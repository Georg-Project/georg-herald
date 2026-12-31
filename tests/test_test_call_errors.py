"""POST /audio/{asset_id}/test-call error surfacing: banners instead of 500s."""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import AudioAsset, CallerIdAttestation, ChurchSettings, User, UserRole
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import SecretBox
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-testcall"
PHONE1 = "+1" + "202" + "555" + "0141"
CALLER = "+1" + "202" + "555" + "0142"
LEAKED = "+1" + "512" + "555" + "0199"


class FakeRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "42.5"}})
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


@pytest.fixture()
def env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
    )
    telephony = MockTelephonyProvider()
    app = create_app(
        settings,
        telephony_factory=lambda: telephony,
        audio_runner=FakeRunner(),
    )
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    factory = app.state.session_factory

    with factory() as session:
        session.add(
            User(
                email="admin@example.org",
                password_hash=hash_password("admin-password-1"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        box = SecretBox(SECRET)
        session.add(
            ChurchSettings(
                church_name="Test Church",
                telephony_provider="telnyx",
                telnyx_api_key_enc=box.encrypt("telnyx-key"),
                telnyx_connection_id="conn-test",
                default_caller_id=box.encrypt(CALLER),
                caller_id_attestation=CallerIdAttestation.VERIFIED_EXTERNAL,
            )
        )
        session.commit()
    yield settings, app, client, telephony, factory


def login_admin(client: TestClient) -> None:
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={"email": "admin@example.org", "password": "admin-password-1", "csrf_token": token},
    )
    assert response.status_code == 303


def csrf(client: TestClient) -> str:
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return csrf_token_for(cookie, SECRET)


def upload_asset(client: TestClient, factory) -> str:
    client.post(
        "/audio/upload",
        data={"csrf_token": csrf(client), "title": "Greeting"},
        files={"file": ("greeting.mp3", b"fake-mp3", "audio/mpeg")},
    )
    with factory() as session:
        return session.execute(select(AudioAsset)).scalars().first().id


def telnyx_status_error(status: int, payload: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.telnyx.com/v2/calls")
    response = httpx.Response(status, json=payload, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


def raise_with(exc: Exception):
    async def _raiser(*args, **kwargs):
        raise exc

    return _raiser


def decoded_error(location: str) -> str:
    assert location.startswith("/audio?error=")
    return urllib.parse.unquote_plus(location.split("error=", 1)[1])


def test_unverified_caller_id_gates_test_call_to_setup(env) -> None:
    """While caller-ID verification is pending, test calls are blocked by the
    setup gate: the admin is redirected to the verification step instead."""
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        church.caller_id_attestation = CallerIdAttestation.UNKNOWN
        session.commit()
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=telephony"
    assert len(telephony.calls) == 0


def test_telnyx_403_provider_error_is_surfaced_without_phone_leak(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    telephony.start_mpc_call = raise_with(  # type: ignore[method-assign]
        telnyx_status_error(
            403,
            {
                "errors": [
                    {
                        "code": "10021",
                        "title": "Caller ID not verified",
                        "detail": f"The caller ID {LEAKED} is not verified on this account.",
                    }
                ]
            },
        )
    )
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    message = decoded_error(location)
    assert "Test call failed (403" in message
    # No raw phone numbers anywhere in the redirect URL.
    assert LEAKED not in location
    assert PHONE1 not in location
    assert CALLER not in location
    assert "[number]" in urllib.parse.unquote_plus(location)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church.first_test_call_sent_at is None

    # The banner renders on /audio when following the redirect.
    page = client.get(location)
    assert page.status_code == 200
    assert 'class="banner err"' in page.text


def test_telnyx_401_shows_credentials_message(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    telephony.start_mpc_call = raise_with(  # type: ignore[method-assign]
        telnyx_status_error(401, {"errors": [{"detail": "bad api key", "code": "10001"}]})
    )
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    assert response.status_code == 303
    message = decoded_error(response.headers["location"])
    assert "credentials were rejected (401)" in message
    assert PHONE1 not in response.headers["location"]


def test_missing_caller_id_gates_to_setup_without_provider_call(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        church.default_caller_id = None
        session.commit()
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    # Without a caller ID the installation is unconfigured, so the setup gate
    # redirects to the initial-setup page before any provider call.
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=telephony"
    assert len(telephony.calls) == 0


def test_invalid_destination_still_422(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": "not-a-number"},
    )
    assert response.status_code == 422
    assert len(telephony.calls) == 0


def test_runtime_error_shows_friendly_banner(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    telephony.start_mpc_call = raise_with(RuntimeError("provider not configured"))  # type: ignore[method-assign]
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    assert response.status_code == 303
    message = decoded_error(response.headers["location"])
    assert "telephony provider is not configured" in message


def test_network_error_shows_friendly_banner(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    telephony.start_mpc_call = raise_with(  # type: ignore[method-assign]
        httpx.ConnectError("connection refused", request=httpx.Request("POST", "https://x"))
    )
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    assert response.status_code == 303
    message = decoded_error(response.headers["location"])
    assert "could not be reached" in message


def test_success_redirects_with_flash_and_records_timestamp(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    asset_id = upload_asset(client, factory)
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": csrf(client), "to_number": PHONE1},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/audio?flash=")
    assert "Test call initiated." in urllib.parse.unquote_plus(location)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church.first_test_call_sent_at is not None
    # Flash banner renders.
    page = client.get(location)
    assert 'class="banner ok"' in page.text
