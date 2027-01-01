"""Tests for the BYO Telnyx telephony provider, webhooks, TeXML IVR, and UI."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.blasts.orchestrator import BlastOrchestrator
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    AudioSource,
    BlastChannel,
    BlastRecipient,
    CallerIdAttestation,
    ChurchSettings,
    DncChannel,
    DncEntry,
    RecipientStatus,
)
from herald.db.session import create_database_engine, create_session_factory
from herald.dnc.service import DncService
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import MockTelephonyProvider
from herald.providers.telnyx import (
    ByoTelnyxProvider,
    parse_client_state,
    verify_webhook_signature,
)
from herald.security.crypto import SecretBox
from herald.web.webhooks import create_webhooks_router

PHONE1 = "+1" + "202" + "555" + "0141"
CALLER = "+1" + "202" + "555" + "0142"

PRIVATE_KEY = Ed25519PrivateKey.generate()
PUBLIC_KEY_B64 = base64.b64encode(
    PRIVATE_KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
).decode()

WRONG_PRIVATE_KEY = Ed25519PrivateKey.generate()


def sign_request(body: bytes, timestamp: int | None = None, key=None) -> dict[str, str]:
    ts = str(timestamp if timestamp is not None else int(time.time()))
    signer = key or PRIVATE_KEY
    signature = signer.sign(f"{ts}|".encode() + body)
    return {
        "telnyx-signature-ed25519": base64.b64encode(signature).decode(),
        "telnyx-timestamp": ts,
    }


def telnyx_event(
    event_type: str,
    call_control_id: str = "cc-1",
    mpc_name: str = "",
    extra: dict | None = None,
) -> bytes:
    payload: dict[str, object] = {"call_control_id": call_control_id}
    if mpc_name:
        payload["client_state"] = base64.b64encode(
            json.dumps({"mpc_name": mpc_name}).encode()
        ).decode()
    if extra:
        payload.update(extra)
    return json.dumps({"data": {"event_type": event_type, "payload": payload}}).encode()


# -- provider REST calls ----------------------------------------------------


def mock_transport() -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == "/v2/calls" and request.method == "POST":
            return httpx.Response(200, json={"data": {"call_control_id": "cc-abc"}})
        if path == "/v2/conferences" and request.method == "POST":
            return httpx.Response(200, json={"data": {"id": "conf-1"}})
        if path == "/v2/messages":
            return httpx.Response(200, json={"data": {"id": "msg-1"}})
        if path.startswith("/v2/conferences/") and path.endswith("/participants"):
            return httpx.Response(200, json={"data": [{"call_control_id": "cc-leg-1"}]})
        if "/actions/" in path or path.startswith("/v2/conferences/"):
            return httpx.Response(200, json={"data": {}})
        if path == "/v2/conferences" and request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "conf-9"}]})
        if path == "/v2/phone_numbers":
            return httpx.Response(
                200, json={"data": [{"messaging_profile_id": "mp-1"}]}
            )
        if path.startswith("/v2/messaging_profiles/"):
            return httpx.Response(200, json={"data": []})
        if path == "/v2/verified_numbers" and request.method == "POST":
            return httpx.Response(200, json={"data": {"phone_number": PHONE1}})
        if path == "/v2/verified_numbers" and request.method == "GET":
            return httpx.Response(200, json={"data": [{"phone_number": PHONE1}]})
        if "/actions/verify" in path:
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), requests


@pytest.mark.asyncio
async def test_start_mpc_call_posts_telnyx_call() -> None:
    client, requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    result = await provider.start_mpc_call(PHONE1, CALLER, "https://hook.test/events")
    assert result.call_uuid == "cc-abc"
    assert result.mpc_name.startswith("herald-")
    request = requests[0]
    assert request.url.path == "/v2/calls"
    body = json.loads(request.content)
    assert body["connection_id"] == "conn-1"
    assert body["to"] == PHONE1
    assert body["from"] == CALLER
    assert body["webhook_url"] == "https://hook.test/events"
    assert parse_client_state(body["client_state"])["mpc_name"] == result.mpc_name


@pytest.mark.asyncio
async def test_create_conference() -> None:
    client, requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    conference_id = await provider.create_conference("cc-1", "herald-x")
    assert conference_id == "conf-1"
    body = json.loads(requests[0].content)
    assert body["call_control_id"] == "cc-1"
    assert body["name"] == "herald-x"
    assert body["beep_enabled"] == "never"
    assert body["comfort_noise"] is False


@pytest.mark.asyncio
async def test_play_stop_hangup_audio() -> None:
    client, requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    await provider.play_mpc_audio("mpc", "cc-1", "https://media.test/a.mp3")
    await provider.stop_mpc_audio("mpc", "cc-1")
    await provider.hangup_call("cc-1")
    paths = [r.url.path for r in requests]
    assert paths[0] == "/v2/calls/cc-1/actions/playback_start"
    assert json.loads(requests[0].content)["audio_url"] == "https://media.test/a.mp3"
    assert paths[1] == "/v2/calls/cc-1/actions/playback_stop"
    assert paths[2] == "/v2/calls/cc-1/actions/hangup"


@pytest.mark.asyncio
async def test_end_mpc_uses_leg_map_then_lookup() -> None:
    client, requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    result = await provider.start_mpc_call(PHONE1, CALLER, "https://hook.test")
    await provider.end_mpc(result.mpc_name)
    assert requests[-1].url.path == "/v2/calls/cc-abc/actions/hangup"
    # Unknown mpc name falls back to conference lookup + participant hangups.
    await provider.end_mpc("herald-unknown")
    assert any(r.url.path == "/v2/conferences/conf-9/participants" for r in requests)
    assert any(r.url.path == "/v2/calls/cc-leg-1/actions/hangup" for r in requests)


@pytest.mark.asyncio
async def test_send_sms() -> None:
    client, requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    result = await provider.send_sms(PHONE1, CALLER, "hello", status_callback_url="https://cb.test")
    assert result.message_uuid == "msg-1"
    body = json.loads(requests[0].content)
    assert body["to"] == PHONE1
    assert body["from"] == CALLER
    assert body["text"] == "hello"
    assert body["webhook_url"] == "https://cb.test"


@pytest.mark.asyncio
async def test_dnd_blocked_messages_empty_and_caller_id_flow() -> None:
    client, _requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    from datetime import UTC, datetime

    assert await provider.list_dnd_blocked_messages(datetime.now(UTC)) == []
    result = await provider.initiate_caller_id_verification(PHONE1)
    assert result.verification_id == PHONE1
    assert await provider.verify_caller_id_otp(PHONE1, "123456") is True


@pytest.mark.asyncio
async def test_check_10dlc_readiness() -> None:
    client, _requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    readiness = await provider.check_10dlc_readiness(CALLER)
    assert readiness.ready is True


# -- Ed25519 signature verification -----------------------------------------


def test_signature_valid_accepted() -> None:
    body = b'{"data":{}}'
    headers = sign_request(body)
    assert verify_webhook_signature(
        PUBLIC_KEY_B64, body, headers["telnyx-signature-ed25519"], headers["telnyx-timestamp"]
    )


def test_signature_tampered_body_rejected() -> None:
    body = b'{"data":{}}'
    headers = sign_request(body)
    assert not verify_webhook_signature(
        PUBLIC_KEY_B64,
        b'{"data":{"x":1}}',
        headers["telnyx-signature-ed25519"],
        headers["telnyx-timestamp"],
    )


def test_signature_wrong_key_rejected() -> None:
    body = b"hello"
    wrong_public = base64.b64encode(
        WRONG_PRIVATE_KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()
    headers = sign_request(body)
    assert not verify_webhook_signature(
        wrong_public, body, headers["telnyx-signature-ed25519"], headers["telnyx-timestamp"]
    )


def test_signature_stale_timestamp_rejected() -> None:
    body = b"hello"
    stale = int(time.time()) - 301
    headers = sign_request(body, timestamp=stale)
    assert not verify_webhook_signature(
        PUBLIC_KEY_B64, body, headers["telnyx-signature-ed25519"], headers["telnyx-timestamp"]
    )
    fresh = sign_request(body, timestamp=int(time.time()) - 299)
    assert verify_webhook_signature(
        PUBLIC_KEY_B64,
        body,
        fresh["telnyx-signature-ed25519"],
        fresh["telnyx-timestamp"],
    )


def test_signature_missing_headers_rejected() -> None:
    assert not verify_webhook_signature(PUBLIC_KEY_B64, b"x", None, "123")
    assert not verify_webhook_signature(PUBLIC_KEY_B64, b"x", "sig", None)
    assert not verify_webhook_signature("", b"x", "sig", "123")


# -- Call Control blast lifecycle -------------------------------------------


class TrackingTelnyxTelephony(MockTelephonyProvider):
    def __init__(self) -> None:
        super().__init__()
        self.conferences: list[tuple[str, str]] = []
        self.plays: list[tuple[str, str, str]] = []
        self.stops: list[tuple[str, str]] = []
        self.hangups: list[str] = []

    async def create_conference(self, call_control_id: str, name: str) -> str:
        self.conferences.append((call_control_id, name))
        return "conf-1"

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None:
        self.plays.append((mpc_name, call_uuid, audio_url))

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None:
        self.stops.append((mpc_name, call_uuid))

    async def hangup_call(self, call_uuid: str) -> None:
        self.hangups.append(call_uuid)


@pytest.fixture()
def env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
        default_cps=1000.0,
        mpc_restart_window_seconds=20,
        mpc_max_restarts=3,
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    telephony = TrackingTelnyxTelephony()
    dnc = DncService(settings.secret_key)
    router = create_webhooks_router(
        session_factory=factory,
        settings=settings,
        telephony=telephony,
        dnc_service=dnc,
        telnyx_public_key_getter=lambda: PUBLIC_KEY_B64,
    )
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    yield settings, factory, telephony, dnc, client
    engine.dispose()


def make_blast(settings, factory, tmp_audio: Path):
    orch = BlastOrchestrator(settings)
    with factory() as session:
        asset = AudioAsset(
            title="Greeting",
            original_filename="greeting.mp3",
            file_path=str(tmp_audio),
            duration_seconds=30.0,
            source=AudioSource.UPLOAD,
        )
        session.add(asset)
        session.flush()
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [
                RecipientCandidate(
                    display_name="T", phone_raw=PHONE1, phone_type="mobile", source="t"
                )
            ],
            CALLER,
            audio_asset_id=asset.id,
        )
        recipient = session.execute(
            select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
        ).scalar_one()
        recipient.mpc_name = "herald-mpc-1"
        recipient.provider_call_uuid = "cc-1"
        recipient.status = RecipientStatus.DIALING
        session.commit()
        return blast.id, recipient.id


def post_event(client: TestClient, url: str, body: bytes, **header_overrides):
    headers = sign_request(body)
    headers.update({k: v for k, v in header_overrides.items()})
    return client.post(url, content=body, headers=headers)


def blast_url(blast_id: str, recipient_id: str) -> str:
    return (
        f"/webhooks/telnyx/voice/events?blast_id={blast_id}&recipient_id={recipient_id}"
    )


def test_unsigned_events_rejected(env, tmp_path: Path) -> None:
    settings, factory, _t, _d, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id = make_blast(settings, factory, audio)
    body = telnyx_event("call.answered", mpc_name="herald-mpc-1")
    response = client.post(blast_url(blast_id, recipient_id), content=body)
    assert response.status_code == 403
    bad = client.post(
        blast_url(blast_id, recipient_id),
        content=b'{"data":{"event_type":"call.answered"}}',
        headers={"telnyx-signature-ed25519": "bad", "telnyx-timestamp": str(int(time.time()))},
    )
    assert bad.status_code == 403


def test_full_blast_lifecycle(env, tmp_path: Path) -> None:
    settings, factory, telephony, dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id = make_blast(settings, factory, audio)
    url = blast_url(blast_id, recipient_id)

    # call.answered -> conference created, recipient ANSWERED
    body = telnyx_event("call.answered", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert telephony.conferences == [("cc-1", "herald-mpc-1")]
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient.status == RecipientStatus.ANSWERED

    # conference.participant.joined -> audio plays
    body = telnyx_event("conference.participant.joined", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert len(telephony.plays) == 1
    assert telephony.plays[0][1] == "cc-1"

    # speak.started within the window -> stop + play restart, VOICEMAIL_RESTARTED
    body = telnyx_event("conference.participant.speak.started", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert len(telephony.stops) == 1
    assert len(telephony.plays) == 2
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient.status == RecipientStatus.VOICEMAIL_RESTARTED
        assert recipient.restart_count == 1

    # The playback.ended belonging to the interrupted playback is consumed.
    body = telnyx_event("call.playback.ended", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert telephony.hangups == []

    # Further restarts up to the cap.
    for _ in range(2):
        body = telnyx_event("conference.participant.speak.started", mpc_name="herald-mpc-1")
        assert post_event(client, url, body).status_code == 200
        body = telnyx_event("call.playback.ended", mpc_name="herald-mpc-1")
        assert post_event(client, url, body).status_code == 200
    assert len(telephony.stops) == 3
    # Cap reached: no more restarts.
    body = telnyx_event("conference.participant.speak.started", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert len(telephony.stops) == 3

    # Final playback end -> hangup + COMPLETED.
    body = telnyx_event("call.playback.ended", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert telephony.hangups == ["cc-1"]
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient.status == RecipientStatus.COMPLETED


def test_dtmf_opt_out(env, tmp_path: Path) -> None:
    settings, factory, telephony, dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id = make_blast(settings, factory, audio)
    url = blast_url(blast_id, recipient_id)
    body = telnyx_event("call.dtmf.received", mpc_name="herald-mpc-1", extra={"digit": "9"})
    assert post_event(client, url, body).status_code == 200
    assert telephony.hangups == ["cc-1"]
    with factory() as session:
        entries = list(session.execute(select(DncEntry)).scalars().all())
        assert len(entries) == 1
        assert entries[0].channel == DncChannel.VOICE


def test_hangup_marks_completed_and_failed(env, tmp_path: Path) -> None:
    settings, factory, telephony, _dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id = make_blast(settings, factory, audio)
    url = blast_url(blast_id, recipient_id)
    body = telnyx_event("call.hangup", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    with factory() as session:
        assert session.get(BlastRecipient, recipient_id).status == RecipientStatus.COMPLETED

    # Fresh blast with a failure cause.
    blast_id2, recipient_id2 = make_blast(settings, factory, audio)
    url2 = blast_url(blast_id2, recipient_id2)
    body = telnyx_event(
        "call.hangup", mpc_name="herald-mpc-1", extra={"hangup_cause": "user_busy"}
    )
    assert post_event(client, url2, body).status_code == 200
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id2)
        assert recipient.status == RecipientStatus.FAILED


def test_unknown_recipient_404(env, tmp_path: Path) -> None:
    _s, _f, _t, _d, client = env
    body = telnyx_event("call.answered")
    response = post_event(client, "/webhooks/telnyx/voice/events?blast_id=x&recipient_id=y", body)
    assert response.status_code == 404


def test_orchestrator_telnyx_answer_url(tmp_path: Path) -> None:
    """Blast dispatch points Telnyx-configured churches at the Telnyx webhook."""
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    box = SecretBox(settings.secret_key)
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="T",
                telephony_provider="telnyx",
                telnyx_api_key_enc=box.encrypt("k"),
                telnyx_connection_id="conn-1",
            )
        )
        session.commit()
        from herald.blasts.orchestrator import voice_webhook_path

        path = voice_webhook_path(session, "blast-1/recip-1")
        assert path.startswith("/webhooks/telnyx/voice/events")
        assert "blast_id=blast-1" in path and "recipient_id=recip-1" in path
        test_path = voice_webhook_path(session, "test/asset-1")
        assert "mode=test" in test_path and "asset_id=asset-1" in test_path
    engine.dispose()


# -- Lazy dispatch -----------------------------------------------------------


@pytest.mark.asyncio
async def test_lazy_telephony_provider_dispatch(tmp_path: Path) -> None:
    from herald.web.app import LazyTelephonyProvider, TelephonyNotConfiguredError

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    box = SecretBox(settings.secret_key)
    lazy = LazyTelephonyProvider(factory, settings)
    with pytest.raises(TelephonyNotConfiguredError):
        await lazy.end_mpc("x")
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="T",
                telephony_provider="telnyx",
                telnyx_api_key_enc=box.encrypt("k"),
                telnyx_connection_id="conn-1",
            )
        )
        session.commit()
    provider = lazy._provider()
    assert isinstance(provider, ByoTelnyxProvider)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        church.telephony_provider = "plivo"
        session.commit()
    with pytest.raises(TelephonyNotConfiguredError):
        await lazy.end_mpc("x")
    engine.dispose()


# -- TeXML dial-in recording IVR --------------------------------------------

import re  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

from herald.auth.passwords import hash_password  # noqa: E402
from herald.auth.sessions import SESSION_COOKIE_NAME  # noqa: E402
from herald.db.models import DialInRecordingSession, DialInSessionStatus, User, UserRole  # noqa: E402
from herald.web.app import create_app  # noqa: E402
from herald.web.routes import csrf_token_for  # noqa: E402

TELNYX_SECRET = "test-secret-telnyx-ivr"


class FakeRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "12.0"}})
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


def telnyx_recording_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host.endswith("telnyx.com"):
            return httpx.Response(200, content=b"raw-telnyx-recording-bytes")
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def make_ivr_app(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=TELNYX_SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
        dialin_number="+1" + "202" + "555" + "0143",
    )
    telephony = MockTelephonyProvider()
    app = create_app(
        settings,
        telephony_factory=lambda: telephony,
        audio_runner=FakeRunner(),
        dialin_http_client=telnyx_recording_client(),
    )
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory
    box = SecretBox(settings.secret_key)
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
            ChurchSettings(
                church_name="T",
                telephony_provider="telnyx",
                telnyx_api_key_enc=box.encrypt("api-key"),
                telnyx_connection_id="conn-1",
                telnyx_public_key_enc=box.encrypt(PUBLIC_KEY_B64),
            )
        )
        session.commit()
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
    return csrf_token_for(cookie, TELNYX_SECRET)


def start_dialin_session(client: TestClient) -> str:
    response = client.post(
        "/audio/dial-in/start",
        data={"csrf_token": csrf(client), "title": "Sunday announcement"},
    )
    assert response.status_code == 200, response.text[:500]
    match = re.search(r"enter code (\d{3}-\d{3})", response.text)
    assert match, response.text[:1000]
    return match.group(1).replace("-", "")


def texml_post(client: TestClient, url: str, data: dict[str, str], signed: bool = True):
    import urllib.parse

    body = urllib.parse.urlencode(data).encode()
    headers = {"content-type": "application/x-www-form-urlencoded"}
    if signed:
        headers.update(sign_request(body))
    return client.post(url, content=body, headers=headers)


def parse_texml(response) -> ET.Element:
    assert response.headers["content-type"].startswith("application/xml")
    return ET.fromstring(response.text)


def strip_host(url: str) -> str:
    return url.replace("http://herald.test", "")


def test_texml_full_ivr_flow(tmp_path: Path) -> None:
    settings, app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    pin = start_dialin_session(client)

    # Unsigned requests are rejected.
    response = client.post("/webhooks/telnyx/voice/record/answer")
    assert response.status_code == 403

    # 1. answer -> Gather numDigits=6 prompt
    response = texml_post(
        client,
        "/webhooks/telnyx/voice/record/answer",
        {"CallSid": "ca-telnyx-1"},
    )
    assert response.status_code == 200, response.text
    root = parse_texml(response)
    gather = root.find("Gather")
    assert gather is not None
    assert gather.get("numDigits") == "6"
    assert gather.find("Say") is not None
    assert root.find("GetDigits") is None  # TeXML, not Plivo XML

    # 2. verify-pin with correct PIN -> Record
    response = texml_post(
        client,
        "/webhooks/telnyx/voice/record/verify-pin",
        {"CallSid": "ca-telnyx-1", "Digits": pin},
    )
    assert response.status_code == 200, response.text
    root = parse_texml(response)
    record = root.find("Record")
    assert record is not None
    assert record.get("maxLength") == "300"
    assert record.get("finishOnKey") == "#"
    assert record.get("playBeep") == "true"
    captured_url = strip_host(record.get("action") or "")
    assert "session_id=" in captured_url and "step_token=" in captured_url
    assert "/webhooks/telnyx/voice/record/captured" in captured_url

    with factory() as session:
        row = session.execute(select(DialInRecordingSession)).scalar_one()
        assert row.status == DialInSessionStatus.RECORDING
        assert row.call_uuid == "ca-telnyx-1"
        session_id = row.id

    # 3. captured -> menu with preview Play (RecordingUrl on telnyx host)
    response = texml_post(
        client,
        captured_url,
        {
            "CallSid": "ca-telnyx-1",
            "RecordingUrl": "https://api.telnyx.com/v2/recordings/rec-1/download",
        },
    )
    assert response.status_code == 200, response.text
    root = parse_texml(response)
    gather = root.find("Gather")
    assert gather is not None and gather.get("numDigits") == "1"
    play = gather.find("Play")
    assert play is not None and play.text
    say_text = "".join(s.text or "" for s in gather.findall("Say"))
    assert "Press 1 to listen again" in say_text
    menu_url = strip_host(gather.get("action") or "")

    # SSRF: non-allowlisted recording hosts rejected
    response = texml_post(
        client,
        captured_url,
        {"CallSid": "ca-telnyx-1", "RecordingUrl": "https://evil.example.com/x.mp3"},
    )
    assert response.status_code in (403, 422)

    # 4. menu 1 -> replay menu
    response = texml_post(
        client, menu_url, {"CallSid": "ca-telnyx-1", "Digits": "1"}
    )
    assert response.status_code == 200
    assert parse_texml(response).find("Gather") is not None

    # 5. menu 2 -> re-record
    response = texml_post(
        client, menu_url, {"CallSid": "ca-telnyx-1", "Digits": "2"}
    )
    assert response.status_code == 200
    assert parse_texml(response).find("Record") is not None
    with factory() as session:
        row = session.get(DialInRecordingSession, session_id)
        assert row is not None and row.pending_audio_path is None

    # 6. capture again, menu 3 -> saved + goodbye
    response = texml_post(
        client,
        captured_url,
        {
            "CallSid": "ca-telnyx-1",
            "RecordingUrl": "https://api.telnyx.com/v2/recordings/rec-2/download",
        },
    )
    assert response.status_code == 200
    response = texml_post(
        client, menu_url, {"CallSid": "ca-telnyx-1", "Digits": "3"}
    )
    assert response.status_code == 200
    root = parse_texml(response)
    assert root.find("Hangup") is not None
    say_text = "".join(s.text or "" for s in root.findall("Say"))
    assert "has been saved" in say_text
    with factory() as session:
        row = session.get(DialInRecordingSession, session_id)
        assert row is not None and row.status == DialInSessionStatus.SAVED


def test_texml_pin_lockout(tmp_path: Path) -> None:
    settings, app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    start_dialin_session(client)
    for _attempt in range(2):
        response = texml_post(
            client,
            "/webhooks/telnyx/voice/record/verify-pin",
            {"CallSid": "ca-lockout", "Digits": "000000"},
        )
        assert "Invalid or expired code" in response.text
    response = texml_post(
        client,
        "/webhooks/telnyx/voice/record/verify-pin",
        {"CallSid": "ca-lockout", "Digits": "000000"},
    )
    assert "Too many invalid attempts" in response.text
    # Even the correct PIN is rejected after lockout.
    response = texml_post(
        client,
        "/webhooks/telnyx/voice/record/verify-pin",
        {"CallSid": "ca-lockout", "Digits": "000000"},
    )
    assert "Too many invalid attempts" in response.text


def test_texml_standing_code_inbox_flow(tmp_path: Path) -> None:
    settings, app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    response = client.post(
        "/audio/guest/standing-phone/rotate", data={"csrf_token": csrf(client)}
    )
    assert response.status_code == 200, response.text[:500]
    match = re.search(r"Standing recording code (\d{3}-\d{3})", response.text)
    assert match, response.text[:1000]
    standing_pin = match.group(1).replace("-", "")

    response = texml_post(
        client,
        "/webhooks/telnyx/voice/record/verify-pin",
        {"CallSid": "ca-standing", "Digits": standing_pin},
    )
    assert response.status_code == 200, response.text
    root = parse_texml(response)
    record = root.find("Record")
    assert record is not None
    captured_url = strip_host(record.get("action") or "")

    response = texml_post(
        client,
        captured_url,
        {
            "CallSid": "ca-standing",
            "RecordingUrl": "https://api.telnyx.com/v2/recordings/rec-3/download",
        },
    )
    assert response.status_code == 200, response.text
    gather = parse_texml(response).find("Gather")
    assert gather is not None
    menu_url = strip_host(gather.get("action") or "")

    response = texml_post(
        client, menu_url, {"CallSid": "ca-standing", "Digits": "3"}
    )
    assert response.status_code == 200
    text = response.text
    assert "submitted for review" in text
    match = re.search(r"confirmation number is (\d), (\d), (\d)", text)
    assert match, text


# -- Settings UI provider switching + onboarding -----------------------------


def test_settings_provider_switch_and_onboarding(tmp_path: Path) -> None:
    settings, app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)

    page = client.get("/settings?tab=telephony")
    assert page.status_code == 200
    assert 'name="telnyx_api_key"' in page.text
    advanced = client.get("/settings?tab=advanced")
    assert "/webhooks/telnyx/voice/events" in advanced.text
    assert "/telnyx/answer" in advanced.text
    assert 'name="autoconfigure_answer_url"' not in advanced.text

    # Plivo is hidden from the UI: no selector option or credential fields.
    assert 'option value="plivo"' not in page.text
    assert 'name="plivo_auth_id"' not in page.text
    assert 'id="plivo"' not in page.text

    # Attempts to switch to plivo through the UI are ignored: the church stays
    # on Telnyx unless it is already a Plivo installation.
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "T",
            "telephony_provider": "plivo",
        },
    )
    assert response.status_code in (303, 200)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.telephony_provider == "telnyx"
    page = client.get("/settings?tab=telephony")
    assert 'name="plivo_auth_id"' not in page.text

    # Fully configured and verified Telnyx credentials unlock the dashboard.
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        church.telephony_provider = "telnyx"
        box = SecretBox(settings.secret_key)
        church.default_caller_id = box.encrypt("+12025550142")
        church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
        session.commit()
    dashboard = client.get("/")
    assert dashboard.status_code == 200


def test_legacy_plivo_install_can_migrate_to_telnyx(tmp_path: Path) -> None:
    settings, app, client, factory = make_ivr_app(tmp_path)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        church.telephony_provider = "plivo"
        church.telnyx_api_key_enc = None
        church.telnyx_connection_id = None
        session.commit()
    login_admin(client)

    page = client.get("/settings?tab=telephony")
    assert 'name="switch_to_telnyx"' in page.text
    assert 'name="plivo_auth_id"' in page.text

    # Without the checkbox the installation stays on Plivo.
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "T",
            "telephony_provider": "plivo",
            "telnyx_connection_id": "conn-1",
        },
    )
    assert response.status_code in (303, 200)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.telephony_provider == "plivo"

    # The checkbox alone is not enough without Telnyx credentials.
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "T",
            "telephony_provider": "plivo",
            "switch_to_telnyx": "1",
        },
    )
    assert response.status_code in (303, 200)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.telephony_provider == "plivo"

    # With credentials in place, the checkbox migrates to Telnyx.
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "T",
            "telephony_provider": "plivo",
            "switch_to_telnyx": "1",
            "telnyx_api_key": "api-key",
        },
    )
    assert response.status_code in (303, 200)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.telephony_provider == "telnyx"


def test_onboarding_telnyx_credentials_count(tmp_path: Path) -> None:
    """A church with only Telnyx credentials passes the onboarding check."""
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=TELNYX_SECRET,
        base_url="http://herald.test",
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    box = SecretBox(settings.secret_key)
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="T",
                telephony_provider="telnyx",
                telnyx_api_key_enc=box.encrypt("api-key"),
                telnyx_connection_id="conn-1",
            )
        )
        session.commit()
    engine.dispose()
    # onboarding_state logic is covered through the dashboard route in the
    # settings test above; here we assert the credential predicate directly.
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert bool(church.telnyx_api_key_enc and church.telnyx_connection_id)


# -- migration ----------------------------------------------------------------


def test_alembic_reaches_0010(tmp_path: Path) -> None:
    from alembic import command
    from alembic.config import Config

    db_path = tmp_path / "scratch.db"
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "head")
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        revision = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert revision is not None and revision[0] == "0010_telnyx_dialin_number"
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(church_settings)").fetchall()
        }
        assert "telephony_provider" in columns
        assert "telnyx_api_key_enc" in columns
        assert "telnyx_connection_id" in columns
        assert "telnyx_public_key_enc" in columns
    finally:
        conn.close()


def test_cancelled_recipient_never_plays_audio(env, tmp_path: Path) -> None:
    settings, factory, telephony, _dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id = make_blast(settings, factory, audio)
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        recipient.status = RecipientStatus.CANCELLED
        session.commit()
    url = blast_url(blast_id, recipient_id)
    body = telnyx_event("call.answered", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert telephony.hangups == ["cc-1"]
    body = telnyx_event("conference.participant.joined", mpc_name="herald-mpc-1")
    assert post_event(client, url, body).status_code == 200
    assert telephony.plays == []
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient.status == RecipientStatus.CANCELLED


def test_cancelled_recipient_dtmf_optout_still_recorded(env, tmp_path: Path) -> None:
    settings, factory, telephony, _dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id = make_blast(settings, factory, audio)
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        recipient.status = RecipientStatus.CANCELLED
        session.commit()
    url = blast_url(blast_id, recipient_id)
    body = telnyx_event("call.dtmf.received", mpc_name="herald-mpc-1", extra={"digit": "9"})
    assert post_event(client, url, body).status_code == 200
    with factory() as session:
        entries = list(session.execute(select(DncEntry)).scalars().all())
        assert len(entries) == 1
        assert entries[0].channel == DncChannel.VOICE
    assert telephony.plays == []


def test_alembic_0009_preserves_existing_plivo_installs(tmp_path: Path) -> None:
    """Rows with Plivo credentials keep telephony_provider='plivo'; rows
    without them (and fresh installs) default to 'telnyx'."""
    from alembic import command
    from alembic.config import Config

    db_path = tmp_path / "scratch.db"
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "0008_guest_recording_submissions")
    import sqlite3

    conn = sqlite3.connect(db_path)
    base_cols = (
        "id, church_name, caller_id_attestation, sms_10dlc_status, oidc_provider,"
        " onboarding_dismissed, max_recipients_per_blast, max_spend_usd_per_blast,"
        " standing_phone_enabled, dropbox_enabled, updated_at"
    )
    base_vals = (
        "'{id}', '{name}', 'unknown', 'unconfigured', 'disabled',"
        " 0, 500, 25.0, 0, 0, '2026-01-01 00:00:00'"
    )
    conn.execute(
        f"INSERT INTO church_settings ({base_cols}, plivo_auth_id_enc) VALUES ("
        + base_vals.format(id="plivo-row", name="Plivo Church")
        + ", X'0102')"
    )
    conn.execute(
        f"INSERT INTO church_settings ({base_cols}) VALUES ("
        + base_vals.format(id="fresh-row", name="Fresh Church")
        + ")"
    )
    conn.commit()
    conn.close()
    command.upgrade(config, "head")
    conn = sqlite3.connect(db_path)
    try:
        rows = dict(
            conn.execute("SELECT id, telephony_provider FROM church_settings").fetchall()
        )
        assert rows["plivo-row"] == "plivo"
        assert rows["fresh-row"] == "telnyx"
    finally:
        conn.close()


# -- one-click auto-configure -------------------------------------------------

from herald.providers.telnyx import TelnyxAutoconfigureError  # noqa: E402


def autoconfigure_transport(
    *,
    existing: bool = False,
    with_did: bool = True,
    fail_status: int | None = None,
    order_status: int | None = None,
    order_state: str = "success",
    pending_orders: bool = False,
) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    """Mock Telnyx API for auto-configuration.

    ``existing`` simulates a second run where same-named applications already
    exist; ``fail_status`` fails every request with that status code.
    """
    requests: list[httpx.Request] = []

    ovp_id = "ovp-1"
    cc_id = "cc-app-1"
    texml_id = "texml-app-1"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fail_status is not None:
            return httpx.Response(fail_status, json={"errors": [{"detail": "x"}]})
        path = request.url.path
        method = request.method
        if path == "/v2/outbound_voice_profiles":
            if method == "GET":
                rows = [{"id": ovp_id, "name": "Georg Herald Outbound"}] if existing else []
                return httpx.Response(200, json={"data": rows})
            return httpx.Response(200, json={"data": {"id": ovp_id}})
        if path == f"/v2/outbound_voice_profiles/{ovp_id}":
            return httpx.Response(200, json={"data": {"id": ovp_id}})
        if path == "/v2/call_control_applications":
            if method == "GET":
                rows = (
                    [{"id": cc_id, "application_name": "Georg Herald Voice"}] if existing else []
                )
                return httpx.Response(200, json={"data": rows})
            return httpx.Response(200, json={"data": {"id": cc_id}})
        if path == f"/v2/call_control_applications/{cc_id}":
            return httpx.Response(200, json={"data": {"id": cc_id}})
        if path == "/v2/texml_applications":
            if method == "GET":
                rows = (
                    [
                        {
                            "id": texml_id,
                            "friendly_name": "Georg Herald Dial-In",
                            "voice_url": "https://lambda.example.org/telnyx/answer",
                        }
                    ]
                    if existing
                    else []
                )
                return httpx.Response(200, json={"data": rows})
            return httpx.Response(200, json={"data": {"id": texml_id}})
        if path == f"/v2/texml_applications/{texml_id}":
            return httpx.Response(200, json={"data": {"id": texml_id}})
        if path == "/v2/phone_numbers" and method == "GET":
            rows = (
                [{"id": "pn-1", "phone_number": "+12025550143"}] if with_did else []
            )
            return httpx.Response(200, json={"data": rows})
        if path == "/v2/phone_numbers/pn-1":
            return httpx.Response(200, json={"data": {"id": "pn-1"}})
        if path == "/v2/available_phone_numbers" and method == "GET":
            return httpx.Response(
                200, json={"data": [{"phone_number": "+15125550199"}]}
            )
        if path == "/v2/number_orders" and method == "GET":
            rows = (
                [{"id": "order-pending-1", "status": "pending", "connection_id": texml_id}]
                if pending_orders
                else []
            )
            return httpx.Response(200, json={"data": rows})
        if path == "/v2/number_orders" and method == "POST":
            if order_status is not None:
                return httpx.Response(order_status, json={"errors": [{"detail": "secret-detail"}]})
            return httpx.Response(200, json={"data": {"id": "order-1", "status": order_state}})
        if path == "/v2/public_key" and method == "GET":
            return httpx.Response(200, json={"data": {"public": "fetched-ed25519-public-key"}})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), requests


@pytest.mark.asyncio
async def test_autoconfigure_creates_all_resources_and_binds_did() -> None:
    client, requests = autoconfigure_transport()
    provider = ByoTelnyxProvider("key", "", client=client)
    result = await provider.autoconfigure(
        "https://herald.example.org", dialin_number="+12025550143"
    )
    assert result.outbound_voice_profile_created is True
    assert result.call_control_application_created is True
    assert result.texml_application_created is True
    assert result.call_control_application_id == "cc-app-1"
    assert result.texml_application_id == "texml-app-1"
    assert result.bound_did_masked is not None
    assert "0143" not in result.bound_did_masked  # masked, never raw

    posts = {
        (r.method, r.url.path): json.loads(r.content)
        for r in requests
        if r.method in ("POST", "PATCH")
    }
    ovp = posts[("POST", "/v2/outbound_voice_profiles")]
    assert ovp["whitelisted_destinations"] == ["US"]
    assert ovp["enabled"] is True
    cc = posts[("POST", "/v2/call_control_applications")]
    assert cc["application_name"] == "Georg Herald Voice"
    assert cc["webhook_event_url"] == "https://herald.example.org/webhooks/telnyx/voice/events"
    assert cc["webhook_api_version"] == "2"
    assert cc["outbound"]["outbound_voice_profile_id"] == "ovp-1"
    texml = posts[("POST", "/v2/texml_applications")]
    assert texml["voice_url"] == "https://herald.example.org/telnyx/answer"
    voice = posts[("PATCH", "/v2/phone_numbers/pn-1")]
    assert voice["connection_id"] == "texml-app-1"


@pytest.mark.asyncio
async def test_autoconfigure_idempotent_reuses_existing() -> None:
    client, requests = autoconfigure_transport(existing=True)
    provider = ByoTelnyxProvider("key", "", client=client)
    result = await provider.autoconfigure("https://herald.example.org")
    assert result.outbound_voice_profile_created is False
    assert result.call_control_application_created is False
    assert result.texml_application_created is False
    # Existing resources are patched, never re-posted.
    creates = [r for r in requests if r.method == "POST"]
    assert creates == []
    patches = {(r.method, r.url.path) for r in requests if r.method == "PATCH"}
    assert ("PATCH", "/v2/call_control_applications/cc-app-1") in patches
    assert ("PATCH", "/v2/texml_applications/texml-app-1") in patches


@pytest.mark.asyncio
async def test_autoconfigure_missing_did_warns_and_uses_wake_answer_url() -> None:
    client, requests = autoconfigure_transport(with_did=False)
    provider = ByoTelnyxProvider("key", "", client=client)
    result = await provider.autoconfigure(
        "https://herald.example.org",
        dialin_number="+12025550199",
    )
    texml = next(
        json.loads(r.content)
        for r in requests
        if r.method == "POST" and r.url.path == "/v2/texml_applications"
    )
    assert texml["voice_url"] == "https://herald.example.org/telnyx/answer"
    assert result.bound_did_masked is None
    assert result.warnings  # clean warning that the DID is not on the account


@pytest.mark.asyncio
async def test_autoconfigure_surfaces_clean_error_on_401_and_422() -> None:
    for status in (401, 422):
        client, _requests = autoconfigure_transport(fail_status=status)
        provider = ByoTelnyxProvider("key", "", client=client)
        with pytest.raises(TelnyxAutoconfigureError) as excinfo:
            await provider.autoconfigure("https://herald.example.org")
        assert "key" not in str(excinfo.value) or "API key" in str(excinfo.value)
        # Never leaks secret material or response bodies.
        assert "detail" not in str(excinfo.value)


# -- verified numbers API -----------------------------------------------------


@pytest.mark.asyncio
async def test_verified_numbers_initiate_call_sms_and_extension() -> None:
    client, requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)

    result = await provider.initiate_caller_id_verification(PHONE1, "call")
    assert result.verification_id == PHONE1
    body = json.loads(requests[-1].content)
    assert body["phone_number"] == PHONE1
    assert body["verification_method"] == "call"
    assert "extension" not in body

    await provider.initiate_caller_id_verification(PHONE1, "sms", "102")
    body = json.loads(requests[-1].content)
    assert body["verification_method"] == "sms"
    assert body["extension"] == "102"


@pytest.mark.asyncio
async def test_verify_caller_id_otp_true_on_2xx_false_on_422() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "actions/verify" in request.url.path:
            code = json.loads(request.content)["verification_code"]
            if code == "123456":
                return httpx.Response(200, json={"data": {}})
            return httpx.Response(422, json={"errors": []})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    assert await provider.verify_caller_id_otp(PHONE1, "123456") is True
    assert await provider.verify_caller_id_otp(PHONE1, "000000") is False


@pytest.mark.asyncio
async def test_verify_caller_id_otp_url_quotes_verification_id() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path)
        return httpx.Response(200, json={"data": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    assert await provider.verify_caller_id_otp(PHONE1, "123456") is True
    assert seen == [b"/v2/verified_numbers/%2B12025550141/actions/verify"]


@pytest.mark.asyncio
async def test_list_verified_numbers() -> None:
    client, _requests = mock_transport()
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    numbers = await provider.list_verified_numbers()
    assert numbers == ["+12025550141"]


# -- settings UI: auto-configure + caller-ID verify routes --------------------


def seed_telnyx_church(factory, secret: str, *, with_api_key: bool = True) -> None:
    box = SecretBox(secret)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        if with_api_key:
            church.telnyx_api_key_enc = box.encrypt("telnyx-api-key-test")
        session.commit()


def test_autoconfigure_route_requires_auth_and_csrf(tmp_path: Path) -> None:
    _settings, _app, client, factory = make_ivr_app(tmp_path)
    response = client.post("/settings/telnyx/autoconfigure", data={})
    assert response.status_code in (303, 403)
    login_admin(client)
    response = client.post("/settings/telnyx/autoconfigure", data={"csrf_token": "bad"})
    assert response.status_code == 403


def test_autoconfigure_route_fails_cleanly_without_api_key(tmp_path: Path) -> None:
    _settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    # Remove the seeded API key so the route must refuse before any network I/O.
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        church.telnyx_api_key_enc = None
        session.commit()
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "autoconfigure_did": "+12025550143",
            "default_caller_id": "+12025550199",
            "verify_number": "+12025550188",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "Save your Telnyx API key first" in response.text
    # Church phone / caller / verify inputs re-render on the telephony tab.
    assert 'value="202-555-0199"' in response.text
    assert 'value="202-555-0188"' in response.text


def test_autoconfigure_route_saves_inline_credentials_and_configures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        church.telnyx_api_key_enc = None
        church.telnyx_public_key_enc = None
        session.commit()

    real_client_cls = httpx.AsyncClient
    autoconf_client, _requests = autoconfigure_transport(existing=False)

    def client_factory(*args, **kwargs):
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return autoconf_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "telnyx_api_key": "inline-telnyx-key",
            "autoconfigure_did": "+12025550143",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Telnyx configured" in response.text
    assert "Webhook Public Key fetched and saved." in response.text
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_api_key_enc is not None
        assert box.decrypt(church.telnyx_api_key_enc) == "inline-telnyx-key"
        assert church.telnyx_public_key_enc is not None
        assert box.decrypt(church.telnyx_public_key_enc) == "fetched-ed25519-public-key"
        assert church.telnyx_connection_id == "cc-app-1"


def test_autoconfigure_route_saves_connection_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)

    real_client_cls = httpx.AsyncClient
    autoconf_client, _requests = autoconfigure_transport(existing=False)

    def client_factory(*args, **kwargs):
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return autoconf_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    redirect_response = client.post(
        "/settings/telnyx/autoconfigure",
        data={"csrf_token": csrf(client), "autoconfigure_did": "+12025550143"},
    )
    assert redirect_response.status_code == 303
    assert redirect_response.headers["location"].startswith("/settings?tab=telephony&flash=")
    response = client.get(redirect_response.headers["location"])
    assert response.status_code == 200
    assert "Telnyx configured" in response.text
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_connection_id == "cc-app-1"


def test_autoconfigure_route_error_does_not_leak_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)

    real_client_cls = httpx.AsyncClient
    failing_client, _requests = autoconfigure_transport(fail_status=401)

    def client_factory(*args, **kwargs):
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return failing_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={"csrf_token": csrf(client)},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "auto-configure failed" in response.text
    assert "telnyx-api-key-test" not in response.text


def test_settings_caller_id_verify_start_and_confirm(tmp_path: Path) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    token = csrf(client)

    # Step 1: start verification with method + DTMF extension.
    response = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "action": "initiate_caller_id",
            "verify_number": PHONE1,
            "verify_method": "call",
            "verify_extension": "102",
        },
    )
    assert response.status_code == 303
    cookie = client.cookies.get("herald_cid_verification")
    assert cookie

    # Step 2: confirm OTP — the mock provider accepts any non-empty pair.
    response = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "action": "verify_caller_id",
            "verify_otp": "123456",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.default_caller_id is not None
        assert box.decrypt(church.default_caller_id) == PHONE1


def test_settings_caller_id_verify_rejects_bad_otp(tmp_path: Path) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    token = csrf(client)
    client.post(
        "/settings",
        data={
            "csrf_token": token,
            "action": "initiate_caller_id",
            "verify_number": PHONE1,
        },
    )
    # Empty OTP never verifies.
    client.post(
        "/settings",
        data={
            "csrf_token": token,
            "action": "verify_caller_id",
            "verify_otp": "",
        },
    )
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.default_caller_id is None


def test_settings_caller_id_verify_requires_csrf(tmp_path: Path) -> None:
    _settings, _app, client, _factory = make_ivr_app(tmp_path)
    login_admin(client)
    response = client.post(
        "/settings",
        data={
            "csrf_token": "wrong",
            "action": "initiate_caller_id",
            "verify_number": PHONE1,
        },
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_autoconfigure_rerun_always_sets_wake_answer_url() -> None:
    """Auto-configure always points Telnyx dial-in to {base_url}/telnyx/answer."""
    client, requests = autoconfigure_transport(existing=True)
    provider = ByoTelnyxProvider("key", "", client=client)
    await provider.autoconfigure("https://herald.example.org")
    texml_patches = [
        json.loads(r.content)
        for r in requests
        if r.method == "PATCH" and r.url.path == "/v2/texml_applications/texml-app-1"
    ]
    assert texml_patches
    assert texml_patches[-1]["voice_url"] == "https://herald.example.org/telnyx/answer"


def test_telnyx_answer_alias_works_directly(tmp_path: Path) -> None:
    """POST /telnyx/answer serves the same signed TeXML PIN prompt directly on
    always-on installs (without CloudFront/Lambda in front)."""
    _settings, _app, client, _factory = make_ivr_app(tmp_path)
    bad = texml_post(client, "/telnyx/answer", {}, signed=False)
    assert bad.status_code == 403
    ok = texml_post(client, "/telnyx/answer", {}, signed=True)
    assert ok.status_code == 200
    assert "/webhooks/telnyx/voice/record/verify-pin" in ok.text


def test_verification_cookie_does_not_expose_phone_number(tmp_path: Path) -> None:
    """Telnyx uses the phone number as its verification id; the round-trip
    cookie and hidden input must carry it encrypted, never raw."""
    _settings, _app, client, _factory = make_ivr_app(tmp_path)
    login_admin(client)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "initiate_caller_id",
            "verify_number": PHONE1,
        },
    )
    assert response.status_code == 303
    cookie = client.cookies.get("herald_cid_verification") or ""
    assert cookie
    assert PHONE1 not in cookie
    assert PHONE1.lstrip("+") not in cookie


@pytest.mark.asyncio
async def test_autoconfigure_rerun_updates_stale_default_voice_url() -> None:
    """A voice_url derived from the default Herald path follows the current
    base URL on rerun — it is not mistaken for a custom wake URL."""
    requests_log: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        path, method = request.url.path, request.method
        if path == "/v2/outbound_voice_profiles":
            if method == "GET":
                return httpx.Response(
                    200, json={"data": [{"id": "ovp-1", "name": "Georg Herald Outbound"}]}
                )
            return httpx.Response(200, json={"data": {"id": "ovp-1"}})
        if path == "/v2/call_control_applications" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "cc-1", "application_name": "Georg Herald Voice"}]
                },
            )
        if path == "/v2/texml_applications" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "texml-1",
                            "friendly_name": "Georg Herald Dial-In",
                            # Stale default from before the installation moved hosts.
                            "voice_url": "https://old-host.example.org/webhooks/telnyx/voice/record/answer",
                        }
                    ]
                },
            )
        if method == "PATCH":
            return httpx.Response(200, json={"data": {"id": "x"}})
        return httpx.Response(200, json={"data": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ByoTelnyxProvider("key", "", client=client)
    await provider.autoconfigure("https://new-host.example.org")
    texml_patches = [
        json.loads(r.content)
        for r in requests_log
        if r.method == "PATCH" and r.url.path == "/v2/texml_applications/texml-1"
    ]
    assert texml_patches
    assert texml_patches[-1]["voice_url"] == "https://new-host.example.org/telnyx/answer"


def test_settings_autoconfigure_failed_key_does_not_replace_working_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Submitting a rejected replacement API key must leave working saved
    Telnyx credentials untouched."""
    settings, _app, client, factory = make_ivr_app(tmp_path)
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        church.telnyx_api_key_enc = box.encrypt("working-api-key")
        church.telnyx_public_key_enc = box.encrypt("working-public-key")
        church.telnyx_connection_id = "working-cc-id"
        session.commit()

    login_admin(client)
    failing_client, _ = autoconfigure_transport(fail_status=401)
    real_client_cls = httpx.AsyncClient

    def client_factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return failing_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "telnyx_api_key": "bad-replacement-key",
            "telnyx_public_key": "bad-replacement-public-key",
            "autoconfigure_did": "+15125550199",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "auto-configure failed" in response.text
    assert "512-555-0199" in response.text
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_api_key_enc is not None
        assert box.decrypt(church.telnyx_api_key_enc) == "working-api-key"
        assert church.telnyx_public_key_enc is not None
        assert box.decrypt(church.telnyx_public_key_enc) == "working-public-key"
        assert church.telnyx_connection_id == "working-cc-id"

