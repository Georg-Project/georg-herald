"""Tests for ByoPlivoProvider using httpx.MockTransport — no network access."""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from _phones import SYNTHETIC_CALLER_ID, SYNTHETIC_PHONE
from herald.providers.plivo import ByoPlivoProvider

AUTH_ID = "MATESTAUTHID0000"
AUTH_TOKEN = "test-auth-token-value"  # noqa: S105 — synthetic test credential


def make_provider(handler) -> ByoPlivoProvider:
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport, auth=(AUTH_ID, AUTH_TOKEN))
    return ByoPlivoProvider(AUTH_ID, AUTH_TOKEN, client=client)


async def test_start_mpc_call_posts_participant() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"calls": [{"call_uuid": "uuid-1"}]})

    provider = make_provider(handler)
    result = await provider.start_mpc_call(
        SYNTHETIC_PHONE, SYNTHETIC_CALLER_ID, "https://example.test/answer"
    )
    assert result.call_uuid == "uuid-1"
    assert result.mpc_name.startswith("herald-")
    assert f"/MultiPartyCall/name_{result.mpc_name}/Participant/" in str(captured["url"])
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["role"] == "customer"
    assert body["to"] == SYNTHETIC_PHONE
    assert body["from"] == SYNTHETIC_CALLER_ID
    assert body["stay_alone"] is True
    assert "participant-speak-events" in body["status_callback_events"]
    # Basic auth header present
    assert str(captured["auth"]).startswith("Basic ")


async def test_start_mpc_call_unique_room_names() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"calls": [{"call_uuid": "uuid-x"}]})

    provider = make_provider(handler)
    first = await provider.start_mpc_call(
        SYNTHETIC_PHONE, SYNTHETIC_CALLER_ID, "https://example.test/answer"
    )
    second = await provider.start_mpc_call(
        SYNTHETIC_PHONE, SYNTHETIC_CALLER_ID, "https://example.test/answer"
    )
    assert first.mpc_name != second.mpc_name
    assert first.mpc_name.startswith("herald-")
    assert second.mpc_name.startswith("herald-")


async def test_play_stop_end_mpc() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={})

    provider = make_provider(handler)
    await provider.play_mpc_audio("mpc1", "member1", "https://example.test/a.mp3")
    await provider.stop_mpc_audio("mpc1", "member1")
    await provider.end_mpc("mpc1")

    methods = [m for m, _ in calls]
    urls = [u for _, u in calls]
    assert methods == ["POST", "DELETE", "DELETE"]
    assert "/MultiPartyCall/name_mpc1/Member/member1/Play/" in urls[0]
    assert "/MultiPartyCall/name_mpc1/Member/member1/Play/" in urls[1]
    assert urls[2].endswith("/MultiPartyCall/name_mpc1/")


async def test_send_sms() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(202, json={"message_uuid": ["msg-uuid-9"]})

    provider = make_provider(handler)
    result = await provider.send_sms(
        SYNTHETIC_PHONE, SYNTHETIC_CALLER_ID, "Hello", status_callback_url="https://example.test/cb"
    )
    assert result.message_uuid == "msg-uuid-9"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["dst"] == SYNTHETIC_PHONE
    assert body["src"] == SYNTHETIC_CALLER_ID
    assert body["url"] == "https://example.test/cb"


async def test_caller_id_verification_flow() -> None:
    posted: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append((str(request.url), json.loads(request.content)))
        if request.url.path.endswith("/VerifiedCallerId/"):
            return httpx.Response(200, json={"verification_id": "vid-1"})
        return httpx.Response(200, json={"status": "verified"})

    provider = make_provider(handler)
    verification = await provider.initiate_caller_id_verification(SYNTHETIC_CALLER_ID)
    assert verification.verification_id == "vid-1"
    assert posted[0][1]["phone_number"] == SYNTHETIC_CALLER_ID
    assert posted[0][1]["channel"] == "call"

    ok = await provider.verify_caller_id_otp("vid-1", "123456")
    assert ok
    assert "/VerifiedCallerId/Verification/vid-1/" in posted[1][0]
    assert posted[1][1]["otp"] == "123456"


async def test_caller_id_otp_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad otp"})

    provider = make_provider(handler)
    assert not await provider.verify_caller_id_otp("vid-x", "000000")


async def test_10dlc_readiness_ready() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/10dlc/Campaign/" in request.url.path:
            return httpx.Response(
                200, json={"campaign_status": "ACTIVE", "brand_id": "brand-1"}
            )
        return httpx.Response(200, json={"campaign_id": "camp-1"})

    provider = make_provider(handler)
    readiness = await provider.check_10dlc_readiness(SYNTHETIC_CALLER_ID)
    assert readiness.ready
    assert readiness.missing_requirements == ()


