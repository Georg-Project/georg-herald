"""Georg Platform entitlement client with ETag caching and outage grace window.

DEC-003 §5: a ``suspended`` entitlement is restrictive but non-destructive —
read-only plus DNC/history export. Standalone mode bypasses all network calls.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

from herald.auth.oidc_config import OIDCRuntimeConfig
from herald.config import HeraldSettings

CACHE_TTL_SECONDS = 600  # 10 minutes
OUTAGE_GRACE_SECONDS = 24 * 3600  # 24 hours


class EntitlementStatus(StrEnum):
    STANDALONE = "standalone"
    GRATIS = "gratis"
    PAID = "paid"
    SUSPENDED = "suspended"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Entitlement:
    status: EntitlementStatus
    can_send_blasts: bool
    can_mutate_settings: bool
    can_import_recipients: bool
    can_view: bool = True
    can_export_dnc: bool = True
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_status(
        cls, status: EntitlementStatus, raw: dict[str, Any] | None = None
    ) -> "Entitlement":
        full_access = (
            EntitlementStatus.STANDALONE,
            EntitlementStatus.GRATIS,
            EntitlementStatus.PAID,
        )
        if status in full_access:
            return cls(
                status=status,
                can_send_blasts=True,
                can_mutate_settings=True,
                can_import_recipients=True,
                raw=raw or {},
            )
        if status is EntitlementStatus.SUSPENDED:
            # Read-only + DNC/history export mode; never destructive.
            return cls(
                status=status,
                can_send_blasts=False,
                can_mutate_settings=False,
                can_import_recipients=False,
                raw=raw or {},
            )
        # Unknown: fail closed to read-only.
        return cls(
            status=EntitlementStatus.UNKNOWN,
            can_send_blasts=False,
            can_mutate_settings=False,
            can_import_recipients=False,
            raw=raw or {},
        )


@dataclass
class _CacheEntry:
    entitlement: Entitlement
    etag: str | None
    fetched_at: float
    last_success_at: float
    cache_key: tuple[str | None, str | None]


class EntitlementClient:
    """Fetches the org's herald entitlement with ETag + 10-minute TTL caching.

    On network failure within the 24-hour grace window, the last successfully
    cached entitlement is honored (DEC-003 §5). Beyond the grace window the
    client fails closed to read-only (UNKNOWN).
    """

    def __init__(
        self,
        settings: HeraldSettings,
        cache_ttl_seconds: int = CACHE_TTL_SECONDS,
        outage_grace_seconds: int = OUTAGE_GRACE_SECONDS,
        runtime_config_resolver: Callable[[], OIDCRuntimeConfig] | None = None,
    ) -> None:
        self._settings = settings
        self._runtime_config_resolver = runtime_config_resolver
        self._cache_ttl = cache_ttl_seconds
        self._grace = outage_grace_seconds
        self._cache: _CacheEntry | None = None

    def current(self, now: float | None = None) -> Entitlement:
        """Return the current entitlement; zero network calls in standalone mode."""
        config = self._config()
        if config.provider == "georg" and (
            config.configuration_error or not config.platform_enabled
        ):
            return Entitlement.from_status(EntitlementStatus.UNKNOWN)
        if not config.platform_enabled:
            return Entitlement.from_status(EntitlementStatus.STANDALONE)
        current = time.time() if now is None else now
        cache_key = (config.platform_api_url, config.platform_org_id)
        if (
            self._cache is not None
            and self._cache.cache_key == cache_key
            and current - self._cache.fetched_at < self._cache_ttl
        ):
            return self._cache.entitlement
        try:
            return self._fetch(current)
        except (httpx.HTTPError, ValueError, KeyError):
            return self._fallback(current)

    def _config(self) -> OIDCRuntimeConfig:
        if self._runtime_config_resolver is not None:
            return self._runtime_config_resolver()
        return OIDCRuntimeConfig(
            provider="georg" if self._settings.platform_enabled else "disabled",
            issuer=self._settings.platform_oidc_issuer,
            client_id=self._settings.platform_oidc_client_id,
            client_secret=self._settings.platform_oidc_client_secret,
            platform_org_id=self._settings.platform_org_id,
            platform_api_url=self._settings.platform_api_url,
        )

    def _fetch(self, now: float) -> Entitlement:
        config = self._config()
        url = f"{config.platform_api_url}/v1/orgs/{config.platform_org_id}/entitlements/herald"
        headers: dict[str, str] = {}
        cache_key = (config.platform_api_url, config.platform_org_id)
        if self._cache is not None and self._cache.cache_key == cache_key and self._cache.etag:
            headers["If-None-Match"] = self._cache.etag
        response = httpx.get(url, headers=headers, timeout=10.0)
        if (
            response.status_code == 304
            and self._cache is not None
            and self._cache.cache_key == cache_key
        ):
            self._cache = _CacheEntry(
                entitlement=self._cache.entitlement,
                etag=self._cache.etag,
                fetched_at=now,
                last_success_at=now,
                cache_key=cache_key,
            )
            return self._cache.entitlement
        response.raise_for_status()
        data = response.json()
        try:
            status = EntitlementStatus(data["status"])
        except ValueError:
            status = EntitlementStatus.UNKNOWN
        entitlement = Entitlement.from_status(status, raw=data)
        self._cache = _CacheEntry(
            entitlement=entitlement,
            etag=response.headers.get("etag"),
            fetched_at=now,
            last_success_at=now,
            cache_key=cache_key,
        )
        return entitlement

    def _fallback(self, now: float) -> Entitlement:
        config = self._config()
        cache_key = (config.platform_api_url, config.platform_org_id)
        if (
            self._cache is not None
            and self._cache.cache_key == cache_key
            and now - self._cache.last_success_at < self._grace
        ):
            return self._cache.entitlement
        # Outage beyond grace or never fetched: fail closed read-only.
        return Entitlement.from_status(EntitlementStatus.UNKNOWN)
