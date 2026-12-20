"""Pull-based reconciliation of Plivo DND-blocked outbound SMS."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from herald.config import HeraldSettings
from herald.db.models import ChurchSettings, DncChannel, DncSource
from herald.dnc.service import DncService
from herald.ingestion.normalize import normalize_phone
from herald.providers.telephony import TelephonyProvider
from herald.security.crypto import SecretBox, hash_phone


@dataclass(frozen=True)
class SmsReconciliationResult:
    fetched_count: int
    applied_count: int
    watermark: datetime | None


def get_church_settings(session: Session) -> ChurchSettings | None:
    return session.execute(select(ChurchSettings).limit(1)).scalars().first()


def plivo_sms_configured(session: Session) -> bool:
    church = get_church_settings(session)
    return bool(
        church is not None
        and church.plivo_auth_id_enc
        and church.plivo_auth_token_enc
        and church.sms_from_number
    )


async def reconcile_dnd_blocked_sms(
    session: Session,
    settings: HeraldSettings,
    telephony: TelephonyProvider,
    *,
    now: datetime | None = None,
    sender_override: str | None = None,
) -> SmsReconciliationResult:
    """Mirror Plivo `error_code=200` DND blocks into DNC and advance the watermark.

    Plivo enforces STOP/UNSTOP carrier-side even when Herald is asleep and rejects
    blocked outbound SMS at zero cost with error code 200. Database changes are
    flushed but not committed here, so callers can make DNC updates and watermark
    advancement part of one atomic transaction.
    """
    current = now or datetime.now(UTC)
    church = get_church_settings(session)

    sender = sender_override
    if sender is None and church is not None and church.sms_from_number:
        sender = SecretBox(settings.secret_key).decrypt(church.sms_from_number)

    def canonical(phone: str) -> str:
        return normalize_phone(phone) or phone.lstrip("+")

    canonical_sender = canonical(sender) if sender else None
    sender_hash = (
        hash_phone(canonical_sender, settings.secret_key) if canonical_sender else None
    )
    watermark = None if church is None else church.last_sms_reconciled_at
    watermark_matches_sender = (
        sender_hash is not None
        and church is not None
        and church.last_sms_reconcile_sender_hash == sender_hash
    )
    since = watermark if watermark_matches_sender else None
    if since is None:
        since = current - timedelta(days=settings.sms_reconcile_lookback_days)
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    # Plivo MDRs commonly render numbers without the leading '+'; query with
    # that form, then still defend locally because account-level listing is shared
    # across senders and campaigns.
    query_sender = sender.lstrip("+") if sender else None
    records = await telephony.list_dnd_blocked_messages(since, query_sender)
    records = sorted(records, key=lambda record: (record.message_time, record.message_uuid))

    dnc = DncService(settings.secret_key)
    applied = 0
    latest = since
    for record in records:
        message_time = record.message_time
        if message_time.tzinfo is None:
            message_time = message_time.replace(tzinfo=UTC)
        if (
            canonical_sender is not None
            and record.from_number
            and canonical(record.from_number) != canonical_sender
        ):
            continue
        # A historical block must not undo a later UNSTOP/admin removal that was
        # already mirrored locally while Herald was awake.
        if dnc.removal_recorded_after(
            session, record.to_number, DncChannel.SMS, message_time
        ):
            continue
        dnc.add_opt_out(
            session,
            record.to_number,
            DncChannel.SMS,
            DncSource.SMS_STOP,
            reason="Plivo DND block (error_code 200)",
        )
        applied += 1
        if message_time > latest:
            latest = message_time

    # Advance even when no rows were returned so a quiet installation does not
    # rescan the full lookback window on every startup.
    watermark = max(current, latest)
    if church is not None:
        # Write timestamp and sender hash as one SQL update even when the hash is
        # unchanged in this ORM session. Attribute assignment alone can omit an
        # unchanged hash, pairing a newer watermark with another overlapping
        # scan's sender in the database.
        session.execute(
            update(ChurchSettings)
            .where(ChurchSettings.id == church.id)
            .values(
                last_sms_reconciled_at=watermark,
                last_sms_reconcile_sender_hash=sender_hash,
            )
            .execution_options(synchronize_session=False)
        )
    session.flush()
    return SmsReconciliationResult(
        fetched_count=len(records), applied_count=applied, watermark=watermark
    )
