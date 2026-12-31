"""Dial-in phone recording service (DEC-005 v3, ADR 0004).

Implements the Herald side of the dial-in IVR: PIN session management, signed
entry/step/preview tokens, shared-router client and redirect verification,
SSRF-guarded recording download, and promotion of captured audio into
permanent ``AudioAsset`` rows via ``AudioService``.

Privacy invariants:
  - Plaintext PINs are never stored or logged; only ``pin_hash`` (HMAC-SHA256
    with a ``dialin-pin:`` domain separator) is persisted.
  - Raw phone numbers are never logged here.
  - ``RecordUrl`` downloads are restricted to an explicit Plivo media allowlist.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from herald.audio.service import AudioService
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    AudioSource,
    ChurchSettings,
    DialInRecordingSession,
    DialInSessionStatus,
    new_id,
    utc_now,
)

ENTRY_TOKEN_TTL_SECONDS = 900
PENDING_MEDIA_TOKEN_TTL_SECONDS = 300
ROUTER_SIG_FRESHNESS_SECONDS = 60
PIN_LENGTH = 6
MAX_PIN_RETRIES = 3

# Explicit Plivo media host allowlist for RecordUrl SSRF protection (ADR 0004).
ALLOWED_MEDIA_HOSTS = {"media.plivo.com", "api.plivo.com"}
ALLOWED_S3_HOST = "s3.amazonaws.com"
ALLOWED_S3_PATH_PREFIX = "/recordings_"
# Telnyx recording hosts (ADR 0006): first-party telnyx.com hosts plus Telnyx
# S3 recording buckets (path-prefixed). Still no redirects, 20 MB cap.
ALLOWED_TELNYX_SUFFIX = ".telnyx.com"
ALLOWED_TELNYX_S3_PATH_PREFIXES = ("/telnyx",)


class DialInError(ValueError):
    """Base class for dial-in validation failures."""


class PinCollisionError(RuntimeError):
    """Raised when a generated PIN collides locally or on the shared router."""


class InvalidTokenError(DialInError):
    """Raised when an entry/step/preview token or router signature is invalid."""


class InvalidRecordingUrlError(DialInError):
    """Raised when a RecordUrl fails the SSRF media allowlist."""


# -- crypto helpers -------------------------------------------------------


def hash_dialin_pin(pin: str, secret_key: str) -> str:
    """HMAC-SHA256 PIN hash with a domain separator so it never collides with
    ``hash_phone`` or any other HMAC use in the codebase."""
    return hmac.new(
        secret_key.encode("utf-8"),
        f"dialin-pin:{pin}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _sign(payload: str, secret_key: str) -> str:
    return hmac.new(
        secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def sign_entry_token(session_id: str, secret_key: str, expires_at: int | None = None) -> str:
    exp = expires_at if expires_at is not None else int(time.time()) + ENTRY_TOKEN_TTL_SECONDS
    sig = _sign(f"entry:{session_id}:{exp}", secret_key)
    return f"{exp}.{sig}"


def verify_entry_token(
    session_id: str, token: str, secret_key: str, now: int | None = None
) -> bool:
    try:
        exp_text, sig = token.split(".", 1)
        exp = int(exp_text)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if current > exp:
        return False
    return hmac.compare_digest(sig, _sign(f"entry:{session_id}:{exp}", secret_key))


def sign_step_token(
    session_id: str, call_uuid: str, expires_at_epoch: int, secret_key: str
) -> str:
    """Turn-to-turn token bound to session, CallUUID, and session expiry."""
    return _sign(f"step:{session_id}:{call_uuid}:{expires_at_epoch}", secret_key)


def verify_step_token(
    session_id: str,
    call_uuid: str,
    expires_at_epoch: int,
    token: str,
    secret_key: str,
    now: int | None = None,
) -> bool:
    current = int(time.time()) if now is None else now
    if current > expires_at_epoch:
        return False
    expected = sign_step_token(session_id, call_uuid, expires_at_epoch, secret_key)
    return hmac.compare_digest(token, expected)


def sign_pending_media_token(
    session_id: str, secret_key: str, ttl_seconds: int = PENDING_MEDIA_TOKEN_TTL_SECONDS
) -> str:
    exp = int(time.time()) + ttl_seconds
    sig = _sign(f"pending-media:{session_id}:{exp}", secret_key)
    return f"{exp}.{sig}"


def verify_pending_media_token(
    session_id: str, token: str, secret_key: str, now: int | None = None
) -> bool:
    try:
        exp_text, sig = token.split(".", 1)
        exp = int(exp_text)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if current > exp:
        return False
    expected = _sign(f"pending-media:{session_id}:{exp}", secret_key)
    return hmac.compare_digest(sig, expected)


def sign_router_redirect(
    session_id: str, call_uuid: str, ts: int, router_secret: str
) -> str:
    return hmac.new(
        router_secret.encode("utf-8"),
        f"{session_id}:{call_uuid}:{ts}".encode(),
        hashlib.sha256,
    ).hexdigest()


def verify_router_redirect(
    session_id: str,
    call_uuid: str,
    ts: int,
    router_sig: str,
    router_secret: str,
    now: int | None = None,
) -> bool:
    current = int(time.time()) if now is None else now
    if abs(current - ts) > ROUTER_SIG_FRESHNESS_SECONDS:
        return False
    expected = sign_router_redirect(session_id, call_uuid, ts, router_secret)
    return hmac.compare_digest(router_sig, expected)


# -- SSRF protection ------------------------------------------------------


def validate_recording_url(url: str) -> str:
    """Allow only https URLs on the explicit Plivo/Telnyx media allowlist."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise InvalidRecordingUrlError("recording URL must use https")
    host = (parsed.hostname or "").lower()
    if host in ALLOWED_MEDIA_HOSTS:
        return url
    if host == "telnyx.com" or host.endswith(ALLOWED_TELNYX_SUFFIX):
        return url
    if host == ALLOWED_S3_HOST and (
        parsed.path.startswith(ALLOWED_S3_PATH_PREFIX)
        or any(
            parsed.path.startswith(prefix)
            for prefix in ALLOWED_TELNYX_S3_PATH_PREFIXES
        )
    ):
        return url
    raise InvalidRecordingUrlError(
        "recording URL host is not in the Plivo/Telnyx media allowlist"
    )


