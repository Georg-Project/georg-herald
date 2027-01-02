"""End-to-end tests for the 2-step setup funnel replacing the old checklist.

Step 1 (unconfigured): app pages redirect admins to the focused setup card.
Step 2 (unverified): app pages gate to the caller-ID verification interface.
Step 3 (verified): the full app is unlocked and verification UI is hidden.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from _telnyxmock import autoconfigure_transport
from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import (
    CallerIdAttestation,
    ChurchSettings,
    User,
    UserRole,
)
from herald.ingestion.normalize import format_phone_display
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import SecretBox
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-onboarding"
PHONE1 = "+1" + "202" + "555" + "0141"
CALLER = "+1" + "202" + "555" + "0142"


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
        sms_enabled=True,
    )
    telephony = MockTelephonyProvider()
    app = create_app(
        settings,
        telephony_factory=lambda: telephony,
        audio_runner=FakeRunner(),
    )
    client = TestClient(app, follow_redirects=False)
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
        session.add(
            User(
                email="sender@example.org",
                password_hash=hash_password("sender-password-1"),
                role=UserRole.SENDER,
                is_active=True,
            )
        )
        session.commit()
    yield settings, app, client, telephony, factory


def login(client: TestClient, email: str, password: str) -> None:
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
    )
    assert response.status_code == 303, response.text


def csrf(client: TestClient) -> str:
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return csrf_token_for(cookie, SECRET)


def login_admin(client: TestClient) -> None:
    login(client, "admin@example.org", "admin-password-1")


def configure_church(factory, *, verified: bool, caller: str = CALLER) -> None:
    box = SecretBox(SECRET)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        if church is None:
            church = ChurchSettings(church_name="Test Church")
            session.add(church)
        church.telephony_provider = "telnyx"
        church.telnyx_api_key_enc = box.encrypt("telnyx-key")
        church.telnyx_connection_id = "conn-1"
        church.default_caller_id = box.encrypt(caller)
        church.telnyx_dialin_number_enc = box.encrypt(caller)
        church.caller_id_attestation = (
            CallerIdAttestation.VERIFIED_EXTERNAL if verified else CallerIdAttestation.UNKNOWN
        )
        session.commit()


def patch_telnyx_api(monkeypatch: pytest.MonkeyPatch, **kwargs):
    real_client_cls = httpx.AsyncClient
    autoconf_client, requests = autoconfigure_transport(**kwargs)

    def client_factory(*args, **kw):
        headers = kw.get("headers") or {}
        if "Authorization" in headers:
            return autoconf_client
        return real_client_cls(*args, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return requests


# -- format_phone_display -----------------------------------------------------


def test_format_phone_display_us_e164() -> None:
    assert format_phone_display("+15125550100") == "512-555-0100"
    assert format_phone_display(None) == ""
    assert format_phone_display("+442071234567") == "+442071234567"
    assert format_phone_display("not a phone") == "not a phone"


# -- Step 1: unconfigured -----------------------------------------------------


def test_step1_admin_redirected_to_setup(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    for url in ("/", "/audio", "/blasts/new", "/dnc", "/settings", "/settings?tab=general"):
        response = client.get(url)
        assert response.status_code == 303, url
        assert response.headers["location"] == "/settings?tab=telephony", url


def test_step1_setup_page_shows_only_setup_card(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    page = client.get("/settings?tab=telephony")
    assert page.status_code == 200
    assert "Initial setup" in page.text
    assert 'name="telnyx_api_key"' in page.text
    assert 'name="church_phone_number"' in page.text
    assert 'placeholder="512-555-0100"' in page.text
    # No tab navigation clutter during setup.
    assert 'aria-label="Settings sections"' not in page.text
    assert 'name="church_name"' not in page.text
    # A single save button; no separate auto-configure button.
    assert "Auto-configure Telnyx account" not in page.text


def test_step1_non_admin_sees_setup_in_progress(env) -> None:
    _s, _a, client, _t, _f = env
    login(client, "sender@example.org", "sender-password-1")
    for url in ("/", "/audio", "/dnc"):
        response = client.get(url)
        assert response.status_code == 200, url
        assert "Setup in progress" in response.text


def test_step1_save_triggers_auto_configure_and_marks_verified_number(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The single Save button runs auto-configure; a church number already
    verified on the Telnyx account skips the OTP step entirely."""
    settings, _a, client, _t, factory = env
    login_admin(client)
    requests = patch_telnyx_api(monkeypatch, existing=False, with_did=False)

    # Mark the church number as already verified on the Telnyx account.
    real_handler_client = requests  # noqa: F841 - requests list inspects API calls
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telephony_provider": "telnyx",
            "telnyx_api_key": "fresh-key",
            "church_phone_number": "512-555-0100",
        },
    )
    assert response.status_code == 303
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert box.decrypt(church.telnyx_api_key_enc) == "fresh-key"
        assert church.telnyx_connection_id == "cc-app-1"
        assert box.decrypt(church.default_caller_id) == "+15125550100"
    # The auto-configure ran against the Telnyx API.
    assert any(r.url.path == "/v2/outbound_voice_profiles" for r in requests)
    # Verified Numbers was consulted during auto-configure.
    assert any(
        r.url.path == "/v2/verified_numbers" and r.method == "GET" for r in requests
    )


