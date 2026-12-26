from pathlib import Path

import pytest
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
    DncChannel,
    RecipientStatus,
)
from herald.db.session import create_database_engine, create_session_factory
from herald.dnc.service import DncService
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import sign_media_token
from herald.web.webhooks import create_webhooks_router

PHONE1 = "+1" + "202" + "555" + "0141"
PHONE2 = "+1" + "202" + "555" + "0143"
CALLER = "+1" + "202" + "555" + "0142"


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
        secret_key="test-secret",
        base_url="https://herald.test",
        default_cps=1000.0,
        sms_enabled=True,
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    telephony = TrackingTelephony()
    dnc = DncService(settings.secret_key)
    router = create_webhooks_router(
        session_factory=factory,
        settings=settings,
        telephony=telephony,
        dnc_service=dnc,
        plivo_auth_token="token",
    )
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    yield settings, factory, telephony, dnc, client
    engine.dispose()


def make_voice_blast(settings, factory, tmp_audio: Path):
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
        recipient.mpc_name = "mpc-test-1"
        recipient.provider_call_uuid = "call-uuid-1"
        recipient.status = RecipientStatus.DIALING
        session.commit()
        return blast.id, recipient.id, asset.id


def post_signed(client: TestClient, url: str, data: dict[str, str]):
    return client.post(url, data=data, headers={"X-Plivo-Signature-V3": "valid"})


def test_media_valid_token(env, tmp_path: Path) -> None:
    settings, factory, *_rest, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"mp3-bytes")
    with factory() as session:
        asset = AudioAsset(
            title="t",
            original_filename="t.mp3",
            file_path=str(audio),
            duration_seconds=1.0,
            source=AudioSource.UPLOAD,
        )
        session.add(asset)
        session.commit()
        asset_id = asset.id

    token = sign_media_token(asset_id, settings.secret_key, 900)
    response = client.get(f"/media/{asset_id}?token={token}")
    assert response.status_code == 200
    assert response.content == b"mp3-bytes"
    assert response.headers["content-type"].startswith("audio/mpeg")


def test_media_expired_and_tampered_token(env, tmp_path: Path) -> None:
    settings, factory, *_rest, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"mp3-bytes")
    with factory() as session:
        asset = AudioAsset(
            title="t",
            original_filename="t.mp3",
            file_path=str(audio),
            duration_seconds=1.0,
            source=AudioSource.UPLOAD,
        )
        session.add(asset)
        session.commit()
        asset_id = asset.id

    response = client.get(f"/media/{asset_id}?token=bad.token")
    assert response.status_code == 403
    # expired (expires_at = 1)
    token = sign_media_token(asset_id, settings.secret_key, -100000)
    assert client.get(f"/media/{asset_id}?token={token}").status_code == 403
    # valid token for wrong asset
    token_other = sign_media_token("other", settings.secret_key, 900)
    assert client.get(f"/media/{asset_id}?token={token_other}").status_code == 403
    # valid token but missing asset
    token_missing = sign_media_token("missing", settings.secret_key, 900)
    assert client.get(f"/media/missing?token={token_missing}").status_code == 404


def test_mpc_webhook_rejects_bad_signature(env, tmp_path: Path) -> None:
    settings, factory, *_rest, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id, _ = make_voice_blast(settings, factory, audio)
    response = client.post(
        f"/webhooks/plivo/mpc/{blast_id}/{recipient_id}",
        data={"Event": "ParticipantJoin"},
        headers={"X-Plivo-Signature-V3": "wrong"},
    )
    assert response.status_code == 403


def test_mpc_join_plays_audio_and_marks_answered(env, tmp_path: Path) -> None:
    settings, factory, telephony, _dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id, asset_id = make_voice_blast(settings, factory, audio)

    response = post_signed(
        client,
        f"/webhooks/plivo/mpc/{blast_id}/{recipient_id}",
        {"Event": "ParticipantJoin", "EventTime": "1000"},
    )
    assert response.status_code == 200
    assert len(telephony.plays) == 1
    mpc_name, call_uuid, url = telephony.plays[0]
    assert mpc_name == "mpc-test-1"
    assert call_uuid == "call-uuid-1"
    assert f"/media/{asset_id}?token=" in url

    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient is not None
        assert recipient.status == RecipientStatus.ANSWERED


def test_mpc_voicemail_restart_flow(env, tmp_path: Path) -> None:
    settings, factory, telephony, _dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id, _asset_id = make_voice_blast(settings, factory, audio)
    url = f"/webhooks/plivo/mpc/{blast_id}/{recipient_id}"

    post_signed(client, url, {"Event": "ParticipantJoin", "EventTime": "1000"})
    # voicemail beep: speak start/stop within restart window
    post_signed(client, url, {"Event": "ParticipantSpeakStart", "EventTime": "1005"})
    response = post_signed(
        client, url, {"Event": "ParticipantSpeakStop", "EventTime": "1010"}
    )
    assert response.status_code == 200
    # restart: stop then play again
    assert telephony.stops == [("mpc-test-1", "call-uuid-1")]
    assert len(telephony.plays) == 2

    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient is not None
        assert recipient.restart_count == 1
        assert recipient.status == RecipientStatus.VOICEMAIL_RESTARTED


def test_mpc_dtmf9_opt_out(env, tmp_path: Path) -> None:
    settings, factory, telephony, dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id, _asset_id = make_voice_blast(settings, factory, audio)
    url = f"/webhooks/plivo/mpc/{blast_id}/{recipient_id}"

    post_signed(client, url, {"Event": "ParticipantJoin", "EventTime": "1000"})
    response = post_signed(
        client, url, {"Event": "ParticipantDigitInput", "Digits": "9", "EventTime": "1002"}
    )
    assert response.status_code == 200
    assert "mpc-test-1" in telephony.ended

    with factory() as session:
        entries = dnc.list_entries(session)
        assert len(entries) == 1
        assert entries[0].channel == DncChannel.VOICE
        assert entries[0].source.value == "dtmf"


