"""End-to-end and security tests for dial-in phone recording (DEC-005 v3, ADR 0004)."""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.audio.dialin import (
    DialInRouterClient,
    PinCollisionError,
    sign_entry_token,
    sign_router_redirect,
)
from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    DialInRecordingSession,
    DialInSessionStatus,
    User,
    UserRole,
)
from herald.providers.telephony import MockTelephonyProvider
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-dialin"


class FakeRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "12.0"}})
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


class FakeRouterClient(DialInRouterClient):
    """Offline router double: records registrations/invalidations, can be told
    to collide on the first N register calls."""

    def __init__(self, collisions: int = 0) -> None:
        self.registrations: list[dict[str, object]] = []
        self.invalidations: list[str] = []
        self._collisions_remaining = collisions

    async def register(
        self, *, session_id: str, pin: str, target_url: str, ttl_seconds: int
    ) -> None:
        if self._collisions_remaining > 0:
            self._collisions_remaining -= 1
            raise PinCollisionError("409")
        self.registrations.append(
            {
                "session_id": session_id,
                "pin": pin,
                "target_url": target_url,
                "ttl_seconds": ttl_seconds,
            }
        )

    async def invalidate(self, session_id: str) -> None:
        self.invalidations.append(session_id)


def recording_http_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.plivo.com":
            return httpx.Response(200, content=b"raw-plivo-recording-bytes")
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def make_app(
    tmp_path: Path,
    *,
    dialin_number: str | None = "+15551234567",
    router: bool = False,
    router_client: FakeRouterClient | None = None,
):
    kwargs: dict[str, object] = {}
    if router:
        kwargs["dialin_router_url"] = "https://router.example.test"
        kwargs["dialin_router_secret"] = "router-secret-test"
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
        dialin_number=dialin_number,
        **kwargs,  # type: ignore[arg-type]
    )
    telephony = MockTelephonyProvider()
    app = create_app(
        settings,
        telephony_factory=lambda: telephony,
        audio_runner=FakeRunner(),
        dialin_http_client=recording_http_client(),
        dialin_router_client=router_client,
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
        session.commit()
    from _setup import mark_church_ready

    mark_church_ready(factory, SECRET)
    return settings, app, client, factory


def login_admin(client: TestClient) -> None:
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={
            "email": "admin@example.org",
            "password": "admin-password-1",
            "csrf_token": token,
        },
    )
    assert response.status_code == 303, response.text


def csrf(client: TestClient) -> str:
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return csrf_token_for(cookie, SECRET)


def start_session(client: TestClient) -> str:
    """POST /audio/dial-in/start; returns the plaintext PIN from the flash."""
    response = client.post(
        "/audio/dial-in/start",
        data={"csrf_token": csrf(client), "title": "Sunday announcement"},
    )
    assert response.status_code == 200, response.text[:500]
    match = re.search(r"enter code (\d{3}-\d{3})", response.text)
    assert match, response.text[:1000]
    return match.group(1).replace("-", "")


def parse_xml(response) -> ET.Element:
    assert response.headers["content-type"].startswith("application/xml")
    return ET.fromstring(response.text)


def plivo_post(client: TestClient, url: str, data: dict[str, str], signed: bool = True):
    headers = {"X-Plivo-Signature-V3": "valid"} if signed else {}
    return client.post(url, data=data, headers=headers)


def extract_action(root: ET.Element, tag: str) -> str:
    el = root.find(tag)
    assert el is not None
    action = el.get("action")
    assert action
    return action


def strip_host(url: str) -> str:
    return url.replace("http://herald.test", "")


# -- standalone BYO DID flow ---------------------------------------------------