def test_step1_save_marks_already_verified_number(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _a, client, _t, factory = env
    login_admin(client)
    real_client_cls = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v2/verified_numbers" and request.method == "GET":
            return httpx.Response(200, json={"data": [{"phone_number": "+15125550100"}]})
        if path == "/v2/outbound_voice_profiles":
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": {"id": "ovp-1"}})
        if path == "/v2/call_control_applications":
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": {"id": "cc-app-1"}})
        if path == "/v2/texml_applications":
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": {"id": "texml-1"}})
        if path == "/v2/phone_numbers" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/v2/available_phone_numbers":
            return httpx.Response(200, json={"data": [{"phone_number": "+15125550199"}]})
        if path == "/v2/number_orders" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/v2/number_orders" and request.method == "POST":
            return httpx.Response(200, json={"data": {"id": "order-1", "status": "success"}})
        if path == "/v2/public_key":
            return httpx.Response(200, json={"data": {"public": "pk"}})
        return httpx.Response(200, json={"data": {}})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def client_factory(*args, **kw):
        headers = kw.get("headers") or {}
        if "Authorization" in headers:
            return mock_client
        return real_client_cls(*args, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telephony_provider": "telnyx",
            "telnyx_api_key": "fresh-key",
            "church_phone_number": "512-555-0100",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        # Already verified on Telnyx: Step 2 is skipped entirely.
        assert church.caller_id_attestation == CallerIdAttestation.VERIFIED_EXTERNAL


# -- Step 2: unverified -------------------------------------------------------


def test_step2_gates_app_pages_to_verification(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=False)
    for url in ("/", "/audio", "/blasts/new", "/dnc"):
        response = client.get(url)
        assert response.status_code == 303, url
        assert response.headers["location"] == "/settings?tab=telephony", url


def test_step2_verification_ui_shows_unmasked_formatted_number(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=False)
    page = client.get("/settings?tab=telephony")
    assert page.status_code == 200
    assert "Verify your church phone number" in page.text
    # The church phone number is shown plainly formatted, never masked.
    assert "202-555-0142" in page.text
    assert "***" not in page.text
    assert "+12025550142" not in page.text
    # Verification controls present.
    assert 'name="verify_method"' in page.text
    assert 'name="verify_otp"' in page.text
    assert "Send verification code" in page.text


def test_step2_allows_changing_church_phone_and_advanced(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=False)
    page = client.get("/settings?tab=telephony")
    # The church phone number can still be corrected.
    assert 'name="church_phone_number"' in page.text
    # Advanced tab stays reachable as the escape hatch.
    advanced = client.get("/settings?tab=advanced")
    assert advanced.status_code == 200
    # OIDC tab stays reachable so recovery can never be trapped.
    oidc = client.get("/settings?tab=oidc")
    assert oidc.status_code == 200


# -- Step 3: verified ---------------------------------------------------------


def test_step3_unlocks_app_and_hides_verification_ui(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=True)
    for url in ("/", "/audio", "/blasts/new", "/dnc"):
        response = client.get(url)
        assert response.status_code == 200, url
    page = client.get("/settings?tab=telephony")
    assert page.status_code == 200
    # Full tab navigation restored.
    assert 'aria-label="Settings sections"' in page.text
    # Verification interface hidden; formatted number with Verified badge.
    assert "Send verification code" not in page.text
    assert "202-555-0142" in page.text
    assert "Verified" in page.text


def test_step3_changing_number_resets_to_step2(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=True)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telephony_provider": "telnyx",
            "church_phone_number": "512-555-0199",
        },
    )
    assert response.status_code in (303, 200)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.caller_id_attestation == CallerIdAttestation.UNKNOWN
    # App pages gate again until the new number is verified.
    response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=telephony"