def test_mpc_teardown_marks_completed(env, tmp_path: Path) -> None:
    settings, factory, telephony, _dnc, client = env
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    blast_id, recipient_id, _asset_id = make_voice_blast(settings, factory, audio)
    url = f"/webhooks/plivo/mpc/{blast_id}/{recipient_id}"

    post_signed(client, url, {"Event": "ParticipantJoin", "EventTime": "1000"})
    response = post_signed(
        client,
        url,
        {"Event": "ParticipantExit", "EventTime": "1050", "TotalCost": "0.0115"},
    )
    assert response.status_code == 200
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient is not None
        assert recipient.status == RecipientStatus.COMPLETED
        assert recipient.billed_amount_usd == pytest.approx(0.0115)


def make_sms_blast(settings, factory):
    orch = BlastOrchestrator(settings)
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.SMS,
            [
                RecipientCandidate(
                    display_name="T", phone_raw=PHONE1, phone_type="mobile", source="t"
                )
            ],
            CALLER,
            sms_body="Hello",
        )
        recipient = session.execute(
            select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
        ).scalar_one()
        session.commit()
        return blast.id, recipient.id


def test_sms_status_callback(env) -> None:
    settings, factory, _telephony, _dnc, client = env
    blast_id, recipient_id = make_sms_blast(settings, factory)

    response = post_signed(
        client,
        f"/webhooks/plivo/sms/status/{blast_id}/{recipient_id}",
        {"Status": "delivered", "MessageUUID": "msg-1", "TotalCost": "0.0117"},
    )
    assert response.status_code == 200
    with factory() as session:
        recipient = session.get(BlastRecipient, recipient_id)
        assert recipient is not None
        assert recipient.status == RecipientStatus.DELIVERED
        assert recipient.billed_amount_usd == pytest.approx(0.0117)
        assert recipient.provider_message_uuid == "msg-1"

    # bad signature rejected
    response = client.post(
        f"/webhooks/plivo/sms/status/{blast_id}/{recipient_id}",
        data={"Status": "failed"},
        headers={"X-Plivo-Signature-V3": "nope"},
    )
    assert response.status_code == 403


def test_sms_status_error_200_mirrors_dnc(env) -> None:
    settings, factory, _telephony, dnc, client = env
    blast_id, recipient_id = make_sms_blast(settings, factory)

    response = post_signed(
        client,
        f"/webhooks/plivo/sms/status/{blast_id}/{recipient_id}",
        {"Status": "failed", "ErrorCode": "200", "MessageUUID": "msg-dnd"},
    )
    assert response.status_code == 200
    with factory() as session:
        entries = dnc.list_entries(session)
        assert len(entries) == 1
        assert entries[0].channel == DncChannel.SMS
        assert entries[0].source.value == "sms_stop"
        assert entries[0].reason == "Plivo DND block (error_code 200)"


def test_inbound_stop_mirrors_dnc(env) -> None:
    settings, factory, _telephony, dnc, client = env
    response = post_signed(
        client,
        "/webhooks/plivo/sms/inbound",
        {"From": PHONE1, "Text": "STOP"},
    )
    assert response.status_code == 200
    with factory() as session:
        entries = dnc.list_entries(session)
        assert len(entries) == 1
        assert entries[0].channel == DncChannel.SMS
        assert entries[0].source.value == "sms_stop"


def test_inbound_unstop_removes_dnc(env) -> None:
    settings, factory, _telephony, dnc, client = env
    with factory() as session:
        from herald.db.models import DncSource

        dnc.add_opt_out(session, PHONE1, DncChannel.SMS, DncSource.SMS_STOP)
        session.commit()
    response = post_signed(
        client,
        "/webhooks/plivo/sms/inbound",
        {"From": PHONE1, "Text": "UNSTOP"},
    )
    assert response.status_code == 200
    with factory() as session:
        assert dnc.list_entries(session, active_only=True) == []


def test_inbound_other_text_no_dnc(env) -> None:
    settings, factory, _telephony, dnc, client = env
    response = post_signed(
        client,
        "/webhooks/plivo/sms/inbound",
        {"From": PHONE1, "Text": "What time is the service?"},
    )
    assert response.status_code == 200
    with factory() as session:
        assert dnc.list_entries(session) == []


def test_inbound_bad_signature(env) -> None:
    *_, client = env
    response = client.post(
        "/webhooks/plivo/sms/inbound",
        data={"From": PHONE1, "Text": "STOP"},
        headers={"X-Plivo-Signature-V3": "wrong"},
    )
    assert response.status_code == 403


def test_webhooks_reject_all_when_auth_token_empty(tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient as TC

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/t2.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    telephony = TrackingTelephony()
    dnc = DncService(settings.secret_key)
    router = create_webhooks_router(
        session_factory=factory,
        settings=settings,
        telephony=telephony,
        dnc_service=dnc,
        plivo_auth_token="",  # unconfigured: must never trust webhooks
    )
    app = FastAPI()
    app.include_router(router)
    client = TC(app)
    response = client.post(
        "/webhooks/plivo/sms/inbound",
        data={"From": PHONE1, "Text": "STOP"},
        headers={"X-Plivo-Signature-V3": "valid"},
    )
    assert response.status_code == 403
    engine.dispose()