def test_standalone_full_flow(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)

    # 1. answer: signed Plivo entry
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/answer",
        {"CallUUID": "call-standalone-1"},
    )
    assert response.status_code == 200
    root = parse_xml(response)
    get_digits = root.find("GetDigits")
    assert get_digits is not None
    assert get_digits.get("numDigits") == "6"

    # 2. verify-pin: correct PIN -> Record XML with step-token action
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "call-standalone-1", "Digits": pin},
    )
    assert response.status_code == 200
    root = parse_xml(response)
    record = root.find("Record")
    assert record is not None
    assert record.get("maxLength") == "300"
    captured_url = strip_host(extract_action(root, "Record"))
    assert "session_id=" in captured_url and "step_token=" in captured_url

    # session is now RECORDING and bound to the CallUUID
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        assert row.status == DialInSessionStatus.RECORDING
        assert row.call_uuid == "call-standalone-1"
        assert row.pin_hash != pin  # never stores plaintext
        session_id = row.id

    # 3. captured: downloads + transcodes -> menu with preview Play
    response = plivo_post(
        client,
        captured_url,
        {
            "CallUUID": "call-standalone-1",
            "RecordUrl": "https://media.plivo.com/rec123.mp3",
        },
    )
    assert response.status_code == 200, response.text
    root = parse_xml(response)
    menu_digits = root.find("GetDigits")
    assert menu_digits is not None
    assert menu_digits.get("numDigits") == "1"
    play = menu_digits.find("Play")
    assert play is not None and play.text
    speak_text = "".join(s.text or "" for s in menu_digits.findall("Speak"))
    assert "Press 1 to listen again" in speak_text
    assert "Press 2 to re-record" in speak_text
    assert "Press 3 to save" in speak_text
    menu_url = strip_host(menu_digits.get("action") or "")
    assert menu_url

    # preview media endpoint serves the pending file with its signed token
    preview_path = strip_host(play.text)
    preview_response = client.get(preview_path)
    assert preview_response.status_code == 200
    assert preview_response.content == b"normalized-mp3-bytes"
    assert preview_response.headers["content-type"].startswith("audio/mpeg")

    # 4. menu 1 -> listen again (replay menu XML)
    response = plivo_post(
        client, menu_url, {"CallUUID": "call-standalone-1", "Digits": "1"}
    )
    assert response.status_code == 200
    root = parse_xml(response)
    assert root.find("GetDigits") is not None

    # 5. menu 2 -> re-record: preview discarded, fresh Record XML
    response = plivo_post(
        client, menu_url, {"CallUUID": "call-standalone-1", "Digits": "2"}
    )
    assert response.status_code == 200
    root = parse_xml(response)
    assert root.find("Record") is not None
    with factory() as session:
        row = session.get(DialInRecordingSession, session_id)
        assert row is not None and row.pending_audio_path is None

    # 6. capture again, then menu 3 -> saved AudioAsset
    response = plivo_post(
        client,
        captured_url,
        {
            "CallUUID": "call-standalone-1",
            "RecordUrl": "https://media.plivo.com/rec456.mp3",
        },
    )
    assert response.status_code == 200
    response = plivo_post(
        client, menu_url, {"CallUUID": "call-standalone-1", "Digits": "3"}
    )
    assert response.status_code == 200
    root = parse_xml(response)
    assert root.find("Hangup") is not None
    speak = root.find("Speak")
    assert speak is not None and "saved" in (speak.text or "").lower()

    with factory() as session:
        row = session.get(DialInRecordingSession, session_id)
        assert row is not None
        assert row.status == DialInSessionStatus.SAVED
        assert row.pending_audio_path is None
        asset = session.execute(select(AudioAsset)).scalar_one()
        assert asset.source == "recording"
        assert asset.duration_seconds == 12.0
        assert Path(asset.file_path).exists()
        assert Path(asset.file_path).read_bytes() == b"normalized-mp3-bytes"


