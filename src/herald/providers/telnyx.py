"""BYO (bring-your-own) Telnyx provider implementing the TelephonyProvider seam.

Telnyx has no multiparty-call primitive equivalent to Plivo's MPC, so Herald
emulates it with Telnyx Call Control conferences: each outbound blast call is
anchored into a one-participant named conference, and voicemail/greeting
detection uses ``conference.participant.speak.started`` events rather than AMD
(ADR 0006). Raw phone numbers, API keys, and public keys are never logged here.
"""

from __future__ import annotations

import base64
import contextlib
import json
import time
import uuid
from datetime import UTC, datetime

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from herald.providers.telephony import (
    CallerIdVerificationResult,
    DndBlockedSmsRecord,
    MpcCallResult,
    SmsResult,
    TenDlcReadiness,
)

TELNYX_API_BASE = "https://api.telnyx.com/v2"

# Telnyx webhook signatures are rejected when the timestamp is more than this
# many seconds from the current time (replay protection, fail-closed).
TELNYX_SIGNATURE_TOLERANCE_SECONDS = 300


class TelnyxUnsupportedError(RuntimeError):
    """Raised when a TelephonyProvider capability has no Telnyx equivalent."""


class ByoTelnyxProvider:
    """Telnyx REST provider using the customer's own Telnyx account credentials.

    ``api_key`` authenticates REST calls (Bearer token); ``public_key`` is the
    base64-encoded Telnyx Ed25519 webhook signing public key used to verify
    inbound webhooks; ``connection_id`` is the Call Control application
    connection the calls are anchored to.
    """

    def __init__(
        self,
        api_key: str,
        connection_id: str,
        public_key: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._connection_id = connection_id
        self._public_key = public_key
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(30.0),
        )
        # In-memory mpc_name -> call_control_id anchor map so end_mpc can hang
        # up the single leg of a one-participant conference without a lookup.
        self._mpc_legs: dict[str, str] = {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _url(self, path: str) -> str:
        return f"{TELNYX_API_BASE}/{path.lstrip('/')}"

    async def start_mpc_call(
        self,
        to_e164: str,
        caller_id: str,
        answer_url: str,
        stay_alone: bool = True,
    ) -> MpcCallResult:
        # Unique per-call conference name prevents collisions across concurrent
        # blasts to the same destination number, mirroring the Plivo MPC scheme.
        mpc_name = f"herald-{uuid.uuid4().hex}"
        client_state = base64.b64encode(
            json.dumps({"mpc_name": mpc_name}).encode()
        ).decode()
        response = await self._client.post(
            self._url("calls"),
            json={
                "connection_id": self._connection_id,
                "to": to_e164,
                "from": caller_id,
                "webhook_url": answer_url,
                "client_state": client_state,
            },
        )
        response.raise_for_status()
        data = response.json().get("data") or {}
        call_control_id = str(data.get("call_control_id") or "")
        if call_control_id:
            self._mpc_legs[mpc_name] = call_control_id
        return MpcCallResult(call_uuid=call_control_id, mpc_name=mpc_name)

    async def create_conference(self, call_control_id: str, name: str) -> str:
        """Anchor an answered call leg into a fresh named conference.

        Returns the Telnyx conference id.
        """
        response = await self._client.post(
            self._url("conferences"),
            json={
                "call_control_id": call_control_id,
                "name": name,
                "beep_enabled": "never",
                "comfort_noise": False,
            },
        )
        response.raise_for_status()
        data = response.json().get("data") or {}
        return str(data.get("id") or "")

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None:
        response = await self._client.post(
            self._url(f"calls/{call_uuid}/actions/playback_start"),
            json={"audio_url": audio_url},
        )
        response.raise_for_status()

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None:
        response = await self._client.post(
            self._url(f"calls/{call_uuid}/actions/playback_stop"),
            json={},
        )
        response.raise_for_status()

    async def hangup_call(self, call_uuid: str) -> None:
        response = await self._client.post(
            self._url(f"calls/{call_uuid}/actions/hangup"),
            json={},
        )
        response.raise_for_status()

    async def end_mpc(self, mpc_name: str) -> None:
        """End a one-participant conference by name.

        Prefers the in-memory leg mapping recorded at dial time; falls back to
        a Telnyx conference-name lookup so teardown survives process restarts.
        """
        call_control_id = self._mpc_legs.get(mpc_name)
        if call_control_id:
            await self.hangup_call(call_control_id)
            return
        response = await self._client.get(
            self._url("conferences"),
            params={"filter[name]": mpc_name},
        )
        response.raise_for_status()
        data = response.json().get("data") or []
        for conference in data if isinstance(data, list) else []:
            if not isinstance(conference, dict):
                continue
            conference_id = str(conference.get("id") or "")
            if not conference_id:
                continue
            # Telnyx ends a conference when its last leg hangs up; there is no
            # reliable conference delete, so tear down each participant leg.
            participants = await self._client.get(
                self._url(f"conferences/{conference_id}/participants")
            )
            if participants.status_code >= 400:
                continue
            rows = participants.json().get("data") or []
            for participant in rows if isinstance(rows, list) else []:
                if not isinstance(participant, dict):
                    continue
                leg = str(participant.get("call_control_id") or "")
                if leg:
                    with contextlib.suppress(Exception):
                        await self.hangup_call(leg)

    async def send_sms(
        self,
        to_e164: str,
        from_number: str,
        body: str,
        status_callback_url: str | None = None,
    ) -> SmsResult:
        payload: dict[str, str] = {
            "from": from_number,
            "to": to_e164,
            "text": body,
        }
        if status_callback_url:
            payload["webhook_url"] = status_callback_url
        response = await self._client.post(self._url("messages"), json=payload)
        response.raise_for_status()
        data = response.json().get("data") or {}
        return SmsResult(message_uuid=str(data.get("id") or ""))

    async def list_dnd_blocked_messages(
        self, since: datetime, from_number: str | None = None
    ) -> list[DndBlockedSmsRecord]:
        """Telnyx has no carrier-side DND blocklist equivalent to Plivo's
        ``error_code=200`` filtering; returns an empty list (ADR 0006)."""
        del since, from_number
        return []

    async def initiate_caller_id_verification(
        self, phone_e164: str, channel: str = "call"
    ) -> CallerIdVerificationResult:
        """Honest unsupported default (ADR 0006): Telnyx's Verify API verifies
        contacts for outbound traffic through a verify profile, not external
        caller IDs for a church's existing number, so there is no clean
        equivalent to Plivo's Verified Caller ID OTP flow. Churches on Telnyx
        use a Telnyx-owned DID instead."""
        raise TelnyxUnsupportedError(
            "caller-ID OTP verification is not supported for Telnyx; use a Telnyx-owned DID"
        )

    async def verify_caller_id_otp(self, verification_id: str, otp: str) -> bool:
        return False

    async def check_10dlc_readiness(self, from_number: str) -> TenDlcReadiness:
        """Best-effort Telnyx 10DLC readiness: number presence plus messaging
        profile linkage (campaign/brand depth documented in ADR 0006)."""
        response = await self._client.get(
            self._url("phone_numbers"),
            params={"filter[phone_number]": from_number},
        )
        response.raise_for_status()
        data = response.json().get("data") or []
        if not data:
            return TenDlcReadiness(
                ready=False, status="number_not_found", missing_requirements=("number",)
            )
        first = data[0] if isinstance(data, list) else {}
        if not isinstance(first, dict):
            return TenDlcReadiness(
                ready=False, status="unknown", missing_requirements=("number",)
            )
        missing: list[str] = []
        profile_id = str(first.get("messaging_profile_id") or "")
        if not profile_id:
            missing.append("messaging_profile")
            status = "no_messaging_profile"
        else:
            campaign_resp = await self._client.get(
                self._url(f"messaging_profiles/{profile_id}/phone_numbers")
            )
            if campaign_resp.status_code >= 400:
                missing.append("messaging_profile_inaccessible")
                status = "messaging_profile_inaccessible"
            else:
                status = "active"
        return TenDlcReadiness(
            ready=not missing,
            status=status,
            missing_requirements=tuple(missing),
        )

    def verify_webhook_signature(
        self,
        url: str,
        body: bytes,
        signature: str | None,
        auth_token: str,
        timestamp: str | None = None,
    ) -> bool:
        """Verify a Telnyx Ed25519 webhook signature (fail-closed).

        ``auth_token`` carries the base64-encoded Telnyx public key. The signed
        payload is ``f"{timestamp}|".encode() + body``; timestamps outside a
        300-second replay window are rejected. Instance-free logic lives in
        :func:`verify_webhook_signature` so tests and the app facade can share
        it.
        """
        public_key = auth_token or self._public_key
        return verify_webhook_signature(public_key, body, signature, timestamp)


def verify_webhook_signature(
    public_key_b64: str,
    body: bytes,
    signature: str | None,
    timestamp: str | None,
    *,
    now: float | None = None,
    tolerance_seconds: int = TELNYX_SIGNATURE_TOLERANCE_SECONDS,
) -> bool:
    """Instance-free Telnyx Ed25519 webhook signature verification.

    Fails closed on missing or malformed headers, wrong keys, tampered bodies,
    and stale timestamps.
    """
    if not signature or not timestamp or not public_key_b64:
        return False
    try:
        ts = int(str(timestamp).strip())
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > tolerance_seconds:
        return False
    try:
        signature_bytes = base64.b64decode(signature, validate=True)
        key_bytes = base64.b64decode(public_key_b64, validate=True)
        public_key = Ed25519PublicKey.from_public_bytes(key_bytes)
    except Exception:
        return False
    signed_payload = f"{timestamp}|".encode() + body
    try:
        public_key.verify(signature_bytes, signed_payload)
    except InvalidSignature:
        return False
    except Exception:
        return False
    return True


def parse_client_state(raw: str | None) -> dict[str, str]:
    """Decode the base64 JSON client_state Telnyx echoes back on webhooks."""
    if not raw:
        return {}
    try:
        decoded = base64.b64decode(raw)
        data = json.loads(decoded.decode())
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)
