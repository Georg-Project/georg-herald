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
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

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


class TelnyxAutoconfigureError(RuntimeError):
    """Raised when one-click Telnyx auto-configuration fails.

    The message is safe to surface in the Settings UI: it never embeds the
    API key, response bodies, or phone numbers.
    """


def telnyx_error_detail(exc: httpx.HTTPStatusError) -> str:
    """Extract human-readable detail from a Telnyx JSON error body.

    Returns an empty string when the body is missing or not the expected
    ``{"errors": [...]}`` shape. The caller is responsible for redacting
    phone-number-like substrings before surfacing the result.
    """
    try:
        payload = exc.response.json()
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    errors = payload.get("errors")
    if not (isinstance(errors, list) and errors and isinstance(errors[0], dict)):
        return ""
    first = errors[0]
    parts = [str(first[key]) for key in ("detail", "title", "code") if first.get(key)]
    return "; ".join(parts)


@dataclass(frozen=True)
class TelnyxAutoconfigureResult:
    """Summary of a one-click Telnyx auto-configuration run."""

    outbound_voice_profile_id: str
    outbound_voice_profile_created: bool
    call_control_application_id: str
    call_control_application_created: bool
    texml_application_id: str
    texml_application_created: bool
    bound_did_masked: str | None = None
    public_key: str | None = None
    warnings: tuple[str, ...] = field(default=())


