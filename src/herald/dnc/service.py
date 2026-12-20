from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from herald.db.models import BlastChannel, DncChannel, DncEntry, DncSource
from herald.ingestion.normalize import (
    IngestionSummary,
    InvalidEntry,
    ParsedRecipient,
    normalize_phone,
    redact_snippet,
)
from herald.providers.chms import RecipientCandidate
from herald.security.crypto import SecretBox, hash_phone

_MASKED_SUFFIX_LEN = 4


class DncService:
    """Shared channel-aware do-not-contact registry used by voice and SMS paths."""

    def __init__(self, secret_key: str) -> None:
        self._secret_key = secret_key
        self._box = SecretBox(secret_key)

    def add_opt_out(
        self,
        session: Session,
        phone_e164: str,
        channel: DncChannel,
        source: DncSource,
        reason: str | None = None,
    ) -> DncEntry:
        normalized = normalize_phone(phone_e164)
        if normalized is None:
            raise ValueError("phone number is not valid E.164-normalizable input")
        phone_hash = hash_phone(normalized, self._secret_key)

        if channel in (DncChannel.VOICE, DncChannel.SMS):
            existing_all = self._find_active(session, phone_hash, DncChannel.ALL)
            if existing_all is not None:
                return existing_all

        if channel == DncChannel.ALL:
            for specific in (DncChannel.VOICE, DncChannel.SMS):
                existing = self._find_active(session, phone_hash, specific)
                if existing is not None:
                    existing.is_active = False

        entry = self._find_any(session, phone_hash, channel)
        if entry is not None:
            entry.is_active = True
            entry.source = source
            if reason is not None:
                entry.reason = reason
            session.flush()
            return entry

        entry = DncEntry(
            phone_hash=phone_hash,
            phone_e164_enc=self._box.encrypt(normalized),
            channel=channel,
            source=source,
            reason=reason,
            is_active=True,
        )
        session.add(entry)
        session.flush()
        return entry

    def remove_opt_out(
        self,
        session: Session,
        phone_e164: str,
        channel: DncChannel | None = None,
    ) -> int:
        normalized = normalize_phone(phone_e164)
        if normalized is None:
            return 0
        phone_hash = hash_phone(normalized, self._secret_key)
        stmt = select(DncEntry).where(
            DncEntry.phone_hash == phone_hash, DncEntry.is_active.is_(True)
        )
        if channel is not None:
            stmt = stmt.where(DncEntry.channel == channel)
        entries = session.execute(stmt).scalars().all()
        for entry in entries:
            entry.is_active = False
        session.flush()
        return len(entries)

    def removal_recorded_after(
        self,
        session: Session,
        phone_e164: str,
        channel: DncChannel,
        when: datetime,
    ) -> bool:
        """Whether this channel has an inactive opt-out removed at/after ``when``."""
        normalized = normalize_phone(phone_e164)
        if normalized is None:
            return False
        phone_hash = hash_phone(normalized, self._secret_key)
        stmt = select(DncEntry).where(
            DncEntry.phone_hash == phone_hash,
            DncEntry.channel == channel,
            DncEntry.is_active.is_(False),
        )
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        for entry in session.execute(stmt).scalars().all():
            updated = entry.updated_at
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            if updated >= when:
                return True
        return False

    def is_opted_out(
        self, session: Session, phone_e164: str, channel: BlastChannel
    ) -> bool:
        normalized = normalize_phone(phone_e164)
        if normalized is None:
            return False
        phone_hash = hash_phone(normalized, self._secret_key)
        dnc_channel = DncChannel(channel.value)
        stmt = select(DncEntry).where(
            DncEntry.phone_hash == phone_hash,
            DncEntry.is_active.is_(True),
            DncEntry.channel.in_([dnc_channel, DncChannel.ALL]),
        )
        return session.execute(stmt).scalars().first() is not None

    def filter_recipients(
        self,
        session: Session,
        candidates: list[RecipientCandidate],
        channel: BlastChannel,
        default_region: str = "US",
    ) -> IngestionSummary:
        """Normalize, deduplicate, and remove opted-out numbers in one pipeline step."""
        summary = IngestionSummary()
        seen_hashes: set[str] = set()
        for candidate in candidates:
            e164 = normalize_phone(candidate.phone_raw, default_region)
            if e164 is None:
                summary.invalid_entries.append(
                    InvalidEntry(
                        redacted_snippet=redact_snippet(candidate.phone_raw),
                        source=candidate.source,
                        reason="invalid phone number",
                    )
                )
                continue
            phone_hash = hash_phone(e164, self._secret_key)
            if phone_hash in seen_hashes:
                summary.duplicate_count += 1
                continue
            seen_hashes.add(phone_hash)
            if self.is_opted_out(session, e164, channel):
                summary.dnc_excluded_count += 1
                continue
            summary.recipients.append(
                ParsedRecipient(
                    display_name=candidate.display_name,
                    phone_e164=e164,
                    phone_hash=phone_hash,
                    phone_type=candidate.phone_type,
                    source=candidate.source,
                    external_id=candidate.external_id,
                )
            )
        return summary

    def list_entries(self, session: Session, active_only: bool = True) -> list[DncEntry]:
        stmt = select(DncEntry).order_by(DncEntry.created_at)
        if active_only:
            stmt = stmt.where(DncEntry.is_active.is_(True))
        return list(session.execute(stmt).scalars().all())

    def decrypt_phone(self, entry: DncEntry) -> str:
        return self._box.decrypt(entry.phone_e164_enc)

    @staticmethod
    def mask_phone(phone_e164: str) -> str:
        if len(phone_e164) <= _MASKED_SUFFIX_LEN:
            return "#" * len(phone_e164)
        return "#" * (len(phone_e164) - _MASKED_SUFFIX_LEN) + phone_e164[-_MASKED_SUFFIX_LEN:]

    def export_csv(self, session: Session, masked: bool = True, active_only: bool = False) -> str:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["phone", "channel", "source", "reason", "is_active", "created_at"])
        for entry in self.list_entries(session, active_only=active_only):
            phone = self.decrypt_phone(entry)
            writer.writerow(
                [
                    self.mask_phone(phone) if masked else phone,
                    entry.channel.value,
                    entry.source.value,
                    entry.reason or "",
                    "true" if entry.is_active else "false",
                    entry.created_at.isoformat(),
                ]
            )
        return output.getvalue()

    @staticmethod
    def _find_active(
        session: Session, phone_hash: str, channel: DncChannel
    ) -> DncEntry | None:
        stmt = select(DncEntry).where(
            DncEntry.phone_hash == phone_hash,
            DncEntry.channel == channel,
            DncEntry.is_active.is_(True),
        )
        return session.execute(stmt).scalars().first()

    @staticmethod
    def _find_any(session: Session, phone_hash: str, channel: DncChannel) -> DncEntry | None:
        stmt = select(DncEntry).where(
            DncEntry.phone_hash == phone_hash,
            DncEntry.channel == channel,
        )
        return session.execute(stmt).scalars().first()
