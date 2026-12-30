import secrets
import warnings
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class HeraldSettings(BaseSettings):
    """Runtime settings with safe standalone defaults."""

    model_config = SettingsConfigDict(env_prefix="HERALD_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./data/herald.db"
    data_dir: Path = Path("./data")
    source_tarball_path: Path = Path("/app/source.tar.gz")
    base_url: str = "http://localhost:8000"
    secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    @model_validator(mode="after")
    def warn_on_ephemeral_secret_key(self) -> "HeraldSettings":
        # Pydantic does not expose whether a default_factory or env var supplied the value,
        # so explicit configuration is recommended here whenever the app starts.
        if not self.__pydantic_fields_set__.intersection({"secret_key"}):
            warnings.warn(
                "HERALD_SECRET_KEY is unset; using an ephemeral development key. "
                "Encrypted data will not survive process restarts.",
                UserWarning,
                stacklevel=2,
            )
        return self

    max_recipients_per_blast: int = Field(default=500, ge=1)
    max_spend_usd_per_blast: float = Field(default=25.0, ge=0)
    default_cps: float = Field(default=2.0, gt=0)
    recipient_retention_days: int = Field(default=14, ge=1)
    idle_sanity_timeout_minutes: int = Field(default=120, ge=1)
    sms_reconcile_lookback_days: int = Field(default=30, ge=1)
    # Herald starts voice-only by default (owner-approved 2026-12-26). All SMS
    # code, schema, and webhooks remain intact; setting HERALD_SMS_ENABLED=true
    # restores full SMS functionality.
    sms_enabled: bool = False

    mpc_restart_window_seconds: int = Field(default=20, ge=1)
    mpc_max_restarts: int = Field(default=3, ge=0)

    # Dial-in phone recording (DEC-005 v3). Hidden/inert when dialin_number is unset.
    dialin_number: str | None = None
    dialin_router_url: str | None = None
    dialin_router_secret: str | None = None
    dialin_pin_ttl_minutes: int = Field(default=15, ge=1, le=60)

    # Guest recording inbox guardrails (ADR 0005).
    inbox_max_pending: int = Field(default=20, ge=1, le=100)
    inbox_max_per_hour: int = Field(default=10, ge=1, le=100)
    inbox_retention_days: int = Field(default=7, ge=1, le=30)

    oidc_provider: str | None = None
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_allowed_domain: str | None = None

    platform_oidc_issuer: str | None = None
    platform_oidc_client_id: str | None = None
    platform_oidc_client_secret: str | None = None
    platform_org_id: str | None = None
    platform_api_url: str | None = None

    @property
    def platform_enabled(self) -> bool:
        explicit_provider = (self.oidc_provider or "").strip().lower()
        if explicit_provider in ("disabled", "custom"):
            return False
        client_id = self.platform_oidc_client_id
        if explicit_provider == "georg":
            client_id = self.oidc_client_id or self.platform_oidc_client_id
        # Issuer and Platform API URL are not required here: the Georg preset
        # defaults them to the canonical locked endpoints (id.georg.church,
        # api.georg.church) in herald.auth.oidc_config.
        client = (client_id or '').strip()
        org = (self.platform_org_id or '').strip()
        return bool(client and org)

    @property
    def mode(self) -> str:
        return "platform" if self.platform_enabled else "standalone"
