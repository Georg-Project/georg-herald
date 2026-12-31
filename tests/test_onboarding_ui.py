"""End-to-end tests for the DEC-004 Day-1 onboarding checklist UI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    Blast,
    ChurchSettings,
    Sms10DlcStatus,
    User,
    UserRole,
)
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
        session.add(
            User(
                email="viewer@example.org",
                password_hash=hash_password("viewer-password-1"),
                role=UserRole.VIEWER,
                is_active=True,
            )
        )
        box = SecretBox(SECRET)
        session.add(
            ChurchSettings(
                church_name="Test Church",
                default_caller_id=box.encrypt(CALLER),
                sms_from_number=box.encrypt(CALLER),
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


def save_plivo_credentials(client: TestClient) -> None:
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "Test Church",
            "plivo_auth_id": "MATESTAUTHID0000",
            "plivo_auth_token": "token-value",
        },
    )
    assert response.status_code == 303


def test_checklist_shown_to_admin_with_initial_state(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    page = client.get("/")
    assert page.status_code == 200
    assert "Day-1 setup checklist" in page.text
    # Caller ID pre-configured in fixture: step 2 done; plivo step not done.
    assert page.text.count('class="done"') == 1
    # Voice not ready yet (no Plivo credentials).
    assert "Setup in progress" in page.text
    # SMS readiness card present with 10DLC steps.
    assert "A2P 10DLC" in page.text
    assert "Unconfigured" in page.text
    assert "Register a Brand" in page.text


def test_checklist_hidden_for_viewer(env) -> None:
    _s, _a, client, _t, _f = env
    login(client, "viewer@example.org", "viewer-password-1")
    page = client.get("/")
    assert page.status_code == 200
    assert "Day-1 setup checklist" not in page.text


def test_checklist_shown_to_sender(env) -> None:
    _s, _a, client, _t, _f = env
    login(client, "sender@example.org", "sender-password-1")
    page = client.get("/")
    assert "Day-1 setup checklist" in page.text


def test_plivo_step_completes_after_saving_credentials(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    save_plivo_credentials(client)
    page = client.get("/")
    assert 'class="done"' in page.text
    # Both plivo and caller id steps are now done.
    assert page.text.count('class="done"') == 2
    # Voice is now Day-1 ready with zero TCR wait.
    assert "Day 1 Ready" in page.text


def test_contacts_step_completes_after_blast_created(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    page = client.get("/")
    assert page.text.count('class="done"') == 1
    with factory() as session:
        from herald.db.models import BlastChannel

        session.add(Blast(title="x", channel=BlastChannel.VOICE))
        session.commit()
    page = client.get("/")
    assert page.text.count('class="done"') == 2


def test_test_call_step_completes_and_persists_timestamp(env) -> None:
    _s, _a, client, telephony, factory = env
    login_admin(client)
    token = csrf(client)
    client.post(
        "/audio/upload",
        data={"csrf_token": token, "title": "Greeting"},
        files={"file": ("greeting.mp3", b"fake-mp3", "audio/mpeg")},
    )
    with factory() as session:
        asset_id = session.execute(select(AudioAsset)).scalars().first().id

    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": token, "to_number": PHONE1},
    )
    assert response.status_code == 303
    assert len(telephony.calls) == 1

    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church.first_test_call_sent_at is not None

    page = client.get("/")
    # caller-id step + test-call step done (plivo creds not configured in fixture,
    # yet test call succeeded because the mock provider doesn't require them).
    assert page.text.count('class="done"') >= 2


def test_failed_test_call_does_not_check_step(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    token = csrf(client)
    client.post(
        "/audio/upload",
        data={"csrf_token": token, "title": "Greeting"},
        files={"file": ("greeting.mp3", b"fake-mp3", "audio/mpeg")},
    )
    with factory() as session:
        asset_id = session.execute(select(AudioAsset)).scalars().first().id
    # Invalid destination number: 422, no timestamp persisted.
    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": token, "to_number": "not-a-number"},
    )
    assert response.status_code == 422
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church.first_test_call_sent_at is None


def test_dismiss_and_reopen_roundtrip(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    token = csrf(client)

    response = client.post("/onboarding/dismiss", data={"csrf_token": token})
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church.onboarding_dismissed is True

    page = client.get("/")
    assert "Day-1 setup checklist" not in page.text
    assert "Show setup checklist" in page.text

    response = client.post("/onboarding/reopen", data={"csrf_token": token})
    assert response.status_code == 303
    page = client.get("/")
    assert "Day-1 setup checklist" in page.text
    assert "Show setup checklist" not in page.text


def test_dismiss_rejects_missing_or_invalid_csrf(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    assert client.post("/onboarding/dismiss").status_code == 403
    assert client.post("/onboarding/dismiss", data={"csrf_token": "bogus"}).status_code == 403
    assert client.post("/onboarding/reopen").status_code == 403


def test_dismiss_requires_authentication_and_role(env) -> None:
    _s, _a, client, _t, _f = env
    # Unauthenticated: redirect to login.
    assert client.post("/onboarding/dismiss").status_code == 303
    # Viewer role: forbidden.
    login(client, "viewer@example.org", "viewer-password-1")
    response = client.post("/onboarding/dismiss", data={"csrf_token": csrf(client)})
    assert response.status_code == 403


def test_sms_webhook_copy_button_in_checklist_and_settings(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    webhook = "http://herald.test/webhooks/plivo/sms/inbound"
    page = client.get("/")
    assert webhook in page.text
    assert "Copy webhook URL" in page.text
    settings_page = client.get("/settings?tab=telephony")
    assert settings_page.status_code == 200
    assert webhook in settings_page.text
    assert "Copy webhook URL" in settings_page.text


def test_sms_readiness_status_transitions_displayed(env) -> None:
    _s, _a, client, _t, factory = env
    login_admin(client)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        church.sms_10dlc_status = Sms10DlcStatus.PENDING
        session.commit()
    page = client.get("/")
    assert "Pending carrier approval" in page.text

    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        church.sms_10dlc_status = Sms10DlcStatus.VERIFIED
        session.commit()
    page = client.get("/")
    assert "Verified" in page.text


def test_checklist_links_to_day1_surfaces(env) -> None:
    _s, _a, client, _t, _f = env
    login_admin(client)
    page = client.get("/")
    assert "/settings?tab=telephony" in page.text
    assert "/blasts/new" in page.text
    assert "/audio" in page.text


def test_sender_sees_checklist_without_settings_links(env) -> None:
    _s, _a, client, _t, _f = env
    login(client, "sender@example.org", "sender-password-1")
    page = client.get("/")
    assert "Day-1 setup checklist" in page.text
    # /settings is admin-only; senders must not be linked to a 403 page.
    assert "/settings#telnyx" not in page.text
    assert 'href="/settings"' not in page.text


def test_dismiss_blocked_when_entitlement_suspended(tmp_path: Path) -> None:
    from herald.auth.entitlements import EntitlementClient, EntitlementStatus

    class FlipClient(EntitlementClient):
        def __init__(self) -> None:
            self.suspended = False

        def current(self):  # type: ignore[override]
            status = (
                EntitlementStatus.SUSPENDED if self.suspended else EntitlementStatus.STANDALONE
            )
            from herald.auth.entitlements import Entitlement

            return Entitlement.from_status(status)

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/susp.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
    )
    flip = FlipClient()
    app = create_app(
        settings,
        telephony_factory=lambda: MockTelephonyProvider(),
        audio_runner=FakeRunner(),
        entitlement_client=flip,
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
        session.add(ChurchSettings(church_name="Test Church"))
        session.commit()

    login_admin(client)
    token = csrf(client)
    assert client.post("/onboarding/dismiss", data={"csrf_token": token}).status_code == 303

    flip.suspended = True
    assert client.post("/onboarding/reopen", data={"csrf_token": token}).status_code == 403
    assert client.post("/onboarding/dismiss", data={"csrf_token": token}).status_code == 403