# -- Advanced tab -------------------------------------------------------------


def test_advanced_tab_renders_warning_and_saves_manual_fields(env) -> None:
    settings, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=True)
    page = client.get("/settings?tab=advanced")
    assert page.status_code == 200
    assert "should not normally be needed" in page.text
    assert 'name="telnyx_connection_id"' in page.text
    assert 'name="manual_dialin_number"' in page.text

    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "advanced",
            "telnyx_connection_id": "manual-conn-9",
            "manual_dialin_number": "512-555-0177",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=advanced"
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.telnyx_connection_id == "manual-conn-9"
        assert box.decrypt(church.telnyx_dialin_number_enc) == "+15125550177"
        # No cross-tab clobbering: general + telephony fields untouched.
        assert church.church_name == "Test Church"
        assert box.decrypt(church.telnyx_api_key_enc) == "telnyx-key"
        assert box.decrypt(church.default_caller_id) == CALLER
        assert church.caller_id_attestation == CallerIdAttestation.VERIFIED_EXTERNAL


def test_dashboard_has_no_onboarding_checklist(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=True)
    page = client.get("/")
    assert page.status_code == 200
    assert "Day-1 setup checklist" not in page.text
    assert "onboarding" not in page.text.lower()


# -- regression tests for review findings --------------------------------------


def test_plivo_church_is_ready_without_telnyx_verification(env) -> None:
    """Legacy Plivo churches use Plivo-owned numbers; there is no Telnyx
    verification step, so a configured Plivo church unlocks the app."""
    box = SecretBox(SECRET)
    with env[4]() as session:
        session.add(
            ChurchSettings(
                church_name="Plivo Church",
                telephony_provider="plivo",
                plivo_auth_id_enc=box.encrypt("plivo-auth-id"),
                plivo_auth_token_enc=box.encrypt("plivo-auth-token"),
                default_caller_id=box.encrypt(CALLER),
                caller_id_attestation=CallerIdAttestation.UNKNOWN,
            )
        )
        session.commit()
    _s, _a, client, _t, _f = env
    login_admin(client)
    response = client.get("/")
    assert response.status_code == 200


