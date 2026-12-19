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

ALLOWED_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".webm"}
DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MB

FFMPEG_ARGS = ("-ac", "1", "-ar", "16000", "-b:a", "64k", "-af", "loudnorm")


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
        suffix = Path(filename).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise AudioValidationError(
                f"unsupported audio extension '{suffix or '(none)'}'; "
                f"allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
            )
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
        code, output = self._runner.run(
            ["ffmpeg", "-y", "-i", str(source), *FFMPEG_ARGS, str(dest)]
        )
        if code != 0:
            raise AudioValidationError("ffmpeg transcoding failed")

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
            asset.duration_seconds = self.probe_duration(final)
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
