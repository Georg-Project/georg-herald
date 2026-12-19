import json
from pathlib import Path

import pytest

from herald.audio.service import (
    AudioService,
    AudioValidationError,
    build_signed_media_url,
)
from herald.config import HeraldSettings
from herald.db.models import AudioAsset, AudioSource
from herald.db.session import create_database_engine, create_session_factory
from herald.security.crypto import sign_media_token


class FakeRunner:
    """Mock ffmpeg/ffprobe runner: transcode copies input, probe returns 42.5s."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, cmd: list[str]) -> tuple[int, str]:
        self.commands.append(cmd)
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "42.5"}})
        if cmd[0] == "ffmpeg":
            dest = Path(cmd[-1])
            dest.write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


@pytest.fixture()
def session_and_settings(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
    )
    engine = create_database_engine(settings)
    factory = create_session_factory(engine)
    with factory() as session:
        from herald.db.models import Base

        Base.metadata.create_all(engine)
        yield session, settings
    engine.dispose()


def test_validation_rejects_bad_extension(session_and_settings) -> None:
    session, settings = session_and_settings
    service = AudioService(settings, runner=FakeRunner())
    with pytest.raises(AudioValidationError):
        service.save(session, "notes.txt", b"x", AudioSource.UPLOAD)
    with pytest.raises(AudioValidationError):
        service.save(session, "audio.mp3", b"", AudioSource.UPLOAD)


def test_validation_enforces_max_size(session_and_settings) -> None:
    session, settings = session_and_settings
    service = AudioService(settings, runner=FakeRunner(), max_bytes=10)
    with pytest.raises(AudioValidationError):
        service.save(session, "audio.mp3", b"x" * 11, AudioSource.UPLOAD)


def test_validation_accepts_browser_recording_blobs(session_and_settings) -> None:
    session, settings = session_and_settings
    service = AudioService(settings, runner=FakeRunner())
    asset = service.save(session, "blob.webm", b"fake-webm", AudioSource.RECORDING)
    assert asset.source == AudioSource.RECORDING


def test_transcode_and_duration_persisted(session_and_settings) -> None:
    session, settings = session_and_settings
    runner = FakeRunner()
    service = AudioService(settings, runner=runner)
    asset = service.save(session, "greeting.wav", b"fake-wav", AudioSource.UPLOAD)
    session.commit()

    ffmpeg_cmd = next(c for c in runner.commands if c[0] == "ffmpeg")
    assert "-ac" in ffmpeg_cmd and "1" in ffmpeg_cmd
    assert "-ar" in ffmpeg_cmd and "16000" in ffmpeg_cmd
    assert "loudnorm" in ffmpeg_cmd

    stored = session.get(AudioAsset, asset.id)
    assert stored is not None
    assert stored.duration_seconds == pytest.approx(42.5)
    assert stored.file_path.endswith(".mp3")
    assert Path(stored.file_path).read_bytes() == b"normalized-mp3-bytes"
    assert str(settings.data_dir) in stored.file_path


def test_transcode_failure_raises(session_and_settings) -> None:
    class FailingRunner:
        def run(self, cmd: list[str]) -> tuple[int, str]:
            return (1, "") if cmd[0] == "ffmpeg" else (0, "{}")

    session, settings = session_and_settings
    service = AudioService(settings, runner=FailingRunner())
    with pytest.raises(AudioValidationError):
        service.save(session, "greeting.wav", b"fake", AudioSource.UPLOAD)


def test_signed_media_url_roundtrip(session_and_settings) -> None:
    _, settings = session_and_settings
    url = build_signed_media_url("asset-123", settings, ttl_seconds=900)
    assert url.startswith("https://herald.test/media/asset-123?token=")
    token = url.split("token=")[1]

    from herald.security.crypto import verify_media_token

    assert verify_media_token("asset-123", token, settings.secret_key)
    assert not verify_media_token("asset-123", token, settings.secret_key, now=9999999999)
    assert not verify_media_token("other-asset", token, settings.secret_key)
    # tampered token
    expires, sig = token.split(".", 1)
    tampered = f"{expires}.{sig[:-2]}xx"
    assert not verify_media_token("asset-123", tampered, settings.secret_key)


def test_sign_media_token_default_ttl() -> None:
    token = sign_media_token("a", "secret", 300)
    assert "." in token