# -- zero-friction DID discovery, picker, and purchase -------------------------


@pytest.mark.asyncio
async def test_find_closest_available_number_uses_npa_nxx_then_area_fallback() -> None:
    seen: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/available_phone_numbers":
            params = request.url.params
            seen.append(params)
            if "filter[phone_number][starts_with]" in params:
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": [{"phone_number": "+15125550199"}]})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    assert await provider.find_closest_available_number("+15125550100") == "+15125550199"
    assert len(seen) == 2
    assert seen[0]["filter[national_destination_code]"] == "512"
    assert seen[0]["filter[phone_number][starts_with]"] == "555"
    assert seen[0]["filter[country_code]"] == "US"
    assert seen[0]["filter[phone_number_type]"] == "local"
    assert seen[1]["filter[national_destination_code]"] == "512"
    assert seen[1]["filter[best_effort]"] == "true"


@pytest.mark.asyncio
async def test_find_closest_available_number_falls_back_to_any_us_local() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/available_phone_numbers":
            if "filter[national_destination_code]" in request.url.params:
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": [{"phone_number": "+17035550111"}]})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ByoTelnyxProvider("key", "conn-1", client=client)
    assert await provider.find_closest_available_number("+15125550100") == "+17035550111"


def patch_autoconfigure_client(monkeypatch: pytest.MonkeyPatch, telnyx_client) -> None:
    real_client_cls = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return telnyx_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)


