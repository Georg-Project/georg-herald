"""Full FastAPI application wiring for Herald.

Boots standalone with zero Georg Platform environment variables (DEC-002):
SQLite in WAL mode, local auth, and a lazily-resolved BYO Plivo provider whose
credentials are decrypted from ``ChurchSettings`` only when a call is placed.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from herald import __version__
from herald.audio.dialin import DialInRecordingService, DialInRouterClient
from herald.audio.guest import GuestRecordingService
from herald.audio.service import AudioService, CommandRunner
from herald.auth.entitlements import EntitlementClient
from herald.auth.oidc_config import OIDCRuntimeConfig, resolve_oidc_config
from herald.auth.platform_oidc import StateStore
from herald.blasts.orchestrator import BlastOrchestrator
from herald.config import HeraldSettings
from herald.db.models import ChurchSettings
from herald.db.session import create_database_engine, create_session_factory
from herald.dnc.service import DncService
from herald.idle import evaluate_idle_readiness
from herald.providers.plivo import ByoPlivoProvider
from herald.providers.telephony import (
    CallerIdVerificationResult,
    DndBlockedSmsRecord,
    MpcCallResult,
    SmsResult,
    TelephonyProvider,
    TenDlcReadiness,
)
from herald.security.crypto import SecretBox
from herald.sms.reconcile import plivo_sms_configured, reconcile_dnd_blocked_sms
from herald.web.routes import RedirectToLoginError, create_ui_router
from herald.web.webhooks import create_webhooks_router


class TelephonyNotConfiguredError(RuntimeError):
    """Raised when a telephony operation is attempted without Plivo credentials."""


def resolve_plivo_credentials(
    session_factory: sessionmaker[Session], settings: HeraldSettings
) -> tuple[str, str] | None:
    """Decrypt (auth_id, auth_token) from ChurchSettings, or None if unconfigured."""
    box = SecretBox(settings.secret_key)
    with session_factory() as session:
        church = session.execute(select(ChurchSettings).limit(1)).scalars().first()
        if church is None or not church.plivo_auth_id_enc or not church.plivo_auth_token_enc:
            return None
        try:
            return box.decrypt(church.plivo_auth_id_enc), box.decrypt(church.plivo_auth_token_enc)
        except Exception:
            return None


def telephony_provider_name(session_factory: sessionmaker[Session]) -> str:
    """Configured telephony provider selector (``plivo`` default, ADR 0006)."""
    with session_factory() as session:
        church = session.execute(select(ChurchSettings).limit(1)).scalars().first()
        if church is None:
            return "telnyx"
        name = str(church.telephony_provider or "").strip().lower()
        if name == "plivo":
            return "plivo"
        return "telnyx"


def resolve_telnyx_credentials(
    session_factory: sessionmaker[Session], settings: HeraldSettings
) -> tuple[str, str, str] | None:
    """Decrypt (api_key, connection_id, public_key) from ChurchSettings."""
    box = SecretBox(settings.secret_key)
    with session_factory() as session:
        church = session.execute(select(ChurchSettings).limit(1)).scalars().first()
        if church is None or not church.telnyx_api_key_enc or not church.telnyx_connection_id:
            return None
        try:
            api_key = box.decrypt(church.telnyx_api_key_enc)
            public_key = (
                box.decrypt(church.telnyx_public_key_enc)
                if church.telnyx_public_key_enc
                else ""
            )
        except Exception:
            return None
        return api_key, str(church.telnyx_connection_id), public_key


class LazyPlivoProvider:
    """TelephonyProvider facade resolving BYO Plivo credentials per operation.

    Credentials live encrypted in the database and can change at runtime, so the
    provider is reconstructed (cheaply) whenever they rotate. Nothing is logged.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: HeraldSettings,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._cached_key: tuple[str, str] | None = None
        self._cached_provider: ByoPlivoProvider | None = None

    def _provider(self) -> TelephonyProvider:
        creds = resolve_plivo_credentials(self._session_factory, self._settings)
        if creds is None:
            raise TelephonyNotConfiguredError(
                "Plivo credentials are not configured; save them in Church Settings first"
            )
        if creds != self._cached_key:
            self._cached_key = creds
            self._cached_provider = ByoPlivoProvider(creds[0], creds[1])
        assert self._cached_provider is not None
        return self._cached_provider

    async def start_mpc_call(
        self, to_e164: str, caller_id: str, answer_url: str, stay_alone: bool = True
    ) -> MpcCallResult:
        return await self._provider().start_mpc_call(to_e164, caller_id, answer_url, stay_alone)

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None:
        await self._provider().play_mpc_audio(mpc_name, call_uuid, audio_url)

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None:
        await self._provider().stop_mpc_audio(mpc_name, call_uuid)

    async def end_mpc(self, mpc_name: str) -> None:
        await self._provider().end_mpc(mpc_name)

    async def create_conference(self, call_control_id: str, name: str) -> str:
        # Telnyx-only provider extension; present so Telnyx voice webhooks can
        # anchor answered legs regardless of which facade variant is wired.
        provider = cast(Any, self._provider())
        conference_id: str = await provider.create_conference(call_control_id, name)
        return conference_id

    async def hangup_call(self, call_uuid: str) -> None:
        provider = cast(Any, self._provider())
        await provider.hangup_call(call_uuid)

    async def send_sms(
        self,
        to_e164: str,
        from_number: str,
        body: str,
        status_callback_url: str | None = None,
    ) -> SmsResult:
        provider = cast(Any, self._provider())
        result: SmsResult = await provider.send_sms(
            to_e164, from_number, body, status_callback_url=status_callback_url
        )
        return result

    async def list_dnd_blocked_messages(
        self, since: datetime, from_number: str | None = None
    ) -> list[DndBlockedSmsRecord]:
        return await self._provider().list_dnd_blocked_messages(since, from_number)

    async def initiate_caller_id_verification(
        self, phone_e164: str, method: str = "call", extension: str | None = None
    ) -> CallerIdVerificationResult:
        provider = cast(Any, self._provider())
        verification: CallerIdVerificationResult = (
            await provider.initiate_caller_id_verification(phone_e164, method, extension)
        )
        return verification

    async def verify_caller_id_otp(self, verification_id: str, otp: str) -> bool:
        return await self._provider().verify_caller_id_otp(verification_id, otp)

    async def check_10dlc_readiness(self, from_number: str) -> TenDlcReadiness:
        return await self._provider().check_10dlc_readiness(from_number)

    def verify_webhook_signature(
        self,
        url: str,
        body: bytes,
        signature: str | None,
        auth_token: str,
        nonce: str | None = None,
        params: dict[str, str] | None = None,
    ) -> bool:
        # Signature verification is credential-independent HMAC logic; delegate
        # to the instance-free implementation shared with ByoPlivoProvider.
        from herald.providers.plivo import verify_webhook_signature as verify_signature

        return verify_signature(url, body, signature, auth_token, nonce, params)


