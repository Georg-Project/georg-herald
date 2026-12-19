from __future__ import annotations

import json
from dataclasses import dataclass

from herald.providers.chms import ChmsGroup, RecipientCandidate
from herald.security.crypto import SecretBox

AWAITING_CREDENTIALS_MESSAGE = "Awaiting ACS Realm partner API credentials"

GUIDANCE = (
    "The ACS Realm partner API is not yet configured for this church. "
    "Until partner credentials are provisioned, use the Realm CSV export "
    "(Realm Office Custom Query or Dashboard export) with the CSV import instead."
)


class RealmApiUnavailableError(RuntimeError):
    """Raised when the Realm API provider is used before partner credentials exist."""

    def __init__(self, message: str = GUIDANCE) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class RealmApiConfig:
    base_url: str
    client_id: str
    client_secret: str
    church_site_id: str

    def serialize(self, box: SecretBox) -> bytes:
        payload = json.dumps(
            {
                "base_url": self.base_url,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "church_site_id": self.church_site_id,
            }
        )
        return box.encrypt(payload)

    @staticmethod
    def deserialize(box: SecretBox, ciphertext: bytes) -> RealmApiConfig:
        data = json.loads(box.decrypt(ciphertext))
        return RealmApiConfig(
            base_url=data["base_url"],
            client_id=data["client_id"],
            client_secret=data["client_secret"],
            church_site_id=data["church_site_id"],
        )


class RealmApiProvider:
    """Feature-flagged stub for the ACS Realm partner API.

    Real integration lands once ACS provisions partner credentials; until then
    this provider reports itself unconfigured and directs users to CSV export.
    """

    def __init__(self, config: RealmApiConfig | None = None) -> None:
        self._config = config

    @property
    def name(self) -> str:
        return "realm_api"

    def is_configured(self) -> bool:
        return self._config is not None

    async def health_check(self) -> bool:
        return False

    def health_status(self) -> str:
        if self._config is None:
            return AWAITING_CREDENTIALS_MESSAGE
        return "Realm API integration pending partner sandbox access"

    async def list_groups(self) -> list[ChmsGroup]:
        raise RealmApiUnavailableError()

    async def fetch_recipients(
        self, group_external_id: str | None = None
    ) -> list[RecipientCandidate]:
        raise RealmApiUnavailableError()
