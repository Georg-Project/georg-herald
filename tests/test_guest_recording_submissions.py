"""End-to-end tests for guest and standing recording submissions (ADR 0005)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.audio.dialin import DialInRouterClient
from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    Blast,
    ChurchSettings,
    DialInRecordingSession,
    DialInSessionStatus,
    RecordingRequest,
    RecordingRequestStatus,
    RecordingSubmission,
    RecordingSubmissionStatus,
    User,
    UserRole,
)
from herald.providers.telephony import MockTelephonyProvider
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-guest-recording"
ROUTER_SECRET = "router-secret-test"


class FakeRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "12.0"}})
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


class FakeRouterClient(DialInRouterClient):
    def __init__(self) -> None:
        self.registrations: list[dict[str, object]] = []
        self.invalidations: list[str] = []

    async def register(
        self,
        *,
        session_id: str,
        pin: str,
        target_url: str,
        ttl_seconds: int | None,
        standing: bool = False,
    ) -> None:
        self.registrations.append(
            {
                "session_id": session_id,
                "pin": pin,
                "target_url": target_url,
                "ttl_seconds": ttl_seconds,
                "standing": standing,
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
    router: bool = False,
    router_client: FakeRouterClient | None = None,
    inbox_max_pending: int = 20,
    inbox_max_per_hour: int = 10,
):
    kwargs: dict[str, object] = {}
    if router:
        kwargs["dialin_router_url"] = "https://router.example.test"
        kwargs["dialin_router_secret"] = ROUTER_SECRET
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
        dialin_number="+15551234567",
        inbox_max_pending=inbox_max_pending,
        inbox_max_per_hour=inbox_max_per_hour,
        **kwargs,  # type: ignore[arg-type]
    )
    app = create_app(
        settings,
        telephony_factory=MockTelephonyProvider,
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
        session.add(
            User(
                email="viewer@example.org",
                password_hash=hash_password("viewer-password-1"),
                role=UserRole.VIEWER,
                is_active=True,
            )
        )
        session.commit()
    from _setup import mark_church_ready

    mark_church_ready(factory, SECRET)
    return settings, app, client, factory


def login(
    client: TestClient,
    email: str = "admin@example.org",
    password: str = "admin-password-1",
) -> None:
    if client.cookies.get(SESSION_COOKIE_NAME):
        client.cookies.clear()
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login", data={"email": email, "password": password, "csrf_token": token}
    )
    assert response.status_code == 303, response.text


def logout(client: TestClient) -> None:
    client.cookies.clear()


def csrf(client: TestClient) -> str:
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return csrf_token_for(cookie, SECRET)


def form_token(html: str) -> str:
    return html.split('name="form_token" value="')[1].split('"')[0]


def parse_xml(response) -> ET.Element:
    assert response.headers["content-type"].startswith("application/xml")
    return ET.fromstring(response.text)


def plivo_post(client: TestClient, url: str, data: dict[str, str]):
    return client.post(url, data=data, headers={"X-Plivo-Signature-V3": "valid"})


def strip_host(url: str) -> str:
    return url.replace("http://herald.test", "")


def complete_phone_recording(client: TestClient, pin: str, call_uuid: str = "call-guest-1") -> str:
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": call_uuid, "Digits": pin},
    )
    assert response.status_code == 200, response.text
    record = parse_xml(response).find("Record")
    assert record is not None and record.get("action")
    captured_url = strip_host(record.get("action") or "")
    response = plivo_post(
        client,
        captured_url,
        {"CallUUID": call_uuid, "RecordUrl": "https://media.plivo.com/rec123.mp3"},
    )
    assert response.status_code == 200, response.text
    digits = parse_xml(response).find("GetDigits")
    assert digits is not None and digits.get("action")
    menu_url = strip_host(digits.get("action") or "")
    response = plivo_post(client, menu_url, {"CallUUID": call_uuid, "Digits": "3"})
    assert response.status_code == 200, response.text
    return response.text


def enable_dropbox(client: TestClient) -> str:
    response = client.post(
        "/audio/guest/dropbox/rotate", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 200, response.text[:500]
    match = re.search(r"/drop/([A-Za-z0-9_\-]+)", response.text)
    assert match, response.text[:1000]
    return match.group(1)


def create_request_link(client: TestClient, ttl: int = 24) -> str:
    response = client.post(
        "/audio/guest/requests/create",
        data={
            "csrf_token": csrf(client),
            "title": "Weekly testimony",
            "speaker_name": "Ministry Leader",
            "ttl_hours": str(ttl),
        },
    )
    assert response.status_code == 200, response.text[:500]
    match = re.search(r"/record/([A-Za-z0-9_\-]+)", response.text)
    assert match, response.text[:1000]
    return match.group(1)


def submit_web_file(client: TestClient, path: str, html: str, title: str = "Guest message"):
    return client.post(
        path,
        data={
            "form_token": form_token(html),
            "title": title,
            "speaker_name": "Guest Speaker",
            "note": "please review",
        },
        files={"file": ("message.webm", b"browser-audio", "audio/webm")},
    )


def test_dropbox_web_submit_headers_approve_and_blast_isolation(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = enable_dropbox(client)
    logout(client)

    response = client.get(f"/drop/{token}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "Dashboard" not in response.text and "Saved audio" not in response.text
    html = response.text
    bad_response = client.post(
        f"/drop/{token}",
        data={"form_token": "bad", "title": "bad"},
        files={"file": ("message.webm", b"browser-audio", "audio/webm")},
    )
    assert bad_response.status_code == 403
    response = submit_web_file(client, f"/drop/{token}", html)
    assert response.status_code == 200, response.text
    assert "Confirmation number: #" in response.text
    assert response.headers["cache-control"] == "no-store"

    with factory() as session:
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert submission.status == RecordingSubmissionStatus.PENDING
        assert submission.source_channel == "web"
        assert submission.file_path.endswith(".mp3")
        assert Path(submission.file_path).read_bytes() == b"normalized-mp3-bytes"
        assert len(submission.reference_code) == 3
        assert session.execute(select(AudioAsset)).scalars().first() is None
        blast_columns = {column.name for column in Blast.__table__.columns}
        assert "recording_submission_id" not in blast_columns
        submission_id = submission.id

    response = client.get(f"/media/inbox/{submission_id}")
    assert response.status_code == 403
    login(client)
    page = client.get("/audio")
    assert "Pending Recordings (Inbox)" in page.text
    preview = re.search(r'src="(/media/inbox/[^"]+)"', page.text)
    assert preview
    assert client.get(preview.group(1)).content == b"normalized-mp3-bytes"

    response = client.post(
        f"/audio/inbox/{submission_id}/approve",
        data={"csrf_token": csrf(client), "title": "Approved guest message"},
    )
    assert response.status_code == 303, response.text
    with factory() as session:
        submission = session.get(RecordingSubmission, submission_id)
        assert submission is not None
        assert submission.status == RecordingSubmissionStatus.APPROVED
        assert submission.audio_asset_id is not None
        asset = session.get(AudioAsset, submission.audio_asset_id)
        assert asset is not None and asset.title == "Approved guest message"
        assert Path(asset.file_path).read_bytes() == b"normalized-mp3-bytes"


def test_invalid_dropbox_token_is_404_and_rotation_disables_old_link(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    assert client.get("/drop/not-a-real-token").status_code == 404
    login(client)
    old_token = enable_dropbox(client)
    new_token = enable_dropbox(client)
    assert old_token != new_token
    logout(client)
    assert client.get(f"/drop/{old_token}").status_code == 404
    assert client.get(f"/drop/{new_token}").status_code == 200
    login(client)
    response = client.post(
        "/audio/guest/dropbox/disable", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 303
    logout(client)
    assert client.get(f"/drop/{new_token}").status_code == 404


def test_dropbox_on_demand_phone_pin_submits_to_inbox(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = enable_dropbox(client)
    logout(client)
    page = client.get(f"/drop/{token}")
    response = client.post(
        f"/drop/{token}/phone", data={"form_token": form_token(page.text)}
    )
    assert response.status_code == 200, response.text
    match = re.search(r"enter code (\d{3}-\d{3})", response.text)
    assert match, response.text[:1000]
    pin = match.group(1).replace("-", "")
    xml = complete_phone_recording(client, pin)
    assert "submitted for review" in xml
    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        assert row.is_inbox_submission is True
        assert row.status == DialInSessionStatus.SAVED
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert submission.dialin_session_id == row.id
        assert submission.source_channel == "phone"


def test_one_off_request_web_single_use_revoke_and_expiry(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = create_request_link(client)
    logout(client)
    response = client.get(f"/record/{token}")
    assert response.status_code == 200
    assert 'value="Weekly testimony"' in response.text
    assert 'value="Ministry Leader"' in response.text
    first_html = response.text
    response = submit_web_file(client, f"/record/{token}", first_html, title="Weekly testimony")
    assert response.status_code == 200
    assert client.get(f"/record/{token}").status_code == 404
    second_submit = submit_web_file(client, f"/record/{token}", first_html, title="Duplicate")
    assert second_submit.status_code == 404
    with factory() as session:
        request = session.execute(select(RecordingRequest)).scalar_one()
        assert request.status == RecordingRequestStatus.SUBMITTED
        assert request.submitted_at is not None
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert submission.request_id == request.id
        assert submission.guest_name == "Guest Speaker"

    login(client)
    revoked_token = create_request_link(client)
    with factory() as session:
        revoked = session.execute(
            select(RecordingRequest).order_by(RecordingRequest.created_at.desc())
        ).scalars().first()
        assert revoked is not None
        revoked_id = revoked.id
    response = client.post(
        f"/audio/guest/requests/{revoked_id}/revoke", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 303
    logout(client)
    assert client.get(f"/record/{revoked_token}").status_code == 404

    login(client)
    expired_token = create_request_link(client)
    with factory() as session:
        expired = session.execute(
            select(RecordingRequest).order_by(RecordingRequest.created_at.desc())
        ).scalars().first()
        assert expired is not None
        expired.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()
    logout(client)
    response = client.get(f"/record/{expired_token}")
    assert response.status_code == 404
    with factory() as session:
        expired = session.execute(
            select(RecordingRequest).order_by(RecordingRequest.created_at.desc())
        ).scalars().first()
        assert expired is not None
        assert expired.status == RecordingRequestStatus.EXPIRED


def test_one_off_request_phone_flow_marks_submitted(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = create_request_link(client)
    logout(client)
    page = client.get(f"/record/{token}")
    response = client.post(
        f"/record/{token}/phone", data={"form_token": form_token(page.text)}
    )
    assert response.status_code == 200
    match = re.search(r"enter code (\d{3}-\d{3})", response.text)
    assert match
    xml = complete_phone_recording(client, match.group(1).replace("-", ""))
    assert "confirmation number is" in xml
    with factory() as session:
        request = session.execute(select(RecordingRequest)).scalar_one()
        assert request.status == RecordingRequestStatus.SUBMITTED
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert submission.request_id == request.id
        assert submission.guest_name == "Ministry Leader"


def test_retired_request_phone_pin_cannot_start_recording(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = create_request_link(client)
    logout(client)
    page = client.get(f"/record/{token}")
    response = client.post(
        f"/record/{token}/phone", data={"form_token": form_token(page.text)}
    )
    assert response.status_code == 200
    match = re.search(r"enter code (\d{3}-\d{3})", response.text)
    assert match
    with factory() as session:
        recording_request = session.execute(select(RecordingRequest)).scalar_one()
        recording_request.status = RecordingRequestStatus.REVOKED
        session.commit()
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "retired-request-call", "Digits": match.group(1).replace("-", "")},
    )
    assert response.status_code == 200
    assert "no longer active" in response.text
    assert parse_xml(response).find("Record") is None


def test_cleared_request_guest_name_stays_empty(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = create_request_link(client)
    logout(client)
    page = client.get(f"/record/{token}")
    response = client.post(
        f"/record/{token}",
        data={
            "form_token": form_token(page.text),
            "title": "Weekly testimony",
            "speaker_name": "",
            "note": "",
        },
        files={"file": ("message.webm", b"browser-audio", "audio/webm")},
    )
    assert response.status_code == 200
    with factory() as session:
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert submission.guest_name is None


def test_active_request_revoke_controls_not_truncated(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    create_request_link(client)
    with factory() as session:
        first_request = session.execute(
            select(RecordingRequest).order_by(RecordingRequest.created_at.asc())
        ).scalars().first()
        assert first_request is not None
        first_request_id = first_request.id
    for _ in range(20):
        create_request_link(client)
    page = client.get("/audio")
    assert page.status_code == 200
    assert f"/audio/guest/requests/{first_request_id}/revoke" in page.text


def test_standalone_standing_phone_rotate_disable_and_spoken_confirmation(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    response = client.post(
        "/audio/guest/standing-phone/rotate", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 200, response.text[:500]
    match = re.search(r"Standing recording code (\d{3}-\d{3})", response.text)
    assert match, response.text[:1000]
    old_pin = match.group(1).replace("-", "")
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.standing_phone_enabled is True
        assert church.standing_phone_code_hash != old_pin
        assert len(church.standing_phone_code_hash or "") == 64

    xml = complete_phone_recording(client, old_pin)
    assert "submitted for review" in xml
    match = re.search(r"confirmation number is (\d), (\d), (\d)", xml)
    assert match, xml
    with factory() as session:
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert list(submission.reference_code) == list(match.groups())

    login(client)
    response = client.post(
        "/audio/guest/standing-phone/rotate", data={"csrf_token": csrf(client)}
    )
    match = re.search(r"Standing recording code (\d{3}-\d{3})", response.text)
    assert match
    new_pin = match.group(1).replace("-", "")
    assert new_pin != old_pin
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "old-code-call", "Digits": old_pin},
    )
    assert "Invalid or expired code" in response.text
    response = client.post(
        "/audio/guest/standing-phone/disable", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 303
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "disabled-code-call", "Digits": new_pin},
    )
    assert "Invalid or expired code" in response.text


def test_shared_router_standing_flow_uses_additive_seam(tmp_path: Path) -> None:
    router = FakeRouterClient()
    settings, app, client, factory = make_app(tmp_path, router=True, router_client=router)
    login(client)
    response = client.post(
        "/audio/guest/standing-phone/rotate", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 200, response.text[:500]
    assert len(router.registrations) == 1
    registration = router.registrations[0]
    assert registration["standing"] is True
    assert registration["ttl_seconds"] is None
    target = urlparse(str(registration["target_url"]))
    standing_token = parse_qs(target.query)["standing_token"][0]
    call_uuid = "standing-router-call"
    ts = int(time.time())
    channel = str(registration["session_id"])
    sig = hmac.new(
        ROUTER_SECRET.encode(), f"{channel}:{call_uuid}:{ts}".encode(), hashlib.sha256
    ).hexdigest()
    stale_ts = ts - 61
    stale_sig = hmac.new(
        ROUTER_SECRET.encode(), f"{channel}:{call_uuid}:{stale_ts}".encode(), hashlib.sha256
    ).hexdigest()
    stale_response = client.post(
        "/webhooks/plivo/voice/record/standing-enter"
        f"?standing_token={standing_token}&channel_id={channel}&ts={stale_ts}&router_sig={stale_sig}",
        data={"CallUUID": call_uuid},
    )
    assert stale_response.status_code == 403

    wrong_channel = "router-signed-wrong-channel"
    wrong_sig = hmac.new(
        ROUTER_SECRET.encode(), f"{wrong_channel}:{call_uuid}:{ts}".encode(), hashlib.sha256
    ).hexdigest()
    wrong_channel_response = client.post(
        "/webhooks/plivo/voice/record/standing-enter"
        f"?standing_token={standing_token}&channel_id={wrong_channel}&ts={ts}&router_sig={wrong_sig}",
        data={"CallUUID": call_uuid},
    )
    assert wrong_channel_response.status_code == 403

    response = client.post(
        "/webhooks/plivo/voice/record/standing-enter"
        f"?standing_token={standing_token}&channel_id={channel}&ts={ts}&router_sig={sig}",
        data={"CallUUID": call_uuid},
    )
    assert response.status_code == 200, response.text
    record = parse_xml(response).find("Record")
    assert record is not None and record.get("action")
    captured_url = strip_host(record.get("action") or "")
    response = client.post(
        captured_url,
        data={"CallUUID": call_uuid, "RecordUrl": "https://media.plivo.com/rec123.mp3"},
    )
    digits = parse_xml(response).find("GetDigits")
    assert digits is not None and digits.get("action")
    menu_url = strip_host(digits.get("action") or "")
    response = client.post(menu_url, data={"CallUUID": call_uuid, "Digits": "3"})
    assert "submitted for review" in response.text
    with factory() as session:
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        assert submission.source_channel == "phone"

    login(client)
    response = client.post(
        "/audio/guest/standing-phone/rotate", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 200
    assert len(router.registrations) == 2
    assert router.invalidations[-1] == registration["session_id"]
    registration = router.registrations[1]

    response = client.post(
        "/audio/guest/standing-phone/disable", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 303
    assert router.invalidations[-1] == registration["session_id"]
    target = urlparse(str(registration["target_url"]))
    disabled_token = parse_qs(target.query)["standing_token"][0]
    disabled_call = "disabled-standing-call"
    disabled_sig = hmac.new(
        ROUTER_SECRET.encode(), f"{channel}:{disabled_call}:{ts}".encode(), hashlib.sha256
    ).hexdigest()
    disabled_response = client.post(
        "/webhooks/plivo/voice/record/standing-enter"
        f"?standing_token={disabled_token}&channel_id={channel}&ts={ts}&router_sig={disabled_sig}",
        data={"CallUUID": disabled_call},
    )
    assert disabled_response.status_code == 403


def test_inbox_discard_and_viewer_forbidden(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = enable_dropbox(client)
    logout(client)
    page = client.get(f"/drop/{token}")
    assert submit_web_file(client, f"/drop/{token}", page.text).status_code == 200
    with factory() as session:
        submission = session.execute(select(RecordingSubmission)).scalar_one()
        submission_id = submission.id
        file_path = Path(submission.file_path)
        assert file_path.exists()

    login(client, "viewer@example.org", "viewer-password-1")
    viewer_csrf = csrf(client)
    response = client.post(
        f"/audio/inbox/{submission_id}/discard", data={"csrf_token": viewer_csrf}
    )
    assert response.status_code == 403
    response = client.post(
        f"/audio/inbox/{submission_id}/approve", data={"csrf_token": viewer_csrf}
    )
    assert response.status_code == 403

    login(client)
    response = client.post(
        f"/audio/inbox/{submission_id}/discard", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 303
    with factory() as session:
        submission = session.get(RecordingSubmission, submission_id)
        assert submission is not None
        assert submission.status == RecordingSubmissionStatus.DISCARDED
        assert not file_path.exists()
        assert session.execute(select(AudioAsset)).scalars().first() is None


def test_queue_cap_web_429_and_phone_polite_hangup(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path, inbox_max_pending=1)
    login(client)
    token = enable_dropbox(client)
    logout(client)
    page = client.get(f"/drop/{token}")
    assert submit_web_file(client, f"/drop/{token}", page.text).status_code == 200
    page = client.get(f"/drop/{token}")
    response = submit_web_file(client, f"/drop/{token}", page.text)
    assert response.status_code == 429

    login(client)
    response = client.post(
        "/audio/guest/standing-phone/rotate", data={"csrf_token": csrf(client)}
    )
    match = re.search(r"Standing recording code (\d{3}-\d{3})", response.text)
    assert match
    pin = match.group(1).replace("-", "")
    response = plivo_post(
        client,
        "/webhooks/plivo/voice/record/verify-pin",
        {"CallUUID": "capacity-call", "Digits": pin},
    )
    assert response.status_code == 200
    assert "recording inbox is currently full" in response.text
    assert parse_xml(response).find("Hangup") is not None


def test_hourly_rate_limit_is_durable_database_count(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(
        tmp_path, inbox_max_pending=20, inbox_max_per_hour=1
    )
    login(client)
    token = enable_dropbox(client)
    logout(client)
    page = client.get(f"/drop/{token}")
    assert submit_web_file(client, f"/drop/{token}", page.text).status_code == 200
    page = client.get(f"/drop/{token}")
    assert submit_web_file(client, f"/drop/{token}", page.text).status_code == 429
    with factory() as session:
        count = len(session.execute(select(RecordingSubmission)).scalars().all())
        assert count == 1


def test_expired_pending_submission_purge_deletes_mp3(tmp_path: Path) -> None:
    settings, app, client, factory = make_app(tmp_path)
    login(client)
    token = enable_dropbox(client)
    logout(client)
    page = client.get(f"/drop/{token}")
    assert submit_web_file(client, f"/drop/{token}", page.text).status_code == 200
    with factory() as session:
        row = session.execute(select(RecordingSubmission)).scalar_one()
        path = Path(row.file_path)
        assert path.exists()
        row.created_at = datetime.now(UTC) - timedelta(days=8)
        session.commit()
        assert app.state.guest_recording_service.purge_expired_submissions(session) == 1
        session.commit()
        assert row.status == RecordingSubmissionStatus.EXPIRED
        assert row.file_path == ""
        assert not path.exists()


def test_migration_0008_schema_and_config_bounds(tmp_path: Path) -> None:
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
    church_columns = {r[1] for r in conn.execute("PRAGMA table_info(church_settings)")}
    assert {
        "standing_phone_enabled",
        "standing_phone_code_hash",
        "standing_phone_session_id",
        "dropbox_enabled",
        "dropbox_token_hash",
    } <= church_columns
    dialin_columns = {r[1] for r in conn.execute("PRAGMA table_info(dialin_recording_sessions)")}
    assert {"is_inbox_submission", "request_id", "submission_channel"} <= dialin_columns
    tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert {"recording_requests", "recording_submissions"} <= tables
    conn.close()

    command.downgrade(config, "0007_dialin_recording_sessions")
    conn = sqlite3.connect(str(db_path))
    version = conn.execute("select version_num from alembic_version").fetchone()[0]
    assert version == "0007_dialin_recording_sessions"
    tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert "recording_requests" not in tables
    assert "recording_submissions" not in tables
    dialin_columns = {r[1] for r in conn.execute("PRAGMA table_info(dialin_recording_sessions)")}
    assert "request_id" not in dialin_columns
    conn.close()

    settings = HeraldSettings()
    assert settings.inbox_max_pending == 20
    assert settings.inbox_max_per_hour == 10
    assert settings.inbox_retention_days == 7
    assert HeraldSettings.model_fields["inbox_max_pending"].metadata
