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


def test_validation_accepts_any_extension(session_and_settings) -> None:
    session, settings = session_and_settings
    service = AudioService(settings, runner=FakeRunner())
    for name in ("notes.aac", "song.flac", "memo.amr", "clip.mp4", "noextension"):
        asset = service.save(session, name, b"x", AudioSource.UPLOAD)
        assert asset.id


def test_validation_rejects_empty_and_blank_filename(session_and_settings) -> None:
    session, settings = session_and_settings
    service = AudioService(settings, runner=FakeRunner())
    with pytest.raises(AudioValidationError):
        service.save(session, "audio.mp3", b"", AudioSource.UPLOAD)
    with pytest.raises(AudioValidationError):
        service.save(session, "   ", b"x", AudioSource.UPLOAD)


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
    service.save(session, "greeting.wav", b"fake-wav", AudioSource.UPLOAD)
    session.commit()

    ffmpeg_cmd = next(c for c in runner.commands if c[0] == "ffmpeg")
    assert "-ac" in ffmpeg_cmd and "1" in ffmpeg_cmd
    assert "-ar" in ffmpeg_cmd and "16000" in ffmpeg_cmd
    assert any("loudnorm" in arg for arg in ffmpeg_cmd)


def test_ffmpeg_hardening_flags(session_and_settings) -> None:
    session, settings = session_and_settings
    runner = FakeRunner()
    service = AudioService(settings, runner=runner)
    asset = service.save(session, "greeting.wav", b"fake-wav", AudioSource.UPLOAD)

    ffmpeg_cmd = next(c for c in runner.commands if c[0] == "ffmpeg")
    # protocol whitelist must appear before -i
    assert ffmpeg_cmd.index("-protocol_whitelist") < ffmpeg_cmd.index("-i")
    assert ffmpeg_cmd[ffmpeg_cmd.index("-protocol_whitelist") + 1] == "file"
    assert "-vn" in ffmpeg_cmd and "-sn" in ffmpeg_cmd and "-dn" in ffmpeg_cmd

    ffprobe_cmd = next(c for c in runner.commands if c[0] == "ffprobe")
    assert "-protocol_whitelist" in ffprobe_cmd
    assert ffprobe_cmd[ffprobe_cmd.index("-protocol_whitelist") + 1] == "file"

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


def test_zero_duration_output_rejected_and_cleaned_up(session_and_settings) -> None:
    class ZeroDurationRunner:
        def run(self, cmd: list[str]) -> tuple[int, str]:
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"empty-audio")
                return 0, ""
            return 0, json.dumps({"format": {"duration": "0"}})

    session, settings = session_and_settings
    service = AudioService(settings, runner=ZeroDurationRunner())
    with pytest.raises(AudioValidationError, match="decodable audio"):
        service.save(session, "bad.mp3", b"fake", AudioSource.UPLOAD)
    audio_dir = settings.data_dir / "audio"
    leftovers = [p for p in audio_dir.iterdir() if p.suffix in {".mp3", ".orig"}]
    assert leftovers == []


def test_zero_duration_guest_submission_rejected(session_and_settings, tmp_path) -> None:
    from herald.audio.guest import GuestRecordingService

    class ZeroDurationRunner:
        def run(self, cmd: list[str]) -> tuple[int, str]:
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"empty-audio")
                return 0, ""
            return 0, json.dumps({"format": {"duration": "0.0"}})

    session, settings = session_and_settings
    audio = AudioService(settings, runner=ZeroDurationRunner())
    guest = GuestRecordingService(settings, audio)
    with pytest.raises(AudioValidationError):
        guest.create_submission(
            session,
            filename="bad.mp4",
            content=b"fake",
            title="t",
            source_channel="dropbox",
        )
    inbox = settings.data_dir / "audio" / "inbox"
    assert not any(inbox.iterdir())


def test_real_ffmpeg_transcodes_flac(session_and_settings, tmp_path) -> None:
    import shutil

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg not installed")
    import subprocess

    src = tmp_path / "tone.flac"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            str(src),
        ],
        check=True,
        capture_output=True,
    )
    session, settings = session_and_settings
    service = AudioService(settings)  # real SubprocessRunner
    asset = service.save(
        session, "tone.flac", src.read_bytes(), AudioSource.UPLOAD
    )
    assert asset.duration_seconds == pytest.approx(1.0, abs=0.3)
    assert Path(asset.file_path).stat().st_size > 0


def test_real_ffmpeg_rejects_m3u8_playlist(session_and_settings, tmp_path) -> None:
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    playlist = tmp_path / "evil.m3u8"
    playlist.write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nhttp://127.0.0.1/seg.ts\n#EXT-X-ENDLIST\n"
    )
    session, settings = session_and_settings
    service = AudioService(settings)
    with pytest.raises(AudioValidationError):
        service.save(session, "evil.m3u8", playlist.read_bytes(), AudioSource.UPLOAD)


def test_real_ffmpeg_rejects_plaintext(session_and_settings) -> None:
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    session, settings = session_and_settings
    service = AudioService(settings)
    with pytest.raises(AudioValidationError):
        service.save(session, "notes.txt", b"just plain text, no audio", AudioSource.UPLOAD)


def test_real_ffmpeg_trims_leading_and_trailing_silence(
    session_and_settings, tmp_path
) -> None:
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    src = tmp_path / "padded.wav"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "aevalsrc=0:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-f", "lavfi", "-i", "aevalsrc=0:d=2",
            "-filter_complex", "concat=n=3:v=0:a=1",
            str(src),
        ],
        check=True,
        capture_output=True,
    )
    session, settings = session_and_settings
    service = AudioService(settings)
    asset = service.save(session, "padded.wav", src.read_bytes(), AudioSource.UPLOAD)
    # 1 s of tone plus ~0.2 s padding on each side; the 2 s silence blocks are gone.
    assert asset.duration_seconds == pytest.approx(1.4, abs=0.35)


def test_real_ffmpeg_rejects_all_silence(session_and_settings, tmp_path) -> None:
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    src = tmp_path / "silence.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "aevalsrc=0:d=2", str(src)],
        check=True,
        capture_output=True,
    )
    session, settings = session_and_settings
    service = AudioService(settings)
    with pytest.raises(AudioValidationError):
        service.save(session, "silence.wav", src.read_bytes(), AudioSource.UPLOAD)
    audio_dir = settings.data_dir / "audio"
    assert not [p for p in audio_dir.iterdir() if p.suffix in {".mp3", ".orig"}]


def test_silence_trim_filter_order(session_and_settings) -> None:
    session, settings = session_and_settings
    runner = FakeRunner()
    service = AudioService(settings, runner=runner)
    service.save(session, "greeting.wav", b"fake-wav", AudioSource.UPLOAD)
    ffmpeg_cmd = next(c for c in runner.commands if c[0] == "ffmpeg")
    af = ffmpeg_cmd[ffmpeg_cmd.index("-af") + 1]
    # loudnorm must run after silence trimming so silence cannot skew measurement
    assert af.index("silenceremove") < af.index("loudnorm")
    assert af.count("silenceremove") == 2
    assert af.count("areverse") == 2
    assert "start_threshold=-40dB" in af
    assert "start_silence=0.2" in af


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
