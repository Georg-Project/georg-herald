from __future__ import annotations

import re
from dataclasses import dataclass, field

import phonenumbers


def normalize_phone(raw: str, default_region: str = "US") -> str | None:
    """Normalize a raw phone string to E.164, or return None if invalid."""
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = phonenumbers.parse(text, default_region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(parsed):
        return None
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def redact_snippet(raw: str, max_len: int = 12) -> str:
    """Return a redacted, truncated snippet of raw input safe for logs/UI.

    Never includes the full original digit sequence.
    """
    digits_only = re.sub(r"\d", "#", raw.strip())
    return digits_only[:max_len]


@dataclass(frozen=True)
class ParsedRecipient:
    display_name: str | None
    phone_e164: str
    phone_hash: str
    phone_type: str | None
    source: str
    external_id: str | None = None


@dataclass(frozen=True)
class InvalidEntry:
    redacted_snippet: str
    source: str
    reason: str


@dataclass
class IngestionSummary:
    recipients: list[ParsedRecipient] = field(default_factory=list)
    duplicate_count: int = 0
    invalid_entries: list[InvalidEntry] = field(default_factory=list)
    dnc_excluded_count: int = 0

    @property
    def valid_count(self) -> int:
        return len(self.recipients)