def test_menu_invalid_digit_reprompts(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    plivo_post(client, "/webhooks/plivo/voice/record/answer", {"CallUUID": "c1"})
    response = plivo_post(
        client, "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "c1", "Digits": pin},
    )
    captured_url = strip_host(extract_action(parse_xml(response), "Record"))
    response = plivo_post(
        client, captured_url,
        {"CallUUID": "c1", "RecordUrl": "https://media.plivo.com/r.mp3"},
    )
    menu_url = strip_host(parse_xml(response).find("GetDigits").get("action"))  # type: ignore[union-attr]
    response = plivo_post(client, menu_url, {"CallUUID": "c1", "Digits": "9"})
    assert response.status_code == 200
    root = parse_xml(response)
    speaks = "".join(s.text or "" for s in root.iter("Speak"))
    assert "Invalid selection" in speaks


# -- security negative tests ---------------------------------------------------


def test_pin_lockout_after_three_failures(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    wrong = "000000" if pin != "000000" else "000001"
    for _attempt in range(3):
        response = plivo_post(
            client,
            "/webhooks/plivo/voice/record/verify-pin",
            {"CallUUID": "c-lock", "Digits": wrong},
        )
        assert response.status_code == 200
    root = parse_xml(response)
    assert root.find("Hangup") is not None
    speaks = "".join(s.text or "" for s in root.iter("Speak"))
    assert "Too many invalid attempts" in speaks
    # even the correct PIN is now locked out for this CallUUID
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "c-lock", "Digits": pin},
    )
    root = parse_xml(response)
    assert "Too many invalid attempts" in "".join(
        s.text or "" for s in root.iter("Speak")
    )


def test_expired_pin_rejected(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "c-exp", "Digits": pin},
    )
    root = parse_xml(response)
    speaks = "".join(s.text or "" for s in root.iter("Speak"))
    assert "Invalid or expired code" in speaks
    assert root.find("Record") is None


def test_standalone_requires_plivo_signature(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/answer",
        {"CallUUID": "c-nosig"},
        signed=False,
    )
    assert response.status_code == 403
    response = client.post(
        "/webhooks/plivo/voice/record/answer",
        data={"CallUUID": "c-nosig"},
        headers={"X-Plivo-Signature-V3": "forged"},
    )
    assert response.status_code == 403