def mask_e164(phone: str) -> str:
    """Mask an E.164 number for display, never exposing more than prefix+last2."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) <= 4:
        return "***"
    return f"+{digits[:2]}…{digits[-2:]}"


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

    # -- one-click auto-configuration ----------------------------------------

    async def _config_request(
        self, method: str, path: str, json_body: dict[str, Any] | None = None
    ) -> httpx.Response:
        kwargs: dict[str, Any] = {"json": json_body} if json_body is not None else {}
        response = await self._client.request(method, self._url(path), **kwargs)
        if response.status_code in (401, 403):
            raise TelnyxAutoconfigureError(
                "Telnyx rejected the API key (authentication failed). "
                "Check that the key is correct and active."
            )
        if response.status_code >= 400:
            endpoint = path.split("?", 1)[0].split("/")[-1].replace("_", " ")
            raise TelnyxAutoconfigureError(
                f"Telnyx API error (HTTP {response.status_code}) while configuring "
                f"{endpoint}. Check the Telnyx portal."
            )
        return response

    async def _find_or_create_application(
        self,
        collection: str,
        name: str,
        create_payload: dict[str, Any],
        update_payload: dict[str, Any],
        *,
        name_field: str = "friendly_name",
    ) -> tuple[str, bool, dict[str, Any]]:
        """Idempotently find by exact name or create, then patch to the desired state.

        Returns ``(id, created, existing_row)``; ``existing_row`` is empty when
        the application was just created.
        """
        listing = await self._config_request("GET", collection)
        rows = listing.json().get("data") or []
        existing_id = ""
        existing_row: dict[str, Any] = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get(name_field) or "") == name:
                existing_id = str(row.get("id") or "")
                existing_row = row
                break
        if not existing_id:
            created = await self._config_request("POST", collection, create_payload)
            data = created.json().get("data") or {}
            existing_id = str(data.get("id") or "")
            if not existing_id:
                raise TelnyxAutoconfigureError(
                    f"Telnyx did not return an id when creating '{name}'."
                )
            return existing_id, True, {}
        await self._config_request("PATCH", f"{collection}/{existing_id}", update_payload)
        return existing_id, False, existing_row

    async def autoconfigure(
        self,
        base_url: str,
        *,
        dialin_number: str | None = None,
        dialin_answer_url: str | None = None,
    ) -> TelnyxAutoconfigureResult:
        """One-click Telnyx account setup: outbound voice profile, Call Control
        application, TeXML application, and optional inbound DID binding.

        Idempotent: repeated runs reuse same-named applications and patch them
        to the desired webhook configuration rather than creating duplicates.
        """
        base = base_url.rstrip("/")
        warnings: list[str] = []

        ovp_payload = {
            "name": "Georg Herald Outbound",
            "whitelisted_destinations": ["US"],
            "enabled": True,
        }
        # Outbound voice profiles use ``name`` (not ``friendly_name``).
        listing = await self._config_request("GET", "outbound_voice_profiles")
        rows = listing.json().get("data") or []
        ovp_id = ""
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("name") or "") == "Georg Herald Outbound":
                ovp_id = str(row.get("id") or "")
                break
        ovp_created = False
        if not ovp_id:
            created = await self._config_request("POST", "outbound_voice_profiles", ovp_payload)
            ovp_id = str((created.json().get("data") or {}).get("id") or "")
            if not ovp_id:
                raise TelnyxAutoconfigureError(
                    "Telnyx did not return an id when creating the outbound voice profile."
                )
            ovp_created = True
        else:
            await self._config_request(
                "PATCH", f"outbound_voice_profiles/{ovp_id}", ovp_payload
            )

        webhook_event_url = f"{base}/webhooks/telnyx/voice/events"
        cc_payload = {
            "friendly_name": "Georg Herald Voice",
            "webhook_event_url": webhook_event_url,
            "webhook_api_version": "2",
            "outbound": {"outbound_voice_profile_id": ovp_id},
        }
        cc_payload["application_name"] = cc_payload.pop("friendly_name")
        cc_id, cc_created, _cc_row = await self._find_or_create_application(
            "call_control_applications",
            "Georg Herald Voice",
            cc_payload,
            cc_payload,
            name_field="application_name",
        )

        answer_url = dialin_answer_url or f"{base}/webhooks/telnyx/voice/record/answer"
        texml_payload = {
            "friendly_name": "Georg Herald Dial-In",
            "voice_url": answer_url,
        }
        texml_id, texml_created, texml_row = await self._find_or_create_application(
            "texml_applications", "Georg Herald Dial-In", texml_payload, texml_payload
        )
        existing_voice_url = str(texml_row.get("voice_url") or "")
        default_derived = existing_voice_url.endswith("/webhooks/telnyx/voice/record/answer")
        if (
            not texml_created
            and dialin_answer_url is None
            and existing_voice_url
            and not default_derived
            and existing_voice_url != answer_url
        ):
            # A rerun with the wake-URL field blank must not clobber a custom
            # wake URL (e.g. the Lambda wake endpoint) set on a previous run.
            # URLs ending in Herald's own dial-in answer path are default-derived,
            # not custom: they follow the current base URL instead, so a public
            # address change does not leave dial-in calls going to a retired host.
            restore_payload = dict(texml_payload)
            restore_payload["voice_url"] = existing_voice_url
            await self._config_request(
                "PATCH", f"texml_applications/{texml_id}", restore_payload
            )

        bound_did_masked: str | None = None
        if dialin_number:
            bound_did_masked = await self._bind_did(dialin_number, texml_id, warnings)

        public_key = await self.fetch_public_key()

        return TelnyxAutoconfigureResult(
            outbound_voice_profile_id=ovp_id,
            outbound_voice_profile_created=ovp_created,
            call_control_application_id=cc_id,
            call_control_application_created=cc_created,
            texml_application_id=texml_id,
            texml_application_created=texml_created,
            bound_did_masked=bound_did_masked,
            public_key=public_key,
            warnings=tuple(warnings),
        )

    async def list_phone_numbers(self) -> list[dict[str, str]]:
        """Phone numbers currently present on the Telnyx account."""
        response = await self._config_request("GET", "phone_numbers")
        rows = response.json().get("data") or []
        numbers: list[dict[str, str]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            phone_id = str(row.get("id") or "")
            phone_number = str(row.get("phone_number") or "")
            if phone_id and phone_number:
                numbers.append({"id": phone_id, "phone_number": phone_number})
        return numbers

    async def find_closest_available_number(self, reference_e164: str | None) -> str | None:
        """Find a US local number as close as possible to ``reference_e164``.

        Proximity order is same NPA-NXX, then same area code with Telnyx
        best-effort matching, then any available US local number. Telnyx's
        number-search documentation says ``starts_with`` excludes the country
        code and, when combined with an area-code filter, contains only the
        prefix within that area code.
        """
        digits = "".join(ch for ch in (reference_e164 or "") if ch.isdigit())
        searches: list[list[tuple[str, str]]] = []
        if len(digits) == 11 and digits.startswith("1"):
            area_code = digits[1:4]
            exchange = digits[4:7]
            base = [
                ("filter[country_code]", "US"),
                ("filter[phone_number_type]", "local"),
                ("filter[limit]", "5"),
                ("filter[quickship]", "true"),
            ]
            searches.append(
                base
                + [
                    ("filter[national_destination_code]", area_code),
                    ("filter[phone_number][starts_with]", exchange),
                ]
            )
            searches.append(
                base
                + [
                    ("filter[national_destination_code]", area_code),
                    ("filter[best_effort]", "true"),
                ]
            )
        searches.append(
            [
                ("filter[country_code]", "US"),
                ("filter[phone_number_type]", "local"),
                ("filter[limit]", "1"),
                ("filter[quickship]", "true"),
            ]
        )
        for params in searches:
            query = urllib.parse.urlencode(params)
            response = await self._config_request("GET", f"available_phone_numbers?{query}")
            rows = response.json().get("data") or []
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict):
                    phone_number = str(row.get("phone_number") or "")
                    if phone_number:
                        return phone_number
        return None

    async def has_pending_number_order(self, connection_id: str) -> bool:
        """Return True if the Telnyx account already has a pending number order
        targeting ``connection_id``."""
        response = await self._config_request(
            "GET", "number_orders?filter%5Bstatus%5D=pending&page%5Bsize%5D=25"
        )
        rows = response.json().get("data") or []
        return any(
            isinstance(row, dict) and str(row.get("connection_id") or "") == connection_id
            for row in (rows if isinstance(rows, list) else [])
        )

    async def purchase_phone_number(
        self, phone_e164: str, connection_id: str
    ) -> tuple[str, str]:
        """Order ``phone_e164`` and bind it to ``connection_id`` in one order.

        Returns ``(order_id, status)`` where ``status`` is the lowercased
        Telnyx order status (e.g. ``"success"`` or ``"pending"``). Raises
        ``TelnyxAutoconfigureError`` if Telnyx reports a failed order or omits
        the order id.
        """
        response = await self._config_request(
            "POST",
            "number_orders",
            {
                "phone_numbers": [{"phone_number": phone_e164}],
                "connection_id": connection_id,
            },
        )
        data = response.json().get("data") or {}
        order_id = str(data.get("id") or "") if isinstance(data, dict) else ""
        if not order_id:
            raise TelnyxAutoconfigureError("Telnyx did not return an id for the number order.")
        status = str(data.get("status") or "").strip().lower() if isinstance(data, dict) else ""
        if status in ("failure", "failed"):
            raise TelnyxAutoconfigureError(
                "Telnyx rejected the phone number order. Check your account balance "
                "and number settings in Mission Control."
            )
        return order_id, status

    async def bind_phone_number(self, phone_id: str, connection_id: str) -> None:
        """Bind an existing account phone-number resource to a connection."""
        await self._config_request(
            "PATCH", f"phone_numbers/{phone_id}", {"connection_id": connection_id}
        )

    async def fetch_public_key(self) -> str | None:
        """Fetch the account's base64 Ed25519 webhook signing public key.

        Telnyx returns ``{"data": {"public": "<base64>"}}`` from
        ``GET /v2/public_key``. Returns ``None`` if unavailable so
        auto-configure can still complete and allow manual entry under Advanced.
        """
        try:
            response = await self._client.get(self._url("public_key"))
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json().get("data") or {}
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        key = str(data.get("public") or data.get("public_key") or "").strip()
        return key or None

    async def _bind_did(
        self, dialin_number: str, texml_app_id: str, warnings: list[str]
    ) -> str | None:
        """Bind a DID on the Telnyx account to the TeXML application.

        Returns the masked DID when bound, or None (with a warning) when the
        number is not present on the account.
        """
        normalized = dialin_number if dialin_number.startswith("+") else f"+{dialin_number}"
        listing = await self._config_request(
            "GET", f"phone_numbers?filter[phone_number]={urllib.parse.quote(normalized)}"
        )
        rows = listing.json().get("data") or []
        phone_id = ""
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                row_number = str(row.get("phone_number") or "")
                if row_number.lstrip("+") == normalized.lstrip("+"):
                    phone_id = str(row.get("id") or "")
                    break
        if not phone_id:
            warnings.append(
                "The dial-in number was not found on this Telnyx account; "
                "bind it to the TeXML application manually in the Telnyx portal."
            )
            return None
        # ``connection_id`` is a property of the phone number resource itself;
        # the /voice sub-resource does not accept it (Telnyx OpenAPI spec).
        await self._config_request(
            "PATCH", f"phone_numbers/{phone_id}", {"connection_id": texml_app_id}
        )
        return mask_e164(normalized)

    # -- verified caller ID (Telnyx Verified Numbers) -------------------------

    async def list_verified_numbers(self) -> list[str]:
        """E.164 numbers verified on this Telnyx account for caller-ID use."""
        response = await self._client.get(self._url("verified_numbers"))
        response.raise_for_status()
        rows = response.json().get("data") or []
        numbers: list[str] = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                number = str(row.get("phone_number") or "")
                if number:
                    numbers.append(number)
        return numbers

    async def is_number_verified(self, e164: str) -> bool:
        """True when ``e164`` is already a verified caller-ID number on the account.

        Fails closed to ``False`` on any API error so a network problem can
        never skip the OTP verification step.
        """
        try:
            numbers = await self.list_verified_numbers()
        except Exception:
            return False
        return e164 in numbers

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
        self, phone_e164: str, method: str = "call", extension: str | None = None
    ) -> CallerIdVerificationResult:
        """Start Telnyx Verified Numbers OTP verification for an external caller ID.

        ``method`` is ``call`` or ``sms``; ``extension`` is an optional DTMF
        extension dialed after the call connects, supporting church office
        phone trees. The verification id for Telnyx is the phone number itself.
        """
        payload: dict[str, str] = {
            "phone_number": phone_e164,
            "verification_method": method,
        }
        if extension:
            payload["extension"] = extension
        response = await self._client.post(self._url("verified_numbers"), json=payload)
        response.raise_for_status()
        return CallerIdVerificationResult(verification_id=phone_e164)

    async def verify_caller_id_otp(self, verification_id: str, otp: str) -> bool:
        quoted = urllib.parse.quote(verification_id, safe="")
        response = await self._client.post(
            self._url(f"verified_numbers/{quoted}/actions/verify"),
            json={"verification_code": otp},
        )
        return response.status_code < 400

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