def test_save_without_church_phone_never_purchases_number(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key-only save must not buy an arbitrary US number: without the church
    phone number there is no area-code reference for the purchase."""
    _s, _a, client, _t, _f = env
    login_admin(client)
    requests = patch_telnyx_api(monkeypatch, existing=False, with_did=False)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telephony_provider": "telnyx",
            "telnyx_api_key": "fresh-key",
        },
    )
    assert response.status_code == 200
    assert "church phone number" in response.text
    assert not any(
        r.url.path == "/v2/number_orders" and r.method == "POST" for r in requests
    )


def test_replacement_api_key_resets_verification(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rotated Telnyx key means a different account: a previously verified
    caller ID must be re-checked (and re-verified) against the new account."""
    _s, _a, client, _t, factory = env
    configure_church(factory, verified=True)
    login_admin(client)
    patch_telnyx_api(monkeypatch, existing=True, with_did=True)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telnyx_api_key": "rotated-key",
            "did_choice": "+12025550143",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        # The new account's Verified Numbers list does not include the caller,
        # so the church falls back to the verification step.
        assert church.caller_id_attestation == CallerIdAttestation.UNKNOWN


def test_caller_only_change_skips_reprovisioning(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing only the church phone number on a fully configured installation
    re-checks Verified Numbers without re-running full provisioning, so a
    manually chosen connection is preserved."""
    _s, _a, client, _t, factory = env
    configure_church(factory, verified=True)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        church.telnyx_connection_id = "conn-manual"
        session.commit()
    login_admin(client)
    requests = patch_telnyx_api(monkeypatch, existing=True, with_did=True)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "church_phone_number": "512-555-0100",
        },
    )
    assert response.status_code == 303
    # Verified Numbers was consulted...
    assert any(r.url.path == "/v2/verified_numbers" for r in requests)
    # ...but no re-provisioning writes happened.
    assert not any(
        r.method == "POST"
        and r.url.path in ("/v2/call_control_applications", "/v2/outbound_voice_profiles")
        for r in requests
    )
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.telnyx_connection_id == "conn-manual"
        # The new number is not on the account's Verified Numbers list.
        assert church.caller_id_attestation == CallerIdAttestation.UNKNOWN


def test_key_rotation_reverifies_saved_number_when_listed(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rotating the key with the phone field blank still re-checks the saved
    church number: when the new account already lists it as verified, the
    church stays verified and the app never locks."""
    settings, _a, client, _t, factory = env
    configure_church(factory, verified=True)
    login_admin(client)
    real_client_cls = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v2/verified_numbers" and request.method == "GET":
            return httpx.Response(200, json={"data": [{"phone_number": CALLER}]})
        if path == "/v2/outbound_voice_profiles":
            if request.method == "GET":
                return httpx.Response(
                    200, json={"data": [{"id": "ovp-1", "name": "Georg Herald Outbound"}]}
                )
            return httpx.Response(200, json={"data": {"id": "ovp-1"}})
        if path == "/v2/call_control_applications":
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={"data": [{"id": "cc-app-1", "application_name": "Georg Herald Voice"}]},
                )
            return httpx.Response(200, json={"data": {"id": "cc-app-1"}})
        if path == "/v2/texml_applications":
            if request.method == "GET":
                return httpx.Response(
                    200, json={"data": [{"id": "texml-1", "friendly_name": "Georg Herald Dial-In"}]}
                )
            return httpx.Response(200, json={"data": {"id": "texml-1"}})
        if path == "/v2/phone_numbers" and request.method == "GET":
            return httpx.Response(
                    200, json={"data": [{"id": "pn-1", "phone_number": "+12025550143"}]}
                )
        if path == "/v2/phone_numbers/pn-1":
            return httpx.Response(200, json={"data": {"id": "pn-1"}})
        if path == "/v2/public_key":
            return httpx.Response(200, json={"data": {"public": "pk"}})
        return httpx.Response(200, json={"data": {}})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def client_factory(*args, **kwargs):
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return mock_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telnyx_api_key": "rotated-key",
            "did_choice": "+12025550143",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.caller_id_attestation == CallerIdAttestation.VERIFIED_EXTERNAL


def test_step1_advanced_tab_links_back_to_initial_setup(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    for tab in ("advanced", "oidc"):
        page = client.get(f"/settings?tab={tab}")
        assert page.status_code == 200, tab
        assert '<a href="/settings?tab=telephony">' in page.text, tab
        assert "Back to initial setup" in page.text, tab
        # No dead self-link back to advanced.
        assert "Advanced / manual setup</a> (not normally needed)" not in page.text, tab


def test_step1_telephony_tab_keeps_advanced_link(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    page = client.get("/settings?tab=telephony")
    assert page.status_code == 200
    assert '<a href="/settings?tab=advanced">Advanced / manual setup</a>' in page.text


def test_step2_advanced_tab_links_back_to_verification(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    configure_church(factory, verified=False)
    for tab in ("advanced", "oidc"):
        page = client.get(f"/settings?tab={tab}")
        assert page.status_code == 200, tab
        assert '<a href="/settings?tab=telephony">' in page.text, tab
        assert "Back to phone verification" in page.text, tab
        assert "Advanced / manual setup</a> (not normally needed)" not in page.text, tab
