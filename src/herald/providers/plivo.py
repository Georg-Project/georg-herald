"""BYO (bring-your-own) Plivo provider implementing the TelephonyProvider seam."""

from __future__ import annotations

import base64
import hashlib
import hmac
import uuid
from datetime import UTC, datetime

import httpx

from herald.providers.telephony import (
    CallerIdVerificationResult,
    InboundSmsRecord,
    MpcCallResult,
    SmsResult,
    TenDlcReadiness,
)

PLIVO_API_BASE = "https://api.plivo.com/v1/Account"

MPC_STATUS_CALLBACK_EVENTS = (
    "mpc-state-changes,participant-state-changes,participant-speak-events,"
    "participant-digit-input-events,participant-audio-events"
)


class ByoPlivoProvider:
    """Plivo REST provider using the customer's own Plivo account credentials.

    Raw phone numbers and the auth token are never logged by this class.
    """

    def __init__(
        self,
        auth_id: str,
        auth_token: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._auth_id = auth_id
        self._auth_token = auth_token
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            auth=(auth_id, auth_token),
            timeout=httpx.Timeout(30.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _url(self, path: str) -> str:
        return f"{PLIVO_API_BASE}/{self._auth_id}/{path.lstrip('/')}"

    async def start_mpc_call(
        self,
        to_e164: str,
        caller_id: str,
        answer_url: str,
        stay_alone: bool = True,
    ) -> MpcCallResult:
        # Unique per-call room name prevents collisions across concurrent blasts
        # to the same destination number.
        mpc_name = f"herald-{uuid.uuid4().hex}"
        response = await self._client.post(
            self._url(f"MultiPartyCall/name_{mpc_name}/Participant/"),
            json={
                "role": "customer",
                "to": to_e164,
                "from": caller_id,
                "answer_url": answer_url,
                "answer_method": "POST",
                "stay_alone": stay_alone,
                "status_callback_events": MPC_STATUS_CALLBACK_EVENTS,
                "status_callback_url": answer_url,
                "status_callback_method": "POST",
            },
        )
        response.raise_for_status()
        data = response.json()
        calls = data.get("calls") or []
        call_uuid = ""
        if calls and isinstance(calls, list):
            first = calls[0]
            if isinstance(first, dict):
                call_uuid = str(first.get("call_uuid") or "")
        if not call_uuid:
            call_uuid = str(data.get("call_uuid") or "")
        return MpcCallResult(call_uuid=call_uuid, mpc_name=mpc_name)

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None:
        response = await self._client.post(
            self._url(f"MultiPartyCall/name_{mpc_name}/Member/{call_uuid}/Play/"),
            json={"url": audio_url},
        )
        response.raise_for_status()

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None:
        response = await self._client.delete(
            self._url(f"MultiPartyCall/name_{mpc_name}/Member/{call_uuid}/Play/"),
        )
        response.raise_for_status()

    async def end_mpc(self, mpc_name: str) -> None:
        response = await self._client.delete(
            self._url(f"MultiPartyCall/name_{mpc_name}/"),
        )
        response.raise_for_status()

    async def send_sms(
        self,
        to_e164: str,
        from_number: str,
        body: str,
        status_callback_url: str | None = None,
    ) -> SmsResult:
        payload: dict[str, str] = {
            "src": from_number,
            "dst": to_e164,
            "text": body,
        }
        if status_callback_url:
            payload["url"] = status_callback_url
            payload["method"] = "POST"
        response = await self._client.post(self._url("Message/"), json=payload)
        response.raise_for_status()
        data = response.json()
        uuids = data.get("message_uuid") or []
        message_uuid = str(uuids[0]) if isinstance(uuids, list) and uuids else str(uuids)
        return SmsResult(message_uuid=message_uuid)

    @staticmethod
    def _extract_message_text(item: dict[str, object]) -> str | None:
        for key in ("text", "message_text", "body", "message"):
            value = item.get(key)
            if value is not None:
                return str(value)
        return None

    async def _inbound_message_text(self, item: dict[str, object]) -> str:
        text = self._extract_message_text(item)
        message_uuid = str(item.get("message_uuid") or "")
        if text is None and message_uuid:
            response = await self._client.get(self._url(f"Message/{message_uuid}/"))
            response.raise_for_status()
            detail = response.json()
            if isinstance(detail, dict):
                text = self._extract_message_text(detail)
        if text is None:
            raise ValueError("inbound Plivo message content is unavailable")
        return text

    async def list_inbound_messages(self, since: datetime) -> list[InboundSmsRecord]:
        """List inbound SMS newer than ``since``, following Plivo offset pagination."""
        records: list[InboundSmsRecord] = []
        limit = 20  # Plivo List Messages maximum page size
        offset = 0
        since_utc = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
        while True:
            response = await self._client.get(
                self._url("Message/"),
                params={
                    "message_direction": "inbound",
                    "message_time__gt": since_utc.strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "limit": limit,
                    "offset": offset,
                },
            )
            response.raise_for_status()
            data = response.json()
            objects = data.get("objects") or []
            if not isinstance(objects, list):
                break
            for item in objects:
                if not isinstance(item, dict):
                    continue
                raw_time = str(item.get("message_time") or "")
                try:
                    message_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if message_time.tzinfo is None:
                    message_time = message_time.replace(tzinfo=UTC)
                message_uuid = str(item.get("message_uuid") or "")
                records.append(
                    InboundSmsRecord(
                        from_number=str(item.get("from_number") or item.get("from") or ""),
                        text=await self._inbound_message_text(item),
                        message_time=message_time,
                        message_uuid=message_uuid,
                    )
                )
            if len(objects) < limit:
                break
            offset += limit
        return sorted(records, key=lambda record: (record.message_time, record.message_uuid))

    async def initiate_caller_id_verification(
        self, phone_e164: str, channel: str = "call"
    ) -> CallerIdVerificationResult:
        response = await self._client.post(
            self._url("VerifiedCallerId/"),
            json={"phone_number": phone_e164, "channel": channel},
        )
        response.raise_for_status()
        data = response.json()
        vid = str(data.get("verification_id") or data.get("id") or "")
        return CallerIdVerificationResult(verification_id=vid)

    async def verify_caller_id_otp(self, verification_id: str, otp: str) -> bool:
        response = await self._client.post(
            self._url(f"VerifiedCallerId/Verification/{verification_id}/"),
            json={"otp": otp},
        )
        return not response.status_code >= 400

    async def check_10dlc_readiness(self, from_number: str) -> TenDlcReadiness:
        missing: list[str] = []
        status = "unknown"
        response = await self._client.get(self._url(f"Number/{from_number}/"))
        if response.status_code == 404:
            return TenDlcReadiness(
                ready=False, status="number_not_found", missing_requirements=("number",)
            )
        response.raise_for_status()
        number_data = response.json()

        campaign_id = number_data.get("campaign_id") or ""
        if not campaign_id:
            missing.append("campaign_linkage")
            status = "no_campaign"
        else:
            campaign_resp = await self._client.get(
                self._url(f"10dlc/Campaign/{campaign_id}/")
            )
            if campaign_resp.status_code >= 400:
                missing.append("campaign_inaccessible")
                status = "campaign_inaccessible"
            else:
                campaign = campaign_resp.json()
                campaign_status = str(campaign.get("campaign_status") or "").upper()
                status = campaign_status.lower() or "unknown"
                if campaign_status not in {"ACTIVE", "VERIFIED"}:
                    missing.append("campaign_not_active")
                brand_id = campaign.get("brand_id") or ""
                if not brand_id:
                    missing.append("brand")

        return TenDlcReadiness(
            ready=not missing,
            status=status,
            missing_requirements=tuple(missing),
        )

    @staticmethod
    def compute_signature_v3(url: str, nonce: str, auth_token: str) -> str:
        """Compute Plivo X-Plivo-Signature-V3 for a POST with no params.

        For GET/POST-with-params the full algorithm sorts parameters; this helper
        covers the common no-parameter case and the verification entry point.
        """
        base = url + nonce
        digest = hmac.new(auth_token.encode(), base.encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def verify_webhook_signature(
        self,
        url: str,
        body: bytes,
        signature: str | None,
        auth_token: str,
        nonce: str | None = None,
        params: dict[str, str] | None = None,
    ) -> bool:
        """Verify a Plivo webhook signature (constant-time compare).

        Uses V3 (nonce-based HMAC-SHA256) when a nonce is given, otherwise falls
        back to the V2 scheme over url + sorted POST parameters.
        """
        if not signature:
            return False
        base = url
        if params:
            for key in sorted(params):
                base += f"{key}{params[key]}"
        if nonce is not None:
            base += nonce
        digest = hmac.new(auth_token.encode(), base.encode(), hashlib.sha256).digest()
        expected = base64.b64encode(digest).decode()
        return hmac.compare_digest(expected, signature)