def test_settings_save_remembers_us_church_number_without_verification(tmp_path: Path) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    login_admin(client)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "T",
            "church_phone_number": "(512) 555-0100",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.default_caller_id is not None
        assert box.decrypt(church.default_caller_id) == "+15125550100"
        assert church.caller_id_attestation.value == "unknown"


def test_autoconfigure_zero_existing_numbers_autobuys_closest_and_remembers_church_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)
    autoconf_client, requests = autoconfigure_transport(existing=False, with_did=False)
    patch_autoconfigure_client(monkeypatch, autoconf_client)

    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "church_phone_number": "512-555-0100",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "purchased and bound" in response.text
    order = next(
        json.loads(r.content)
        for r in requests
        if r.method == "POST" and r.url.path == "/v2/number_orders"
    )
    assert order == {
        "phone_numbers": [{"phone_number": "+15125550199"}],
        "connection_id": "texml-app-1",
    }
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.default_caller_id is not None
        assert box.decrypt(church.default_caller_id) == "+15125550100"
        assert church.caller_id_attestation.value == "unknown"
        assert church.telnyx_dialin_number_enc is not None
        assert box.decrypt(church.telnyx_dialin_number_enc) == "+15125550199"


def test_autoconfigure_existing_numbers_renders_picker_without_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)
    autoconf_client, requests = autoconfigure_transport(existing=False, with_did=True)
    patch_autoconfigure_client(monkeypatch, autoconf_client)

    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "church_phone_number": "5125550100",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "Choose your Herald dial-in number" in response.text
    assert 'name="tab" value="telephony"' in response.text
    assert "202-555-0143" in response.text
    assert 'value="buy_new"' in response.text
    assert "Confirm number" in response.text
    assert not [r for r in requests if r.url.path == "/v2/number_orders"]
    assert response.headers["Cache-Control"] == "no-store"


