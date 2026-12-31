"""End-to-end web UI tests: auth, CSRF, roles, settings, audio, blasts, DNC."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.auth.entitlements import Entitlement, EntitlementClient, EntitlementStatus
from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    Blast,
    BlastChannel,
    BlastRecipient,
    BlastStatus,
    CallerIdAttestation,
    ChurchSettings,
    DncEntry,
    RecipientStatus,
    User,
    UserRole,
)
from herald.ingestion.normalize import format_phone_display
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import SecretBox, sign_media_token
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-ui"
PHONE1 = "+1" + "202" + "555" + "0141"
PHONE2 = "+1" + "202" + "555" + "0143"
CALLER = "+1" + "202" + "555" + "0142"


class FakeRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "42.5"}})
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


class TrackingTelephony(MockTelephonyProvider):
    def __init__(self) -> None:
        super().__init__()
        self.plays: list[tuple[str, str, str]] = []
        self.stops: list[tuple[str, str]] = []
        self.ended: list[str] = []

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None:
        self.plays.append((mpc_name, call_uuid, audio_url))

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None:
        self.stops.append((mpc_name, call_uuid))

    async def end_mpc(self, mpc_name: str) -> None:
        self.ended.append(mpc_name)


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
    telephony = TrackingTelephony()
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
                email="viewer@example.org",
                password_hash=hash_password("viewer-password-1"),
                role=UserRole.VIEWER,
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
                plivo_auth_id_enc=box.encrypt("plivo-auth-id"),
                plivo_auth_token_enc=box.encrypt("plivo-auth-token"),
                default_caller_id=box.encrypt(CALLER),
                sms_from_number=box.encrypt(CALLER),
                caller_id_attestation=CallerIdAttestation.VERIFIED_EXTERNAL,
            )
        )
        session.commit()
    yield settings, app, client, telephony, factory


def login(client: TestClient, email: str, password: str) -> None:
    # Grab the anonymous CSRF token from the login page markup.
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


# -- auth & access control ---------------------------------------------------


def test_unauthenticated_redirects_to_login(env) -> None:
    _settings, _app, client, _t, _f = env
    assert client.get("/").status_code == 303
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/settings").status_code == 303
    assert client.get("/audio").status_code == 303
    assert client.get("/dnc").status_code == 303
    assert client.get("/blasts/new").status_code == 303


def test_local_login_and_dashboard(env) -> None:
    _settings, _app, client, _t, _f = env
    login_admin(client)
    response = client.get("/")
    assert response.status_code == 200
    assert "Dashboard" in response.text


def test_login_rejects_bad_password(env) -> None:
    _settings, _app, client, _t, _f = env
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={"email": "admin@example.org", "password": "wrong", "csrf_token": token},
    )
    assert response.status_code == 401


def test_csrf_rejection_on_missing_or_invalid_token(env) -> None:
    _settings, _app, client, _t, _f = env
    login_admin(client)
    assert client.post("/dnc/add", data={"phone": PHONE1, "channel": "all"}).status_code == 403
    assert (
        client.post(
            "/dnc/add",
            data={"phone": PHONE1, "channel": "all", "csrf_token": "bogus"},
        ).status_code
        == 403
    )
    # Valid token passes.
    response = client.post(
        "/dnc/add",
        data={"phone": PHONE1, "channel": "all", "csrf_token": csrf(client)},
    )
    assert response.status_code == 303


def test_viewer_denied_blast_creation_and_settings(env) -> None:
    _settings, _app, client, _t, _f = env
    login(client, "viewer@example.org", "viewer-password-1")
    # Viewer can read dashboard.
    assert client.get("/").status_code == 200
    # Viewer is denied blast composer and settings.
    assert client.get("/blasts/new").status_code == 403
    assert client.get("/settings").status_code == 403
    response = client.post(
        "/blasts/draft",
        data={"csrf_token": csrf(client), "title": "x", "channel": "voice"},
    )
    assert response.status_code == 403
    response = client.post(
        "/settings",
        data={"csrf_token": csrf(client), "action": "save", "church_name": "x"},
    )
    assert response.status_code == 403


def test_oidc_routes_404_in_standalone(env) -> None:
    _settings, _app, client, _t, _f = env
    assert client.get("/auth/oidc/login").status_code == 404
    assert client.get("/auth/oidc/callback").status_code == 404


# -- settings ----------------------------------------------------------------


def test_settings_save_encrypts_credentials_and_never_echoes(env) -> None:
    settings, app, client, _t, factory = env
    login_admin(client)
    auth_id = "MATESTAUTHID0000"
    auth_token = "super-secret-token-value"
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "Updated Church",
            "max_recipients_per_blast": "250",
            "max_spend_usd_per_blast": "10.5",
            "plivo_auth_id": auth_id,
            "plivo_auth_token": auth_token,
        },
    )
    assert response.status_code == 303

    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.church_name == "Updated Church"
        assert church.max_recipients_per_blast == 250
        # Credentials are encrypted at rest, never stored in plaintext.
        assert auth_token.encode() not in (church.plivo_auth_token_enc or b"")
        assert auth_id.encode() not in (church.plivo_auth_id_enc or b"")
        box = SecretBox(SECRET)
        assert box.decrypt(church.plivo_auth_token_enc) == auth_token

    page = client.get("/settings?tab=telephony")
    assert page.status_code == 200
    # Never echoed back into HTML.
    assert auth_token not in page.text
    assert auth_id not in page.text
    assert "Configured" in page.text
    assert "Unconfigured" in page.text  # 10DLC badge
    # Realm stub card present on the integrations tab.
    integrations = client.get("/settings?tab=integrations")
    assert integrations.status_code == 200
    assert "Awaiting ACS Realm partner API credentials" in integrations.text


def test_settings_10dlc_check_button(env) -> None:
    _settings, _app, client, _t, factory = env
    login_admin(client)
    response = client.post(
        "/settings",
        data={"csrf_token": csrf(client), "action": "check_10dlc"},
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        # Mock provider reports unconfigured readiness.
        assert church.sms_10dlc_status.value == "unconfigured"


# -- audio -------------------------------------------------------------------


def test_audio_upload_record_and_signed_playback(env) -> None:
    _settings, app, client, _t, factory = env
    login_admin(client)
    token = csrf(client)

    response = client.post(
        "/audio/upload",
        data={"csrf_token": token, "title": "Weekly update"},
        files={"file": ("update.mp3", b"fake-mp3-bytes", "audio/mpeg")},
    )
    assert response.status_code == 303

    response = client.post(
        "/audio/record",
        data={"csrf_token": token, "title": "Browser recording"},
        files={"file": ("recording.webm", b"fake-webm-bytes", "audio/webm")},
    )
    assert response.status_code == 303

    page = client.get("/audio")
    assert page.status_code == 200
    assert "Weekly update" in page.text
    assert "Browser recording" in page.text
    assert "Send Test Call to Me" in page.text
    # Recorded numbers must not leak; page must not contain raw test phones.
    assert PHONE1 not in page.text

    with factory() as session:
        assets = list(session.execute(select(AudioAsset)).scalars().all())
        assert len(assets) == 2
        assert all(a.duration_seconds == pytest.approx(42.5) for a in assets)
        asset = assets[0]
        media_token = sign_media_token(asset.id, SECRET)
        path = f"/media/{asset.id}?token={media_token}"

    playback = client.get(path)
    assert playback.status_code == 200
    assert playback.content == b"normalized-mp3-bytes"


def test_audio_upload_accepts_any_extension(env) -> None:
    _settings, _app, client, _t, _f = env
    login_admin(client)
    # Extensions are no longer an allowlist: any ffmpeg-decodable file is
    # accepted (the fake runner stands in for a successful decode).
    for name in ("notes.aac", "clip.mp4", "noext"):
        response = client.post(
            "/audio/upload",
            data={"csrf_token": csrf(client), "title": "x"},
            files={"file": (name, b"media-bytes", "application/octet-stream")},
        )
        assert response.status_code == 303


def test_voice_test_call_end_to_end(env) -> None:
    _settings, app, client, telephony, factory = env
    login_admin(client)
    token = csrf(client)
    client.post(
        "/audio/upload",
        data={"csrf_token": token, "title": "Greeting"},
        files={"file": ("greeting.mp3", b"fake-mp3", "audio/mpeg")},
    )
    with factory() as session:
        asset = session.execute(select(AudioAsset)).scalars().first()
        asset_id = asset.id

    response = client.post(
        f"/audio/{asset_id}/test-call",
        data={"csrf_token": token, "to_number": PHONE1},
    )
    assert response.status_code == 303
    # The mock provider placed exactly one outbound call with a per-asset
    # test webhook answer URL.
    assert len(telephony.calls) == 1
    call = telephony.calls[0]
    assert call["to"] == PHONE1
    assert f"/webhooks/plivo/mpc/test/{asset_id}" in str(call["answer_url"])

    # Drive the dedicated test webhook: join -> voicemail restart -> teardown.
    url = f"/webhooks/plivo/mpc/test/{asset_id}"
    mpc_name = str(call["mpc_name"])
    call_uuid = str(call["call_uuid"])
    base = {"MPCName": mpc_name, "CallUUID": call_uuid}

    def signed(data: dict[str, str]):
        return client.post(url, data=data, headers={"X-Plivo-Signature-V3": "valid"})

    # Unsigned webhook is rejected.
    assert client.post(url, data={**base, "Event": "ParticipantJoin"}).status_code == 403

    assert signed({**base, "Event": "ParticipantJoin", "EventTime": "1000"}).status_code == 200
    assert len(telephony.plays) == 1
    assert f"/media/{asset_id}" in telephony.plays[0][2]

    # Voicemail speech inside the restart window triggers one restart.
    assert signed({**base, "Event": "ParticipantSpeakStart", "EventTime": "1005"}).status_code == (
        200
    )
    assert signed({**base, "Event": "ParticipantSpeakStop", "EventTime": "1010"}).status_code == 200
    assert len(telephony.stops) == 1
    assert len(telephony.plays) == 2

    # The first post-restart AudioStop belongs to the interrupted playback;
    # the second signals the restarted audio finished and tears down the MPC.
    assert signed({**base, "Event": "ParticipantAudioStop", "EventTime": "1015"}).status_code == 200
    assert mpc_name not in telephony.ended
    assert signed({**base, "Event": "ParticipantAudioStop", "EventTime": "1045"}).status_code == 200
    assert mpc_name in telephony.ended


# -- blast flows --------------------------------------------------------------


def _upload_audio(client: TestClient) -> str:
    client.post(
        "/audio/upload",
        data={"csrf_token": csrf(client), "title": "Greeting"},
        files={"file": ("greeting.mp3", b"fake-mp3", "audio/mpeg")},
    )
    return ""  # asset id resolved from DB by callers


def test_voice_blast_full_flow(env) -> None:
    _settings, _app, client, telephony, factory = env
    login_admin(client)
    token = csrf(client)
    _upload_audio(client)

    with factory() as session:
        asset = session.execute(select(AudioAsset)).scalars().first()
        asset_id = asset.id

    pasted = f"Alice {PHONE1}\nBob {PHONE2}\nAliceDupe {PHONE1}"
    response = client.post(
        "/blasts/draft",
        data={
            "csrf_token": token,
            "title": "Sunday reminder",
            "channel": "voice",
            "audio_asset_id": asset_id,
            "recipient_method": "paste",
            "pasted_text": pasted,
        },
    )
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.endswith("/confirm")
    blast_id = location.split("/")[2]

    # Confirmation page shows counts and cost.
    page = client.get(location)
    assert page.status_code == 200
    assert "Sunday reminder" in page.text
    assert "Duplicates removed" in page.text
    assert "DNC excluded" in page.text
    assert "$" in page.text
    assert PHONE1 not in page.text  # phone numbers never in HTML

    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.DRAFT
        assert blast.recipient_count == 2  # duplicate removed

    # Missing/invalid confirmation token is rejected.
    bad = client.post(
        f"/blasts/{blast_id}/confirm",
        data={"csrf_token": token, "confirmation_token": "bogus"},
    )
    assert bad.status_code == 422

    # Extract the real token from the confirm page.
    confirm_token = page.text.split('name="confirmation_token" value="')[1].split('"')[0]
    response = client.post(
        f"/blasts/{blast_id}/confirm",
        data={"csrf_token": token, "confirmation_token": confirm_token},
    )
    assert response.status_code == 303

    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.COMPLETED
        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast_id)
            ).scalars().all()
        )
        assert len(recipients) == 2
        assert all(r.status == RecipientStatus.DIALING for r in recipients)
        assert all(r.mpc_name for r in recipients)
        # Unique per-call MPC room names (no collisions across recipients).
        mpc_names = {r.mpc_name for r in recipients}
        assert len(mpc_names) == 2

    assert len(telephony.calls) == 2
    # Numbers are dialed; authenticated staff see full numbers on blast detail.
    detail = client.get(f"/blasts/{blast_id}")
    assert detail.status_code == 200
    assert "completed" in detail.text
    assert format_phone_display(PHONE1) in detail.text
    # Recipients are still in live-call states (mock webhooks never advance
    # them), so the emergency cancel stays available even though dispatch
    # finished and the blast row reads "completed".
    assert "Emergency Cancel Blast" in detail.text

    # Emergency cancel still processes without error on a finished blast.
    response = client.post(
        f"/blasts/{blast_id}/cancel",
        data={"csrf_token": token},
    )
    assert response.status_code == 303
    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.CANCELLED


def test_emergency_cancel_mid_blast(env) -> None:
    settings, _app, client, telephony, factory = env
    # Slow CPS so only some recipients dispatch; here we validate the cancel
    # endpoint tears down active MPCs and flips queued recipients.
    login_admin(client)
    token = csrf(client)
    _upload_audio(client)
    with factory() as session:
        asset = session.execute(select(AudioAsset)).scalars().first()
        asset_id = asset.id

    response = client.post(
        "/blasts/draft",
        data={
            "csrf_token": token,
            "title": "Cancel test",
            "channel": "voice",
            "audio_asset_id": asset_id,
            "recipient_method": "paste",
            "pasted_text": f"Alice {PHONE1}",
        },
    )
    blast_id = response.headers["location"].split("/")[2]
    page = client.get(f"/blasts/{blast_id}/confirm")
    confirm_token = page.text.split('name="confirmation_token" value="')[1].split('"')[0]
    client.post(
        f"/blasts/{blast_id}/confirm",
        data={"csrf_token": token, "confirmation_token": confirm_token},
    )
    # Detail page renders delivery breakdown.
    detail = client.get(f"/blasts/{blast_id}")
    assert detail.status_code == 200
    assert "Delivery status" in detail.text

    response = client.post(f"/blasts/{blast_id}/cancel", data={"csrf_token": token})
    assert response.status_code == 303
    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.CANCELLED
    # The live MPC was torn down.
    assert telephony.ended, "expected at least one MPC teardown"


REALM_CSV = (
    "First Name,Last Name,Mobile Phone,Home Phone\n"
    f"Alice,Smith,{PHONE1},{PHONE2}\n"
    "Bob,Jones,,\n"
)


def test_sms_blast_flow_realm_csv(env) -> None:
    _settings, _app, client, telephony, factory = env
    login_admin(client)
    token = csrf(client)

    response = client.post(
        "/blasts/draft",
        data={
            "csrf_token": token,
            "title": "SMS blast",
            "channel": "sms",
            "sms_body": "Service moved to 10am this Sunday.",
            "append_opt_out_footer": "yes",
            "recipient_method": "csv",
            "phone_filter": "mobile_only",
        },
        files={"csv_file": ("realm.csv", REALM_CSV, "text/csv")},
    )
    assert response.status_code == 303, response.text
    blast_id = response.headers["location"].split("/")[2]

    page = client.get(f"/blasts/{blast_id}/confirm")
    assert page.status_code == 200
    assert "opted in" in page.text  # attestation checkbox copy
    assert "Segments" in page.text or "segments" in page.text
    assert PHONE1 not in page.text

    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.channel == BlastChannel.SMS
        # mobile_only: Alice in, Bob skipped (no mobile).
        assert blast.recipient_count == 1

    confirm_token = page.text.split('name="confirmation_token" value="')[1].split('"')[0]

    # Without attestation the orchestrator refuses.
    rejected = client.post(
        f"/blasts/{blast_id}/confirm",
        data={"csrf_token": token, "confirmation_token": confirm_token},
    )
    assert rejected.status_code == 422

    response = client.post(
        f"/blasts/{blast_id}/confirm",
        data={
            "csrf_token": token,
            "confirmation_token": confirm_token,
            "opt_in_attested": "yes",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.status == BlastStatus.COMPLETED
    assert len(telephony.messages) == 1
    message = telephony.messages[0]
    assert message["to"] == PHONE1
    assert "Reply STOP to opt out" in message["body"]


# -- DNC ---------------------------------------------------------------------


def test_dnc_add_remove_export(env) -> None:
    _settings, _app, client, _t, factory = env
    login_admin(client)
    token = csrf(client)

    response = client.post(
        "/dnc/add",
        data={"csrf_token": token, "phone": PHONE1, "channel": "all", "reason": "requested"},
    )
    assert response.status_code == 303

    page = client.get("/dnc")
    assert page.status_code == 200
    # Masked in HTML: suffix visible, full number never.
    assert PHONE1 not in page.text
    assert "0141" in page.text

    export = client.get("/dnc/export.csv")
    assert export.status_code == 200
    assert "text/csv" in export.headers["content-type"]
    assert PHONE1 not in export.text
    assert "0141" in export.text

    with factory() as session:
        entry = session.execute(select(DncEntry)).scalars().first()
        entry_id = entry.id

    response = client.post(f"/dnc/{entry_id}/remove", data={"csrf_token": token})
    assert response.status_code == 303
    with factory() as session:
        entry = session.get(DncEntry, entry_id)
        assert entry is not None
        assert entry.is_active is False


def test_dnc_excludes_number_from_blast(env) -> None:
    _settings, _app, client, telephony, factory = env
    login_admin(client)
    token = csrf(client)
    client.post(
        "/dnc/add",
        data={"csrf_token": token, "phone": PHONE1, "channel": "all"},
    )
    _upload_audio(client)
    with factory() as session:
        asset = session.execute(select(AudioAsset)).scalars().first()
        asset_id = asset.id
    response = client.post(
        "/blasts/draft",
        data={
            "csrf_token": token,
            "title": "dnc test",
            "channel": "voice",
            "audio_asset_id": asset_id,
            "recipient_method": "paste",
            "pasted_text": f"Alice {PHONE1}\nBob {PHONE2}",
        },
    )
    assert response.status_code == 303
    blast_id = response.headers["location"].split("/")[2]
    with factory() as session:
        blast = session.get(Blast, blast_id)
        assert blast is not None
        assert blast.recipient_count == 1
        assert blast.dnc_excluded_count == 1


# -- suspended entitlement ----------------------------------------------------


class SuspendedEntitlementClient(EntitlementClient):
    def current(self, now: float | None = None) -> Entitlement:
        return Entitlement.from_status(EntitlementStatus.SUSPENDED)


@pytest.fixture()
def suspended_env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
        sms_enabled=True,
    )
    telephony = TrackingTelephony()
    app = create_app(
        settings,
        telephony_factory=lambda: telephony,
        audio_runner=FakeRunner(),
        entitlement_client=SuspendedEntitlementClient(settings),
    )
    client = TestClient(app, follow_redirects=False)
    with app.state.session_factory() as session:
        session.add(
            User(
                email="admin@example.org",
                password_hash=hash_password("admin-password-1"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.commit()
    from _setup import mark_church_ready

    mark_church_ready(app.state.session_factory, SECRET)
    yield client


def test_suspended_entitlement_read_only_enforcement(suspended_env) -> None:
    client = suspended_env
    login_admin(client)
    token = csrf(client)

    # Dashboard renders with the suspended banner.
    page = client.get("/")
    assert page.status_code == 200
    assert "suspended" in page.text.lower()

    # Writes are blocked.
    assert (
        client.post(
            "/settings",
            data={"csrf_token": token, "action": "save", "church_name": "x"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/audio/upload",
            data={"csrf_token": token, "title": "x"},
            files={"file": ("a.mp3", b"bytes", "audio/mpeg")},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/blasts/draft",
            data={"csrf_token": token, "title": "x", "channel": "voice"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/dnc/add", data={"csrf_token": token, "phone": PHONE1, "channel": "all"}
        ).status_code
        == 403
    )
    # DNC export remains available (restrictive but non-destructive).
    assert client.get("/dnc/export.csv").status_code == 200


# -- blast detail recipients table --------------------------------------------


def _seed_blast_with_recipients(factory, secret: str = SECRET) -> str:
    from herald.security.crypto import hash_phone

    box = SecretBox(secret)
    with factory() as session:
        blast = Blast(
            title="Recipients test blast",
            channel=BlastChannel.VOICE,
            status=BlastStatus.COMPLETED,
            recipient_count=4,
        )
        session.add(blast)
        session.flush()
        session.add_all(
            [
                BlastRecipient(
                    blast_id=blast.id,
                    display_name="Alice",
                    phone_hash=hash_phone(PHONE1, secret),
                    phone_e164_enc=box.encrypt(PHONE1),
                    status=RecipientStatus.COMPLETED,
                    restart_count=2,
                    billed_amount_usd=0.0123,
                ),
                BlastRecipient(
                    blast_id=blast.id,
                    display_name="Bob",
                    phone_hash=hash_phone(PHONE2, secret),
                    phone_e164_enc=box.encrypt(PHONE2),
                    status=RecipientStatus.FAILED,
                    restart_count=0,
                    error_message="carrier rejected",
                ),
                BlastRecipient(
                    blast_id=blast.id,
                    display_name=None,
                    phone_hash="x" * 64,
                    phone_e164_enc=b"",
                    status=RecipientStatus.COMPLETED,
                    restart_count=1,
                ),
                BlastRecipient(
                    blast_id=blast.id,
                    display_name="Broken",
                    phone_hash="y" * 64,
                    phone_e164_enc=b"not-valid-ciphertext",
                    status=RecipientStatus.QUEUED,
                    restart_count=0,
                ),
            ]
        )
        session.commit()
        return blast.id


def test_blast_detail_renders_recipient_table(env) -> None:
    _settings, _app, client, _t, factory = env
    blast_id = _seed_blast_with_recipients(factory)
    login_admin(client)
    page = client.get(f"/blasts/{blast_id}")
    assert page.status_code == 200
    # Full decrypted numbers shown to authenticated staff while unpurged.
    assert format_phone_display(PHONE1) in page.text
    assert format_phone_display(PHONE2) in page.text
    assert "Alice" in page.text
    assert "carrier rejected" in page.text
    assert "$0.0123" in page.text
    # Purged and undecryptable rows render cleanly without crashing.
    assert "(purged)" in page.text
    assert "(unavailable)" in page.text
    assert "retention window" in page.text
    # Voice blast shows restart counts.
    assert "Restarts" in page.text
    # Aggregate delivery status card shows all recipients regardless of filter.
    assert "Delivery status" in page.text


def test_blast_detail_no_store_header(env) -> None:
    _settings, _app, client, _t, factory = env
    blast_id = _seed_blast_with_recipients(factory)
    login_admin(client)
    page = client.get(f"/blasts/{blast_id}")
    assert page.headers["cache-control"] == "no-store"


def test_blast_detail_status_filter(env) -> None:
    _settings, _app, client, _t, factory = env
    blast_id = _seed_blast_with_recipients(factory)
    login_admin(client)
    page = client.get(f"/blasts/{blast_id}?status=failed")
    assert page.status_code == 200
    assert format_phone_display(PHONE2) in page.text  # failed recipient shown
    # completed recipients filtered out of the per-recipient table
    assert PHONE1 not in page.text
    assert "Alice" not in page.text
    assert "Bob" in page.text
    # Aggregate status counts remain regardless of filter.
    assert "Delivery status" in page.text
    assert "completed" in page.text
    # Invalid filter falls back to showing everything.
    page = client.get(f"/blasts/{blast_id}?status=bogus")
    assert page.status_code == 200
    assert "Alice" in page.text
    assert "Bob" in page.text


def test_blast_detail_unauthenticated_no_leak(env) -> None:
    _settings, _app, client, _t, factory = env
    blast_id = _seed_blast_with_recipients(factory)
    response = client.get(f"/blasts/{blast_id}")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert PHONE1 not in response.text


def test_blast_detail_hides_numbers_past_retention_deadline(env) -> None:
    from datetime import UTC, datetime, timedelta

    _settings, _app, client, _t, factory = env
    blast_id = _seed_blast_with_recipients(factory)
    with factory() as session:
        blast = session.get(Blast, blast_id)
        blast.purge_recipients_after = datetime.now(UTC) - timedelta(hours=1)
        session.commit()
    login_admin(client)
    page = client.get(f"/blasts/{blast_id}")
    assert page.status_code == 200
    # Retention deadline passed but the hourly purge has not run yet: numbers
    # must not render even though the ciphertext rows still exist.
    assert PHONE1 not in page.text
    assert PHONE2 not in page.text
    assert "(purged)" in page.text
