"""Plivo webhook and signed-media router.

Built by ``create_webhooks_router`` so the application layer wires dependencies
(settings, session factory, telephony provider, DNC service) without this module
owning construction. No raw phone numbers are ever logged here.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import cast

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session, sessionmaker

from herald.audio.service import build_signed_media_url
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    Blast,
    BlastRecipient,
    DncChannel,
    DncSource,
    RecipientStatus,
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

    return router
