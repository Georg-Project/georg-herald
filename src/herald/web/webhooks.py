"""Plivo webhook and signed-media router.

Built by ``create_webhooks_router`` so the application layer wires dependencies
(settings, session factory, telephony provider, DNC service) without this module
owning construction. No raw phone numbers are ever logged here.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from herald.audio.dialin import (
    DialInError,
    DialInRecordingService,
    InvalidRecordingUrlError,
    InvalidTokenError,
    hash_dialin_pin,
    verify_pending_media_token,
)
from herald.audio.guest import (
    GuestRecordingService,
    GuestRequestInactiveError,
    GuestSubmissionError,
    hash_standing_pin,
    request_is_active,
    standing_entry_token,
    verify_inbox_media_token,
)
from herald.audio.service import AudioService, build_signed_media_url
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    Blast,
    BlastRecipient,
    ChurchSettings,
    DialInRecordingSession,
    DialInSessionStatus,
    DncChannel,
    DncSource,
    RecipientStatus,
    RecordingRequest,
)
from herald.dnc.service import DncService
from herald.providers.telephony import TelephonyProvider
from herald.security.crypto import SecretBox, verify_media_token
from herald.sms.inbound import classify_inbound_sms
from herald.voice.mpc_engine import MpcCallState, MpcEvent, MpcVoiceEngine

_STATUS_MAP = {
    "sent": RecipientStatus.SENT,
    "delivered": RecipientStatus.DELIVERED,
    "failed": RecipientStatus.FAILED,
    "undelivered": RecipientStatus.FAILED,
    "rejected": RecipientStatus.FAILED,
    "queued": RecipientStatus.QUEUED,
}


def create_webhooks_router(
    *,
    session_factory: sessionmaker[Session],
    settings: HeraldSettings,
    telephony: TelephonyProvider,
    dnc_service: DncService,
    plivo_auth_token: str = "",
    auth_token_getter: Callable[[], str] | None = None,
    telnyx_public_key_getter: Callable[[], str] | None = None,
    dialin_service: DialInRecordingService | None = None,
) -> APIRouter:
    router = APIRouter()
    box = SecretBox(settings.secret_key)
    engine = MpcVoiceEngine(
        restart_window_seconds=float(settings.mpc_restart_window_seconds),
        max_restarts=settings.mpc_max_restarts,
    )
    # In-memory per-call MPC state. Reconstructed state after a restart is
    # conservative: unknown join time means no further voicemail restarts.
    mpc_states: dict[str, MpcCallState] = {}
    test_states: dict[str, MpcCallState] = {}

    def verify(
        request: Request,
        body: bytes,
        signature: str | None,
        params: dict[str, str] | None = None,
    ) -> bool:
        token = auth_token_getter() if auth_token_getter is not None else plivo_auth_token
        if not token:
            # No signing key configured: never trust inbound webhooks.
            return False
        nonce = request.headers.get("x-plivo-signature-v3-nonce")
        url = str(request.url)
        checker = cast(Callable[..., bool], telephony.verify_webhook_signature)
        try:
            return bool(
                checker(url, body, signature, token, nonce=nonce, params=params)
            )
        except TypeError:
            return bool(checker(url, body, signature, token))

    @router.get("/media/inbox/{submission_id}")
    def get_inbox_media(submission_id: str, token: str = "") -> Response:
        if not verify_inbox_media_token(submission_id, token, settings.secret_key):
            return Response(status_code=403)
        from herald.db.models import RecordingSubmission, RecordingSubmissionStatus

        with session_factory() as session:
            row = session.get(RecordingSubmission, submission_id)
            if (
                row is None
                or row.status != RecordingSubmissionStatus.PENDING
                or not row.file_path
            ):
                return Response(status_code=404)
            path = Path(row.file_path)
            if not path.exists():
                return Response(status_code=404)
            return FileResponse(path, media_type="audio/mpeg")

    @router.get("/media/{asset_id}")
    def get_media(asset_id: str, token: str = "") -> Response:
        if not verify_media_token(asset_id, token, settings.secret_key):
            return Response(status_code=403)
        with session_factory() as session:
            asset = session.get(AudioAsset, asset_id)
            if asset is None or not asset.file_path:
                return Response(status_code=404)
            path = Path(asset.file_path)
            if not path.exists():
                return Response(status_code=404)
            return FileResponse(path, media_type="audio/mpeg")

    @router.post("/webhooks/plivo/mpc/test/{asset_id}")
    async def mpc_test_event(asset_id: str, request: Request) -> Response:
        """Voice test-call webhook: plays one audio asset in a 1-participant MPC.

        Stateless apart from in-memory engine state; no Blast row required.
        """
        body = await request.body()
        form = await request.form()
        params = {str(k): str(v) for k, v in form.items()}
        signature = request.headers.get("x-plivo-signature-v3")
        if not verify(request, body, signature, params):
            return Response(status_code=403)

        event_name = str(form.get("Event") or form.get("event") or "")
        mpc_name = str(form.get("MPCName") or form.get("mpc_name") or "")
        call_uuid = str(form.get("CallUUID") or form.get("call_uuid") or "")

        with session_factory() as session:
            asset = session.get(AudioAsset, asset_id)
            if asset is None:
                return Response(status_code=404)
            audio_url = build_signed_media_url(asset.id, settings)

        state_key = mpc_name or call_uuid or asset_id
        state = test_states.get(state_key)
        if state is None:
            state = MpcCallState(
                mpc_name=mpc_name,
                call_uuid=call_uuid,
                audio_url=audio_url,
            )
            test_states[state_key] = state

        try:
            event_time = float(str(form.get("EventTime") or "")) or None
        except ValueError:
            event_time = None
        digit = form.get("Digits") or form.get("Digit")
        exit_cause = form.get("ExitCause") or form.get("HangupCause")
        actions = engine.handle_event(
            state,
            event_name,
            event_time=event_time,
            digit=str(digit) if digit else None,
            exit_cause=str(exit_cause) if exit_cause else None,
        )
        for action in actions:
            if action.kind == "PlayAudio" and action.audio_url:
                await telephony.play_mpc_audio(state.mpc_name, state.call_uuid, action.audio_url)
            elif action.kind == "RestartAudio" and action.audio_url:
                await telephony.stop_mpc_audio(state.mpc_name, state.call_uuid)
                await telephony.play_mpc_audio(state.mpc_name, state.call_uuid, action.audio_url)
            elif action.kind == "EndMpc":
                await telephony.end_mpc(state.mpc_name)
                test_states.pop(state_key, None)
        return Response(status_code=200)

    @router.post("/webhooks/plivo/mpc/{blast_id}/{recipient_id}")
    async def mpc_event(blast_id: str, recipient_id: str, request: Request) -> Response:
        body = await request.body()
        form = await request.form()
        params = {str(k): str(v) for k, v in form.items()}
        signature = request.headers.get("x-plivo-signature-v3")
        if not verify(request, body, signature, params):
            return Response(status_code=403)

        event_name = str(form.get("Event") or form.get("event") or "")
        digit = form.get("Digits") or form.get("Digit")
        exit_cause = form.get("ExitCause") or form.get("HangupCause")
        billed = form.get("TotalCost") or form.get("BillRate")

        with session_factory() as session:
            recipient = session.get(BlastRecipient, recipient_id)
            if recipient is None or recipient.blast_id != blast_id:
                return Response(status_code=404)
            blast = session.get(Blast, blast_id)
            if blast is None:
                return Response(status_code=404)

            state = mpc_states.get(recipient_id)
            if state is None:
                audio_url = ""
                if blast.audio_asset_id:
                    audio_url = build_signed_media_url(blast.audio_asset_id, settings)
                state = MpcCallState(
                    mpc_name=recipient.mpc_name or "",
                    call_uuid=recipient.provider_call_uuid or "",
                    audio_url=audio_url,
                    restart_count=recipient.restart_count,
                )
                mpc_states[recipient_id] = state

            try:
                event_time = float(str(form.get("EventTime") or "")) or None
            except ValueError:
                event_time = None
            actions = engine.handle_event(
                state,
                event_name,
                event_time=event_time,
                digit=str(digit) if digit else None,
                exit_cause=str(exit_cause) if exit_cause else None,
            )

            for action in actions:
                if action.kind == "PlayAudio" and action.audio_url:
                    await telephony.play_mpc_audio(
                        state.mpc_name, state.call_uuid, action.audio_url
                    )
                elif action.kind == "RestartAudio" and action.audio_url:
                    await telephony.stop_mpc_audio(state.mpc_name, state.call_uuid)
                    await telephony.play_mpc_audio(
                        state.mpc_name, state.call_uuid, action.audio_url
                    )
                    recipient.restart_count = state.restart_count
                    recipient.status = RecipientStatus.VOICEMAIL_RESTARTED
                elif action.kind == "EndMpc":
                    await telephony.end_mpc(state.mpc_name)
                elif action.kind == "OptOutVoice":
                    phone = box.decrypt(recipient.phone_e164_enc)
                    dnc_service.add_opt_out(
                        session, phone, DncChannel.VOICE, DncSource.DTMF
                    )
                elif action.kind == "MarkCompleted":
                    if recipient.status != RecipientStatus.VOICEMAIL_RESTARTED:
                        recipient.status = RecipientStatus.COMPLETED
                    else:
                        recipient.status = RecipientStatus.COMPLETED
                elif action.kind == "MarkFailed":
                    recipient.status = RecipientStatus.FAILED
                    recipient.error_message = action.reason

            if event_name == MpcEvent.PARTICIPANT_JOIN:
                recipient.status = RecipientStatus.ANSWERED
            if billed:
                with contextlib.suppress(ValueError):
                    recipient.billed_amount_usd = float(str(billed))
            recipient.restart_count = state.restart_count
            session.commit()
        return Response(status_code=200)

    @router.post("/webhooks/plivo/sms/status/{blast_id}/{recipient_id}")
    async def sms_status(blast_id: str, recipient_id: str, request: Request) -> Response:
        body = await request.body()
        form = await request.form()
        params = {str(k): str(v) for k, v in form.items()}
        signature = request.headers.get("x-plivo-signature-v3")
        if not verify(request, body, signature, params):
            return Response(status_code=403)

        status_text = str(form.get("Status") or "").lower()
        error_code = str(form.get("ErrorCode") or form.get("error_code") or "")
        billed = form.get("TotalCost") or form.get("billed_amount")

        with session_factory() as session:
            recipient = session.get(BlastRecipient, recipient_id)
            if recipient is None or recipient.blast_id != blast_id:
                return Response(status_code=404)
            if error_code == "200":
                phone = ""
                if recipient.phone_e164_enc:
                    phone = box.decrypt(recipient.phone_e164_enc)
                if not phone:
                    phone = str(form.get("To") or "")
                if phone:
                    dnc_service.add_opt_out(
                        session,
                        phone,
                        DncChannel.SMS,
                        DncSource.SMS_STOP,
                        reason="Plivo DND block (error_code 200)",
                    )
            new_status = _STATUS_MAP.get(status_text)
            if new_status is not None:
                recipient.status = new_status
            message_uuid = form.get("MessageUUID")
            if message_uuid:
                recipient.provider_message_uuid = str(message_uuid)
            if billed:
                with contextlib.suppress(ValueError):
                    recipient.billed_amount_usd = float(str(billed))
            session.commit()
        return Response(status_code=200)

    @router.post("/webhooks/plivo/sms/inbound")
    async def sms_inbound(request: Request) -> Response:
        body = await request.body()
        form = await request.form()
        params = {str(k): str(v) for k, v in form.items()}
        signature = request.headers.get("x-plivo-signature-v3")
        if not verify(request, body, signature, params):
            return Response(status_code=403)

        from_number = str(form.get("From") or "")
        text = str(form.get("Text") or "")
        classification = classify_inbound_sms(text)

        with session_factory() as session:
            if classification == "opt_out":
                dnc_service.add_opt_out(
                    session,
                    from_number,
                    DncChannel.SMS,
                    DncSource.SMS_STOP,
                    reason="inbound STOP keyword",
                )
                session.commit()
            elif classification == "opt_in":
                dnc_service.remove_opt_out(session, from_number, DncChannel.SMS)
                session.commit()
        return Response(status_code=200)

    # -- Telnyx Call Control voice blast events (ADR 0006) --------------------

    import json as _json

    from herald.providers.telnyx import parse_client_state
    from herald.providers.telnyx import verify_webhook_signature as verify_telnyx_signature

    @dataclass
    class TelnyxCallState:
        joined_at: float | None = None
        restart_count: int = 0
        restart_in_flight: bool = False
        completed: bool = False

    telnyx_states: dict[str, TelnyxCallState] = {}

    def verify_telnyx(request: Request, body: bytes) -> bool:
        public_key = telnyx_public_key_getter() if telnyx_public_key_getter else ""
        if not public_key:
            return False
        signature = request.headers.get("telnyx-signature-ed25519")
        timestamp = request.headers.get("telnyx-timestamp")
        return verify_telnyx_signature(public_key, body, signature, timestamp)

    @router.post("/webhooks/telnyx/voice/events")
    async def telnyx_voice_events(
        request: Request,
        blast_id: str = "",
        recipient_id: str = "",
        mode: str = "",
        asset_id: str = "",
    ) -> Response:
        body = await request.body()
        if not verify_telnyx(request, body):
            return Response(status_code=403)
        try:
            envelope = _json.loads(body.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            return Response(status_code=400)
        data = envelope.get("data") or {}
        if not isinstance(data, dict):
            return Response(status_code=400)
        event_type = str(data.get("event_type") or "")
        payload = data.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        call_control_id = str(payload.get("call_control_id") or "")
        client_state = parse_client_state(str(payload.get("client_state") or ""))

        for_telnyx = getattr(telephony, "for_telnyx", None)
        if callable(for_telnyx):
            try:
                provider = cast(Any, for_telnyx())
            except Exception:
                return Response(status_code=403)
        else:
            provider = cast(Any, telephony)
        now = time.monotonic()
        restart_window = float(settings.mpc_restart_window_seconds)
        max_restarts = int(settings.mpc_max_restarts)

        failure_causes = {
            "no_answer",
            "busy",
            "failed",
            "rejected",
            "cancel",
            "user_busy",
            "call_rejected",
            "unallocated_number",
        }

        if mode == "test":
            state_key = client_state.get("mpc_name") or call_control_id or asset_id
            state = telnyx_states.setdefault(state_key, TelnyxCallState())
            audio_url = ""
            with session_factory() as session:
                asset = session.get(AudioAsset, asset_id) if asset_id else None
                if asset is not None:
                    audio_url = build_signed_media_url(asset.id, settings)
            if not audio_url:
                return Response(status_code=404)
            if event_type == "call.answered":
                await provider.create_conference(
                    call_control_id, client_state.get("mpc_name") or state_key
                )
            elif event_type == "conference.participant.joined":
                state.joined_at = now
                await provider.play_mpc_audio("", call_control_id, audio_url)
            elif event_type == "conference.participant.speak.started":
                within_window = (
                    state.joined_at is not None
                    and (now - state.joined_at) <= restart_window
                )
                if within_window and state.restart_count < max_restarts:
                    state.restart_count += 1
                    state.restart_in_flight = True
                    await provider.stop_mpc_audio("", call_control_id)
                    await provider.play_mpc_audio("", call_control_id, audio_url)
            elif event_type == "call.playback.ended":
                if state.restart_in_flight:
                    state.restart_in_flight = False
                else:
                    await provider.hangup_call(call_control_id)
                    telnyx_states.pop(state_key, None)
            elif event_type == "call.hangup":
                telnyx_states.pop(state_key, None)
            return Response(status_code=200)

        if not blast_id or not recipient_id:
            return Response(status_code=404)

        with session_factory() as session:
            recipient = session.get(BlastRecipient, recipient_id)
            if recipient is None or recipient.blast_id != blast_id:
                return Response(status_code=404)
            blast = session.get(Blast, blast_id)
            if blast is None:
                return Response(status_code=404)

            if recipient.status == RecipientStatus.CANCELLED:
                # Emergency cancellation beat the answer: never start playback
                # on a cancelled recipient, just tear the leg down. A digit-9
                # opt-out is still honored even though the blast was cancelled,
                # and no in-memory state is retained for the cancelled call.
                if event_type in ("call.answered", "conference.participant.joined"):
                    with contextlib.suppress(Exception):
                        await provider.hangup_call(
                            recipient.provider_call_uuid or call_control_id
                        )
                elif event_type == "call.dtmf.received":
                    digit = str(payload.get("digit") or "")
                    if digit == "9":
                        phone = box.decrypt(recipient.phone_e164_enc)
                        dnc_service.add_opt_out(
                            session, phone, DncChannel.VOICE, DncSource.DTMF
                        )
                        session.commit()
                        with contextlib.suppress(Exception):
                            await provider.hangup_call(
                                recipient.provider_call_uuid or call_control_id
                            )
                return Response(status_code=200)

            existing_state = telnyx_states.get(recipient_id)
            if existing_state is None:
                state = TelnyxCallState(restart_count=recipient.restart_count)
                telnyx_states[recipient_id] = state
            else:
                state = existing_state

            mpc_name = recipient.mpc_name or client_state.get("mpc_name") or ""
            call_uuid = recipient.provider_call_uuid or call_control_id
            audio_url = ""
            if blast.audio_asset_id:
                audio_url = build_signed_media_url(blast.audio_asset_id, settings)

            if event_type == "call.answered":
                await provider.create_conference(call_uuid, mpc_name)
                recipient.status = RecipientStatus.ANSWERED
            elif event_type == "conference.participant.joined":
                state.joined_at = now
                if audio_url:
                    await provider.play_mpc_audio(mpc_name, call_uuid, audio_url)
            elif event_type == "conference.participant.speak.started":
                within_window = (
                    state.joined_at is not None
                    and (now - state.joined_at) <= restart_window
                )
                if within_window and state.restart_count < max_restarts and audio_url:
                    state.restart_count += 1
                    state.restart_in_flight = True
                    await provider.stop_mpc_audio(mpc_name, call_uuid)
                    await provider.play_mpc_audio(mpc_name, call_uuid, audio_url)
                    recipient.restart_count = state.restart_count
                    recipient.status = RecipientStatus.VOICEMAIL_RESTARTED
            elif event_type == "call.dtmf.received":
                digit = str(payload.get("digit") or "")
                if digit == "9":
                    phone = box.decrypt(recipient.phone_e164_enc)
                    dnc_service.add_opt_out(
                        session, phone, DncChannel.VOICE, DncSource.DTMF
                    )
                    await provider.hangup_call(call_uuid)
            elif event_type == "call.playback.ended":
                if state.restart_in_flight:
                    state.restart_in_flight = False
                elif not state.completed:
                    state.completed = True
                    await provider.hangup_call(call_uuid)
                    end_reason = str(
                        payload.get("reason")
                        or payload.get("playback_ended_reason")
                        or payload.get("status")
                        or ""
                    ).lower()
                    if end_reason in {"failed", "file_not_found", "error", "failure"}:
                        recipient.status = RecipientStatus.FAILED
                        recipient.error_message = f"playback_{end_reason}"
                    else:
                        recipient.status = RecipientStatus.COMPLETED
            elif event_type == "call.hangup":
                cause = str(payload.get("hangup_cause") or "").lower()
                if cause in failure_causes and recipient.status not in (
                    RecipientStatus.COMPLETED,
                    RecipientStatus.VOICEMAIL_RESTARTED,
                ):
                    recipient.status = RecipientStatus.FAILED
                    recipient.error_message = cause
                elif recipient.status not in (
                    RecipientStatus.VOICEMAIL_RESTARTED,
                    RecipientStatus.FAILED,
                ):
                    recipient.status = RecipientStatus.COMPLETED
                state.completed = True
                telnyx_states.pop(recipient_id, None)
            recipient.restart_count = state.restart_count
            session.commit()
        return Response(status_code=200)

    # -- dial-in phone recording IVR (DEC-005 v3 / ADR 0004) -----------------

    if dialin_service is not None:
        dialin = dialin_service
        # Failed PIN attempts tracked per CallUUID, never persisted.
        pin_failures: dict[str, int] = {}
        router_mode = bool(settings.dialin_router_url and settings.dialin_router_secret)

        def inbox_request_still_active(
            session: Session, row: DialInRecordingSession | None
        ) -> bool:
            if row is None or not row.is_inbox_submission or not row.request_id:
                return True
            recording_request = session.get(RecordingRequest, row.request_id)
            return recording_request is not None and request_is_active(recording_request)

        def xml_response(root: ET.Element) -> Response:
            body = ET.tostring(root, encoding="unicode", xml_declaration=False)
            return Response(content=body, media_type="application/xml")

        def make_response_root() -> ET.Element:
            return ET.Element("Response")

        def speak(parent: ET.Element, text: str) -> None:
            el = ET.SubElement(parent, "Speak")
            el.text = text

        def hangup_xml(text: str) -> Response:
            root = make_response_root()
            speak(root, text)
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        def record_xml(action_url: str) -> Response:
            root = make_response_root()
            speak(root, "Record your message after the beep. Press pound when finished.")
            ET.SubElement(
                root,
                "Record",
                {
                    "action": action_url,
                    "method": "POST",
                    "maxLength": "300",
                    "finishOnKey": "#",
                    "playBeep": "true",
                },
            )
            return xml_response(root)

        def verify_standalone_signature(
            request: Request, body: bytes, params: dict[str, str]
        ) -> bool:
            signature = request.headers.get("x-plivo-signature-v3")
            return verify(request, body, signature, params)

        def action_url(path: str, params: dict[str, str]) -> str:
            from urllib.parse import urlencode

            return f"{settings.base_url}{path}?{urlencode(params)}"

        async def parse_form(request: Request) -> tuple[bytes, dict[str, str]]:
            body = await request.body()
            form = await request.form()
            return body, {str(k): str(v) for k, v in form.items()}

        def load_session(session: Session, session_id: str) -> DialInRecordingSession | None:
            return session.get(DialInRecordingSession, session_id)

        def step_params(row: DialInRecordingSession) -> dict[str, str]:
            return {"session_id": row.id, "step_token": dialin.step_token_for(row)}

        def validate_step(
            row: DialInRecordingSession | None,
            session_id: str,
            step_token: str,
            call_uuid: str,
        ) -> bool:
            if row is None or row.id != session_id:
                return False
            if row.status != DialInSessionStatus.RECORDING or row.call_uuid != call_uuid:
                return False
            return dialin.verify_step(row, call_uuid, step_token)

        def capacity_available(session: Session) -> bool:
            try:
                GuestRecordingService(settings, AudioService(settings)).check_capacity(session)
                return True
            except GuestSubmissionError:
                return False

        def verify_standing_router_signature(
            channel_id: str, call_uuid: str, ts: int, router_sig: str
        ) -> bool:
            if not settings.dialin_router_secret:
                return False
            if abs(int(time.time()) - ts) > 60:
                return False
            expected = hmac.new(
                settings.dialin_router_secret.encode("utf-8"),
                f"{channel_id}:{call_uuid}:{ts}".encode(),
                hashlib.sha256,
            ).hexdigest()
            return hmac.compare_digest(router_sig, expected)

        @router.get("/media/pending/{session_id}")
        def get_pending_media(session_id: str, token: str = "") -> Response:
            if not verify_pending_media_token(session_id, token, settings.secret_key):
                return Response(status_code=403)
            with session_factory() as session:
                row = session.get(DialInRecordingSession, session_id)
                if row is None or not row.pending_audio_path:
                    return Response(status_code=404)
                path = Path(row.pending_audio_path)
                if not path.exists():
                    return Response(status_code=404)
                return FileResponse(path, media_type="audio/mpeg")

        @router.post("/webhooks/plivo/voice/record/answer")
        async def dialin_answer(request: Request) -> Response:
            """Standalone BYO DID entry point."""
            if router_mode:
                return Response(status_code=404)
            body, params = await parse_form(request)
            if not verify_standalone_signature(request, body, params):
                return Response(status_code=403)
            root = make_response_root()
            get_digits = ET.SubElement(
                root,
                "GetDigits",
                {
                    "action": f"{settings.base_url}/webhooks/plivo/voice/record/verify-pin",
                    "method": "POST",
                    "numDigits": "6",
                    "timeout": "15",
                    "retries": "1",
                },
            )
            speak(get_digits, "Welcome. Please enter your six digit recording code.")
            speak(root, "We did not receive your code. Goodbye.")
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        @router.post("/webhooks/plivo/voice/record/verify-pin")
        async def dialin_verify_pin(request: Request) -> Response:
            if router_mode:
                return Response(status_code=404)
            body, params = await parse_form(request)
            if not verify_standalone_signature(request, body, params):
                return Response(status_code=403)
            digits = str(params.get("Digits") or "")
            call_uuid = str(params.get("CallUUID") or "")
            if not call_uuid:
                return Response(status_code=403)
            attempts = pin_failures.get(call_uuid, 0)
            if attempts >= 3:
                return hangup_xml("Too many invalid attempts. Goodbye.")
            pin_hash = hash_dialin_pin(digits, settings.secret_key)
            with session_factory() as session:
                row = dialin.find_by_pin_hash(session, pin_hash)
                standing_match = False
                if row is None:
                    church = session.execute(
                        select(ChurchSettings).limit(1)
                    ).scalars().first()
                    standing_match = bool(
                        church is not None
                        and church.standing_phone_enabled
                        and church.standing_phone_code_hash
                        and hmac.compare_digest(
                            church.standing_phone_code_hash,
                            hash_standing_pin(digits, settings.secret_key),
                        )
                    )
                    if standing_match:
                        if not capacity_available(session):
                            return hangup_xml(
                                "The recording inbox is currently full. Please try again later."
                            )
                        try:
                            row = dialin.spawn_inbox_session(session)
                            dialin.bind_inbox_call(row, call_uuid)
                        except (GuestSubmissionError, InvalidTokenError):
                            return hangup_xml(
                                "The recording inbox is currently full. Please try again later."
                            )
                        session.commit()
                        pin_failures.pop(call_uuid, None)
                        return record_xml(
                            action_url(
                                "/webhooks/plivo/voice/record/captured", step_params(row)
                            )
                        )
                if row is not None and not inbox_request_still_active(session, row):
                    return hangup_xml(
                        "This recording invitation is no longer active. Goodbye."
                    )
                if (
                    row is not None
                    and not standing_match
                    and dialin.verify_standalone_pin(row, digits, call_uuid)
                ):
                    session.commit()
                    pin_failures.pop(call_uuid, None)
                    return record_xml(
                        action_url(
                            "/webhooks/plivo/voice/record/captured", step_params(row)
                        )
                    )
                pin_failures[call_uuid] = attempts + 1
                if pin_failures[call_uuid] >= 3:
                    return hangup_xml("Too many invalid attempts. Goodbye.")
            root = make_response_root()
            get_digits = ET.SubElement(
                root,
                "GetDigits",
                {
                    "action": f"{settings.base_url}/webhooks/plivo/voice/record/verify-pin",
                    "method": "POST",
                    "numDigits": "6",
                    "timeout": "15",
                    "retries": "1",
                },
            )
            speak(get_digits, "Invalid or expired code. Please try again.")
            speak(root, "We did not receive your code. Goodbye.")
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        @router.post("/webhooks/plivo/voice/record/enter")
        async def dialin_enter(
            request: Request,
            session_id: str = "",
            entry_token: str = "",
            ts: int = 0,
            router_sig: str = "",
        ) -> Response:
            """Shared-router entry point: verifies entry token, router signature
            freshness, and binds the first CallUUID (anti-replay)."""
            if not router_mode:
                return Response(status_code=404)
            body, params = await parse_form(request)
            del body
            call_uuid = str(params.get("CallUUID") or "")
            if not session_id or not entry_token or not call_uuid or not ts or not router_sig:
                return Response(status_code=403)
            with session_factory() as session:
                row = load_session(session, session_id)
                if not inbox_request_still_active(session, row):
                    return hangup_xml(
                        "This recording invitation is no longer active. Goodbye."
                    )
                try:
                    dialin.enter_via_router(
                        row, session_id, entry_token, call_uuid, ts, router_sig
                    )
                except InvalidTokenError:
                    return Response(status_code=403)
                session.commit()
                assert row is not None
                return record_xml(
                    action_url("/webhooks/plivo/voice/record/captured", step_params(row))
                )

        @router.post("/webhooks/plivo/voice/record/standing-enter")
        async def dialin_standing_enter(
            request: Request,
            standing_token: str = "",
            channel_id: str = "",
            ts: int = 0,
            router_sig: str = "",
        ) -> Response:
            """Shared-router standing-code entry (router v1.1 additive seam)."""
            if not router_mode:
                return Response(status_code=404)
            body, params = await parse_form(request)
            del body
            call_uuid = str(params.get("CallUUID") or "")
            if not standing_token or not channel_id or not call_uuid or not ts or not router_sig:
                return Response(status_code=403)
            if not verify_standing_router_signature(channel_id, call_uuid, ts, router_sig):
                return Response(status_code=403)
            with session_factory() as session:
                church = session.execute(select(ChurchSettings).limit(1)).scalars().first()
                if (
                    church is None
                    or not church.standing_phone_enabled
                    or not church.standing_phone_session_id
                    or not hmac.compare_digest(
                        channel_id, church.standing_phone_session_id
                    )
                    or not hmac.compare_digest(
                        standing_token,
                        standing_entry_token(
                            church.standing_phone_session_id, settings.secret_key
                        ),
                    )
                ):
                    return Response(status_code=403)
                if not capacity_available(session):
                    return hangup_xml(
                        "The recording inbox is currently full. Please try again later."
                    )
                try:
                    row = dialin.spawn_inbox_session(session)
                    dialin.bind_inbox_call(row, call_uuid)
                except (GuestSubmissionError, InvalidTokenError):
                    return hangup_xml(
                        "The recording inbox is currently full. Please try again later."
                    )
                session.commit()
                return record_xml(
                    action_url("/webhooks/plivo/voice/record/captured", step_params(row))
                )

        @router.post("/webhooks/plivo/voice/record/captured")
        async def dialin_captured(
            request: Request, session_id: str = "", step_token: str = ""
        ) -> Response:
            body, params = await parse_form(request)
            if not router_mode and not verify_standalone_signature(request, body, params):
                return Response(status_code=403)
            call_uuid = str(params.get("CallUUID") or "")
            record_url = str(params.get("RecordUrl") or "")
            if not session_id or not step_token or not call_uuid:
                return Response(status_code=403)
            with session_factory() as session:
                row = load_session(session, session_id)
                if not validate_step(row, session_id, step_token, call_uuid):
                    return Response(status_code=403)
                assert row is not None
                try:
                    await dialin.capture_recording(session, row, session_id, call_uuid, record_url)
                except InvalidRecordingUrlError:
                    return Response(status_code=403)
                except (DialInError, InvalidTokenError):
                    return Response(status_code=422)
                session.commit()
                preview_url = dialin.pending_preview_url(row.id)
                menu_url = action_url(
                    "/webhooks/plivo/voice/record/menu", step_params(row)
                )
            root = make_response_root()
            get_digits = ET.SubElement(
                root,
                "GetDigits",
                {
                    "action": menu_url,
                    "method": "POST",
                    "numDigits": "1",
                    "timeout": "20",
                    "retries": "1",
                },
            )
            play = ET.SubElement(get_digits, "Play")
            play.text = preview_url
            speak(
                get_digits,
                "Press 1 to listen again. Press 2 to re-record. Press 3 to save.",
            )
            speak(root, "We did not receive your selection. Goodbye.")
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        @router.post("/webhooks/plivo/voice/record/menu")
        async def dialin_menu(
            request: Request, session_id: str = "", step_token: str = ""
        ) -> Response:
            body, params = await parse_form(request)
            if not router_mode and not verify_standalone_signature(request, body, params):
                return Response(status_code=403)
            call_uuid = str(params.get("CallUUID") or "")
            digit = str(params.get("Digits") or "")
            if not session_id or not step_token or not call_uuid:
                return Response(status_code=403)
            with session_factory() as session:
                row = load_session(session, session_id)
                if not validate_step(row, session_id, step_token, call_uuid):
                    return Response(status_code=403)
                assert row is not None
                menu_url = action_url(
                    "/webhooks/plivo/voice/record/menu", step_params(row)
                )
                captured_url = action_url(
                    "/webhooks/plivo/voice/record/captured", step_params(row)
                )
                preview_url = dialin.pending_preview_url(row.id)
                if digit == "1":
                    # Replay: rebuild the same GetDigits menu with a fresh preview token.
                    session.commit()
                    root = make_response_root()
                    get_digits = ET.SubElement(
                        root,
                        "GetDigits",
                        {
                            "action": menu_url,
                            "method": "POST",
                            "numDigits": "1",
                            "timeout": "20",
                            "retries": "1",
                        },
                    )
                    play = ET.SubElement(get_digits, "Play")
                    play.text = preview_url
                    speak(
                        get_digits,
                        "Press 1 to listen again. Press 2 to re-record. Press 3 to save.",
                    )
                    speak(root, "We did not receive your selection. Goodbye.")
                    ET.SubElement(root, "Hangup")
                    return xml_response(root)
                if digit == "2":
                    dialin.discard_preview(row, session_id)
                    session.commit()
                    return record_xml(captured_url)
                if digit == "3":
                    if row.is_inbox_submission:
                        try:
                            reference_code = await dialin.save_inbox_recording(
                                session, row, session_id, call_uuid
                            )
                        except GuestRequestInactiveError:
                            return hangup_xml(
                                "This recording invitation is no longer active. Goodbye."
                            )
                        except GuestSubmissionError:
                            return hangup_xml(
                                "The recording inbox is currently full. Please try again later."
                            )
                        except DialInError:
                            return Response(status_code=422)
                        session.commit()
                        spoken = ", ".join(reference_code)
                        return hangup_xml(
                            "Your recording has been submitted for review. "
                            f"Your confirmation number is {spoken}. Thank you. Goodbye."
                        )
                    try:
                        await dialin.save_recording(session, row, session_id, call_uuid)
                    except DialInError:
                        return Response(status_code=422)
                    session.commit()
                    return hangup_xml(
                        "Your recording has been saved. Thank you. Goodbye."
                    )
            # Invalid digit: re-prompt once.
            root = make_response_root()
            get_digits = ET.SubElement(
                root,
                "GetDigits",
                {
                    "action": menu_url,
                    "method": "POST",
                    "numDigits": "1",
                    "timeout": "20",
                    "retries": "1",
                },
            )
            speak(
                get_digits,
                (
                    "Invalid selection. Press 1 to listen again. "
                    "Press 2 to re-record. Press 3 to save."
                ),
            )
            speak(root, "We did not receive your selection. Goodbye.")
            ET.SubElement(root, "Hangup")
            return xml_response(root)


        # -- Telnyx TeXML dial-in recording IVR (ADR 0006) -------------------
        # Mirrors the standalone Plivo XML flow above against the same
        # DialInRecordingService/GuestRecordingService, rendered in TeXML
        # (<Gather>/<Say>/<Play>/<Record>) with CallSid/RecordingUrl form keys.
        # Telnyx IVR is always direct-to-Herald: the shared Plivo router mode
        # does not apply to it.

        def texml_root() -> ET.Element:
            return ET.Element("Response")

        def say(parent: ET.Element, text: str) -> None:
            el = ET.SubElement(parent, "Say")
            el.text = text

        def texml_hangup(text: str) -> Response:
            root = texml_root()
            say(root, text)
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        def texml_pin_prompt(action: str, prompt: str) -> Response:
            root = texml_root()
            gather = ET.SubElement(
                root,
                "Gather",
                {
                    "action": action,
                    "method": "POST",
                    "numDigits": "6",
                    "timeout": "15",
                },
            )
            say(gather, prompt)
            say(root, "We did not receive your code. Goodbye.")
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        def texml_record(action: str) -> Response:
            root = texml_root()
            say(root, "Record your message after the beep. Press pound when finished.")
            ET.SubElement(
                root,
                "Record",
                {
                    "action": action,
                    "method": "POST",
                    "maxLength": "300",
                    "finishOnKey": "#",
                    "playBeep": "true",
                },
            )
            return xml_response(root)

        def texml_menu_prompt(menu_url: str, preview_url: str, invalid: bool = False) -> Response:
            root = texml_root()
            gather = ET.SubElement(
                root,
                "Gather",
                {
                    "action": menu_url,
                    "method": "POST",
                    "numDigits": "1",
                    "timeout": "20",
                },
            )
            play = ET.SubElement(gather, "Play")
            play.text = preview_url
            if invalid:
                say(
                    gather,
                    (
                        "Invalid selection. Press 1 to listen again. "
                        "Press 2 to re-record. Press 3 to save."
                    ),
                )
            else:
                say(
                    gather,
                    "Press 1 to listen again. Press 2 to re-record. Press 3 to save.",
                )
            say(root, "We did not receive your selection. Goodbye.")
            ET.SubElement(root, "Hangup")
            return xml_response(root)

        telnyx_pin_prompt_url = (
            f"{settings.base_url}/webhooks/telnyx/voice/record/verify-pin"
        )

        def verify_texml_request(request: Request, body: bytes) -> bool:
            return verify_telnyx(request, body)

        @router.post("/telnyx/answer")
        @router.post("/webhooks/telnyx/voice/record/answer")
        async def telnyx_dialin_answer(request: Request) -> Response:
            body = await request.body()
            if not verify_texml_request(request, body):
                return Response(status_code=403)
            return texml_pin_prompt(
                telnyx_pin_prompt_url,
                "Welcome. Please enter your six digit recording code.",
            )

        @router.post("/webhooks/telnyx/voice/record/verify-pin")
        async def telnyx_dialin_verify_pin(request: Request) -> Response:
            body, params = await parse_form(request)
            if not verify_texml_request(request, body):
                return Response(status_code=403)
            digits = str(params.get("Digits") or "")
            call_uuid = str(params.get("CallSid") or params.get("CallUUID") or "")
            if not call_uuid:
                return Response(status_code=403)
            attempts = pin_failures.get(call_uuid, 0)
            if attempts >= 3:
                return texml_hangup("Too many invalid attempts. Goodbye.")
            pin_hash = hash_dialin_pin(digits, settings.secret_key)
            with session_factory() as session:
                row = dialin.find_by_pin_hash(session, pin_hash)
                standing_match = False
                if row is None:
                    church = session.execute(
                        select(ChurchSettings).limit(1)
                    ).scalars().first()
                    standing_match = bool(
                        church is not None
                        and church.standing_phone_enabled
                        and church.standing_phone_code_hash
                        and hmac.compare_digest(
                            church.standing_phone_code_hash,
                            hash_standing_pin(digits, settings.secret_key),
                        )
                    )
                    if standing_match:
                        if not capacity_available(session):
                            return texml_hangup(
                                "The recording inbox is currently full. Please try again later."
                            )
                        try:
                            row = dialin.spawn_inbox_session(session)
                            dialin.bind_inbox_call(row, call_uuid)
                        except (GuestSubmissionError, InvalidTokenError):
                            return texml_hangup(
                                "The recording inbox is currently full. Please try again later."
                            )
                        session.commit()
                        pin_failures.pop(call_uuid, None)
                        return texml_record(
                            action_url(
                                "/webhooks/telnyx/voice/record/captured",
                                step_params(row),
                            )
                        )
                if row is not None and not inbox_request_still_active(session, row):
                    return texml_hangup(
                        "This recording invitation is no longer active. Goodbye."
                    )
                if (
                    row is not None
                    and not standing_match
                    and dialin.verify_standalone_pin(row, digits, call_uuid)
                ):
                    session.commit()
                    pin_failures.pop(call_uuid, None)
                    return texml_record(
                        action_url(
                            "/webhooks/telnyx/voice/record/captured",
                            step_params(row),
                        )
                    )
                pin_failures[call_uuid] = attempts + 1
                if pin_failures[call_uuid] >= 3:
                    return texml_hangup("Too many invalid attempts. Goodbye.")
            return texml_pin_prompt(
                telnyx_pin_prompt_url,
                "Invalid or expired code. Please try again.",
            )

        @router.post("/webhooks/telnyx/voice/record/captured")
        async def telnyx_dialin_captured(
            request: Request, session_id: str = "", step_token: str = ""
        ) -> Response:
            body, params = await parse_form(request)
            if not verify_texml_request(request, body):
                return Response(status_code=403)
            call_uuid = str(params.get("CallSid") or params.get("CallUUID") or "")
            record_url = str(
                params.get("RecordingUrl") or params.get("RecordUrl") or ""
            )
            if not session_id or not step_token or not call_uuid:
                return Response(status_code=403)
            with session_factory() as session:
                row = load_session(session, session_id)
                if not validate_step(row, session_id, step_token, call_uuid):
                    return Response(status_code=403)
                assert row is not None
                try:
                    await dialin.capture_recording(session, row, session_id, call_uuid, record_url)
                except InvalidRecordingUrlError:
                    return Response(status_code=403)
                except (DialInError, InvalidTokenError):
                    return Response(status_code=422)
                session.commit()
                preview_url = dialin.pending_preview_url(row.id)
                menu_url = action_url(
                    "/webhooks/telnyx/voice/record/menu", step_params(row)
                )
            return texml_menu_prompt(menu_url, preview_url)

        @router.post("/webhooks/telnyx/voice/record/menu")
        async def telnyx_dialin_menu(
            request: Request, session_id: str = "", step_token: str = ""
        ) -> Response:
            body, params = await parse_form(request)
            if not verify_texml_request(request, body):
                return Response(status_code=403)
            call_uuid = str(params.get("CallSid") or params.get("CallUUID") or "")
            digit = str(params.get("Digits") or "")
            if not session_id or not step_token or not call_uuid:
                return Response(status_code=403)
            with session_factory() as session:
                row = load_session(session, session_id)
                if not validate_step(row, session_id, step_token, call_uuid):
                    return Response(status_code=403)
                assert row is not None
                menu_url = action_url(
                    "/webhooks/telnyx/voice/record/menu", step_params(row)
                )
                captured_url = action_url(
                    "/webhooks/telnyx/voice/record/captured", step_params(row)
                )
                preview_url = dialin.pending_preview_url(row.id)
                if digit == "1":
                    session.commit()
                    return texml_menu_prompt(menu_url, preview_url)
                if digit == "2":
                    dialin.discard_preview(row, session_id)
                    session.commit()
                    return texml_record(captured_url)
                if digit == "3":
                    if row.is_inbox_submission:
                        try:
                            reference_code = await dialin.save_inbox_recording(
                                session, row, session_id, call_uuid
                            )
                        except GuestRequestInactiveError:
                            return texml_hangup(
                                "This recording invitation is no longer active. Goodbye."
                            )
                        except GuestSubmissionError:
                            return texml_hangup(
                                "The recording inbox is currently full. Please try again later."
                            )
                        except DialInError:
                            return Response(status_code=422)
                        session.commit()
                        spoken = ", ".join(reference_code)
                        return texml_hangup(
                            "Your recording has been submitted for review. "
                            f"Your confirmation number is {spoken}. Thank you. Goodbye."
                        )
                    try:
                        await dialin.save_recording(session, row, session_id, call_uuid)
                    except DialInError:
                        return Response(status_code=422)
                    session.commit()
                    return texml_hangup(
                        "Your recording has been saved. Thank you. Goodbye."
                    )
            return texml_menu_prompt(menu_url, preview_url, invalid=True)

    return router
