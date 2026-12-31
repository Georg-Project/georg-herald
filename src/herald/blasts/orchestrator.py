"""Blast orchestrator: drafts, two-step confirmation, paced dispatch, cancel, purge."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from herald.config import HeraldSettings
from herald.db.models import (
    Blast,
    BlastChannel,
    BlastRecipient,
    BlastStatus,
    ChurchSettings,
    RecipientStatus,
)
from herald.dnc.service import DncService
from herald.ingestion.normalize import normalize_phone
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import SmsResult, TelephonyProvider
from herald.security.crypto import SecretBox
from herald.sms.reconcile import plivo_sms_configured, reconcile_dnd_blocked_sms
from herald.sms.segments import (
    count_segments,
    detect_encoding,
    estimate_sms_cost,
    format_sms_body,
)
from herald.voice.mpc_engine import estimate_voice_cost

CONFIRMATION_TOKEN_TTL_SECONDS = 900


class BlastCapExceededError(ValueError):
    """Raised when a draft exceeds recipient or spend caps."""

    def __init__(self, message: str, *, cap: float, requested: float, kind: str) -> None:
        super().__init__(message)
        self.cap = cap
        self.requested = requested
        self.kind = kind


class BlastStateError(ValueError):
    """Raised on invalid blast state transitions or confirmation tokens."""


@dataclass(frozen=True)
class BlastConfirmationPreview:
    blast_id: str
    recipient_count: int
    dnc_excluded_count: int
    caller_id_masked: str | None
    audio_duration_seconds: float | None
    sms_segments: int | None
    sms_encoding: str | None
    estimated_cost_usd: float | None
    max_spend_usd: float | None
    ten_dlc_warning: str | None
    confirmation_token: str


def voice_webhook_path(session: Session, suffix: str) -> str:
    """Provider-specific voice webhook path for outbound calls (ADR 0006).

    Telnyx Call Control posts events for a call to the ``webhook_url`` given at
    dial time, so blast/test routing identifiers travel as query parameters.
    """
    church = session.execute(select(ChurchSettings).limit(1)).scalars().first()
    provider = str(getattr(church, "telephony_provider", "plivo") or "plivo")
    if provider.strip().lower() == "telnyx":
        if suffix.startswith("test/"):
            asset_id = suffix.removeprefix("test/")
            return f"/webhooks/telnyx/voice/events?mode=test&asset_id={asset_id}"
        blast_id, _, recipient_id = suffix.partition("/")
        return (
            f"/webhooks/telnyx/voice/events?blast_id={blast_id}"
            f"&recipient_id={recipient_id}"
        )
    return f"/webhooks/plivo/mpc/{suffix}"


def mask_caller_id(caller_id: str) -> str:
    if len(caller_id) <= 4:
        return "#" * len(caller_id)
    return "#" * (len(caller_id) - 4) + caller_id[-4:]


class BlastOrchestrator:
    """Coordinates drafts, confirmation, dispatch, cancellation, and PII purge."""

    def __init__(self, settings: HeraldSettings) -> None:
        self._settings = settings
        self._box = SecretBox(settings.secret_key)
        self._dnc = DncService(settings.secret_key)

    # -- draft creation -----------------------------------------------------

    def create_draft(
        self,
        session: Session,
        title: str,
        channel: BlastChannel,
        candidates: list[RecipientCandidate],
        caller_id: str,
        audio_asset_id: str | None = None,
        sms_body: str | None = None,
        append_opt_out_footer: bool = True,
        max_spend_usd: float | None = None,
        created_by_id: str | None = None,
    ) -> Blast:
        if channel == BlastChannel.SMS and not self._settings.sms_enabled:
            raise BlastStateError("SMS blasts are disabled in this deployment")
        if len(candidates) > self._settings.max_recipients_per_blast:
            raise BlastCapExceededError(
                "candidate count exceeds max recipients per blast",
                cap=float(self._settings.max_recipients_per_blast),
                requested=float(len(candidates)),
                kind="recipients",
            )
        summary = self._dnc.filter_recipients(session, candidates, channel)
        if not summary.recipients:
            raise BlastCapExceededError(
                "no eligible recipients after normalization and DNC filtering",
                cap=1.0,
                requested=0.0,
                kind="recipients",
            )
        if len(summary.recipients) > self._settings.max_recipients_per_blast:
            raise BlastCapExceededError(
                "recipient count exceeds max recipients per blast",
                cap=float(self._settings.max_recipients_per_blast),
                requested=float(len(summary.recipients)),
                kind="recipients",
            )

        recipient_count = len(summary.recipients)
        estimated_cost: float
        if channel == BlastChannel.VOICE:
            if audio_asset_id is None:
                raise ValueError("voice blasts require an audio asset")
            from herald.db.models import AudioAsset

            asset = session.get(AudioAsset, audio_asset_id)
            if asset is None:
                raise ValueError("audio asset not found")
            estimated_cost = estimate_voice_cost(
                recipient_count, asset.duration_seconds or 0.0
            )
        else:
            if not sms_body:
                raise ValueError("SMS blasts require a body")
            estimated_cost = estimate_sms_cost(
                recipient_count, sms_body, append_opt_out_footer
            ).cost_usd

        cap = max_spend_usd if max_spend_usd is not None else self._settings.max_spend_usd_per_blast
        effective_cap = min(cap, self._settings.max_spend_usd_per_blast)
        if estimated_cost > effective_cap:
            raise BlastCapExceededError(
                "estimated cost exceeds spend cap",
                cap=effective_cap,
                requested=estimated_cost,
                kind="spend",
            )

        now = datetime.now(UTC)
        blast = Blast(
            title=title,
            channel=channel,
            status=BlastStatus.DRAFT,
            audio_asset_id=audio_asset_id if channel == BlastChannel.VOICE else None,
            sms_body=sms_body if channel == BlastChannel.SMS else None,
            sms_append_footer=append_opt_out_footer,
            caller_id=self._box.encrypt(caller_id),
            recipient_count=recipient_count,
            dnc_excluded_count=summary.dnc_excluded_count,
            estimated_cost_usd=estimated_cost,
            max_spend_usd=cap,
            created_by_id=created_by_id,
            purge_recipients_after=now + timedelta(
                days=self._settings.recipient_retention_days
            ),
        )
        session.add(blast)
        session.flush()

        for parsed in summary.recipients:
            session.add(
                BlastRecipient(
                    blast_id=blast.id,
                    display_name=parsed.display_name,
                    phone_hash=parsed.phone_hash,
                    phone_e164_enc=self._box.encrypt(parsed.phone_e164),
                    status=RecipientStatus.QUEUED,
                )
            )
        session.flush()
        return blast

    # -- confirmation --------------------------------------------------------

    def _sign_confirmation(self, blast_id: str, expires_at: int) -> str:
        payload = f"confirm:{blast_id}:{expires_at}".encode()
        sig = hmac.new(
            self._settings.secret_key.encode(), payload, hashlib.sha256
        ).hexdigest()
        return f"{expires_at}.{sig}"

    def _verify_confirmation(self, blast_id: str, token: str) -> bool:
        try:
            expires_text, sig = token.split(".", 1)
            expires_at = int(expires_text)
        except ValueError:
            return False
        if int(time.time()) > expires_at:
            return False
        payload = f"confirm:{blast_id}:{expires_at}".encode()
        expected = hmac.new(
            self._settings.secret_key.encode(), payload, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected)

    def prepare_confirmation(
        self, session: Session, blast_id: str
    ) -> BlastConfirmationPreview:
        blast = session.get(Blast, blast_id)
        if blast is None:
            raise BlastStateError("blast not found")
        if blast.status != BlastStatus.DRAFT:
            raise BlastStateError("blast is not in DRAFT status")

        caller_masked = None
        if blast.caller_id:
            caller_masked = mask_caller_id(self._box.decrypt(blast.caller_id))

        audio_duration = None
        sms_segments = None
        sms_encoding = None
        if blast.channel == BlastChannel.VOICE and blast.audio_asset is not None:
            audio_duration = blast.audio_asset.duration_seconds
        elif blast.channel == BlastChannel.SMS and blast.sms_body:
            final_body = format_sms_body(blast.sms_body, blast.sms_append_footer)
            sms_segments = count_segments(final_body)
            sms_encoding = detect_encoding(final_body)

        ten_dlc_warning = None
        if blast.channel == BlastChannel.SMS:
            ten_dlc_warning = (
                "SMS 10DLC registration is not verified; delivery may be blocked "
                "or filtered by carriers."
            )

        expires_at = int(time.time()) + CONFIRMATION_TOKEN_TTL_SECONDS
        return BlastConfirmationPreview(
            blast_id=blast.id,
            recipient_count=blast.recipient_count,
            dnc_excluded_count=blast.dnc_excluded_count,
            caller_id_masked=caller_masked,
            audio_duration_seconds=audio_duration,
            sms_segments=sms_segments,
            sms_encoding=sms_encoding,
            estimated_cost_usd=blast.estimated_cost_usd,
            max_spend_usd=blast.max_spend_usd,
            ten_dlc_warning=ten_dlc_warning,
            confirmation_token=self._sign_confirmation(blast.id, expires_at),
        )

    # -- dispatch ------------------------------------------------------------

    def _recipient_unit_cost(self, blast: Blast) -> float:
        if blast.recipient_count <= 0 or blast.estimated_cost_usd is None:
            return 0.0
        return blast.estimated_cost_usd / blast.recipient_count

    async def confirm_and_start(
        self,
        session: Session,
        blast_id: str,
        confirmation_token: str,
        telephony: TelephonyProvider,
        opt_in_attested: bool = False,
    ) -> Blast:
        blast = session.get(Blast, blast_id)
        if blast is None:
            raise BlastStateError("blast not found")
        if blast.status != BlastStatus.DRAFT:
            raise BlastStateError("blast is not in DRAFT status")
        if not self._verify_confirmation(blast_id, confirmation_token):
            raise BlastStateError("invalid or expired confirmation token")
        if blast.channel == BlastChannel.SMS and not self._settings.sms_enabled:
            raise BlastStateError("SMS blasts are disabled in this deployment")
        if blast.channel == BlastChannel.SMS and not opt_in_attested:
            raise BlastStateError(
                "SMS blasts require explicit opt-in attestation before sending"
            )

        if blast.channel == BlastChannel.SMS and plivo_sms_configured(session):
            # Best effort only: Plivo enforces STOP carrier-side at zero cost even
            # if this local mirror cannot be synchronized. Never expose provider
            # exception text because HTTP errors can contain credential-bearing URLs.
            try:
                blast_sender = self._box.decrypt(blast.caller_id) if blast.caller_id else None
                await reconcile_dnd_blocked_sms(
                    session, self._settings, telephony, sender_override=blast_sender
                )
                session.commit()
            except Exception as exc:
                session.rollback()
                logging.getLogger(__name__).warning(
                    "pre-blast SMS DND reconciliation failed: %s", type(exc).__name__
                )
            session.refresh(blast)
            if blast.status != BlastStatus.DRAFT:
                raise BlastStateError("blast changed state during SMS reconciliation")

        blast.status = BlastStatus.CONFIRMED
        session.flush()
        blast.status = BlastStatus.RUNNING
        blast.started_at = datetime.now(UTC)
        # Commit before the first provider call so concurrent watchdogs and
        # webhook workers can see non-draft in-flight work. A crash after this
        # point leaves a RUNNING blast for the sanity-timeout path to surface.
        session.commit()

        caller_id = self._box.decrypt(blast.caller_id) if blast.caller_id else ""
        cap = (
            blast.max_spend_usd
            if blast.max_spend_usd is not None
            else self._settings.max_spend_usd_per_blast
        )
        unit_cost = self._recipient_unit_cost(blast)
        spent = 0.0
        pace = 1.0 / self._settings.default_cps
        capping = False

        stmt = (
            select(BlastRecipient)
            .where(BlastRecipient.blast_id == blast.id)
            .order_by(BlastRecipient.id)
        )
        recipients = list(session.execute(stmt).scalars().all())
        for recipient in recipients:
            # Pick up emergency cancellation committed by another session/task.
            session.refresh(blast)
            if blast.status == BlastStatus.CANCELLED:
                recipient.status = RecipientStatus.CANCELLED
                recipient.error_message = "blast cancelled mid-dispatch"
                session.commit()
                continue
            if recipient.status != RecipientStatus.QUEUED:
                continue
            # Epsilon tolerance: binary floating-point accumulation must not
            # cancel the final recipient of an exactly-at-cap blast.
            if capping or (unit_cost > 0 and spent + unit_cost > cap + 1e-9):
                capping = True
                recipient.status = RecipientStatus.CANCELLED
                recipient.error_message = "spend cap reached mid-blast"
                continue
            if not recipient.phone_e164_enc:
                # PII already purged past retention; never sendable.
                recipient.status = RecipientStatus.CANCELLED
                recipient.error_message = "recipient PII purged before dispatch"
                session.commit()
                continue
            phone = self._box.decrypt(recipient.phone_e164_enc)
            if self._dnc.is_opted_out(session, phone, blast.channel):
                recipient.status = RecipientStatus.DNC_SKIPPED
                session.commit()
                continue
            try:
                if blast.channel == BlastChannel.VOICE:
                    answer_url = (
                        f"{self._settings.base_url}"
                        f"{voice_webhook_path(session, f'{blast.id}/{recipient.id}')}"
                    )
                    result = await telephony.start_mpc_call(phone, caller_id, answer_url)
                    session.refresh(recipient)
                    recipient.provider_call_uuid = result.call_uuid
                    recipient.mpc_name = result.mpc_name
                    # A fast webhook may already have marked this recipient;
                    # only advance recipients the callbacks haven't touched.
                    if recipient.status == RecipientStatus.QUEUED:
                        recipient.status = RecipientStatus.DIALING
                    elif recipient.status == RecipientStatus.CANCELLED:
                        # Emergency stop landed while Plivo was accepting the call:
                        # it is live but was never tracked, so tear it down now.
                        # A teardown failure must not flip the recipient to FAILED;
                        # provider IDs are recorded so a later cancel can retry.
                        with contextlib.suppress(Exception):
                            await telephony.end_mpc(result.mpc_name)
                else:
                    body = format_sms_body(
                        blast.sms_body or "", blast.sms_append_footer
                    )
                    status_url = (
                        f"{self._settings.base_url}/webhooks/plivo/sms/status/"
                        f"{blast.id}/{recipient.id}"
                    )
                    sms_sender = cast(Callable[..., Awaitable[SmsResult]], telephony.send_sms)
                    try:
                        sms_result = await sms_sender(
                            phone, caller_id, body, status_callback_url=status_url
                        )
                    except TypeError:
                        sms_result = await sms_sender(phone, caller_id, body)
                    session.refresh(recipient)
                    recipient.provider_message_uuid = sms_result.message_uuid
                    # A delivery/failure callback may already have committed the
                    # final outcome; never overwrite it with the interim SENT.
                    if recipient.status == RecipientStatus.QUEUED:
                        recipient.status = RecipientStatus.SENT
                spent = round(spent + unit_cost, 9)
            except Exception as exc:  # provider failure must not halt the blast
                recipient.status = RecipientStatus.FAILED
                recipient.error_message = type(exc).__name__
            # Commit per recipient so webhook handlers in other sessions can see
            # provider identifiers as soon as the call is placed.
            session.commit()
            await asyncio.sleep(pace)

        session.refresh(blast)
        blast.actual_cost_usd = round(spent, 4)
        if blast.status != BlastStatus.CANCELLED:
            blast.status = BlastStatus.COMPLETED
        blast.completed_at = datetime.now(UTC)
        session.commit()
        return blast

    # -- single-recipient test send ------------------------------------------

    async def send_test_message(
        self,
        session: Session,
        channel: BlastChannel,
        to_e164: str,
        caller_id: str,
        telephony: TelephonyProvider,
        audio_asset_id: str | None = None,
        sms_body: str | None = None,
    ) -> str:
        """Send a single test call/SMS. Returns the provider call/message UUID."""
        normalized = normalize_phone(to_e164)
        if normalized is None:
            raise ValueError("destination is not valid E.164-normalizable input")
        if channel == BlastChannel.VOICE:
            answer_url = (
                f"{self._settings.base_url}"
                f"{voice_webhook_path(session, 'test/' + (audio_asset_id or 'none'))}"
            )
            result = await telephony.start_mpc_call(normalized, caller_id, answer_url)
            return result.call_uuid
        if not sms_body:
            raise ValueError("test SMS requires a body")
        sms_result = await telephony.send_sms(
            normalized, caller_id, format_sms_body(sms_body)
        )
        return sms_result.message_uuid

    # -- emergency cancel -----------------------------------------------------

    async def cancel_blast(
        self, session: Session, blast_id: str, telephony: TelephonyProvider
    ) -> int:
        """Emergency stop: cancel queued recipients and end active MPCs."""
        blast = session.get(Blast, blast_id)
        if blast is None:
            raise BlastStateError("blast not found")
        blast.status = BlastStatus.CANCELLED
        blast.completed_at = datetime.now(UTC)

        stmt = select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
        recipients = list(session.execute(stmt).scalars().all())
        cancelled = 0
        active_mpcs: set[str] = set()
        for recipient in recipients:
            if recipient.status == RecipientStatus.QUEUED:
                recipient.status = RecipientStatus.CANCELLED
                cancelled += 1
            elif (
                recipient.status
                in (
                    RecipientStatus.DIALING,
                    RecipientStatus.ANSWERED,
                    RecipientStatus.VOICEMAIL_RESTARTED,
                    # Cancelled mid-send with a live call whose teardown failed or
                    # raced the first stop; provider IDs let us retry.
                    RecipientStatus.CANCELLED,
                    RecipientStatus.FAILED,
                )
                and recipient.mpc_name
            ):
                active_mpcs.add(recipient.mpc_name)
        for mpc_name in active_mpcs:
            # A teardown failure (e.g. Plivo 404 for an already-ended room) must
            # not skip teardown of the remaining live calls.
            with contextlib.suppress(Exception):
                await telephony.end_mpc(mpc_name)
        session.flush()
        return cancelled

    # -- PII TTL purge ---------------------------------------------------------

    def purge_expired_recipients(
        self, session: Session, now: datetime | None = None
    ) -> int:
        """Overwrite recipient phone PII past retention, preserving aggregate stats."""
        current = now or datetime.now(UTC)
        stmt = select(Blast).where(Blast.purge_recipients_after <= current)
        purged = 0
        for blast in session.execute(stmt).scalars().all():
            recipient_stmt = select(BlastRecipient).where(
                BlastRecipient.blast_id == blast.id,
                BlastRecipient.phone_e164_enc != b"",
            )
            for recipient in session.execute(recipient_stmt).scalars().all():
                recipient.phone_e164_enc = b""
                recipient.display_name = None
                purged += 1
        session.flush()
        return purged