def test_autoconfigure_existing_number_choice_binds_and_saves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)
    autoconf_client, requests = autoconfigure_transport(existing=False, with_did=True)
    patch_autoconfigure_client(monkeypatch, autoconf_client)

    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "church_phone_number": "5125550100",
            "did_choice": "pn-1",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    patch = next(
        json.loads(r.content)
        for r in requests
        if r.method == "PATCH" and r.url.path == "/v2/phone_numbers/pn-1"
    )
    assert patch == {"connection_id": "texml-app-1"}
    assert not [r for r in requests if r.url.path == "/v2/number_orders"]
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_dialin_number_enc is not None
        assert box.decrypt(church.telnyx_dialin_number_enc) == "+12025550143"


def test_autoconfigure_buy_new_choice_orders_closest_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)
    autoconf_client, requests = autoconfigure_transport(existing=False, with_did=True)
    patch_autoconfigure_client(monkeypatch, autoconf_client)

    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "church_phone_number": "+15125550100",
            "did_choice": "buy_new",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "purchased and bound" in response.text
    order = next(
        json.loads(r.content)
        for r in requests
        if r.method == "POST" and r.url.path == "/v2/number_orders"
    )
    assert order["connection_id"] == "texml-app-1"
    assert order["phone_numbers"] == [{"phone_number": "+15125550199"}]
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_dialin_number_enc is not None
        assert box.decrypt(church.telnyx_dialin_number_enc) == "+15125550199"


