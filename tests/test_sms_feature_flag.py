"""Feature-flag tests: HERALD_SMS_ENABLED gates SMS off by default.

Herald starts voice-only (owner-approved 2026-12-26). These tests verify the
default-disabled fail-closed behavior and that sms_enabled=True restores SMS.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.blasts.orchestrator import BlastOrchestrator, BlastStateError
from herald.config import HeraldSettings
from herald.db.models import (
    Blast,
    BlastChannel,
    BlastStatus,
    CallerIdAttestation,
    ChurchSettings,
    User,
    UserRole,
)
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import SecretBox
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-flag"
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


def make_env(tmp_path: Path, *, sms_enabled: bool):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
        sms_enabled=sms_enabled,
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
        box = SecretBox(SECRET)
        session.add(
            ChurchSettings(
                church_name="Test Church",
                telephony_provider="plivo",
                default_caller_id=box.encrypt(CALLER),
                sms_from_number=box.encrypt(CALLER),
                plivo_auth_id_enc=box.encrypt("auth-id"),
                plivo_auth_token_enc=box.encrypt("auth-token"),
                caller_id_attestation=CallerIdAttestation.VERIFIED_EXTERNAL,
            )
        )
        session.commit()
    return settings, app, client, telephony, factory


@pytest.fixture()
def disabled_env(tmp_path: Path):
    yield make_env(tmp_path, sms_enabled=False)


@pytest.fixture()
def enabled_env(tmp_path: Path):
    yield make_env(tmp_path, sms_enabled=True)


def login(client: TestClient, email: str, password: str) -> None:
    page = client.get("/login")
    assert page.status_code == 200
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


def login_sender(client: TestClient) -> None:
    login(client, "sender@example.org", "sender-password-1")


def candidate(phone: str) -> RecipientCandidate:
    return RecipientCandidate(
        display_name="Test", phone_raw=phone, phone_type="mobile", source="test"
    )


def test_sms_enabled_defaults_to_false() -> None:
    assert HeraldSettings(secret_key="x").sms_enabled is False


# -- UI hidden when disabled ---------------------------------------------------


def test_blast_new_hides_sms_when_disabled(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_sender(client)
    response = client.get("/blasts/new")
    assert response.status_code == 200
    assert '<option value="sms">' not in response.text
    assert 'id="sms-fields"' not in response.text
    assert 'id="segment-counter"' not in response.text
    assert "10DLC" not in response.text
    assert '<input type="hidden" name="channel" value="voice">' in response.text


def test_onboarding_hides_sms_card_when_disabled(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_admin(client)
    response = client.get("/")
    assert response.status_code == 200
    assert "SMS (A2P 10DLC)" not in response.text
    assert 'class="webhook-copy"' not in response.text


def test_settings_hides_sms_card_when_disabled(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_admin(client)
    response = client.get("/settings?tab=telephony")
    assert response.status_code == 200
    assert "<h2>SMS</h2>" not in response.text
    assert "check_10dlc" not in response.text
    assert "sms_from_number" not in response.text


def test_dnc_hides_sms_option_when_disabled(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_admin(client)
    response = client.get("/dnc")
    assert response.status_code == 200
    assert '<option value="sms">' not in response.text
    assert '<option value="voice">' in response.text
    assert '<option value="all">' in response.text


# -- Fail-closed POSTs when disabled -------------------------------------------


def test_draft_post_sms_returns_403_and_creates_nothing(disabled_env) -> None:
    _s, _a, client, _t, factory = disabled_env
    login_sender(client)
    response = client.post(
        "/blasts/draft",
        data={
            "csrf_token": csrf(client),
            "title": "SMS blast",
            "channel": "sms",
            "sms_body": "hello",
            "pasted_text": f"Test {PHONE1}",
        },
    )
    assert response.status_code == 403
    with factory() as session:
        count = session.execute(select(Blast)).scalars().all()
    assert count == []


def _create_sms_draft_directly(factory, settings: HeraldSettings) -> str:
    """Insert an SMS draft bypassing the orchestrator, simulating a draft that
    pre-dates the flag being turned off."""
    orch = BlastOrchestrator(
        settings.model_copy(update={"sms_enabled": True})
    )
    with factory() as session:
        blast = orch.create_draft(
            session,
            "legacy sms draft",
            BlastChannel.SMS,
            [candidate(PHONE1)],
            CALLER,
            sms_body="hello",
        )
        session.commit()
        return blast.id


def test_confirm_page_for_sms_draft_returns_403(disabled_env) -> None:
    settings, _a, client, _t, factory = disabled_env
    blast_id = _create_sms_draft_directly(factory, settings)
    login_sender(client)
    response = client.get(f"/blasts/{blast_id}/confirm")
    assert response.status_code == 403


def test_confirm_start_post_for_sms_draft_returns_403_no_telephony(disabled_env) -> None:
    settings, _a, client, telephony, factory = disabled_env
    blast_id = _create_sms_draft_directly(factory, settings)
    login_sender(client)
    response = client.post(
        f"/blasts/{blast_id}/confirm",
        data={
            "csrf_token": csrf(client),
            "confirmation_token": "anything",
            "opt_in_attested": "yes",
        },
    )
    assert response.status_code == 403
    assert telephony.messages == []
    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.DRAFT


def test_check_10dlc_post_returns_403(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_admin(client)
    response = client.post(
        "/settings",
        data={"csrf_token": csrf(client), "action": "check_10dlc"},
    )
    assert response.status_code == 403


def test_settings_save_ignores_sms_from_number_when_disabled(disabled_env) -> None:
    _s, _a, client, _t, factory = disabled_env
    login_admin(client)
    # Clear the seeded SMS number first.
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        church.sms_from_number = None
        session.commit()
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "Test Church",
            "sms_from_number": PHONE1,
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.sms_from_number is None


def test_dnc_add_sms_returns_403(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_admin(client)
    response = client.post(
        "/dnc/add",
        data={
            "csrf_token": csrf(client),
            "phone": PHONE1,
            "channel": "sms",
        },
    )
    assert response.status_code == 403


def test_dnc_add_voice_and_all_still_work_when_disabled(disabled_env) -> None:
    _s, _a, client, _t, _f = disabled_env
    login_admin(client)
    for channel in ("voice", "all"):
        response = client.post(
            "/dnc/add",
            data={
                "csrf_token": csrf(client),
                "phone": PHONE1,
                "channel": channel,
            },
        )
        assert response.status_code == 303, channel


# -- Orchestrator fail-closed ---------------------------------------------------


def test_orchestrator_refuses_sms_draft_creation(disabled_env) -> None:
    settings, _a, _c, _t, factory = disabled_env
    orch = BlastOrchestrator(settings)
    with factory() as session, pytest.raises(BlastStateError, match="disabled"):
        orch.create_draft(
            session,
            "sms",
            BlastChannel.SMS,
            [candidate(PHONE1)],
            CALLER,
            sms_body="hello",
        )


async def test_orchestrator_refuses_starting_preexisting_sms_draft(disabled_env) -> None:
    settings, _a, _c, telephony, factory = disabled_env
    blast_id = _create_sms_draft_directly(factory, settings)
    orch = BlastOrchestrator(settings)
    with factory() as session:
        preview = orch.prepare_confirmation(session, blast_id)
        with pytest.raises(BlastStateError, match="disabled"):
            await orch.confirm_and_start(
                session,
                blast_id,
                preview.confirmation_token,
                telephony,
                opt_in_attested=True,
            )


# -- Startup reconciliation skipped ---------------------------------------------


def test_startup_reconcile_skipped_when_disabled(tmp_path: Path) -> None:
    """With sms_enabled=False, booting the app never polls Plivo for DND
    even when SMS credentials are configured."""
    settings, app, client, telephony, factory = make_env(tmp_path, sms_enabled=False)
    assert settings.sms_enabled is False
    dnd_calls: list[object] = []
    original = telephony.list_dnd_blocked_messages

    async def tracking(*args: object, **kwargs: object) -> object:
        dnd_calls.append(args)
        return await original(*args, **kwargs)  # type: ignore[arg-type]

    telephony.list_dnd_blocked_messages = tracking  # type: ignore[method-assign]
    # The lifespan startup path runs inside the TestClient context manager.
    with TestClient(app, follow_redirects=False):
        pass
    assert dnd_calls == []


# -- sms_enabled=True restores SMS ----------------------------------------------


def test_blast_new_shows_sms_when_enabled(enabled_env) -> None:
    _s, _a, client, _t, _f = enabled_env
    login_sender(client)
    response = client.get("/blasts/new")
    assert response.status_code == 200
    assert '<option value="sms">' in response.text
    assert 'id="sms-fields"' in response.text


def test_settings_shows_sms_card_when_enabled(enabled_env) -> None:
    _s, _a, client, _t, _f = enabled_env
    login_admin(client)
    response = client.get("/settings?tab=telephony")
    assert response.status_code == 200
    assert "<h2>SMS</h2>" in response.text
    assert "check_10dlc" in response.text


def test_dnc_shows_sms_option_when_enabled(enabled_env) -> None:
    _s, _a, client, _t, _f = enabled_env
    login_admin(client)
    response = client.get("/dnc")
    assert response.status_code == 200
    assert '<option value="sms">' in response.text


def test_sms_draft_end_to_end_when_enabled(enabled_env) -> None:
    _s, _a, client, telephony, factory = enabled_env
    login_sender(client)
    response = client.post(
        "/blasts/draft",
        data={
            "csrf_token": csrf(client),
            "title": "SMS blast",
            "channel": "sms",
            "sms_body": "hello",
            "pasted_text": f"Test {PHONE1}",
        },
    )
    assert response.status_code == 303
    location = response.headers["location"]
    blast_id = location.split("/")[2]
    confirm_page = client.get(f"/blasts/{blast_id}/confirm")
    assert confirm_page.status_code == 200
    token = confirm_page.text.split('name="confirmation_token" value="')[1].split('"')[0]
    start = client.post(
        f"/blasts/{blast_id}/confirm",
        data={
            "csrf_token": csrf(client),
            "confirmation_token": token,
            "opt_in_attested": "yes",
        },
    )
    assert start.status_code == 303
    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.COMPLETED
    assert len(telephony.messages) == 1