async def download_recording(
    url: str, max_bytes: int, client: httpx.AsyncClient | None = None
) -> bytes:
    """Download a recording with the SSRF allowlist, no redirects, size cap."""
    validate_recording_url(url)

    async def _fetch(c: httpx.AsyncClient) -> bytes:
        async with c.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200:
                raise DialInError(f"recording download failed with status {response.status_code}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise DialInError("recording exceeds maximum size")
                chunks.append(chunk)
            return b"".join(chunks)

    if client is not None:
        return await _fetch(client)
    async with httpx.AsyncClient() as owned:
        return await _fetch(owned)


# -- shared router client -------------------------------------------------


class DialInRouterClient:
    """Client for the private standalone shared router (ADR 0004 v1 contract).

    The router carries zero audio and zero church data: it only maps a PIN to
    a target Herald webhook URL for the session TTL.
    """

    def __init__(
        self,
        router_url: str,
        router_secret: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._router_url = router_url.rstrip("/")
        self._router_secret = router_secret
        self._client = client

    async def register(
        self,
        *,
        session_id: str,
        pin: str,
        target_url: str,
        ttl_seconds: int | None,
        standing: bool = False,
    ) -> None:
        payload = {
            "session_id": session_id,
            "pin": pin,
            "target_url": target_url,
            "ttl_seconds": None if standing else ttl_seconds,
        }
        if standing:
            payload["standing"] = True
        headers = {"Authorization": f"Bearer {self._router_secret}"}

        async def _post(c: httpx.AsyncClient) -> httpx.Response:
            return await c.post(
                f"{self._router_url}/v1/register", json=payload, headers=headers
            )

        if self._client is not None:
            response = await _post(self._client)
        else:
            async with httpx.AsyncClient() as owned:
                response = await _post(owned)
        if response.status_code == 409:
            raise PinCollisionError("PIN already registered on the shared router")
        response.raise_for_status()

    async def invalidate(self, session_id: str) -> None:
        """Best-effort session invalidation; never raises on router unreachability."""
        headers = {"Authorization": f"Bearer {self._router_secret}"}
        try:
            if self._client is not None:
                await self._client.delete(
                    f"{self._router_url}/v1/sessions/{session_id}", headers=headers
                )
            else:
                async with httpx.AsyncClient() as owned:
                    await owned.delete(
                        f"{self._router_url}/v1/sessions/{session_id}", headers=headers
                    )
        except Exception:
            pass


# -- service --------------------------------------------------------------


def _epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def generate_pin() -> str:
    return f"{secrets.randbelow(10**PIN_LENGTH):0{PIN_LENGTH}d}"


class DialInRecordingService:
    def __init__(
        self,
        settings: HeraldSettings,
        audio_service: AudioService,
        router_client: DialInRouterClient | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._audio = audio_service
        self._http_client = http_client
        self._router: DialInRouterClient | None
        if router_client is not None:
            self._router = router_client
        elif settings.dialin_router_url and settings.dialin_router_secret:
            self._router = DialInRouterClient(
                settings.dialin_router_url,
                settings.dialin_router_secret,
                client=http_client,
            )
        else:
            self._router = None

    @property
    def router_enabled(self) -> bool:
        return self._router is not None

    def entry_token_for(self, session_id: str) -> str:
        return sign_entry_token(session_id, self._settings.secret_key)

    def pending_preview_url(self, session_id: str) -> str:
        token = sign_pending_media_token(session_id, self._settings.secret_key)
        return f"{self._settings.base_url}/media/pending/{session_id}?token={token}"

    def step_token_for(self, session: DialInRecordingSession) -> str:
        return sign_step_token(
            session.id, session.call_uuid or "", _epoch(session.expires_at),
            self._settings.secret_key,
        )

    def verify_step(self, session: DialInRecordingSession, call_uuid: str, token: str) -> bool:
        return verify_step_token(
            session.id, call_uuid, _epoch(session.expires_at), token,
            self._settings.secret_key,
        )

    async def create_session(
        self,
        session: Session,
        title: str | None = None,
        created_by_id: str | None = None,
        is_inbox_submission: bool = False,
        request_id: str | None = None,
        submission_channel: str | None = None,
    ) -> tuple[DialInRecordingSession, str]:
        """Create a PENDING session with a collision-free PIN; returns (row, plaintext PIN).

        The plaintext PIN is returned for the one-time UI flash only and never
        persisted. Retries up to MAX_PIN_RETRIES on local or router collision.
        """
        from urllib.parse import urlencode

        ttl = timedelta(minutes=self._settings.dialin_pin_ttl_minutes)
        for _ in range(MAX_PIN_RETRIES):
            pin = generate_pin()
            pin_hash = hash_dialin_pin(pin, self._settings.secret_key)
            existing = session.execute(
                select(DialInRecordingSession).where(
                    DialInRecordingSession.pin_hash == pin_hash,
                    DialInRecordingSession.status.in_(
                        [DialInSessionStatus.PENDING, DialInSessionStatus.RECORDING]
                    ),
                )
            ).scalars().first()
            if existing is not None and existing.expires_at and self._is_active(existing):
                continue
            row_id = new_id()
            # Router registration happens before any database write so the SQLite
            # write lock is never held across the network await. The registered
            # target URL carries the entry token the /enter webhook requires; the
            # router appends its own ts/router_sig redirect parameters.
            if self._router is not None:
                entry_token = sign_entry_token(
                    row_id,
                    self._settings.secret_key,
                    expires_at=int(time.time()) + int(ttl.total_seconds()),
                )
                target_url = (
                    f"{self._settings.base_url}/webhooks/plivo/voice/record/enter"
                    f"?{urlencode({'session_id': row_id, 'entry_token': entry_token})}"
                )
                try:
                    await self._router.register(
                        session_id=row_id,
                        pin=pin,
                        target_url=target_url,
                        ttl_seconds=int(ttl.total_seconds()),
                    )
                except PinCollisionError:
                    continue
            row = DialInRecordingSession(
                id=row_id,
                pin_hash=pin_hash,
                title=title,
                created_by_id=created_by_id,
                status=DialInSessionStatus.PENDING,
                is_inbox_submission=is_inbox_submission,
                request_id=request_id,
                submission_channel=submission_channel,
                expires_at=utc_now() + ttl,
            )
            session.add(row)
            session.flush()
            return row, pin
        raise PinCollisionError("could not allocate a collision-free PIN")

    def spawn_inbox_session(
        self,
        db_session: Session,
        *,
        title: str | None = None,
        request_id: str | None = None,
    ) -> DialInRecordingSession:
        """Create an internal inbox dial-in session for an already-authenticated standing call."""
        from herald.audio.guest import GuestRecordingService, hash_guest_value

        GuestRecordingService(self._settings, self._audio).check_capacity(db_session)
        row = DialInRecordingSession(
            pin_hash=hash_guest_value(
                "dialin-pin", secrets.token_urlsafe(18), self._settings.secret_key
            ),
            title=title or "Guest phone recording",
            status=DialInSessionStatus.PENDING,
            is_inbox_submission=True,
            request_id=request_id,
            submission_channel="phone",
            expires_at=utc_now() + timedelta(minutes=self._settings.dialin_pin_ttl_minutes),
        )
        db_session.add(row)
        db_session.flush()
        return row

    def bind_inbox_call(
        self, row: DialInRecordingSession, call_uuid: str
    ) -> DialInRecordingSession:
        if row.status != DialInSessionStatus.PENDING or not self._is_active(row):
            raise InvalidTokenError("inbox dial-in session is not active")
        row.call_uuid = call_uuid
        row.status = DialInSessionStatus.RECORDING
        return row

    async def rotate_standing_code(self, church: ChurchSettings) -> tuple[str, str]:
        """Register/re-register the standing code and return (plaintext code, session id).

        The plaintext code is returned solely for the one-time admin flash; only
        its HMAC hash should be assigned to ``ChurchSettings`` by the caller.
        """
        from urllib.parse import urlencode

        from herald.audio.guest import (
            generate_standing_code,
            hash_standing_pin,
            standing_entry_token,
        )
        for _ in range(MAX_PIN_RETRIES):
            code = generate_standing_code()
            if (
                church.standing_phone_code_hash
                and hmac.compare_digest(
                    hash_standing_pin(code, self._settings.secret_key),
                    church.standing_phone_code_hash,
                )
            ):
                continue
            session_id = new_id()
            if self._router is not None:
                token = standing_entry_token(session_id, self._settings.secret_key)
                target_url = (
                    f"{self._settings.base_url}/webhooks/plivo/voice/record/standing-enter"
                    f"?{urlencode({'standing_token': token})}"
                )
                try:
                    await self._router.register(
                        session_id=session_id,
                        pin=code,
                        target_url=target_url,
                        ttl_seconds=None,
                        standing=True,
                    )
                except PinCollisionError:
                    continue
            return code, session_id
        raise PinCollisionError("could not allocate a collision-free standing code")

    async def disable_standing_code(self, session_id: str | None) -> None:
        if self._router is not None and session_id:
            await self._router.invalidate(session_id)

    def _is_active(self, row: DialInRecordingSession) -> bool:
        exp = row.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        active = row.status in (DialInSessionStatus.PENDING, DialInSessionStatus.RECORDING)
        return active and exp > utc_now()

    def find_by_pin_hash(self, session: Session, pin_hash: str) -> DialInRecordingSession | None:
        # Only PENDING sessions can accept a PIN entry, and newest-first ordering
        # ensures a reissued PIN resolves to the active session rather than an
        # older inactive one that happens to share the hash.
        return session.execute(
            select(DialInRecordingSession)
            .where(
                DialInRecordingSession.pin_hash == pin_hash,
                DialInRecordingSession.status == DialInSessionStatus.PENDING,
            )
            .order_by(DialInRecordingSession.created_at.desc())
        ).scalars().first()

    def verify_standalone_pin(
        self,
        row: DialInRecordingSession,
        pin: str,
        call_uuid: str,
    ) -> bool:
        """Validate PIN against a PENDING session; on success binds CallUUID and
        transitions to RECORDING. Returns True only on success."""
        if row.pin_hash != hash_dialin_pin(pin, self._settings.secret_key):
            return False
        if row.status != DialInSessionStatus.PENDING:
            return False
        if not self._is_active(row):
            return False
        row.call_uuid = call_uuid
        row.status = DialInSessionStatus.RECORDING
        return True

    def enter_via_router(
        self,
        row: DialInRecordingSession | None,
        session_id: str,
        entry_token: str,
        call_uuid: str,
        ts: int,
        router_sig: str,
    ) -> DialInRecordingSession:
        """Shared-router entry verification: entry token, router signature freshness,
        PENDING/non-expired state, and first-CallUUID binding (anti-replay)."""
        if not verify_entry_token(session_id, entry_token, self._settings.secret_key):
            raise InvalidTokenError("invalid or expired entry token")
        if not self._settings.dialin_router_secret:
            raise InvalidTokenError("router mode is not configured")
        if not verify_router_redirect(
            session_id, call_uuid, ts, router_sig, self._settings.dialin_router_secret
        ):
            raise InvalidTokenError("invalid or stale router signature")
        if row is None or row.id != session_id:
            raise InvalidTokenError("unknown dial-in session")
        if row.status != DialInSessionStatus.PENDING or not self._is_active(row):
            raise InvalidTokenError("dial-in session is not active")
        row.call_uuid = call_uuid
        row.status = DialInSessionStatus.RECORDING
        return row

    async def capture_recording(
        self,
        db_session: Session,
        row: DialInRecordingSession,
        session_id: str,
        call_uuid: str,
        record_url: str,
    ) -> Path:
        """Download (SSRF-safe) and transcode a captured recording into pending storage."""
        if row.id != session_id or row.call_uuid != call_uuid:
            raise InvalidTokenError("session/call binding mismatch")
        if row.status != DialInSessionStatus.RECORDING:
            raise InvalidTokenError("session is not in recording state")
        content = await download_recording(
            record_url, self._audio.max_bytes, client=self._http_client
        )
        pending_dir = self._settings.data_dir / "audio" / "pending"
        pending_dir.mkdir(parents=True, exist_ok=True)
        staging = pending_dir / f"{session_id}.orig"
        final = pending_dir / f"{session_id}.mp3"
        import asyncio

        try:
            await asyncio.to_thread(staging.write_bytes, content)
            self._audio.transcode(staging, final)
            # An all-silence capture trims to an unplayable header-only mp3;
            # reject it like any other undecodable audio instead of saving it.
            self._audio.check_decodable(final)
        except Exception:
            await asyncio.to_thread(final.unlink, missing_ok=True)
            raise
        finally:
            await asyncio.to_thread(staging.unlink, missing_ok=True)
        # The session may have been cancelled concurrently while the download
        # and transcode were in flight; never attach audio to an inactive row.
        db_session.refresh(row)
        if row.status != DialInSessionStatus.RECORDING or row.call_uuid != call_uuid:
            await asyncio.to_thread(final.unlink, missing_ok=True)
            raise InvalidTokenError("session is no longer active")
        row.pending_audio_path = str(final)
        db_session.flush()
        return final

    def discard_preview(self, row: DialInRecordingSession, session_id: str) -> None:
        if row.id != session_id:
            raise InvalidTokenError("session mismatch")
        if row.pending_audio_path:
            Path(row.pending_audio_path).unlink(missing_ok=True)
            row.pending_audio_path = None

    async def save_recording(
        self,
        db_session: Session,
        row: DialInRecordingSession,
        session_id: str,
        call_uuid: str,
    ) -> AudioAsset:
        """Promote the pending mp3 into a permanent AudioAsset and finish the session."""
        if row.id != session_id or row.call_uuid != call_uuid:
            raise InvalidTokenError("session/call binding mismatch")
        if not row.pending_audio_path:
            raise DialInError("no pending recording to save")
        import asyncio

        pending = Path(row.pending_audio_path)
        if not await asyncio.to_thread(pending.exists):
            raise DialInError("pending recording file is missing")
        content = await asyncio.to_thread(pending.read_bytes)
        asset = AudioAsset(
            title=row.title or "Phone recording",
            original_filename="dial-in-recording.mp3",
            file_path="",
            source=AudioSource.RECORDING,
            created_by_id=row.created_by_id,
        )
        db_session.add(asset)
        db_session.flush()
        audio_dir = self._settings.data_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        final = audio_dir / f"{asset.id}.mp3"
        import asyncio as _asyncio

        await _asyncio.to_thread(final.write_bytes, content)
        asset.duration_seconds = self._audio.probe_duration(final)
        asset.file_path = str(final)
        row.audio_asset_id = asset.id
        row.status = DialInSessionStatus.SAVED
        await _asyncio.to_thread(pending.unlink, missing_ok=True)
        row.pending_audio_path = None
        db_session.flush()
        if self._router is not None:
            await self._router.invalidate(row.id)
        return asset

    async def save_inbox_recording(
        self,
        db_session: Session,
        row: DialInRecordingSession,
        session_id: str,
        call_uuid: str,
    ) -> str:
        """Move the pending capture into the moderated inbox and return its confirmation code."""
        from herald.audio.guest import GuestRecordingService

        if row.id != session_id or row.call_uuid != call_uuid:
            raise InvalidTokenError("session/call binding mismatch")
        if not row.pending_audio_path:
            raise DialInError("no pending recording to save")
        import asyncio

        pending = Path(row.pending_audio_path)
        if not await asyncio.to_thread(pending.exists):
            raise DialInError("pending recording file is missing")
        submission = GuestRecordingService(self._settings, self._audio).create_phone_submission(
            db_session,
            pending_path=pending,
            title=row.title or "Guest phone recording",
            dialin_session_id=row.id,
            request_id=row.request_id,
        )
        row.status = DialInSessionStatus.SAVED
        row.pending_audio_path = None
        db_session.flush()
        if self._router is not None:
            await self._router.invalidate(row.id)
        return submission.reference_code

    async def cancel_session(self, db_session: Session, row: DialInRecordingSession) -> None:
        import asyncio

        row.status = DialInSessionStatus.CANCELLED
        if row.pending_audio_path:
            await asyncio.to_thread(Path(row.pending_audio_path).unlink, missing_ok=True)
            row.pending_audio_path = None
        db_session.flush()
        if self._router is not None:
            await self._router.invalidate(row.id)

    def purge_expired_sessions(self, db_session: Session) -> int:
        """Mark expired non-saved sessions EXPIRED and clean up pending files."""
        now = utc_now()
        rows = db_session.execute(
            select(DialInRecordingSession).where(
                DialInRecordingSession.status.in_(
                    [DialInSessionStatus.PENDING, DialInSessionStatus.RECORDING]
                )
            )
        ).scalars().all()
        purged = 0
        for row in rows:
            exp = row.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= now:
                row.status = DialInSessionStatus.EXPIRED
                if row.pending_audio_path:
                    Path(row.pending_audio_path).unlink(missing_ok=True)
                    row.pending_audio_path = None
                purged += 1
        # Cancelled rows never transition further, but a capture racing the
        # cancellation may have left a pending file behind; clean it up here.
        leftover = db_session.execute(
            select(DialInRecordingSession).where(
                DialInRecordingSession.status.in_(
                    [
                        DialInSessionStatus.CANCELLED,
                        DialInSessionStatus.EXPIRED,
                        DialInSessionStatus.SAVED,
                    ]
                ),
                DialInRecordingSession.pending_audio_path.isnot(None),
            )
        ).scalars().all()
        for row in leftover:
            Path(row.pending_audio_path or "").unlink(missing_ok=True)
            row.pending_audio_path = None
        db_session.flush()
        return purged