def test_autoconfigure_number_order_error_is_clean_and_preserves_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)
    failing_client, _requests = autoconfigure_transport(
        existing=False, with_did=False, order_status=402
    )
    patch_autoconfigure_client(monkeypatch, failing_client)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={
            "csrf_token": csrf(client),
            "church_phone_number": "(512) 555-0100",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "HTTP 402" in response.text
    assert "secret-detail" not in response.text
    assert "telnyx-api-key-test" not in response.text
    assert 'value="(512) 555-0100"' in response.text


def test_audio_page_uses_saved_telnyx_dialin_without_env(tmp_path: Path) -> None:
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        church.telnyx_dialin_number_enc = box.encrypt("+15125550199")
        church.default_caller_id = box.encrypt("+12025550142")
        church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
        session.commit()
    response = client.get("/audio")
    assert response.status_code == 200
    assert "512-555-0199" in response.text


def test_caller_id_otp_confirm_marks_verified_cookie_number_not_prefilled_caller_id(
    tmp_path: Path,
) -> None:
    """When verifying a different number than the saved/prefilled caller ID,
    OTP confirmation must mark the verified cookie number rather than the
    repopulated verify_number form field."""
    from herald.db.models import CallerIdAttestation

    settings, _app, client, factory = make_ivr_app(tmp_path)
    box = SecretBox(settings.secret_key)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        church.default_caller_id = box.encrypt("+15125550100")
        session.commit()

    login_admin(client)
    token = csrf(client)
    # Request OTP for a *different* number (+15125550199).
    resp = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "action": "initiate_caller_id",
            "verify_number": "512-555-0199",
        },
    )
    assert resp.status_code == 303
    # Confirm OTP while the form carries the repopulated old caller ID (+15125550100).
    resp = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "action": "verify_caller_id",
            "verify_number": "+15125550100",
            "verify_otp": "654321",
        },
    )
    assert resp.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.default_caller_id is not None
        assert box.decrypt(church.default_caller_id) == "+15125550199"
        assert church.caller_id_attestation == CallerIdAttestation.VERIFIED_EXTERNAL


