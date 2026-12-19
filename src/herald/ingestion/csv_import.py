from __future__ import annotations

import csv
import enum
import io
from dataclasses import dataclass

from herald.providers.chms import ChmsGroup, RecipientCandidate


class PhoneFilterMode(enum.StrEnum):
    MOBILE_ONLY = "mobile_only"
    PRIMARY_PREFERRED = "primary_preferred"
    ALL = "all"


REALM_COLUMNS = {
    "first_name": "First Name",
    "last_name": "Last Name",
    "preferred_name": "Preferred Name",
    "mobile_phone": "Mobile Phone",
    "home_phone": "Home Phone",
    "work_phone": "Work Phone",
    "primary_phone": "Primary Phone",
}

REALM_REQUIRED = {"first_name", "last_name"}
REALM_PHONE_KEYS = ("mobile_phone", "home_phone", "work_phone", "primary_phone")


def _normalize_header(header: str) -> str:
    return header.strip().lower().replace("_", " ")


def detect_realm_headers(fieldnames: list[str]) -> dict[str, str] | None:
    """Map canonical Realm keys to actual CSV column names, or None if not a Realm export."""
    lookup = {_normalize_header(name): name for name in fieldnames}
    mapping: dict[str, str] = {}
    for key, canonical in REALM_COLUMNS.items():
        actual = lookup.get(_normalize_header(canonical))
        if actual is not None:
            mapping[key] = actual
    if not all(key in mapping for key in REALM_REQUIRED):
        return None
    if not any(key in mapping for key in REALM_PHONE_KEYS):
        return None
    return mapping


def _display_name(row: dict[str, str], mapping: dict[str, str]) -> str | None:
    first = row.get(mapping.get("first_name", ""), "").strip()
    last = row.get(mapping.get("last_name", ""), "").strip()
    preferred = ""
    if "preferred_name" in mapping:
        preferred = row.get(mapping["preferred_name"], "").strip()
    first_part = preferred or first
    full = f"{first_part} {last}".strip()
    return full or None


@dataclass(frozen=True)
class CsvRowError:
    row_number: int
    reason: str


def _rows_from_text(text: str) -> tuple[list[str], list[dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    fieldnames = list(reader.fieldnames or [])
    rows = [
        {key: (value if value is not None else "") for key, value in row.items()}
        for row in reader
    ]
    return fieldnames, rows


class RealmCsvProvider:
    """Ingests ACS Technologies Realm Office Custom Query / Dashboard CSV exports."""

    def __init__(
        self,
        csv_text: str = "",
        filter_mode: PhoneFilterMode = PhoneFilterMode.PRIMARY_PREFERRED,
        default_region: str = "US",
    ) -> None:
        self._csv_text = csv_text
        self.filter_mode = filter_mode
        self._default_region = default_region

    @property
    def name(self) -> str:
        return "realm_csv"

    def set_csv(self, csv_text: str) -> None:
        self._csv_text = csv_text

    def is_configured(self) -> bool:
        return self.detect() is not None

    async def health_check(self) -> bool:
        return self.is_configured()

    async def list_groups(self) -> list[ChmsGroup]:
        return []

    def detect(self) -> dict[str, str] | None:
        if not self._csv_text.strip():
            return None
        fieldnames, _rows = _rows_from_text(self._csv_text)
        if not fieldnames:
            return None
        return detect_realm_headers(fieldnames)

    def parse_rows(self) -> tuple[list[RecipientCandidate], list[CsvRowError]]:
        """Parse rows into candidates; rows with no usable phone are skipped as errors."""
        mapping = self.detect()
        if mapping is None:
            raise ValueError(
                "CSV does not match the Realm export format "
                "(expected First Name / Last Name plus at least one phone column)."
            )
        _fieldnames, rows = _rows_from_text(self._csv_text)
        candidates: list[RecipientCandidate] = []
        errors: list[CsvRowError] = []
        for index, row in enumerate(rows, start=2):
            name = _display_name(row, mapping)
            phones: list[tuple[str, str]] = []
            mobile = row.get(mapping.get("mobile_phone", ""), "").strip()
            primary = row.get(mapping.get("primary_phone", ""), "").strip()
            home = row.get(mapping.get("home_phone", ""), "").strip()
            work = row.get(mapping.get("work_phone", ""), "").strip()

            if self.filter_mode == PhoneFilterMode.MOBILE_ONLY:
                if mobile:
                    phones.append((mobile, "mobile"))
            elif self.filter_mode == PhoneFilterMode.PRIMARY_PREFERRED:
                if primary:
                    phones.append((primary, "primary"))
                elif mobile:
                    phones.append((mobile, "mobile"))
            else:
                for value, label in (
                    (mobile, "mobile"),
                    (primary, "primary"),
                    (home, "home"),
                    (work, "work"),
                ):
                    if value:
                        phones.append((value, label))

            if not phones:
                errors.append(CsvRowError(row_number=index, reason="no phone in selected mode"))
                continue
            for value, label in phones:
                candidates.append(
                    RecipientCandidate(
                        display_name=name,
                        phone_raw=value,
                        phone_type=label,
                        source="realm_csv",
                    )
                )
        return candidates, errors

    async def fetch_recipients(
        self, group_external_id: str | None = None
    ) -> list[RecipientCandidate]:
        candidates, _errors = self.parse_rows()
        return candidates


class GenericCsvProvider:
    """CSV ingestion with an explicit column mapping."""

    def __init__(
        self,
        csv_text: str = "",
        phone_column: str = "phone",
        name_column: str | None = None,
        default_region: str = "US",
    ) -> None:
        self._csv_text = csv_text
        self.phone_column = phone_column
        self.name_column = name_column
        self._default_region = default_region

    @property
    def name(self) -> str:
        return "generic_csv"

    def set_csv(self, csv_text: str) -> None:
        self._csv_text = csv_text

    def is_configured(self) -> bool:
        if not self._csv_text.strip():
            return False
        fieldnames, _rows = _rows_from_text(self._csv_text)
        return self.phone_column in fieldnames

    async def health_check(self) -> bool:
        return self.is_configured()

    async def list_groups(self) -> list[ChmsGroup]:
        return []

    async def fetch_recipients(
        self, group_external_id: str | None = None
    ) -> list[RecipientCandidate]:
        _fieldnames, rows = _rows_from_text(self._csv_text)
        candidates: list[RecipientCandidate] = []
        for row in rows:
            phone = row.get(self.phone_column, "").strip()
            if not phone:
                continue
            name = row.get(self.name_column, "").strip() if self.name_column else None
            candidates.append(
                RecipientCandidate(
                    display_name=name or None,
                    phone_raw=phone,
                    phone_type=None,
                    source="generic_csv",
                )
            )
        return candidates