async def test_10dlc_readiness_missing_campaign() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    provider = make_provider(handler)
    readiness = await provider.check_10dlc_readiness(SYNTHETIC_CALLER_ID)
    assert not readiness.ready
    assert "campaign_linkage" in readiness.missing_requirements


async def test_10dlc_readiness_inactive_campaign() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/10dlc/Campaign/" in request.url.path:
            return httpx.Response(200, json={"campaign_status": "PENDING", "brand_id": "b"})
        return httpx.Response(200, json={"campaign_id": "camp-1"})

    provider = make_provider(handler)
    readiness = await provider.check_10dlc_readiness(SYNTHETIC_CALLER_ID)
    assert not readiness.ready
    assert "campaign_not_active" in readiness.missing_requirements


async def test_10dlc_readiness_number_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    provider = make_provider(handler)
    readiness = await provider.check_10dlc_readiness(SYNTHETIC_CALLER_ID)
    assert not readiness.ready
    assert readiness.status == "number_not_found"


def _sign_base(base: str, token: str = AUTH_TOKEN) -> str:
    """Sign an already-canonicalized base string; tests hardcode the base."""
    digest = hmac.new(token.encode(), base.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def test_verify_webhook_signature_v3_no_params() -> None:
    """POST with no params signs ``{url}.{nonce}`` per Plivo's V3 spec."""
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook"
    nonce = "nonce-abc"
    sig = _sign_base(f"{url}.{nonce}")
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce)


def test_verify_webhook_signature_v3_post_params_only() -> None:
    """POST with form params and no query signs ``{url}?{sorted_kv}.{nonce}``."""
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook"
    nonce = "nonce-abc"
    params = {"To": SYNTHETIC_PHONE, "From": SYNTHETIC_CALLER_ID}
    base = f"{url}?From{SYNTHETIC_CALLER_ID}To{SYNTHETIC_PHONE}.{nonce}"
    sig = _sign_base(base)
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce, params=params)


def test_verify_webhook_signature_v3_query_and_post_params() -> None:
    """Query and POST params sign ``{url}?{sorted_query}.{sorted_kv}.{nonce}``."""
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook?zeta=last&alpha=first"
    nonce = "nonce-abc"
    params = {"Key": "value"}
    base = f"{url.split('?')[0]}?alpha=first&zeta=last.Keyvalue.{nonce}"
    sig = _sign_base(base)
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce, params=params)


def test_verify_webhook_signature_v3_query_only() -> None:
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook?b=2&a=1"
    nonce = "nonce-abc"
    base = f"https://example.test/webhook?a=1&b=2.{nonce}"
    sig = _sign_base(base)
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce)


def test_verify_webhook_signature_v3_percent_encoded_path() -> None:
    """Plivo signs the percent-decoded path."""
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook/%2Fencoded"
    nonce = "nonce-abc"
    base = f"https://example.test/webhook//encoded.{nonce}"
    sig = _sign_base(base)
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce)


def test_verify_webhook_signature_v3_comma_separated() -> None:
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook"
    nonce = "nonce-abc"
    good = _sign_base(f"{url}.{nonce}")
    other = base64.b64encode(b"y" * 32).decode()
    # valid second signature accepted
    assert provider.verify_webhook_signature(
        url, b"", f"{other}, {good}", AUTH_TOKEN, nonce=nonce
    )
    # all-invalid list rejected
    bad = base64.b64encode(b"x" * 32).decode()
    assert not provider.verify_webhook_signature(
        url, b"", f"{other},{bad}", AUTH_TOKEN, nonce=nonce
    )


def test_verify_webhook_signature_v3_legacy_concatenation_rejected() -> None:
    """Herald's pre-fix concatenation (no separators) must not validate."""
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook"
    nonce = "nonce-abc"
    params = {"Key": "value"}
    legacy_base = url + "Key" + "value" + nonce
    legacy_sig = _sign_base(legacy_base)
    assert not provider.verify_webhook_signature(
        url, b"", legacy_sig, AUTH_TOKEN, nonce=nonce, params=params
    )
    # legacy no-params form (url + nonce, missing the dot) also rejected
    legacy_no_params = _sign_base(url + nonce)
    assert not provider.verify_webhook_signature(
        url, b"", legacy_no_params, AUTH_TOKEN, nonce=nonce
    )