class LazyTelephonyProvider(LazyPlivoProvider):
    """TelephonyProvider facade dispatching to BYO Plivo or BYO Telnyx.

    The active provider is chosen per operation from
    ``ChurchSettings.telephony_provider`` (default ``plivo``, ADR 0006), so a
    provider switch in Settings takes effect without a restart. Webhook
    signature verification remains scheme-specific: Plivo webhooks verify
    through this facade's HMAC logic, while Telnyx webhooks verify Ed25519
    separately in the webhooks router.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: HeraldSettings,
    ) -> None:
        super().__init__(session_factory, settings)
        self._cached_telnyx_key: tuple[str, str, str] | None = None
        self._cached_telnyx: object | None = None

    def _provider(self) -> TelephonyProvider:
        if telephony_provider_name(self._session_factory) == "telnyx":
            from herald.providers.telnyx import ByoTelnyxProvider

            creds = resolve_telnyx_credentials(self._session_factory, self._settings)
            if creds is None:
                raise TelephonyNotConfiguredError(
                    "Telnyx credentials are not configured; save them in Church Settings first"
                )
            if creds != self._cached_telnyx_key:
                self._cached_telnyx_key = creds
                self._cached_telnyx = ByoTelnyxProvider(creds[0], creds[1], creds[2])
            return cast(TelephonyProvider, self._cached_telnyx)
        return super()._provider()

    def for_telnyx(self) -> TelephonyProvider:
        """Telnyx provider regardless of the currently selected provider.

        Telnyx webhook callbacks concern calls that were placed through Telnyx
        even if an administrator switched providers mid-flight, so Telnyx
        webhook handlers must not follow the per-operation dispatch.
        """
        from herald.providers.telnyx import ByoTelnyxProvider

        creds = resolve_telnyx_credentials(self._session_factory, self._settings)
        if creds is None:
            raise TelephonyNotConfiguredError(
                "Telnyx credentials are not configured; save them in Church Settings first"
            )
        if creds != self._cached_telnyx_key:
            self._cached_telnyx_key = creds
            self._cached_telnyx = ByoTelnyxProvider(creds[0], creds[1], creds[2])
        return cast(TelephonyProvider, self._cached_telnyx)


def create_app(
    settings: HeraldSettings | None = None,
    telephony_factory: Callable[[], TelephonyProvider] | None = None,
    audio_runner: CommandRunner | None = None,
    entitlement_client: EntitlementClient | None = None,
    dialin_http_client: httpx.AsyncClient | None = None,
    dialin_router_client: DialInRouterClient | None = None,
) -> FastAPI:
    app_settings = settings or HeraldSettings()

    app_settings.data_dir.mkdir(parents=True, exist_ok=True)
    # Migrate (not create_all) so the alembic ledger stays authoritative and
    # the break-glass CLI never tries to recreate existing tables.
    from herald.auth.cli import run_migrations

    run_migrations(app_settings)
    engine = create_database_engine(app_settings)
    session_factory = create_session_factory(engine)

    orchestrator = BlastOrchestrator(app_settings)
    audio_service = AudioService(app_settings, runner=audio_runner)
    guest_recording_service = GuestRecordingService(app_settings, audio_service)
    dialin_service = DialInRecordingService(
        app_settings,
        audio_service,
        router_client=dialin_router_client,
        http_client=dialin_http_client,
    )
    dnc_service = DncService(app_settings.secret_key)
    def runtime_oidc_config() -> OIDCRuntimeConfig:
        return resolve_oidc_config(app_settings, session_factory)

    entitlements = entitlement_client or EntitlementClient(
        app_settings, runtime_config_resolver=runtime_oidc_config
    )
    oidc_state_store = StateStore()

    lazy_plivo = LazyTelephonyProvider(session_factory, app_settings)

    def resolve_telephony() -> TelephonyProvider:
        if telephony_factory is not None:
            return telephony_factory()
        return lazy_plivo

    def auth_token_getter() -> str:
        creds = resolve_plivo_credentials(session_factory, app_settings)
        return creds[1] if creds else ""

    def telnyx_public_key_getter() -> str:
        creds = resolve_telnyx_credentials(session_factory, app_settings)
        return creds[2] if creds else ""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # PII TTL purge on startup and hourly thereafter; failures never block boot.
        import asyncio as _asyncio

        def run_purge() -> None:
            try:
                with session_factory() as session:
                    orchestrator.purge_expired_recipients(session)
                    dialin_service.purge_expired_sessions(session)
                    guest_recording_service.purge_expired_submissions(session)
                    session.commit()
            except Exception:
                pass

        run_purge()

        async def run_startup_reconcile() -> None:
            try:
                with session_factory() as session:
                    if app_settings.sms_enabled and plivo_sms_configured(session):
                        await reconcile_dnd_blocked_sms(session, app_settings, resolve_telephony())
                        session.commit()
            except Exception as exc:
                # HTTP exceptions embed request URLs, and Plivo URLs contain the
                # account auth ID. Log only the exception type, never its text/URL.
                logging.getLogger(__name__).warning(
                    "startup SMS DND reconciliation failed: %s", type(exc).__name__
                )

        await run_startup_reconcile()
        stop_purge = _asyncio.Event()

        async def purge_loop() -> None:
            # Hourly cadence keeps expired recipient PII from outliving its
            # retention deadline while the process stays up.
            import contextlib as _contextlib

            while not stop_purge.is_set():
                with _contextlib.suppress(_asyncio.TimeoutError):
                    await _asyncio.wait_for(stop_purge.wait(), timeout=3600.0)
                if stop_purge.is_set():
                    break
                await _asyncio.to_thread(run_purge)

        purge_task = _asyncio.create_task(purge_loop())
        try:
            yield
        finally:
            stop_purge.set()
            purge_task.cancel()
            engine.dispose()

    app = FastAPI(title="Herald", version=__version__, lifespan=lifespan)
    app.mount(
        "/static",
        StaticFiles(directory=Path(__file__).parent / "static"),
        name="static",
    )
    app.state.settings = app_settings
    app.state.session_factory = session_factory
    app.state.orchestrator = orchestrator
    app.state.audio_service = audio_service
    app.state.dialin_service = dialin_service
    app.state.guest_recording_service = guest_recording_service
    app.state.dnc_service = dnc_service
    app.state.entitlement_client = entitlements

    @app.exception_handler(RedirectToLoginError)
    async def redirect_to_login_handler(request: Request, _exc: RedirectToLoginError):  # type: ignore[no-untyped-def]
        return RedirectResponse("/login", status_code=303)

    @app.get("/healthz")
    def healthz() -> dict[str, object]:
        with session_factory() as session:
            readiness = evaluate_idle_readiness(
                session,
                sanity_timeout_minutes=app_settings.idle_sanity_timeout_minutes,
            )
        return {
            "status": "ok",
            "version": __version__,
            "mode": runtime_oidc_config().mode,
            "idle_safe": readiness.idle_safe,
            "active_blasts": readiness.active_blasts,
            "in_flight_recipients": readiness.in_flight_recipients,
            "wedged_blasts": readiness.wedged_blasts,
            "active_dialin_sessions": readiness.active_dialin_sessions,
        }

    @app.get("/source.tar.gz")
    def source_tarball() -> FileResponse:
        tarball = app_settings.source_tarball_path
        if not tarball.is_file():
            raise HTTPException(
                status_code=404,
                detail="Source tarball is not available in this environment",
            )
        return FileResponse(
            tarball,
            media_type="application/gzip",
            filename=f"georg-herald-{__version__}-source.tar.gz",
        )

    webhooks_router = create_webhooks_router(
        session_factory=session_factory,
        settings=app_settings,
        telephony=resolve_telephony(),
        dnc_service=dnc_service,
        auth_token_getter=auth_token_getter if telephony_factory is None else None,
        telnyx_public_key_getter=telnyx_public_key_getter,
        plivo_auth_token="test-auth-token" if telephony_factory is not None else "",
        dialin_service=dialin_service,
    )
    app.include_router(webhooks_router)

    ui_router = create_ui_router(
        session_factory=session_factory,
        settings=app_settings,
        telephony_resolver=resolve_telephony,
        orchestrator=orchestrator,
        audio_service=audio_service,
        dnc_service=dnc_service,
        entitlement_client=entitlements,
        oidc_state_store=oidc_state_store,
        dialin_service=dialin_service,
    )
    app.include_router(ui_router)

    return app
