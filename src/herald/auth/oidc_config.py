"""Runtime OIDC provider resolution for DEC-003 v2.

Environment variables take precedence over Settings UI persistence. Setting
``HERALD_OIDC_PROVIDER`` (including ``disabled``) is an explicit operator choice.
When it is absent, complete legacy ``HERALD_PLATFORM_OIDC_*`` configuration is
interpreted as the ``georg`` provider for backwards compatibility; otherwise the
encrypted ``ChurchSettings`` row is used.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from herald.config import HeraldSettings
from herald.db.models import ChurchSettings
from herald.security.crypto import SecretBox

VALID_PROVIDERS = {"disabled", "georg", "custom"}

# Canonical Georg Platform endpoints locked in georg-architecture DEC-003/DEC-004.
# The Georg preset uses these when an operator does not override them explicitly.
GEORG_OIDC_ISSUER = "https://id.georg.church"
GEORG_PLATFORM_API_URL = "https://api.georg.church"


def _georg_default(value: str | None, canonical: str) -> str | None:
    return _clean(value) or canonical


@dataclass(frozen=True)
class OIDCRuntimeConfig:
    provider: str = "disabled"
    issuer: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    allowed_domain: str | None = None
    platform_org_id: str | None = None
    platform_api_url: str | None = None
    source: str = "default"
    configuration_error: bool = False

    @property
    def enabled(self) -> bool:
        if self.configuration_error:
            return False
        if self.provider == "custom":
            return bool(self.issuer and self.client_id)
        if self.provider == "georg":
            return bool(
                self.issuer and self.client_id and self.platform_org_id and self.platform_api_url
            )
        return False

    @property
    def platform_enabled(self) -> bool:
        return bool(
            self.provider == "georg"
            and self.enabled
            and self.platform_org_id
            and self.platform_api_url
        )

    @property
    def mode(self) -> str:
        return "platform" if self.platform_enabled else "standalone"


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def env_oidc_config(settings: HeraldSettings) -> OIDCRuntimeConfig | None:
    """Return explicit/backwards-compatible env config, or None when DB may be used."""
    explicit = _clean(settings.oidc_provider)
    if explicit is not None:
        provider = explicit.lower()
        if provider not in VALID_PROVIDERS:
            return OIDCRuntimeConfig(provider="disabled", source="env")
        if provider == "georg":
            return OIDCRuntimeConfig(
                provider="georg",
                issuer=_georg_default(
                    _clean(settings.oidc_issuer) or settings.platform_oidc_issuer,
                    GEORG_OIDC_ISSUER,
                ),
                client_id=(
                    _clean(settings.oidc_client_id) or _clean(settings.platform_oidc_client_id)
                ),
                client_secret=_clean(settings.oidc_client_secret)
                or _clean(settings.platform_oidc_client_secret),
                allowed_domain=_clean(settings.oidc_allowed_domain),
                platform_org_id=_clean(settings.platform_org_id),
                platform_api_url=_georg_default(settings.platform_api_url, GEORG_PLATFORM_API_URL),
                source="env",
            )
        if provider == "custom":
            return OIDCRuntimeConfig(
                provider="custom",
                issuer=_clean(settings.oidc_issuer),
                client_id=_clean(settings.oidc_client_id),
                client_secret=_clean(settings.oidc_client_secret),
                allowed_domain=_clean(settings.oidc_allowed_domain),
                source="env",
            )
        return OIDCRuntimeConfig(provider="disabled", source="env")

    # DEC-003 v1 backwards compatibility: complete legacy platform env vars imply Georg.
    if settings.platform_enabled:
        return OIDCRuntimeConfig(
            provider="georg",
            issuer=_georg_default(settings.platform_oidc_issuer, GEORG_OIDC_ISSUER),
            client_id=_clean(settings.platform_oidc_client_id),
            client_secret=_clean(settings.platform_oidc_client_secret),
            platform_org_id=_clean(settings.platform_org_id),
            platform_api_url=_georg_default(settings.platform_api_url, GEORG_PLATFORM_API_URL),
            source="legacy-env",
        )
    return None


def database_oidc_config(session: Session, settings: HeraldSettings) -> OIDCRuntimeConfig:
    church = session.execute(select(ChurchSettings).limit(1)).scalars().first()
    if church is None:
        return OIDCRuntimeConfig()
    provider = (church.oidc_provider or "disabled").lower()
    if provider not in VALID_PROVIDERS:
        provider = "disabled"
    secret: str | None = None
    configuration_error = False
    if church.oidc_client_secret_enc:
        try:
            secret = SecretBox(settings.secret_key).decrypt(church.oidc_client_secret_enc)
        except Exception:
            # Fail closed without downgrading a configured Georg deployment to
            # unrestricted standalone operation.
            configuration_error = True
    is_georg = provider == "georg"
    return OIDCRuntimeConfig(
        provider=provider,
        issuer=(
            _georg_default(church.oidc_issuer, GEORG_OIDC_ISSUER)
            if is_georg
            else _clean(church.oidc_issuer)
        ),
        client_id=_clean(church.oidc_client_id),
        client_secret=secret,
        allowed_domain=_clean(church.oidc_allowed_domain),
        platform_org_id=_clean(church.oidc_platform_org_id),
        platform_api_url=(
            _georg_default(church.oidc_platform_api_url, GEORG_PLATFORM_API_URL)
            if is_georg
            else _clean(church.oidc_platform_api_url)
        ),
        source="database",
        configuration_error=configuration_error,
    )


def resolve_oidc_config(
    settings: HeraldSettings,
    session_factory: sessionmaker[Session] | None = None,
) -> OIDCRuntimeConfig:
    env = env_oidc_config(settings)
    if env is not None:
        return env
    if session_factory is None:
        return OIDCRuntimeConfig()
    try:
        with session_factory() as session:
            return database_oidc_config(session, settings)
    except Exception:
        # Settings storage must never make the application unbootable.
        return OIDCRuntimeConfig()