def test_verify_webhook_signature_v3_tampering_rejected() -> None:
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook?a=1"
    nonce = "nonce-abc"
    params = {"Key": "value"}
    base = f"https://example.test/webhook?a=1.Keyvalue.{nonce}"
    sig = _sign_base(base)
    # valid baseline
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce, params=params)
    # tampered query param
    assert not provider.verify_webhook_signature(
        "https://example.test/webhook?a=2", b"", sig, AUTH_TOKEN, nonce=nonce, params=params
    )
    # tampered POST param
    assert not provider.verify_webhook_signature(
        url, b"", sig, AUTH_TOKEN, nonce=nonce, params={"Key": "tampered"}
    )
    # wrong nonce
    assert not provider.verify_webhook_signature(
        url, b"", sig, AUTH_TOKEN, nonce="nonce-other", params=params
    )
    # missing signature
    assert not provider.verify_webhook_signature(
        url, b"", None, AUTH_TOKEN, nonce=nonce, params=params
    )
    # wrong token
    wrong = _sign_base(base, token="wrong-token")
    assert not provider.verify_webhook_signature(
        url, b"", wrong, AUTH_TOKEN, nonce=nonce, params=params
    )


def test_compute_signature_v3_roundtrip() -> None:
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook?a=1"
    nonce = "nonce-abc"
    params = {"Key": "value"}
    sig = ByoPlivoProvider.compute_signature_v3(url, nonce, AUTH_TOKEN, params)
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, nonce=nonce, params=params)


def test_verify_webhook_signature_v2_params() -> None:
    provider = make_provider(lambda r: httpx.Response(200))
    url = "https://example.test/webhook"
    params = {"To": SYNTHETIC_PHONE, "From": SYNTHETIC_CALLER_ID}
    base = url + "From" + SYNTHETIC_CALLER_ID + "To" + SYNTHETIC_PHONE
    digest = hmac.new(AUTH_TOKEN.encode(), base.encode(), hashlib.sha256).digest()
    sig = base64.b64encode(digest).decode()
    assert provider.verify_webhook_signature(url, b"", sig, AUTH_TOKEN, params=params)


async def test_http_error_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    provider = make_provider(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await provider.send_sms(SYNTHETIC_PHONE, SYNTHETIC_CALLER_ID, "hi")


async def test_list_dnd_blocked_messages_paginates_and_sorts() -> None:
    requests: list[str] = []

    def message(idx: int, minutes: int) -> dict[str, str]:
        return {
            "message_uuid": f"m-{idx}",
            "to_number": SYNTHETIC_PHONE,
            "error_code": "200",
            "message_time": (
                datetime(2026, 12, 1, 12, tzinfo=UTC) + timedelta(minutes=minutes)
            ).isoformat(),
        }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        offset = int(request.url.params.get("offset", "0"))
        if offset == 0:
            objects = [message(index, 20 - index) for index in range(20)]
        else:
            objects = [message(20, 0)]
        return httpx.Response(200, json={"objects": objects})

    provider = make_provider(handler)
    records = await provider.list_dnd_blocked_messages(datetime(2026, 12, 1, tzinfo=UTC))
    assert len(records) == 21
    assert len(requests) == 2
    assert "message_direction=outbound" in requests[0]
    assert "error_code=200" in requests[0]
    assert "offset=20" in requests[1]
    assert "limit=20" in requests[0]
    assert (
        "message_time__gt=2026-12-01+" in requests[0]
        or "message_time__gt=2026-12-01%20" in requests[0]
    )
    assert records[0].message_uuid == "m-20"
    assert records[-1].message_uuid == "m-0"
    assert records[0].to_number == SYNTHETIC_PHONE


async def test_list_dnd_blocked_messages_requires_recipient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "objects": [
                    {
                        "message_uuid": "m-missing",
                        "message_time": "2026-12-01 12:00:00",
                    }
                ]
            },
        )

    provider = make_provider(handler)
    with pytest.raises(ValueError, match="missing its recipient"):
        await provider.list_dnd_blocked_messages(datetime(2026, 11, 30, tzinfo=UTC))


async def test_list_dnd_blocked_messages_filters_sender() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, json={"objects": []})

    provider = make_provider(handler)
    await provider.list_dnd_blocked_messages(
        datetime(2026, 12, 1, tzinfo=UTC),
        from_number=SYNTHETIC_CALLER_ID.lstrip("+"),
    )
    assert f"from_number={SYNTHETIC_CALLER_ID.lstrip(chr(43))}" in requests[0]
