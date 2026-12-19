from __future__ import annotations

import re

import phonenumbers

from herald.ingestion.normalize import normalize_phone
from herald.providers.chms import ChmsGroup, RecipientCandidate

_NAME_RE = re.compile(r"[A-Za-z][A-Za-z'.\- ]{1,60}")
_SEPARATORS_RE = re.compile(r"[\t,;|•·\-–—():]+")


def _name_from_line(line: str, match_start: int, match_end: int) -> str | None:
    """Best-effort extraction of a person's name on the same line as a phone number."""
    remainder = (line[:match_start] + " " + line[match_end:]).strip()
    remainder = _SEPARATORS_RE.sub(" ", remainder)
    candidates = []
    for token in _NAME_RE.finditer(remainder):
        words = token.group().strip().split()
        alpha_words = [w for w in words if any(c.isalpha() for c in w)]
        if alpha_words:
            candidates.append(" ".join(alpha_words))
    if not candidates:
        return None
    best = max(candidates, key=len).strip()
    if len(best) < 2:
        return None
    return best[:255]


def extract_from_text(text: str, default_region: str = "US") -> list[RecipientCandidate]:
    """Extract phone numbers from arbitrary pasted text using phonenumbers matching.

    Deduplicates by normalized E.164 value. Never raises on malformed input.
    """
    candidates: list[RecipientCandidate] = []
    seen: set[str] = set()
    lines = text.splitlines()
    offsets: list[int] = []
    pos = 0
    for line_with_end in text.splitlines(keepends=True):
        offsets.append(pos)
        pos += len(line_with_end)

    for match in phonenumbers.PhoneNumberMatcher(
        text, default_region, leniency=phonenumbers.Leniency.POSSIBLE
    ):
        raw = match.raw_string
        e164 = normalize_phone(raw, default_region)
        if e164 is None or e164 in seen:
            continue
        seen.add(e164)
        line_no = text.count("\n", 0, match.start)
        line = lines[line_no] if line_no < len(lines) else ""
        line_start = offsets[line_no] if line_no < len(offsets) else 0
        name = _name_from_line(
            line, match.start - line_start, match.end - line_start
        )
        candidates.append(
            RecipientCandidate(
                display_name=name,
                phone_raw=e164,
                phone_type=None,
                source="pasted_text",
            )
        )
    return candidates


class PastedTextProvider:
    """ChMS provider backed by user-pasted free text."""

    def __init__(self, text: str = "", default_region: str = "US") -> None:
        self._text = text
        self._default_region = default_region

    @property
    def name(self) -> str:
        return "pasted_text"

    def set_text(self, text: str) -> None:
        self._text = text

    def is_configured(self) -> bool:
        return True

    async def health_check(self) -> bool:
        return True

    async def list_groups(self) -> list[ChmsGroup]:
        return []

    async def fetch_recipients(
        self, group_external_id: str | None = None
    ) -> list[RecipientCandidate]:
        return extract_from_text(self._text, self._default_region)