def test_ssrf_record_urls_rejected(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    plivo_post(client, "/webhooks/plivo/voice/record/answer", {"CallUUID": "c-ssrf"})
    response = plivo_post(
        client, "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "c-ssrf", "Digits": pin},
    )
    captured_url = strip_host(extract_action(parse_xml(response), "Record"))
    for evil in (
        "http://169.254.169.254/latest",
        "https://evil.example/a.mp3",
        "http://media.plivo.com/downgraded.mp3",
        "https://s3.amazonaws.com/other-bucket/x.mp3",
    ):
        response = plivo_post(
            client, captured_url, {"CallUUID": "c-ssrf", "RecordUrl": evil}
        )
        assert response.status_code == 403, evil
    # allowlisted s3 recordings path works
    response = plivo_post(
        client,
        captured_url,
        {"CallUUID": "c-ssrf", "RecordUrl": "https://s3.amazonaws.com/recordings_x/y.mp3"},
    )
    # 404 from mock transport -> download fails cleanly, not a crash or save
    assert response.status_code in (200, 422)


def test_step_token_binding_rejects_wrong_call(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    plivo_post(client, "/webhooks/plivo/voice/record/answer", {"CallUUID": "c-real"})
    response = plivo_post(
        client, "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "c-real", "Digits": pin},
    )
    captured_url = strip_host(extract_action(parse_xml(response), "Record"))
    # a second CallUUID replaying the same action URL must be rejected
    response = plivo_post(
        client, captured_url,
        {"CallUUID": "c-attacker", "RecordUrl": "https://media.plivo.com/r.mp3"},
    )
    assert response.status_code == 403
    # tampered step_token rejected
    evil_url = captured_url.replace(captured_url.split("step_token=")[1][:8], "deadbeef")
    response = plivo_post(
        client, evil_url,
        {"CallUUID": "c-real", "RecordUrl": "https://media.plivo.com/r.mp3"},
    )
    assert response.status_code == 403


# -- shared-router mode --------------------------------------------------------


def router_enter(client: TestClient, session_id: str, call_uuid: str, ts: int | None = None):
    ts = int(time.time()) if ts is None else ts
    entry_token = sign_entry_token(session_id, SECRET)
    sig = sign_router_redirect(session_id, call_uuid, ts, "router-secret-test")
    return client.post(
        f"/webhooks/plivo/voice/record/enter"
        f"?session_id={session_id}&entry_token={entry_token}&ts={ts}&router_sig={sig}",
        data={"CallUUID": call_uuid},
    )


def test_router_mode_full_flow_with_collision_retry(tmp_path: Path) -> None:
    fake_router = FakeRouterClient(collisions=1)
    settings, app, client, factory = make_app(tmp_path, router=True, router_client=fake_router)
    login_admin(client)
    pin = start_session(client)

    # first PIN collided on the router (409), second succeeded — 2 distinct PINs
    assert len(fake_router.registrations) == 1
    registered_pin = str(fake_router.registrations[0]["pin"])
    assert registered_pin == pin  # the plaintext PIN matches what the router got
    session_id = str(fake_router.registrations[0]["session_id"])
    target_url = str(fake_router.registrations[0]["target_url"])
    assert target_url.startswith(
        "http://herald.test/webhooks/plivo/voice/record/enter?session_id="
    )
    assert "entry_token=" in target_url

    # enter with valid tokens -> Record XML
    response = router_enter(client, session_id, "call-router-1")
    assert response.status_code == 200, response.text
    root = parse_xml(response)
    captured_url = strip_host(extract_action(root, "Record"))

    # captured -> menu 3 -> saved; router session invalidated best-effort
    response = client.post(
        captured_url,
        data={
            "CallUUID": "call-router-1",
            "RecordUrl": "https://media.plivo.com/rec.mp3",
        },
    )
    assert response.status_code == 200, response.text
    menu_url = strip_host(parse_xml(response).find("GetDigits").get("action"))  # type: ignore[union-attr]
    response = client.post(
        menu_url, data={"CallUUID": "call-router-1", "Digits": "3"}
    )
    assert response.status_code == 200
    with factory() as session:
        row = session.get(DialInRecordingSession, session_id)
        assert row is not None and row.status == DialInSessionStatus.SAVED
    assert fake_router.invalidations == [session_id]


def test_router_enter_rejects_bad_sig_stale_ts_and_replay(tmp_path: Path) -> None:
    fake_router = FakeRouterClient()
    settings, app, client, factory = make_app(tmp_path, router=True, router_client=fake_router)
    login_admin(client)
    start_session(client)
    session_id = str(fake_router.registrations[0]["session_id"])

    # bad router_sig
    ts = int(time.time())
    entry_token = sign_entry_token(session_id, SECRET)
    response = client.post(
        f"/webhooks/plivo/voice/record/enter"
        f"?session_id={session_id}&entry_token={entry_token}&ts={ts}&router_sig=bad",
        data={"CallUUID": "c1"},
    )
    assert response.status_code == 403

    # stale ts (> 60s)
    response = router_enter(client, session_id, "c1", ts=ts - 120)
    assert response.status_code == 403

    # forged/expired entry token
    sig = sign_router_redirect(session_id, "c1", ts, "router-secret-test")
    response = client.post(
        f"/webhooks/plivo/voice/record/enter"
        f"?session_id={session_id}&entry_token=forged&ts={ts}&router_sig={sig}",
        data={"CallUUID": "c1"},
    )
    assert response.status_code == 403

    # valid entry succeeds once...
    response = router_enter(client, session_id, "call-router-1")
    assert response.status_code == 200
    # ...replay of the exact same entry is rejected (session no longer PENDING)
    response = router_enter(client, session_id, "call-router-1")
    assert response.status_code == 403
    # ...and a second CallUUID cannot hijack the active session
    response = router_enter(client, session_id, "call-attacker")
    assert response.status_code == 403


def test_router_mode_disables_standalone_endpoints(tmp_path: Path) -> None:
    fake_router = FakeRouterClient()
    settings, app, client, factory = make_app(tmp_path, router=True, router_client=fake_router)
    response = plivo_post(
        client, "/webhooks/plivo/voice/record/answer", {"CallUUID": "c1"}
    )
    assert response.status_code == 404


# -- purge, UI visibility, cancel, migration -----------------------------------


def test_purge_expired_sessions_cleans_pending_files(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    plivo_post(client, "/webhooks/plivo/voice/record/answer", {"CallUUID": "c-purge"})
    response = plivo_post(
        client, "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "c-purge", "Digits": pin},
    )
    captured_url = strip_host(extract_action(parse_xml(response), "Record"))
    plivo_post(
        client, captured_url,
        {"CallUUID": "c-purge", "RecordUrl": "https://media.plivo.com/r.mp3"},
    )
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        pending = Path(row.pending_audio_path)
        assert pending.exists()
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()
    dialin = app.state.dialin_service
    with factory() as session:
        purged = dialin.purge_expired_sessions(session)
        session.commit()
    assert purged == 1
    assert not pending.exists()
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        assert row.status == DialInSessionStatus.EXPIRED
        assert row.pending_audio_path is None


def test_ui_hides_card_without_dialin_number(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path, dialin_number=None)
    login_admin(client)
    response = client.get("/audio")
    assert response.status_code == 200
    assert "Record by phone" not in response.text
    # start endpoint is inert too
    response = client.post(
        "/audio/dial-in/start", data={"csrf_token": csrf(client), "title": "x"}
    )
    assert response.status_code == 403


def test_ui_shows_card_with_dialin_number(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    response = client.get("/audio")
    assert response.status_code == 200
    assert "Record by phone" in response.text
    assert "555-123-4567" in response.text


def test_cancel_session(tmp_path: Path) -> None:
    fake_router = FakeRouterClient()
    settings, app, client, factory = make_app(tmp_path, router=True, router_client=fake_router)
    login_admin(client)
    start_session(client)
    session_id = str(fake_router.registrations[0]["session_id"])
    response = client.post(
        f"/audio/dial-in/{session_id}/cancel", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 303
    with factory() as session:
        row = session.get(DialInRecordingSession, session_id)
        assert row is not None and row.status == DialInSessionStatus.CANCELLED
    assert fake_router.invalidations == [session_id]


def test_pin_hash_never_plaintext_and_domain_separated(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        assert row.pin_hash != pin
        assert len(row.pin_hash) == 64
        # domain separation: differs from hash_phone-style HMAC without prefix
        import hashlib
        import hmac

        raw = hmac.new(SECRET.encode(), pin.encode(), hashlib.sha256).hexdigest()
        assert row.pin_hash != raw


def test_alembic_upgrade_includes_0008(tmp_path: Path) -> None:
    from alembic import command
    from alembic.config import Config

    db_path = tmp_path / "migrated.db"
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "head")
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    version = conn.execute("select version_num from alembic_version").fetchone()[0]
    assert version == "0010_telnyx_dialin_number"
    columns = [r[1] for r in conn.execute("PRAGMA table_info(dialin_recording_sessions)")]
    for expected in (
        "id", "pin_hash", "title", "created_by_id", "status", "call_uuid",
        "pending_audio_path", "audio_asset_id", "failed_attempts",
        "expires_at", "created_at", "updated_at",
    ):
        assert expected in columns
    conn.close()


def test_find_by_pin_hash_prefers_active_pending_session(tmp_path: Path) -> None:
    """A reissued PIN must resolve to the new active session, not an older
    inactive row sharing the same hash (e.g. after cancel/save/expire)."""
    import asyncio

    from herald.audio.dialin import hash_dialin_pin

    settings, app, client, factory = make_app(tmp_path)
    login_admin(client)
    pin = start_session(client)
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        first_id = row.id
        asyncio.run(app.state.dialin_service.cancel_session(session, row))
        # older inactive row + newer pending row with the same pin hash
        newer = DialInRecordingSession(
            pin_hash=hash_dialin_pin(pin, SECRET),
            status=DialInSessionStatus.PENDING,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        session.add(newer)
        session.commit()
        found = app.state.dialin_service.find_by_pin_hash(
            session, hash_dialin_pin(pin, SECRET)
        )
        assert found is not None
        assert found.id != first_id
        assert found.status == DialInSessionStatus.PENDING
