"""Audio ingestion pipeline: validation, loudness-normalized transcode, storage."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Protocol

from sqlalchemy.orm import Session

from herald.config import HeraldSettings
from herald.db.models import AudioAsset, AudioSource
from herald.security.crypto import sign_media_token

DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MB

# Silence trimming runs BEFORE loudnorm so leading/trailing silence cannot
# skew loudness measurement. The areverse round-trip trims trailing silence
# the same way as leading; start_silence=0.2 keeps 0.2 s of padding so the
# first/last syllables are never clipped, and pauses mid-speech survive
# because only start_periods=1 (the very first non-silence) is trimmed.
# `aformat` first forces 16 kHz mono before the silenceremove/areverse chain:
# areverse buffers the whole stream in memory, so without this a multi-minute
# stereo upload (which can fit under 20 MB compressed) would buffer at the
# source sample rate and could exhaust host RAM.
SILENCE_TRIM = (
    "aformat=sample_rates=16000:channel_layouts=mono,"
    "silenceremove=start_periods=1:start_duration=0:start_threshold=-40dB:start_silence=0.2"
    ",areverse,"
    "silenceremove=start_periods=1:start_duration=0:start_threshold=-40dB:start_silence=0.2"
    ",areverse"
)
FFMPEG_ARGS = ("-ac", "1", "-ar", "16000", "-b:a", "64k", "-af", f"{SILENCE_TRIM},loudnorm")


class AudioValidationError(ValueError):
    """Raised when an uploaded audio file fails validation or transcoding."""


class CommandRunner(Protocol):
    """Injectable process runner so tests never need real audio fixtures."""

    def run(self, cmd: list[str]) -> tuple[int, str]:
        """Run a command, returning (exit_code, combined stdout)."""


class SubprocessRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return result.returncode, result.stdout + result.stderr


class AudioService:
    """Validates, transcodes, and stores audio assets for blast playback."""

    def __init__(
        self,
        settings: HeraldSettings,
        runner: CommandRunner | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self._settings = settings
        self._runner = runner or SubprocessRunner()
        self.max_bytes = max_bytes

    def validate(self, filename: str, content: bytes) -> None:
        # Any ffmpeg-decodable container is accepted; ffmpeg detects the format
        # from magic bytes, not the filename extension. Undecodable content is
        # rejected at transcode/probe time instead.
        if not filename.strip():
            raise AudioValidationError("audio file must have a name")
        if not content:
            raise AudioValidationError("audio file is empty")
        if len(content) > self.max_bytes:
            raise AudioValidationError(
                f"audio file exceeds maximum size of {self.max_bytes // (1024 * 1024)} MB"
            )

    def probe_duration(self, path: Path) -> float | None:
        code, output = self._runner.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-protocol_whitelist",
                "file",
                str(path),
            ]
        )
        if code != 0:
            return None
        try:
            data = json.loads(output)
            return float(data["format"]["duration"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None

    def transcode(self, source: Path, dest: Path) -> None:
        # `-protocol_whitelist file` before `-i` blocks network access and
        # playlist/concat indirection (e.g. m3u8 fetching remote segments);
        # `-vn -sn -dn` keeps only the audio stream.
        code, output = self._runner.run(
            [
                "ffmpeg",
                "-y",
                "-protocol_whitelist",
                "file",
                "-i",
                str(source),
                "-vn",
                "-sn",
                "-dn",
                *FFMPEG_ARGS,
                str(dest),
            ]
        )
        if code != 0:
            raise AudioValidationError(
                "Could not decode audio from that file — upload any standard "
                "audio or video recording."
            )
        if not dest.exists() or dest.stat().st_size == 0:
            raise AudioValidationError("file does not contain decodable audio")

    def check_decodable(self, dest: Path) -> float | None:
        """Probe a transcoded file, rejecting missing/zero-duration output.

        An unprobeable file (``None``) means ffmpeg produced no playable
        audio stream — e.g. an all-silence recording trimmed to nothing.
        """
        duration = self.probe_duration(dest)
        if duration is None or duration <= 0:
            raise AudioValidationError("file does not contain decodable audio")
        return duration

    def save(
        self,
        session: Session,
        filename: str,
        content: bytes,
        source: AudioSource,
        title: str | None = None,
        created_by_id: str | None = None,
    ) -> AudioAsset:
        """Validate, normalize to 16 kHz mono MP3, store, and persist an asset row."""
        self.validate(filename, content)
        asset = AudioAsset(
            title=title or Path(filename).stem,
            original_filename=filename,
            file_path="",
            source=source,
            created_by_id=created_by_id,
        )
        session.add(asset)
        session.flush()

        audio_dir = self._settings.data_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        staging = audio_dir / f"{asset.id}.orig"
        final = audio_dir / f"{asset.id}.mp3"
        try:
            staging.write_bytes(content)
            self.transcode(staging, final)
            asset.duration_seconds = self.check_decodable(final)
        except Exception:
            final.unlink(missing_ok=True)
            raise
        finally:
            staging.unlink(missing_ok=True)
        asset.file_path = str(final)
        session.flush()
        return asset


def build_signed_media_url(
    asset_id: str,
    settings: HeraldSettings,
    ttl_seconds: int = 900,
) -> str:
    """Short-lived signed playback URL for the media endpoint."""
    token = sign_media_token(asset_id, settings.secret_key, ttl_seconds)
    return f"{settings.base_url}/media/{asset_id}?token={token}"
