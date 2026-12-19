from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RecipientCandidate:
    display_name: str | None
    phone_raw: str
    phone_type: str | None
    source: str
    external_id: str | None = None


@dataclass(frozen=True)
class ChmsGroup:
    external_id: str
    name: str


class ChMSProvider(Protocol):
    """Church management system recipient-ingestion boundary."""

    @property
    def name(self) -> str: ...

    def is_configured(self) -> bool: ...

    async def health_check(self) -> bool: ...

    async def list_groups(self) -> list[ChmsGroup]: ...

    async def fetch_recipients(
        self, group_external_id: str | None = None
    ) -> list[RecipientCandidate]: ...