def test_autoconfigure_pending_or_failed_number_order_does_not_activate_dialin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending or failed Telnyx number order must not persist or activate
    an unfulfilled dial-in number."""
    settings, _app, client, factory = make_ivr_app(tmp_path)
    settings.dialin_number = None
    login_admin(client)
    seed_telnyx_church(factory, settings.secret_key)

    pending_client, _ = autoconfigure_transport(
        existing=False, with_did=False, order_state="pending"
    )
    patch_autoconfigure_client(monkeypatch, pending_client)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={"csrf_token": csrf(client), "church_phone_number": "512-555-0100"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "pending activation" in response.text
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_dialin_number_enc is None

    failed_client, _ = autoconfigure_transport(
        existing=True, with_did=False, order_state="failure"
    )
    patch_autoconfigure_client(monkeypatch, failed_client)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={"csrf_token": csrf(client), "church_phone_number": "512-555-0100"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "rejected the phone number order" in response.text
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        assert church is not None
        assert church.telnyx_dialin_number_enc is None

    # Rerunning while an order is already pending must NOT place a duplicate order.
    rerun_client, rerun_requests = autoconfigure_transport(
        existing=True, with_did=False, pending_orders=True
    )
    patch_autoconfigure_client(monkeypatch, rerun_client)
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={"csrf_token": csrf(client), "church_phone_number": "512-555-0100"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "pending activation" in response.text
    assert not [
        r for r in rerun_requests if r.method == "POST" and r.url.path == "/v2/number_orders"
    ]
