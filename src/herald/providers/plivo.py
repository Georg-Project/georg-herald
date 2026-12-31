"""BYO (bring-your-own) Plivo provider implementing the TelephonyProvider seam."""

from __future__ import annotations

import base64
import hashlib
import hmac
import urllib.parse
import uuid
from datetime import UTC, datetime

import httpx

from herald.providers.telephony import (
    CallerIdVerificationResult,
    DndBlockedSmsRecord,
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

    async def list_dnd_blocked_messages(
        self, since: datetime, from_number: str | None = None
    ) -> list[DndBlockedSmsRecord]:
        """List outbound SMS blocked by Plivo DND (`error_code=200`)."""
        records: list[DndBlockedSmsRecord] = []
        limit = 20  # Plivo List Messages maximum page size
        offset = 0
        since_utc = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
        while True:
            response = await self._client.get(
                self._url("Message/"),
                params={
                    key: value
                    for key, value in {
                        "message_direction": "outbound",
                        "error_code": "200",
                        "message_time__gt": since_utc.strftime("%Y-%m-%d %H:%M:%S.%f"),
                        "from_number": from_number,
                        "limit": limit,
                        "offset": offset,
                    }.items()
                    if value is not None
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
                to_number = str(item.get("to_number") or item.get("to") or "")
                if not to_number:
                    raise ValueError("DND-blocked Plivo message is missing its recipient")
                records.append(
                    DndBlockedSmsRecord(
                        to_number=to_number,
                        message_time=message_time,
                        message_uuid=str(item.get("message_uuid") or ""),
                        from_number=str(item.get("from_number") or item.get("from") or ""),
                    )
                )
            if len(objects) < limit:
                break
            offset += limit
        return sorted(records, key=lambda record: (record.message_time, record.message_uuid))

    async def initiate_caller_id_verification(
        self, phone_e164: str, method: str = "call", extension: str | None = None
    ) -> CallerIdVerificationResult:
        # ``extension`` is a Telnyx Verified Numbers DTMF feature with no Plivo
        # equivalent; it is accepted for interface parity and ignored.
        response = await self._client.post(
            self._url("VerifiedCallerId/"),
            json={"phone_number": phone_e164, "channel": method},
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
    def compute_signature_v3(
        url: str,
        nonce: str,
        auth_token: str,
        params: dict[str, str] | None = None,
    ) -> str:
        """Compute Plivo's documented ``X-Plivo-Signature-V3`` for a POST webhook.

        Canonicalization follows Plivo's official V3 specification:

        1. Percent-decode the URL path and drop the query string.
        2. Sort query parameters by key as ``k=v`` pairs joined by ``&`` (only the
           first value of a repeated key is signed).
        3. If a query string or POST parameters exist, append ``?`` plus the
           sorted query string. If both exist, append a ``.`` separator before
           the POST parameter string.
        4. Append POST parameters as sorted ``key`` + ``value`` concatenations.
        5. Append ``.{nonce}`` (dot separator before the nonce).
        6. HMAC-SHA256 with the auth token, base64-encoded.
        """
        base = canonical_v3_base_string(url, params) + f".{nonce}"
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

        Uses Plivo's documented V3 scheme (see :func:`canonical_v3_base_string`)
        when a nonce is given, otherwise falls back to the legacy V2 scheme over
        ``url`` + sorted POST parameters. Plivo may send several comma-separated
        signatures in ``X-Plivo-Signature-V3`` during rotation; any one match is
        accepted. Fails closed on a missing or invalid signature.
        """
        return verify_webhook_signature(url, body, signature, auth_token, nonce, params)


def canonical_v3_base_string(url: str, params: dict[str, str] | None = None) -> str:
    """Build Plivo's documented V3 POST canonical base string (before the nonce).

    See :meth:`ByoPlivoProvider.compute_signature_v3` for the full algorithm.
    """
    parsed = urllib.parse.urlsplit(url)
    decoded_path = urllib.parse.unquote(parsed.path)
    base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, decoded_path, "", ""))
    query_map = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    query_pairs = "&".join(
        f"{key}={query_map[key][0] if query_map[key] else ''}" for key in sorted(query_map)
    )
    post_params = params or {}
    if query_pairs or post_params:
        base += f"?{query_pairs}"
    if query_pairs and post_params:
        base += "."
    for key in sorted(post_params):
        base += f"{key}{post_params[key]}"
    return base


def verify_webhook_signature(
    url: str,
    body: bytes,
    signature: str | None,
    auth_token: str,
    nonce: str | None = None,
    params: dict[str, str] | None = None,
) -> bool:
    """Instance-free Plivo webhook signature verification.

    Implements the documented V3 scheme when ``nonce`` is present and the legacy
    V2 scheme otherwise. See :meth:`ByoPlivoProvider.verify_webhook_signature`.
    """
    if not signature:
        return False
    if nonce is not None:
        expected = ByoPlivoProvider.compute_signature_v3(url, nonce, auth_token, params)
    else:
        base = url
        if params:
            for key in sorted(params):
                base += f"{key}{params[key]}"
        digest = hmac.new(auth_token.encode(), base.encode(), hashlib.sha256).digest()
        expected = base64.b64encode(digest).decode()
    return any(
        hmac.compare_digest(expected, candidate.strip())
        for candidate in signature.split(",")
        if candidate.strip()
    )
