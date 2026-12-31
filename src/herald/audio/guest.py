"""Guest and standing recording submissions (ADR 0005).

Privacy invariants: plaintext standing codes, drop-box tokens, request tokens,
and phone PINs are never persisted or logged. Only domain-separated HMAC-SHA256
hashes keyed by ``HERALD_SECRET_KEY`` are stored in the database.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from herald.audio.service import AudioService
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    AudioSource,
    ChurchSettings,
    RecordingRequest,
    RecordingRequestStatus,
    RecordingSubmission,
    RecordingSubmissionStatus,
    utc_now,
)

INBOX_MEDIA_TOKEN_TTL_SECONDS = 900


class GuestSubmissionError(ValueError):
    """Base class for guest submission validation failures."""


class InboxCapacityError(GuestSubmissionError):
    """Raised when the pending inbox is full."""


class InboxRateLimitError(GuestSubmissionError):
    """Raised when the durable hourly submission cap is reached."""


class GuestRequestInactiveError(GuestSubmissionError):
    """Raised when a one-off recording request is no longer active."""


def hash_guest_value(domain: str, plaintext: str, secret_key: str) -> str:
    return hmac.new(
        secret_key.encode("utf-8"),
        f"{domain}:{plaintext}".encode(),
        hashlib.sha256,
    ).hexdigest()


def hash_standing_pin(pin: str, secret_key: str) -> str:
    return hash_guest_value("standing-pin", pin, secret_key)


def hash_dropbox_token(token: str, secret_key: str) -> str:
    return hash_guest_value("dropbox-token", token, secret_key)


def hash_request_token(token: str, secret_key: str) -> str:
    return hash_guest_value("req-token", token, secret_key)


def generate_guest_token() -> str:
    return secrets.token_urlsafe(32)


def generate_standing_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def generate_reference_code(session: Session) -> str:
    """Allocate a human-spoken 3-digit confirmation code, avoiding live duplicates."""
    for _ in range(20):
        code = f"{secrets.randbelow(1000):03d}"
        existing = session.execute(
            select(RecordingSubmission).where(
                RecordingSubmission.reference_code == code,
                RecordingSubmission.status == RecordingSubmissionStatus.PENDING,
            )
        ).scalars().first()
        if existing is None:
            return code
    return f"{secrets.randbelow(1000):03d}"


def _sign(payload: str, secret_key: str) -> str:
    return hmac.new(
        secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def sign_inbox_media_token(
    submission_id: str, secret_key: str, ttl_seconds: int = INBOX_MEDIA_TOKEN_TTL_SECONDS
) -> str:
    exp = int(time.time()) + ttl_seconds
    sig = _sign(f"inbox-media:{submission_id}:{exp}", secret_key)
    return f"{exp}.{sig}"


def verify_inbox_media_token(
    submission_id: str, token: str, secret_key: str, now: int | None = None
) -> bool:
    try:
        exp_text, sig = token.split(".", 1)
        exp = int(exp_text)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if current > exp:
        return False
    expected = _sign(f"inbox-media:{submission_id}:{exp}", secret_key)
    return hmac.compare_digest(sig, expected)


def guest_form_token(kind: str, lookup_hash: str, secret_key: str) -> str:
    """Stateless unauthenticated form token bound to the guest link class and hash."""
    return _sign(f"guest-form:{kind}:{lookup_hash}", secret_key)


def verify_guest_form_token(
    kind: str, lookup_hash: str, token: str, secret_key: str
) -> bool:
    return hmac.compare_digest(token, guest_form_token(kind, lookup_hash, secret_key))


def standing_entry_token(standing_session_id: str, secret_key: str) -> str:
    return hash_guest_value("standing-entry", standing_session_id, secret_key)


def normalize_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def request_is_active(request: RecordingRequest, now: datetime | None = None) -> bool:
    current = now or utc_now()
    return (
        request.status == RecordingRequestStatus.ACTIVE
        and normalize_dt(request.expires_at) > current
    )


def expire_requests(session: Session) -> int:
    now = utc_now()
    rows = session.execute(
        select(RecordingRequest).where(RecordingRequest.status == RecordingRequestStatus.ACTIVE)
    ).scalars().all()
    count = 0
    for row in rows:
        if normalize_dt(row.expires_at) <= now:
            row.status = RecordingRequestStatus.EXPIRED
            count += 1
    if count:
        session.flush()
    return count


class GuestRecordingService:
    """Transcode, store, review, and purge unauthenticated recording submissions."""

    def __init__(self, settings: HeraldSettings, audio_service: AudioService) -> None:
        self._settings = settings
        self._audio = audio_service

    def check_capacity(self, session: Session) -> None:
        pending_count = session.execute(
            select(func.count())
            .select_from(RecordingSubmission)
            .where(RecordingSubmission.status == RecordingSubmissionStatus.PENDING)
        ).scalar_one()
        if pending_count >= self._settings.inbox_max_pending:
            raise InboxCapacityError("pending recording inbox is full")
        cutoff = utc_now() - timedelta(hours=1)
        hourly_count = session.execute(
            select(func.count())
            .select_from(RecordingSubmission)
            .where(RecordingSubmission.created_at >= cutoff)
        ).scalar_one()
        if hourly_count >= self._settings.inbox_max_per_hour:
            raise InboxRateLimitError("hourly guest submission limit reached")

    def _new_submission(
        self,
        session: Session,
        *,
        title: str,
        source_channel: str,
        guest_name: str | None = None,
        note: str | None = None,
        request_id: str | None = None,
        dialin_session_id: str | None = None,
    ) -> RecordingSubmission:
        self.check_capacity(session)
        if request_id:
            linked_request = session.get(RecordingRequest, request_id)
            if linked_request is None or not request_is_active(linked_request):
                raise GuestRequestInactiveError("recording request is no longer active")
        clean_title = title.strip()[:255] if title.strip() else "Guest recording"
        clean_guest_name = guest_name.strip()[:255] if guest_name and guest_name.strip() else None
        row = RecordingSubmission(
            reference_code=generate_reference_code(session),
            title=clean_title,
            guest_name=clean_guest_name,
            note=note.strip() if note and note.strip() else None,
            file_path="",
            source_channel=source_channel,
            status=RecordingSubmissionStatus.PENDING,
            request_id=request_id,
            dialin_session_id=dialin_session_id,
        )
        session.add(row)
        session.flush()
        return row

    def create_submission(
        self,
        session: Session,
        *,
        filename: str,
        content: bytes,
        title: str,
        source_channel: str,
        guest_name: str | None = None,
        note: str | None = None,
        request_id: str | None = None,
        dialin_session_id: str | None = None,
    ) -> RecordingSubmission:
        """Validate and transcode browser/uploaded audio into ``data/audio/inbox``."""
        self._audio.validate(filename, content)
        row = self._new_submission(
            session,
            title=title,
            source_channel=source_channel,
            guest_name=guest_name,
            note=note,
            request_id=request_id,
            dialin_session_id=dialin_session_id,
        )
        inbox_dir = self._settings.data_dir / "audio" / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        staging = inbox_dir / f"{row.id}.orig"
        final = inbox_dir / f"{row.id}.mp3"
        try:
            staging.write_bytes(content)
            self._audio.transcode(staging, final)
            row.duration_seconds = self._audio.check_decodable(final)
        except Exception:
            final.unlink(missing_ok=True)
            raise
        finally:
            staging.unlink(missing_ok=True)
        row.file_path = str(final)
        self._claim_request_submitted(session, request_id)
        session.flush()
        return row

    def create_phone_submission(
        self,
        session: Session,
        *,
        pending_path: Path,
        title: str,
        dialin_session_id: str,
        request_id: str | None = None,
    ) -> RecordingSubmission:
        """Move an already transcoded dial-in capture into moderated inbox storage."""
        guest_name = None
        if request_id:
            linked_request = session.get(RecordingRequest, request_id)
            guest_name = linked_request.speaker_name if linked_request else None
        row = self._new_submission(
            session,
            title=title,
            source_channel="phone",
            guest_name=guest_name,
            request_id=request_id,
            dialin_session_id=dialin_session_id,
        )
        inbox_dir = self._settings.data_dir / "audio" / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        final = inbox_dir / f"{row.id}.mp3"
        shutil.move(str(pending_path), final)
        row.duration_seconds = self._audio.probe_duration(final)
        row.file_path = str(final)
        self._claim_request_submitted(session, request_id)
        session.flush()
        return row

    def _claim_request_submitted(self, session: Session, request_id: str | None) -> None:
        if not request_id:
            return
        now = utc_now()
        result = cast(CursorResult[Any], session.execute(
            update(RecordingRequest)
            .where(
                RecordingRequest.id == request_id,
                RecordingRequest.status == RecordingRequestStatus.ACTIVE,
                RecordingRequest.expires_at > now,
            )
            .values(status=RecordingRequestStatus.SUBMITTED, submitted_at=now)
            .execution_options(synchronize_session=False)
        ))
        if result.rowcount != 1:
            raise GuestRequestInactiveError("recording request is no longer active")

    def approve(
        self, session: Session, row: RecordingSubmission, reviewed_by_id: str
    ) -> AudioAsset:
        if row.status != RecordingSubmissionStatus.PENDING:
            raise GuestSubmissionError("submission is not pending")
        source = Path(row.file_path)
        if not source.exists():
            raise GuestSubmissionError("submission audio file is missing")
        asset = AudioAsset(
            title=row.title,
            original_filename="guest-recording.mp3",
            file_path="",
            source=AudioSource.RECORDING,
            created_by_id=reviewed_by_id,
        )
        session.add(asset)
        session.flush()
        audio_dir = self._settings.data_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        final = audio_dir / f"{asset.id}.mp3"
        shutil.copyfile(source, final)
        asset.duration_seconds = row.duration_seconds or self._audio.probe_duration(final)
        asset.file_path = str(final)
        row.audio_asset_id = asset.id
        row.status = RecordingSubmissionStatus.APPROVED
        row.reviewed_by_id = reviewed_by_id
        row.reviewed_at = utc_now()
        source.unlink(missing_ok=True)
        row.file_path = ""
        session.flush()
        return asset

    def discard(self, session: Session, row: RecordingSubmission, reviewed_by_id: str) -> None:
        if row.status != RecordingSubmissionStatus.PENDING:
            raise GuestSubmissionError("submission is not pending")
        if row.file_path:
            Path(row.file_path).unlink(missing_ok=True)
            row.file_path = ""
        row.status = RecordingSubmissionStatus.DISCARDED
        row.reviewed_by_id = reviewed_by_id
        row.reviewed_at = utc_now()
        session.flush()

    def purge_expired_submissions(self, session: Session) -> int:
        cutoff = utc_now() - timedelta(days=self._settings.inbox_retention_days)
        rows = session.execute(
            select(RecordingSubmission).where(
                RecordingSubmission.status == RecordingSubmissionStatus.PENDING,
                RecordingSubmission.created_at <= cutoff,
            )
        ).scalars().all()
        for row in rows:
            if row.file_path:
                Path(row.file_path).unlink(missing_ok=True)
                row.file_path = ""
            row.status = RecordingSubmissionStatus.EXPIRED
            row.reviewed_at = utc_now()
        if rows:
            session.flush()
        return len(rows)

    @staticmethod
    def find_dropbox_church(session: Session, token_hash: str) -> ChurchSettings | None:
        return session.execute(
            select(ChurchSettings).where(
                ChurchSettings.dropbox_enabled.is_(True),
                ChurchSettings.dropbox_token_hash == token_hash,
            )
        ).scalars().first()

    @staticmethod
    def find_active_request(session: Session, token_hash: str) -> RecordingRequest | None:
        expire_requests(session)
        row = session.execute(
            select(RecordingRequest).where(RecordingRequest.token_hash == token_hash)
        ).scalars().first()
        if row is not None and request_is_active(row):
            return row
        return None
