"""Server-rendered web UI router: auth, dashboard, settings, audio, blasts, DNC.

All state-changing POST routes validate a session-derived CSRF token. Raw phone
numbers are masked in every rendered page; encrypted credentials are never echoed
back into HTML.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Form, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.datastructures import UploadFile as StarletteUploadFile

from herald.audio.dialin import DialInRecordingService, PinCollisionError
from herald.audio.guest import (
    GuestRecordingService,
    GuestRequestInactiveError,
    GuestSubmissionError,
    expire_requests,
    generate_guest_token,
    guest_form_token,
    hash_dropbox_token,
    hash_request_token,
    hash_standing_pin,
    sign_inbox_media_token,
    verify_guest_form_token,
)
from herald.audio.service import AudioService, AudioValidationError, build_signed_media_url
from herald.auth.entitlements import Entitlement, EntitlementClient
from herald.auth.oidc_config import (
    GEORG_OIDC_ISSUER,
    OIDCRuntimeConfig,
    env_oidc_config,
    resolve_oidc_config,
)
from herald.auth.passwords import verify_password
from herald.auth.platform_oidc import (
    JWKSCache,
    OIDCError,
    StateStore,
    build_authorization_url,
    build_logout_url,
    map_platform_role,
    oauth_basic_authorization_header,
    platform_role_from_claims,
    validate_oidc_id_token,
)
from herald.auth.sessions import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    decode_session,
    decode_session_auth_method,
    encode_session,
)
from herald.blasts.orchestrator import (
    BlastCapExceededError,
    BlastOrchestrator,
    BlastStateError,
)
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    AudioSource,
    Blast,
    BlastChannel,
    BlastRecipient,
    BlastStatus,
    CallerIdAttestation,
    ChurchSettings,
    DialInRecordingSession,
    DialInSessionStatus,
    DncChannel,
    DncSource,
    RecipientStatus,
    RecordingRequest,
    RecordingRequestStatus,
    RecordingSubmission,
    RecordingSubmissionStatus,
    Sms10DlcStatus,
    User,
    UserRole,
    utc_now,
)
from herald.dnc.service import DncService
from herald.ingestion.csv_import import GenericCsvProvider, PhoneFilterMode, RealmCsvProvider
from herald.ingestion.normalize import format_phone_display, normalize_phone
from herald.ingestion.pasted import extract_from_text
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import TelephonyProvider
from herald.providers.telnyx import telnyx_error_detail
from herald.security.crypto import SecretBox

TEMPLATES_DIR = Path(__file__).parent / "templates"

logger = logging.getLogger(__name__)

_PHONE_LIKE = re.compile(r"\+\d{7,15}")


def _redact_phones(text: str) -> str:
    """Strip E.164-like number strings so provider errors never leak them."""
    return _PHONE_LIKE.sub("[number]", text)


def _test_call_provider_error(exc: httpx.HTTPStatusError, church: Any) -> str:
    """Build a user-facing, phone-number-free message for a provider rejection."""
    status = exc.response.status_code
    detail = _redact_phones(telnyx_error_detail(exc))
    suffix = f" {detail}" if detail else ""
    if status == 401:
        return (
            "Telephony credentials were rejected (401). "
            "An administrator needs to check the provider credentials under "
            "Settings → Telephony & Caller ID."
        )
    if (
        status == 403
        and church is not None
        and church.caller_id_attestation == CallerIdAttestation.UNKNOWN
    ):
        return (
            f"Test call rejected by telephony provider (403{suffix}). "
            "Your church Caller ID hasn't been verified yet — an administrator "
            "needs to verify it under Settings → Telephony & Caller ID → Voice caller ID."
        )
    return f"Test call failed ({status}: {detail or 'provider error'})."


class RedirectToLoginError(Exception):
    """Raised by UI auth dependencies when no valid session exists."""


def csrf_token_for(session_token: str, secret_key: str) -> str:
    """Derive a stateless CSRF token bound to the signed session cookie."""
    return hmac.new(
        secret_key.encode(), b"herald-csrf-v1" + session_token.encode(), hashlib.sha256
    ).hexdigest()


def create_ui_router(
    *,
    session_factory: sessionmaker[Session],
    settings: HeraldSettings,
    telephony_resolver: Callable[[], TelephonyProvider],
    orchestrator: BlastOrchestrator,
    audio_service: AudioService,
    dnc_service: DncService,
    entitlement_client: EntitlementClient,
    oidc_state_store: StateStore | None = None,
    dialin_service: DialInRecordingService | None = None,
) -> APIRouter:
    router = APIRouter()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    box = SecretBox(settings.secret_key)
    guest_service = GuestRecordingService(settings, audio_service)
    jwks_caches: dict[str, JWKSCache] = {}

    # -- helpers ----------------------------------------------------------

    def current_user(request: Request) -> User | None:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if not token:
            return None
        user_id = decode_session(token, settings.secret_key)
        if user_id is None:
            return None
        with session_factory() as session:
            user = session.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
            if user is None or not user.is_active:
                return None
            session.expunge(user)
            return user

    def require_user(request: Request) -> User:
        user = current_user(request)
        if user is None:
            raise RedirectToLoginError()
        return user

    def require_role(request: Request, minimum: UserRole) -> User:
        user = require_user(request)
        order = {UserRole.VIEWER: 0, UserRole.SENDER: 1, UserRole.ADMIN: 2}
        if order.get(user.role, -1) < order[minimum]:
            raise PermissionError("insufficient role")
        return user

    PRE_AUTH_COOKIE = "herald_preauth"

    def ensure_preauth_cookie(request: Request, response: Response) -> str:
        import secrets as _secrets

        value = request.cookies.get(PRE_AUTH_COOKIE)
        if not value:
            value = _secrets.token_urlsafe(24)
            response.set_cookie(
                PRE_AUTH_COOKIE, value, httponly=True, samesite="lax", max_age=3600
            )
        return value

    def login_csrf_token(request: Request) -> str:
        # Pre-auth CSRF token bound to a random per-browser cookie, so a login
        # form rendered for one browser cannot be replayed from another.
        value = request.cookies.get(PRE_AUTH_COOKIE) or "anonymous"
        return csrf_token_for(f"preauth:{value}", settings.secret_key)

    def verify_csrf_or_403(request: Request, provided: str | None) -> None:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token is None:
            preauth = request.cookies.get(PRE_AUTH_COOKIE) or "anonymous"
            token = f"preauth:{preauth}"
        expected = csrf_token_for(token, settings.secret_key)
        if not provided or not hmac.compare_digest(provided, expected):
            raise PermissionError("invalid or missing CSRF token")

    def entitlement() -> Entitlement:
        return entitlement_client.current()

    def context(request: Request, user: User | None, **extra: object) -> dict[str, object]:
        token = request.cookies.get(SESSION_COOKIE_NAME) or "anonymous"
        ent = entitlement()
        base: dict[str, object] = {
            "request": request,
            "user": user,
            "csrf_token": csrf_token_for(token, settings.secret_key),
            "suspended_banner": ent.status.value == "suspended",
            "can_write": ent.can_send_blasts,
            "sms_enabled": settings.sms_enabled,
        }
        base.update(extra)
        return base

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def get_church(session: Session) -> ChurchSettings | None:
        return session.execute(select(ChurchSettings).limit(1)).scalars().first()

    def decrypt_or_none(ciphertext: bytes | None) -> str | None:
        if not ciphertext:
            return None
        try:
            return box.decrypt(ciphertext)
        except Exception:
            return None

    def effective_dialin_number(session: Session | None = None) -> str | None:
        if settings.dialin_number:
            return settings.dialin_number
        if session is not None:
            church = get_church(session)
            return decrypt_or_none(church.telnyx_dialin_number_enc) if church else None
        with session_factory() as new_session:
            church = get_church(new_session)
            return decrypt_or_none(church.telnyx_dialin_number_enc) if church else None

    def oidc_runtime() -> OIDCRuntimeConfig:
        return resolve_oidc_config(settings, session_factory)

    def oidc_template_state(config: OIDCRuntimeConfig) -> dict[str, object]:
        return {
            "oidc_enabled": config.enabled,
            "oidc_provider": config.provider,
            "oidc_button_label": (
                "Sign in with Georg" if config.provider == "georg" else "Sign in with SSO"
            ),
        }

    # -- auth --------------------------------------------------------------

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        response = templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "user": None,
                "csrf_token": login_csrf_token(request),
                **oidc_template_state(oidc_runtime()),
                "error": None,
                "suspended_banner": False,
                "flash": None,
            },
        )
        if PRE_AUTH_COOKIE not in request.cookies:
            # Set the cookie, then re-render the token bound to it.
            value = ensure_preauth_cookie(request, response)
            token = csrf_token_for(f"preauth:{value}", settings.secret_key)
            response = templates.TemplateResponse(
                request,
                "login.html",
                {
                    "request": request,
                    "user": None,
                    "csrf_token": token,
                    **oidc_template_state(oidc_runtime()),
                    "error": None,
                    "suspended_banner": False,
                    "flash": None,
                },
            )
            response.set_cookie(
                PRE_AUTH_COOKIE, value, httponly=True, samesite="lax", max_age=3600
            )
        return response

    @router.post("/login")
    def login_submit(
        request: Request,
        email: Annotated[str, Form()] = "",
        password: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        with session_factory() as session:
            user = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if (
                user is None
                or not user.is_active
                or user.password_hash is None
                or not verify_password(password, user.password_hash)
            ):
                return templates.TemplateResponse(
                    request,
                    "login.html",
                    {
                        "request": request,
                        "user": None,
                        "csrf_token": login_csrf_token(request),
                        **oidc_template_state(oidc_runtime()),
                        "error": "Invalid email or password.",
                        "suspended_banner": False,
                        "flash": None,
                    },
                    status_code=401,
                )
            session_token = encode_session(
                user.id, settings.secret_key, auth_method="password"
            )
        response = redirect("/")
        response.set_cookie(
            SESSION_COOKIE_NAME,
            session_token,
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.base_url.startswith("https://"),
        )
        return response

    @router.post("/logout")
    async def logout(request: Request, csrf_token: Annotated[str, Form()] = "") -> Response:
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        user = current_user(request)
        target = "/login"
        # Platform mode: cascade to OIDC RP-Initiated Logout when the session
        # came from the Platform (local-only users skip the round trip).
        config = oidc_runtime()
        if config.provider == "georg" and config.enabled and user is not None and user.oidc_sub:
            try:
                discovery = await oidc_discovery(config)
                end_session = discovery.get("end_session_endpoint")
                if end_session:
                    target = build_logout_url(
                        end_session,
                        post_logout_redirect_uri=f"{settings.base_url}/login",
                    )
            except httpx.HTTPError:
                target = "/login"
        response = redirect(target)
        response.delete_cookie(SESSION_COOKIE_NAME)
        return response

    # -- OIDC (DEC-003 v2: disabled / Georg / custom) -------------------------

    async def oidc_discovery(config: OIDCRuntimeConfig) -> dict[str, Any]:
        assert config.issuer is not None
        url = f"{config.issuer.rstrip('/')}/.well-known/openid-configuration"
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url)
            response.raise_for_status()
            data = response.json()
            return dict(data)

    @router.get("/auth/oidc/login")
    async def oidc_login(request: Request) -> Response:
        config = oidc_runtime()
        if not config.enabled or oidc_state_store is None:
            return Response(status_code=404)
        try:
            discovery = await oidc_discovery(config)
        except httpx.HTTPError:
            return Response(status_code=502, content="OIDC discovery failed")
        entry = oidc_state_store.issue()
        redirect_uri = f"{settings.base_url}/auth/oidc/callback"
        url = build_authorization_url(
            settings,
            entry,
            discovery["authorization_endpoint"],
            redirect_uri,
            client_id=config.client_id,
        )
        response = redirect(url)
        # Bind the flow to the initiating browser so a callback replayed in a
        # different browser (login CSRF) is rejected.
        response.set_cookie(
            "herald_oidc_state",
            entry.state,
            httponly=True,
            samesite="lax",
            max_age=600,
            secure=settings.base_url.startswith("https://"),
        )
        return response

    @router.get("/auth/oidc/callback")
    async def oidc_callback(request: Request, code: str = "", state: str = "") -> Response:
        config = oidc_runtime()
        if not config.enabled or oidc_state_store is None:
            return Response(status_code=404)
        if request.cookies.get("herald_oidc_state") != state or not state:
            return Response(status_code=401, content="OIDC state mismatch")
        try:
            entry = oidc_state_store.consume(state)
            discovery = await oidc_discovery(config)
            redirect_uri = f"{settings.base_url}/auth/oidc/callback"
            token_data_form = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": config.client_id or "",
                "code_verifier": entry.code_verifier,
            }
            supported_methods = discovery.get("token_endpoint_auth_methods_supported")
            if isinstance(supported_methods, list):
                methods = {str(method) for method in supported_methods}
            else:
                # RFC 8414 default when the metadata member is omitted.
                methods = {"client_secret_basic"}
            token_headers = None
            if config.client_secret:
                if "client_secret_basic" in methods:
                    token_headers = {
                        "Authorization": oauth_basic_authorization_header(
                            config.client_id or "", config.client_secret
                        )
                    }
                else:
                    token_data_form["client_secret"] = config.client_secret
            async with httpx.AsyncClient(timeout=10.0) as client:
                token_response = await client.post(
                    discovery["token_endpoint"],
                    data=token_data_form,
                    headers=token_headers,
                )
                token_response.raise_for_status()
                token_data = token_response.json()
            jwks_uri = discovery["jwks_uri"]
            jwks = jwks_caches.get(jwks_uri)
            if jwks is None:
                jwks = JWKSCache(jwks_uri=jwks_uri)
                jwks_caches[jwks_uri] = jwks
            claims = validate_oidc_id_token(
                str(token_data["id_token"]), config, jwks, expected_nonce=entry.nonce
            )
            role = (
                map_platform_role(platform_role_from_claims(claims))
                if config.provider == "georg"
                else None
            )
        except (OIDCError, httpx.HTTPError, KeyError, ValueError):
            return Response(status_code=401, content="OIDC authentication failed")

        email_raw = str(claims.get("email") or "").strip()
        email = email_raw.lower()
        sub = str(claims.get("sub") or "")
        if not email or not sub:
            return Response(status_code=401, content="OIDC claims incomplete")
        with session_factory() as session:
            # Georg subjects are platform-scoped. Custom SSO must link by the
            # verified email instead: subject values are not unique across
            # independent issuers, so matching them would cross provider boundaries.
            user = None
            if config.provider == "georg":
                user = session.execute(
                    select(User).where(User.oidc_sub == sub)
                ).scalar_one_or_none()
            email_user = session.execute(
                select(User).where(User.email == email_raw)
            ).scalar_one_or_none()
            if email_user is None:
                email_matches = (
                    session.execute(select(User).where(func.lower(User.email) == email))
                    .scalars()
                    .all()
                )
                if len(email_matches) > 1:
                    return Response(status_code=401, content="OIDC account conflict")
                email_user = email_matches[0] if email_matches else None
            if user is not None and email_user is not None and user.id != email_user.id:
                return Response(status_code=401, content="OIDC account conflict")
            if user is None:
                user = email_user
            if user is None:
                # Fail closed for custom OIDC: new users are viewers unless an
                # administrator later promotes them. Georg roles remain pinned to
                # the platform claim mapping above.
                user = User(
                    email=email,
                    oidc_sub=sub if config.provider == "georg" else None,
                    role=role if role is not None else UserRole.VIEWER,
                    is_active=True,
                )
                session.add(user)
            else:
                if config.provider == "georg":
                    user.oidc_sub = sub
                    if role is not None:
                        user.role = role
                # Custom OIDC deliberately preserves an existing local role.
            session.commit()
            session.refresh(user)
            session_token = encode_session(user.id, settings.secret_key, auth_method="oidc")
        response = redirect("/")
        response.set_cookie(
            SESSION_COOKIE_NAME,
            session_token,
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.base_url.startswith("https://"),
        )
        response.delete_cookie("herald_oidc_state")
        return response

    # -- setup funnel (2-step gate) ------------------------------------------

    def church_setup_state(church: ChurchSettings | None) -> str:
        """Classify the church into the setup funnel: unconfigured / unverified / ready."""
        if church is None:
            return "unconfigured"
        if (church.telephony_provider or "telnyx") == "plivo":
            configured = bool(
                church.plivo_auth_id_enc
                and church.plivo_auth_token_enc
                and church.default_caller_id
            )
        else:
            configured = bool(
                church.telnyx_api_key_enc
                and church.default_caller_id
                and church.telnyx_connection_id
            )
        if not configured:
            return "unconfigured"
        if (church.telephony_provider or "telnyx") == "plivo":
            # Caller-ID verification is a Telnyx-only flow; Plivo churches use
            # Plivo-owned numbers and have no verification step to complete.
            return "ready"
        if church.caller_id_attestation == CallerIdAttestation.UNKNOWN:
            return "unverified"
        return "ready"

    def current_setup_state() -> str:
        with session_factory() as session:
            return church_setup_state(get_church(session))

    def setup_gate_response(request: Request, user: User) -> Response | None:
        """Gate app pages behind the 2-step setup funnel.

        Admins are redirected to the focused setup page; other signed-in users
        see a clean setup-in-progress message. Returns None when setup is done.
        """
        state = current_setup_state()
        if state == "ready":
            return None
        if user.role != UserRole.ADMIN:
            response = templates.TemplateResponse(
                request,
                "setup_pending.html",
                context(request, user, flash=None),
            )
            response.headers["Cache-Control"] = "no-store"
            return response
        return redirect("/settings?tab=telephony")

    # -- dashboard -----------------------------------------------------------

    @router.get("/", response_class=HTMLResponse)
    def dashboard(request: Request) -> Response:
        user = current_user(request)
        if user is None:
            return redirect("/login")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        with session_factory() as session:
            blasts = list(
                session.execute(
                    select(Blast).order_by(Blast.created_at.desc()).limit(50)
                ).scalars().all()
            )
            session.expunge_all()
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            context(
                request,
                user,
                blasts=blasts,
                flash=None,
            ),
        )

    # -- settings ------------------------------------------------------------

    settings_tabs = ("general", "telephony", "oidc", "integrations", "advanced")

    def normalize_settings_tab(value: str | None) -> str:
        return value if value in settings_tabs else "general"

    def render_settings_page(
        request: Request,
        user: User,
        *,
        flash: str | None = None,
        active_tab: str = "general",
        autoconfigure_did: str = "",
        autoconfigure_answer_url: str = "",
        default_caller_id_input: str = "",
        church_phone_number_input: str = "",
        verify_number_input: str = "",
        telnyx_did_options: list[dict[str, str]] | None = None,
    ) -> HTMLResponse:
        with session_factory() as session:
            church = get_church(session)
            remembered_caller = (
                decrypt_or_none(church.default_caller_id) if church is not None else None
            )
            remembered_dialin = (
                decrypt_or_none(church.telnyx_dialin_number_enc) if church is not None else None
            )
            data: dict[str, object] = {
                "church": church,
                "plivo_configured": bool(church and church.plivo_auth_id_enc),
                "telephony_provider": (
                    str(church.telephony_provider or "telnyx") if church else "telnyx"
                ),
                "telnyx_configured": bool(
                    church and church.telnyx_api_key_enc and church.telnyx_connection_id
                ),
                "telnyx_connection_id": (
                    str(church.telnyx_connection_id or "") if church else ""
                ),
                "telnyx_public_key_configured": bool(
                    church and church.telnyx_public_key_enc
                ),
                "telnyx_voice_events_url": (
                    f"{settings.base_url}/webhooks/telnyx/voice/events"
                ),
                "telnyx_dialin_answer_url": (
                    f"{settings.base_url}/webhooks/telnyx/voice/record/answer"
                ),
                "autoconfigure_did": format_phone_display(autoconfigure_did),
                "autoconfigure_answer_url": autoconfigure_answer_url,
                "default_caller_id_input": format_phone_display(
                    default_caller_id_input or remembered_caller or ""
                ),
                "church_phone_number_input": format_phone_display(
                    church_phone_number_input
                    or default_caller_id_input
                    or remembered_caller
                    or ""
                ),
                "verify_number_input": format_phone_display(
                    verify_number_input or remembered_caller or ""
                ),
                "telnyx_did_options": (
                    [
                        {**row, "phone_number": format_phone_display(row.get("phone_number") or "")}
                        for row in telnyx_did_options
                    ]
                    if telnyx_did_options
                    else None
                ),
                "telnyx_dialin_number_display": (
                    format_phone_display(remembered_dialin) if remembered_dialin else None
                ),
                "caller_id_display": None,
                "sms_from_display": None,
                "setup_state": church_setup_state(church),
                "attestation": (
                    {
                        CallerIdAttestation.PLIVO_DID: "provider-owned number",
                        CallerIdAttestation.VERIFIED_EXTERNAL: "verified external number",
                        CallerIdAttestation.UNKNOWN: "unverified",
                    }.get(church.caller_id_attestation, "unverified")
                    if church
                    else "unverified"
                ),
                "ten_dlc_status": (church.sms_10dlc_status.value if church else "unconfigured"),
                "ten_dlc_detail": None,
                "oidc_config": oidc_runtime(),
                "oidc_env_managed": env_oidc_config(settings) is not None,
                "oidc_callback_url": f"{settings.base_url}/auth/oidc/callback",
                "sms_webhook_url": f"{settings.base_url}/webhooks/plivo/sms/inbound",
                "verification_id": request.cookies.get("herald_cid_verification"),  # vid|number
                "error": None,
                "flash": flash,
                "active_tab": normalize_settings_tab(active_tab),
            }
            if church is not None:
                caller = remembered_caller
                if caller:
                    data["caller_id_display"] = format_phone_display(caller)
                sms_from = decrypt_or_none(church.sms_from_number)
                if sms_from:
                    data["sms_from_display"] = format_phone_display(sms_from)
        response = templates.TemplateResponse(
            request, "settings.html", context(request, user, **data)
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(
        request: Request, flash: str | None = None, tab: str | None = None
    ) -> Response:
        try:
            user = require_role(request, UserRole.ADMIN)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        active = normalize_settings_tab(tab)
        state = current_setup_state()
        if state != "ready" and active in ("general", "integrations"):
            # The Telephony tab is the focused setup page; OIDC stays reachable
            # so entitlement recovery can never be trapped, and Advanced stays
            # reachable as the deliberate escape hatch.
            return redirect("/settings?tab=telephony")
        return render_settings_page(
            request, user, flash=flash, active_tab=active
        )

    @router.post("/settings")
    async def settings_submit(
        request: Request,
        action: Annotated[str, Form()] = "save",
        csrf_token: Annotated[str, Form()] = "",
        tab: Annotated[str, Form()] = "",
        church_name: Annotated[str, Form()] = "",
        max_recipients_per_blast: Annotated[int, Form()] = 500,
        max_spend_usd_per_blast: Annotated[float, Form()] = 25.0,
        plivo_auth_id: Annotated[str, Form()] = "",
        plivo_auth_token: Annotated[str, Form()] = "",
        telephony_provider: Annotated[str, Form()] = "",
        switch_to_telnyx: Annotated[str, Form()] = "",
        telnyx_api_key: Annotated[str, Form()] = "",
        telnyx_connection_id: Annotated[str, Form()] = "",
        telnyx_public_key: Annotated[str, Form()] = "",
        manual_dialin_number: Annotated[str, Form()] = "",
        did_choice: Annotated[str, Form()] = "",
        default_caller_id: Annotated[str, Form()] = "",
        church_phone_number: Annotated[str, Form()] = "",
        sms_from_number: Annotated[str, Form()] = "",
        verify_number: Annotated[str, Form()] = "",
        verify_otp: Annotated[str, Form()] = "",
        verify_method: Annotated[str, Form()] = "call",
        verify_extension: Annotated[str, Form()] = "",
        verification_id: Annotated[str, Form()] = "",
        oidc_provider: Annotated[str, Form()] = "disabled",
        oidc_issuer: Annotated[str, Form()] = "",
        oidc_client_id: Annotated[str, Form()] = "",
        oidc_client_secret: Annotated[str, Form()] = "",
        oidc_allowed_domain: Annotated[str, Form()] = "",
        oidc_platform_org_id: Annotated[str, Form()] = "",
        oidc_platform_api_url: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            user = require_role(request, UserRole.ADMIN)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        ent = entitlement()
        oidc_recovery_mode = False
        if not ent.can_mutate_settings:
            # A local break-glass admin may repair OIDC configuration even when
            # a bad Georg org or Platform outage makes entitlements read-only.
            # The inputs are validated below so this exception cannot mutate
            # non-OIDC church, Plivo, caller-ID, or SMS settings.
            session_cookie = request.cookies.get(SESSION_COOKIE_NAME) or ""
            if (
                action == "save"
                and user.password_hash is not None
                and decode_session_auth_method(session_cookie, settings.secret_key) == "password"
                and oidc_runtime().provider == "georg"
            ):
                oidc_recovery_mode = True
            else:
                return Response(status_code=403, content="entitlement suspended: read-only mode")

        telephony = telephony_resolver()

        tab_key = tab.strip().lower()
        if tab_key not in ("general", "telephony", "oidc", "integrations", "advanced"):
            tab_key = ""
        apply_general = tab_key in ("", "general")
        apply_telephony = tab_key in ("", "telephony")
        apply_oidc = tab_key in ("", "oidc")
        apply_advanced = tab_key in ("", "advanced")

        def save_redirect() -> Response:
            if tab_key:
                return redirect(f"/settings?tab={tab_key}")
            return redirect("/settings")

        if oidc_recovery_mode and tab_key in ("general", "telephony", "advanced"):
            return Response(
                status_code=403,
                content="entitlement recovery permits OIDC settings only",
            )

        with session_factory() as session:
            church = get_church(session)
            church_preexists = church is not None
            if oidc_recovery_mode and not church_preexists:
                # Recovery permits correcting OIDC on an existing row only;
                # creating a new row would smuggle in a submitted church name
                # and default caps outside the OIDC-only write boundary.
                return Response(
                    status_code=403,
                    content="entitlement recovery permits OIDC settings only",
                )
            if church is None:
                church = ChurchSettings(church_name=church_name or "My Church")
                session.add(church)
                session.flush()

            if action == "initiate_caller_id":
                number = normalize_phone(verify_number) if verify_number else None
                if number is None:
                    return redirect("/settings?tab=telephony")
                method = verify_method.strip().lower() if verify_method.strip() else "call"
                if method not in ("call", "sms"):
                    method = "call"
                try:
                    result = await telephony.initiate_caller_id_verification(
                        number, method, verify_extension.strip() or None
                    )
                except Exception:
                    return redirect("/settings?tab=telephony")
                resp = redirect("/settings?tab=telephony")
                # Carry the number being verified through the OTP round trip;
                # it is the admin's own input, scoped to a 15-minute HTTP-only cookie.
                resp.set_cookie(
                    "herald_cid_verification",
                    # Both halves encrypted: Telnyx uses the phone number itself
                    # as the verification id, so storing it raw would leak the
                    # number into browser storage and page HTML. Fernet tokens
                    # are urlsafe base64 and never contain the "|" separator.
                    f"{box.encrypt(result.verification_id).decode()}|{box.encrypt(number).decode()}",
                    httponly=True,
                    max_age=900,
                )
                return resp

            if action == "verify_caller_id":
                cookie_raw = verification_id or request.cookies.get("herald_cid_verification") or ""
                vid_enc, _, cookie_number_enc = cookie_raw.partition("|")
                vid = ""
                if vid_enc:
                    try:
                        vid = box.decrypt(vid_enc.encode())
                    except Exception:
                        vid = ""
                if vid and verify_otp:
                    try:
                        ok = await telephony.verify_caller_id_otp(vid, verify_otp)
                    except Exception:
                        ok = False
                    if ok:
                        cookie_number: str | None = None
                        if cookie_number_enc:
                            try:
                                cookie_number = box.decrypt(cookie_number_enc.encode())
                            except Exception:
                                cookie_number = None
                        number = (
                            normalize_phone(cookie_number)
                            if cookie_number
                            else (normalize_phone(verify_number) if verify_number else None)
                        )
                        if number:
                            church.default_caller_id = box.encrypt(number)
                            church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
                            session.commit()
                resp = redirect("/settings?tab=telephony")
                resp.delete_cookie("herald_cid_verification")
                return resp

            if action == "check_10dlc":
                if not settings.sms_enabled:
                    return Response(status_code=403, content="SMS is disabled in this deployment")
                from_number = decrypt_or_none(church.sms_from_number) or (
                    normalize_phone(sms_from_number) if sms_from_number else None
                )
                if from_number:
                    try:
                        readiness = await telephony.check_10dlc_readiness(from_number)
                        if readiness.ready:
                            church.sms_10dlc_status = Sms10DlcStatus.VERIFIED
                        elif readiness.status in ("pending", "partial"):
                            church.sms_10dlc_status = Sms10DlcStatus.PENDING
                        else:
                            church.sms_10dlc_status = Sms10DlcStatus.UNCONFIGURED
                        session.commit()
                    except Exception:
                        pass
                return redirect("/settings?tab=telephony")

            existing_caller = (
                decrypt_or_none(church.default_caller_id) if church_preexists else None
            )
            submitted_church_phone = (
                normalize_phone(church_phone_number) if church_phone_number.strip() else None
            )
            submitted_default_caller = (
                normalize_phone(default_caller_id) if default_caller_id.strip() else None
            )
            submitted_verify_number = (
                normalize_phone(verify_number) if verify_number.strip() else None
            )
            # action == "save"
            if oidc_recovery_mode and tab_key == "" and (
                not church_preexists
                or church_name != church.church_name
                or max_recipients_per_blast != church.max_recipients_per_blast
                or max_spend_usd_per_blast != church.max_spend_usd_per_blast
                or plivo_auth_id.strip()
                or plivo_auth_token.strip()
                or telnyx_api_key.strip()
                or telnyx_public_key.strip()
                or switch_to_telnyx.strip()
                or (
                    telephony_provider.strip()
                    and telephony_provider.strip().lower()
                    != (church.telephony_provider or "telnyx")
                )
                or (
                    telnyx_connection_id.strip()
                    and telnyx_connection_id.strip() != (church.telnyx_connection_id or "")
                )
                or (
                    church_phone_number.strip()
                    and (existing_caller is None or submitted_church_phone != existing_caller)
                )
                or (
                    default_caller_id.strip()
                    and (existing_caller is None or submitted_default_caller != existing_caller)
                )
                or sms_from_number.strip()
                or manual_dialin_number.strip()
                or telnyx_public_key.strip()
                or did_choice.strip()
                or (
                    verify_number.strip()
                    and (existing_caller is None or submitted_verify_number != existing_caller)
                )
                or verify_otp.strip()
            ):
                return Response(
                    status_code=403,
                    content="entitlement recovery permits OIDC settings only",
                )
            if apply_general:
                if church_name:
                    church.church_name = church_name
                church.max_recipients_per_blast = max(1, max_recipients_per_blast)
                church.max_spend_usd_per_blast = max(0.0, max_spend_usd_per_blast)
            if apply_telephony and plivo_auth_id.strip():
                church.plivo_auth_id_enc = box.encrypt(plivo_auth_id.strip())
            if apply_telephony and plivo_auth_token.strip():
                church.plivo_auth_token_enc = box.encrypt(plivo_auth_token.strip())
            provider_choice = telephony_provider.strip().lower() if apply_telephony else ""
            switching_to_telnyx = (
                apply_telephony
                and switch_to_telnyx.strip()
                and church.telephony_provider == "plivo"
            )
            if switching_to_telnyx:
                # Migration is only safe once Telnyx credentials are in place
                # (already saved or in this submission) and no blast is in
                # flight — in-flight Plivo calls would otherwise be stranded.
                telnyx_ready = bool(church.telnyx_api_key_enc or telnyx_api_key.strip()) and bool(
                    (church.telnyx_connection_id or "").strip() or telnyx_connection_id.strip()
                )
                blasts_in_flight = int(
                    session.execute(
                        select(func.count())
                        .select_from(Blast)
                        .where(Blast.status.in_([BlastStatus.CONFIRMED, BlastStatus.RUNNING]))
                    ).scalar_one()
                )
                provider_choice = "telnyx" if telnyx_ready and not blasts_in_flight else "plivo"
            if apply_telephony and provider_choice == "telnyx":
                church.telephony_provider = "telnyx"
            elif (
                apply_telephony
                and provider_choice == "plivo"
                and church.telephony_provider == "plivo"
            ):
                # Plivo is hidden from the UI (owner decision 2026-12-31, ADR
                # 0006): only installations already on Plivo may stay on it.
                church.telephony_provider = "plivo"
            # A submitted Telnyx key is only persisted after auto-configure
            # proves it valid (below). The legacy exception: an installation
            # still on Plivo may stage Telnyx credentials ahead of migration.
            submitted_telnyx_key = telnyx_api_key.strip() if apply_telephony else ""
            staying_on_plivo = (church.telephony_provider or "telnyx") == "plivo"
            if apply_telephony and submitted_telnyx_key and staying_on_plivo:
                church.telnyx_api_key_enc = box.encrypt(submitted_telnyx_key)
            if (apply_telephony or apply_advanced) and telnyx_connection_id.strip():
                church.telnyx_connection_id = telnyx_connection_id.strip()
            if (apply_telephony or apply_advanced) and telnyx_public_key.strip():
                church.telnyx_public_key_enc = box.encrypt(telnyx_public_key.strip())
            if apply_advanced and manual_dialin_number.strip():
                manual_dialin = normalize_phone(manual_dialin_number.strip())
                if manual_dialin is not None:
                    church.telnyx_dialin_number_enc = box.encrypt(manual_dialin)
            caller_changed = False
            if apply_telephony:
                caller_input = church_phone_number.strip() or default_caller_id.strip()
                caller = normalize_phone(caller_input) if caller_input else None
                if caller:
                    existing_caller = decrypt_or_none(church.default_caller_id)
                    if existing_caller != caller:
                        church.default_caller_id = box.encrypt(caller)
                        church.caller_id_attestation = CallerIdAttestation.UNKNOWN
                        caller_changed = True
            # SMS configuration cannot be mutated while SMS is disabled.
            sms_from = (
                normalize_phone(sms_from_number)
                if apply_telephony and sms_from_number.strip() and settings.sms_enabled
                else None
            )
            if sms_from:
                church.sms_from_number = box.encrypt(sms_from)
                if church.sms_10dlc_status == Sms10DlcStatus.UNCONFIGURED:
                    church.sms_10dlc_status = Sms10DlcStatus.PENDING

            if apply_oidc:
                provider = oidc_provider.strip().lower()
                if provider not in ("disabled", "georg", "custom"):
                    provider = "disabled"
                new_oidc_issuer = oidc_issuer.strip() or None
                new_oidc_client_id = oidc_client_id.strip() or None
                previous_provider = church.oidc_provider or "disabled"

                def _effective_issuer(issuer: str | None, for_provider: str) -> str | None:
                    if for_provider == "georg":
                        return issuer or GEORG_OIDC_ISSUER
                    return issuer

                endpoint_changed = (
                    _effective_issuer(church.oidc_issuer or None, previous_provider)
                    != _effective_issuer(new_oidc_issuer, provider)
                    or (church.oidc_client_id or None) != new_oidc_client_id
                )
                active_provider_changed = (
                    previous_provider != provider
                    and previous_provider != "disabled"
                    and provider != "disabled"
                )
                church.oidc_provider = provider
                church.oidc_issuer = new_oidc_issuer
                church.oidc_client_id = new_oidc_client_id
                church.oidc_allowed_domain = oidc_allowed_domain.strip().lower().lstrip("@") or None
                church.oidc_platform_org_id = oidc_platform_org_id.strip() or None
                church.oidc_platform_api_url = oidc_platform_api_url.strip() or None
                if oidc_client_secret.strip():
                    church.oidc_client_secret_enc = box.encrypt(oidc_client_secret.strip())
                elif endpoint_changed or active_provider_changed:
                    # A blank secret normally means "unchanged", but carrying it to
                    # a different issuer/client/provider would disclose it there.
                    church.oidc_client_secret_enc = None
            session.commit()

            # Save on the Telephony tab automatically runs Telnyx
            # auto-configuration whenever there is something to configure:
            # a newly submitted key, a missing connection or dial-in number,
            # or a changed church phone number (which re-checks Verified
            # Numbers). A submitted replacement key that fails validation is
            # never persisted, so a working saved key cannot be clobbered.
            should_autoconfigure = False
            lightweight_recheck = False
            if apply_telephony and action == "save" and not staying_on_plivo:
                have_key = bool(submitted_telnyx_key) or bool(church.telnyx_api_key_enc)
                needs_configure = bool(submitted_telnyx_key) or not (
                    (church.telnyx_connection_id or "").strip()
                    and church.telnyx_dialin_number_enc
                )
                confirm_selection = bool(did_choice.strip())
                should_autoconfigure = have_key and (
                    needs_configure or caller_changed or confirm_selection
                )
                # When only the church phone number changed and Telnyx is fully
                # configured, skip full re-provisioning (which would replace a
                # manually chosen connection) and just re-check Verified Numbers.
                lightweight_recheck = bool(
                    should_autoconfigure
                    and caller_changed
                    and not needs_configure
                    and not confirm_selection
                    and not manual_dialin_number.strip()
                )
        if should_autoconfigure and lightweight_recheck:
            return await recheck_caller_id_verification(request)
        if should_autoconfigure:
            return await run_telnyx_autoconfigure(
                request,
                user,
                telnyx_api_key=submitted_telnyx_key,
                telnyx_public_key=telnyx_public_key,
                church_phone_number=church_phone_number,
                default_caller_id=default_caller_id,
                verify_number=verify_number,
                did_choice=did_choice,
            )
        return save_redirect()

    async def recheck_caller_id_verification(request: Request) -> Response:
        """Re-check only the Verified Numbers list after the church phone
        number changed on an already-configured Telnyx installation."""
        import urllib.parse

        from herald.providers.telnyx import ByoTelnyxProvider

        with session_factory() as session:
            church = get_church(session)
            caller = decrypt_or_none(church.default_caller_id) if church is not None else None
            api_key = (
                decrypt_or_none(church.telnyx_api_key_enc) if church is not None else None
            )
            if church is None or not api_key or not caller:
                return redirect("/settings?tab=telephony")
            provider = ByoTelnyxProvider(api_key, church.telnyx_connection_id or "")
            try:
                verified = await provider.is_number_verified(caller)
            finally:
                await provider.aclose()
            if verified:
                church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
                session.commit()
                message = (
                    "Church phone number saved and already verified on your Telnyx account."
                )
            else:
                message = (
                    "Church phone number saved. Verify it below before sending calls."
                )
            return redirect(f"/settings?tab=telephony&flash={urllib.parse.quote(message)}")

    async def run_telnyx_autoconfigure(
        request: Request,
        user: User,
        *,
        telnyx_api_key: str = "",
        telnyx_public_key: str = "",
        autoconfigure_did: str = "",
        autoconfigure_answer_url: str = "",
        church_phone_number: str = "",
        default_caller_id: str = "",
        verify_number: str = "",
        did_choice: str = "",
    ) -> Response:
        """Shared save+auto-configure flow used by both the Telephony Save
        button and the standalone auto-configure endpoint."""
        import urllib.parse

        def flash_redirect(message: str) -> Response:
            return redirect(f"/settings?tab=telephony&flash={urllib.parse.quote(message)}")

        caller_input = church_phone_number.strip() or default_caller_id.strip()
        caller = normalize_phone(caller_input) if caller_input else None

        def render_error(message: str) -> HTMLResponse:
            # Manual override fields (wake URL, manual DID binding) live on the
            # Advanced tab now; errors involving them re-render there.
            error_tab = (
                "advanced"
                if (autoconfigure_did.strip() or autoconfigure_answer_url.strip())
                and not (church_phone_number.strip() or default_caller_id.strip())
                else "telephony"
            )
            return render_settings_page(
                request,
                user,
                flash=message,
                active_tab=error_tab,
                autoconfigure_did=autoconfigure_did,
                autoconfigure_answer_url=autoconfigure_answer_url,
                church_phone_number_input=caller_input,
                default_caller_id_input=caller_input,
                verify_number_input=verify_number,
            )

        if caller_input and caller is None:
            return render_error("Enter a valid US phone number for the church phone number.")

        from herald.providers.telnyx import (
            ByoTelnyxProvider,
            TelnyxAutoconfigureError,
            mask_e164,
        )

        submitted_api_key = telnyx_api_key.strip()
        submitted_public_key = telnyx_public_key.strip()

        with session_factory() as session:
            church = get_church(session)
            if caller:
                if church is None:
                    church = ChurchSettings(church_name="My Church")
                    session.add(church)
                    session.flush()
                existing_caller = decrypt_or_none(church.default_caller_id)
                if existing_caller != caller:
                    church.default_caller_id = box.encrypt(caller)
                    church.caller_id_attestation = CallerIdAttestation.UNKNOWN
                session.commit()

            api_key: str | None = submitted_api_key or None
            if api_key is None and church is not None and church.telnyx_api_key_enc:
                try:
                    api_key = box.decrypt(church.telnyx_api_key_enc)
                except Exception:
                    api_key = None
            if not api_key:
                return render_error(
                    "Save your Telnyx API key first, then run auto-configure."
                )

            manual_did_input = autoconfigure_did.strip()
            manual_did = normalize_phone(manual_did_input) if manual_did_input else None
            if manual_did_input and manual_did is None:
                return render_error("Enter a valid US phone number for the manual dial-in number.")
            if manual_did is None and settings.dialin_number:
                manual_did = normalize_phone(settings.dialin_number)
            answer_url = autoconfigure_answer_url.strip() or None
            if answer_url is not None and not answer_url.startswith(("https://", "http://")):
                return render_error("Custom wake URL must start with https:// or http://")
            provider = ByoTelnyxProvider(
                api_key, (church.telnyx_connection_id or "") if church is not None else ""
            )
            try:
                result = await provider.autoconfigure(
                    settings.base_url,
                    dialin_number=manual_did,
                    dialin_answer_url=answer_url,
                )
            except TelnyxAutoconfigureError as exc:
                await provider.aclose()
                return render_error(f"Telnyx auto-configure failed: {exc}")
            except Exception:
                await provider.aclose()
                return render_error(
                    "Telnyx auto-configure failed: could not reach the Telnyx API."
                )

            # Auto-configuration succeeded, so inline replacement credentials are
            # proven valid before they may overwrite the saved working credentials.
            if church is None:
                church = ChurchSettings(church_name="My Church")
                session.add(church)
            if submitted_api_key:
                previous_key = (
                    decrypt_or_none(church.telnyx_api_key_enc)
                    if church.telnyx_api_key_enc
                    else None
                )
                if previous_key != submitted_api_key:
                    church.caller_id_attestation = CallerIdAttestation.UNKNOWN
                church.telnyx_api_key_enc = box.encrypt(submitted_api_key)
            if submitted_public_key:
                church.telnyx_public_key_enc = box.encrypt(submitted_public_key)
            elif result.public_key:
                church.telnyx_public_key_enc = box.encrypt(result.public_key)
            church.telnyx_connection_id = result.call_control_application_id
            # If the church phone number is already verified on the Telnyx
            # account, the OTP step is unnecessary — mark it verified now.
            check_number = caller or decrypt_or_none(church.default_caller_id)
            if (
                check_number
                and church.caller_id_attestation == CallerIdAttestation.UNKNOWN
                and await provider.is_number_verified(check_number)
            ):
                church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
            session.commit()

            selected_did: str | None = None
            selected_did_masked: str | None = None
            did_purchased = False
            did_order_pending = False
            choice = did_choice.strip()
            try:
                if manual_did:
                    if result.bound_did_masked:
                        selected_did = manual_did
                        selected_did_masked = result.bound_did_masked
                else:
                    existing_numbers = await provider.list_phone_numbers()
                    reference_number = caller
                    if reference_number is None and church is not None:
                        reference_number = decrypt_or_none(church.default_caller_id)
                    if existing_numbers and not choice:
                        return render_settings_page(
                            request,
                            user,
                            active_tab="telephony",
                            flash=(
                                "Telnyx apps are configured. Choose which existing phone "
                                "number Herald should use, or buy the closest new local number."
                            ),
                            autoconfigure_did=autoconfigure_did,
                            autoconfigure_answer_url=autoconfigure_answer_url,
                            church_phone_number_input=caller_input,
                            default_caller_id_input=caller_input,
                            verify_number_input=verify_number,
                            telnyx_did_options=existing_numbers,
                        )
                    if choice == "buy_new" or (not choice and not existing_numbers):
                        if await provider.has_pending_number_order(result.texml_application_id):
                            did_order_pending = True
                        else:
                            if reference_number is None:
                                raise TelnyxAutoconfigureError(
                                    "Enter your church phone number so Herald can choose "
                                    "a nearby local dial-in number."
                                )
                            closest = await provider.find_closest_available_number(reference_number)
                            if closest is None:
                                raise TelnyxAutoconfigureError(
                                    "Telnyx did not return an available US local phone number."
                                )
                            _order_id, order_state = await provider.purchase_phone_number(
                                closest, result.texml_application_id
                            )
                            if order_state == "success":
                                selected_did = normalize_phone(closest) or closest
                                selected_did_masked = mask_e164(selected_did)
                                did_purchased = True
                            else:
                                did_order_pending = True
                    elif choice:
                        choice_normalized = normalize_phone(choice)
                        selected_row: dict[str, str] | None = None
                        for row in existing_numbers:
                            row_number = row.get("phone_number", "")
                            if (
                                choice == row.get("id")
                                or choice == row_number
                                or (
                                    choice_normalized is not None
                                    and choice_normalized == normalize_phone(row_number)
                                )
                            ):
                                selected_row = row
                                break
                        if selected_row is None:
                            raise TelnyxAutoconfigureError(
                                "The selected phone number is no longer on this Telnyx account."
                            )
                        await provider.bind_phone_number(
                            selected_row["id"], result.texml_application_id
                        )
                        selected_did = selected_row["phone_number"]
                        selected_did_masked = mask_e164(selected_did)
            except TelnyxAutoconfigureError as exc:
                return render_error(f"Telnyx auto-configure failed: {exc}")
            except Exception:
                return render_error(
                    "Telnyx auto-configure failed: could not reach the Telnyx API."
                )
            finally:
                await provider.aclose()

            if selected_did and selected_did_masked and church is not None:
                church.telnyx_dialin_number_enc = box.encrypt(selected_did)
                session.commit()
        verb_cc = "created" if result.call_control_application_created else "updated"
        verb_texml = "created" if result.texml_application_created else "updated"
        message = (
            f"Telnyx configured: Call Control app {verb_cc} and saved as the "
            f"connection ID; TeXML dial-in app {verb_texml}."
        )
        if result.public_key and not submitted_public_key:
            message += " Webhook Public Key fetched and saved."
        if selected_did_masked:
            verb = "purchased and bound" if did_purchased else "bound"
            message += f" Dial-in number {selected_did_masked} {verb} to the TeXML app."
        elif did_order_pending:
            message += (
                " A local phone number order was submitted to Telnyx and is pending activation; "
                "re-run Auto-configure once active to finish binding it."
            )
        for warning in result.warnings:
            message += f" {warning}"
        return flash_redirect(message)


    @router.post("/settings/telnyx/autoconfigure")
    async def telnyx_autoconfigure(
        request: Request,
        csrf_token: Annotated[str, Form()] = "",
        telnyx_api_key: Annotated[str, Form()] = "",
        telnyx_public_key: Annotated[str, Form()] = "",
        autoconfigure_did: Annotated[str, Form()] = "",
        autoconfigure_answer_url: Annotated[str, Form()] = "",
        church_phone_number: Annotated[str, Form()] = "",
        default_caller_id: Annotated[str, Form()] = "",
        verify_number: Annotated[str, Form()] = "",
        did_choice: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            user = require_role(request, UserRole.ADMIN)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_mutate_settings:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        return await run_telnyx_autoconfigure(
            request,
            user,
            telnyx_api_key=telnyx_api_key,
            telnyx_public_key=telnyx_public_key,
            autoconfigure_did=autoconfigure_did,
            autoconfigure_answer_url=autoconfigure_answer_url,
            church_phone_number=church_phone_number,
            default_caller_id=default_caller_id,
            verify_number=verify_number,
            did_choice=did_choice,
        )

    # -- unauthenticated guest recording pages (ADR 0005) ---------------------

    def protect_guest_response(response: HTMLResponse) -> HTMLResponse:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def render_guest_page(
        request: Request,
        *,
        kind: str,
        token: str,
        lookup_hash: str,
        title: str = "",
        speaker_name: str = "",
        flash: str | None = None,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        response = templates.TemplateResponse(
            request,
            "guest_record.html",
            {
                "request": request,
                "user": None,
                "csrf_token": "",
                "suspended_banner": False,
                "kind": kind,
                "token": token,
                "form_token": guest_form_token(kind, lookup_hash, settings.secret_key),
                "title": title,
                "speaker_name": speaker_name,
                "flash": flash,
                "error": error,
                "dialin_number": format_phone_display(effective_dialin_number()),
            },
            status_code=status_code,
        )
        return protect_guest_response(response)

    def render_guest_confirmation(request: Request, reference_code: str) -> HTMLResponse:
        response = templates.TemplateResponse(
            request,
            "guest_confirmation.html",
            {
                "request": request,
                "user": None,
                "csrf_token": "",
                "suspended_banner": False,
                "flash": None,
                "reference_code": reference_code,
                "spoken_reference": ", ".join(reference_code),
            },
        )
        return protect_guest_response(response)

    def guest_not_found() -> HTMLResponse:
        return protect_guest_response(HTMLResponse("Not found", status_code=404))

    async def submit_guest_audio(
        request: Request,
        *,
        kind: str,
        token: str,
        file: UploadFile | None,
        form_token: str,
        title: str,
        speaker_name: str,
        note: str,
    ) -> Response:
        lookup_hash = (
            hash_dropbox_token(token, settings.secret_key)
            if kind == "drop"
            else hash_request_token(token, settings.secret_key)
        )
        with session_factory() as session:
            church = None
            recording_request = None
            if kind == "drop":
                church = guest_service.find_dropbox_church(session, lookup_hash)
                valid_link = church is not None
                default_title = ""
                request_id = None
            else:
                recording_request = guest_service.find_active_request(session, lookup_hash)
                session.commit()
                valid_link = recording_request is not None
                default_title = recording_request.title or "" if recording_request else ""
                request_id = recording_request.id if recording_request else None
            if not valid_link:
                return guest_not_found()
            if not verify_guest_form_token(kind, lookup_hash, form_token, settings.secret_key):
                return Response(status_code=403, content="invalid form token")
            if file is None or not file.filename:
                return render_guest_page(
                    request,
                    kind=kind,
                    token=token,
                    lookup_hash=lookup_hash,
                    title=title or default_title,
                    speaker_name=speaker_name,
                    error="Choose or record an audio file before submitting.",
                    status_code=422,
                )
            content = await file.read(audio_service.max_bytes + 1)
            try:
                submission = guest_service.create_submission(
                    session,
                    filename=file.filename,
                    content=content,
                    title=title or default_title or "Guest recording",
                    source_channel="web",
                    guest_name=speaker_name or None,
                    note=note or None,
                    request_id=request_id,
                )
                session.commit()
            except AudioValidationError:
                return render_guest_page(
                    request,
                    kind=kind,
                    token=token,
                    lookup_hash=lookup_hash,
                    title=title or default_title,
                    speaker_name=speaker_name,
                    error="Audio validation failed. Use MP3, WAV, M4A, OGG, or WebM under 20 MB.",
                    status_code=422,
                )
            except GuestRequestInactiveError:
                return guest_not_found()
            except GuestSubmissionError:
                return Response(status_code=429, content="recording inbox is full")
        return render_guest_confirmation(request, submission.reference_code)

    async def start_guest_phone(
        request: Request,
        *,
        kind: str,
        token: str,
        form_token: str,
    ) -> Response:
        lookup_hash = (
            hash_dropbox_token(token, settings.secret_key)
            if kind == "drop"
            else hash_request_token(token, settings.secret_key)
        )
        dialin_number = effective_dialin_number()
        if not dialin_number or dialin_service is None:
            return guest_not_found()
        with session_factory() as session:
            recording_request = None
            if kind == "drop":
                valid_link = guest_service.find_dropbox_church(session, lookup_hash) is not None
                title = "Guest phone recording"
                speaker = ""
                request_id = None
            else:
                recording_request = guest_service.find_active_request(session, lookup_hash)
                session.commit()
                valid_link = recording_request is not None
                title = (
                    (recording_request.title if recording_request else None)
                    or "Guest phone recording"
                )
                speaker = (recording_request.speaker_name if recording_request else None) or ""
                request_id = recording_request.id if recording_request else None
            if not valid_link:
                return guest_not_found()
            if not verify_guest_form_token(kind, lookup_hash, form_token, settings.secret_key):
                return Response(status_code=403, content="invalid form token")
            try:
                guest_service.check_capacity(session)
                _row, pin = await dialin_service.create_session(
                    session,
                    title=title,
                    is_inbox_submission=True,
                    request_id=request_id,
                    submission_channel="phone",
                )
                session.commit()
            except GuestSubmissionError:
                return Response(status_code=429, content="recording inbox is full")
            except PinCollisionError:
                return Response(status_code=503, content="could not allocate a PIN; try again")
        return render_guest_page(
            request,
            kind=kind,
            token=token,
            lookup_hash=lookup_hash,
            title=title if kind == "record" else "",
            speaker_name=speaker,
            flash=(
                f"Call {format_phone_display(dialin_number)} and enter code {pin[:3]}-{pin[3:]} "
                f"within {settings.dialin_pin_ttl_minutes} minutes."
            ),
        )

    @router.get("/drop/{token}", response_class=HTMLResponse)
    def dropbox_page(request: Request, token: str) -> Response:
        lookup_hash = hash_dropbox_token(token, settings.secret_key)
        with session_factory() as session:
            if guest_service.find_dropbox_church(session, lookup_hash) is None:
                return guest_not_found()
        return render_guest_page(request, kind="drop", token=token, lookup_hash=lookup_hash)

    @router.post("/drop/{token}", response_class=HTMLResponse)
    async def dropbox_submit(
        request: Request,
        token: str,
        file: UploadFile | None = None,
        form_token: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
        speaker_name: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
    ) -> Response:
        return await submit_guest_audio(
            request,
            kind="drop",
            token=token,
            file=file,
            form_token=form_token,
            title=title,
            speaker_name=speaker_name,
            note=note,
        )

    @router.post("/drop/{token}/phone", response_class=HTMLResponse)
    async def dropbox_phone(
        request: Request, token: str, form_token: Annotated[str, Form()] = ""
    ) -> Response:
        return await start_guest_phone(request, kind="drop", token=token, form_token=form_token)

    @router.get("/record/{token}", response_class=HTMLResponse)
    def request_page(request: Request, token: str) -> Response:
        lookup_hash = hash_request_token(token, settings.secret_key)
        with session_factory() as session:
            recording_request = guest_service.find_active_request(session, lookup_hash)
            session.commit()
            if recording_request is None:
                return guest_not_found()
            title = recording_request.title or ""
            speaker = recording_request.speaker_name or ""
        return render_guest_page(
            request,
            kind="record",
            token=token,
            lookup_hash=lookup_hash,
            title=title,
            speaker_name=speaker,
        )

    @router.post("/record/{token}", response_class=HTMLResponse)
    async def request_submit(
        request: Request,
        token: str,
        file: UploadFile | None = None,
        form_token: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
        speaker_name: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
    ) -> Response:
        return await submit_guest_audio(
            request,
            kind="record",
            token=token,
            file=file,
            form_token=form_token,
            title=title,
            speaker_name=speaker_name,
            note=note,
        )

    @router.post("/record/{token}/phone", response_class=HTMLResponse)
    async def request_phone(
        request: Request, token: str, form_token: Annotated[str, Form()] = ""
    ) -> Response:
        return await start_guest_phone(request, kind="record", token=token, form_token=form_token)

    # -- audio ---------------------------------------------------------------

    def render_audio_page(
        request: Request,
        user: User,
        flash: str | None = None,
        error: str | None = None,
    ) -> Response:
        with session_factory() as session:
            expire_requests(session)
            session.commit()
            assets = list(
                session.execute(select(AudioAsset).order_by(AudioAsset.created_at.desc()))
                .scalars().all()
            )
            inbox_items = list(
                session.execute(
                    select(RecordingSubmission)
                    .where(RecordingSubmission.status == RecordingSubmissionStatus.PENDING)
                    .order_by(RecordingSubmission.created_at.desc())
                ).scalars().all()
            )
            active_requests = list(
                session.execute(
                    select(RecordingRequest)
                    .where(RecordingRequest.status == RecordingRequestStatus.ACTIVE)
                    .order_by(RecordingRequest.created_at.desc())
                ).scalars().all()
            )
            recent_inactive_requests = list(
                session.execute(
                    select(RecordingRequest)
                    .where(RecordingRequest.status != RecordingRequestStatus.ACTIVE)
                    .order_by(RecordingRequest.created_at.desc())
                    .limit(20)
                ).scalars().all()
            )
            recording_requests = active_requests + recent_inactive_requests
            church = get_church(session)
            standing_phone_enabled = bool(church and church.standing_phone_enabled)
            dropbox_enabled = bool(church and church.dropbox_enabled)
            dialin_sessions: list[DialInRecordingSession] = []
            dialin_number = effective_dialin_number(session)
            if dialin_number:
                now = datetime.now(UTC)
                dialin_sessions = list(
                    session.execute(
                        select(DialInRecordingSession).where(
                            DialInRecordingSession.status.in_(
                                [DialInSessionStatus.PENDING, DialInSessionStatus.RECORDING]
                            )
                        )
                    ).scalars().all()
                )
                def active(s: DialInRecordingSession) -> bool:
                    exp = s.expires_at
                    if exp.tzinfo is None:
                        exp = exp.replace(tzinfo=UTC)
                    return exp > now

                dialin_sessions = [s for s in dialin_sessions if active(s)]
            session.expunge_all()
        for asset in assets:
            asset.play_url = build_signed_media_url(asset.id, settings)  # type: ignore[attr-defined]
        for item in inbox_items:
            token = sign_inbox_media_token(item.id, settings.secret_key)
            item.play_url = f"/media/inbox/{item.id}?token={token}"  # type: ignore[attr-defined]
        return templates.TemplateResponse(
            request,
            "audio.html",
            context(
                request,
                user,
                assets=assets,
                error=error,
                flash=flash,
                dialin_number=format_phone_display(dialin_number),
                dialin_sessions=dialin_sessions,
                inbox_items=inbox_items,
                recording_requests=recording_requests,
                standing_phone_enabled=standing_phone_enabled,
                dropbox_enabled=dropbox_enabled,
            ),
        )

    @router.get("/audio", response_class=HTMLResponse)
    def audio_page(request: Request) -> Response:
        user = current_user(request)
        if user is None:
            return redirect("/login")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        return render_audio_page(
            request,
            user,
            flash=request.query_params.get("flash"),
            error=request.query_params.get("error"),
        )

    @router.post("/audio/dial-in/start")
    async def dialin_start(
        request: Request,
        title: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            user = require_user(request)
        except RedirectToLoginError:
            return redirect("/login")
        form = await request.form()
        try:
            verify_csrf_or_403(request, str(form.get("csrf_token") or ""))
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if user.role not in (UserRole.SENDER, UserRole.ADMIN):
            return Response(status_code=403, content="insufficient role")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        dialin_number = effective_dialin_number()
        if not dialin_number or dialin_service is None:
            return Response(status_code=403, content="dial-in recording is not configured")
        try:
            with session_factory() as session:
                row, pin = await dialin_service.create_session(
                    session, title=title or None, created_by_id=user.id
                )
                session.commit()
        except PinCollisionError:
            return Response(status_code=503, content="could not allocate a PIN; try again")
        formatted_pin = f"{pin[:3]}-{pin[3:]}"
        flash = (
            f"Call {dialin_number} and enter code {formatted_pin} "
            f"(expires in {settings.dialin_pin_ttl_minutes} minutes)"
        )
        return render_audio_page(request, user, flash=flash)

    @router.post("/audio/dial-in/{session_id}/cancel")
    async def dialin_cancel(
        request: Request,
        session_id: str,
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            user = require_user(request)
        except RedirectToLoginError:
            return redirect("/login")
        if user.role not in (UserRole.SENDER, UserRole.ADMIN):
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        if dialin_service is None:
            return Response(status_code=403, content="dial-in recording is not configured")
        with session_factory() as session:
            row = session.get(DialInRecordingSession, session_id)
            if row is None:
                return Response(status_code=404)
            if row.status in (DialInSessionStatus.PENDING, DialInSessionStatus.RECORDING):
                await dialin_service.cancel_session(session, row)
                session.commit()
        return redirect("/audio")

    def validate_guest_control(
        request: Request, csrf_token: str, *, admin_only: bool = False
    ) -> User | Response:
        try:
            user = require_user(request)
        except RedirectToLoginError:
            return redirect("/login")
        allowed = (
            user.role == UserRole.ADMIN
            if admin_only
            else user.role in (UserRole.SENDER, UserRole.ADMIN)
        )
        if not allowed:
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        return user

    def ensure_church(session: Session) -> ChurchSettings:
        church = get_church(session)
        if church is None:
            church = ChurchSettings(church_name="My Church")
            session.add(church)
            session.flush()
        return church

    @router.post("/audio/guest/standing-phone/rotate")
    async def standing_phone_rotate(
        request: Request, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        result = validate_guest_control(request, csrf_token, admin_only=True)
        if isinstance(result, Response):
            return result
        user = result
        dialin_number = effective_dialin_number()
        if not dialin_number or dialin_service is None:
            return Response(status_code=403, content="dial-in recording is not configured")
        with session_factory() as session:
            church = ensure_church(session)
            old_standing_session_id = church.standing_phone_session_id
            try:
                code, standing_session_id = await dialin_service.rotate_standing_code(church)
            except Exception:
                return Response(status_code=503, content="could not register standing code")
            church.standing_phone_enabled = True
            church.standing_phone_code_hash = hash_standing_pin(code, settings.secret_key)
            church.standing_phone_session_id = standing_session_id
            try:
                session.commit()
            except Exception:
                session.rollback()
                await dialin_service.disable_standing_code(standing_session_id)
                return Response(status_code=503, content="could not save standing code")
            if old_standing_session_id and old_standing_session_id != standing_session_id:
                await dialin_service.disable_standing_code(old_standing_session_id)
        flash = (
            f"Standing recording code {code[:3]}-{code[3:]} enabled for {dialin_number}. "
            "Save it now; it will not be shown again."
        )
        return render_audio_page(request, user, flash=flash)

    @router.post("/audio/guest/standing-phone/disable")
    async def standing_phone_disable(
        request: Request, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        result = validate_guest_control(request, csrf_token, admin_only=True)
        if isinstance(result, Response):
            return result
        if dialin_service is None:
            return Response(status_code=403, content="dial-in recording is not configured")
        with session_factory() as session:
            church = get_church(session)
            if church is not None:
                await dialin_service.disable_standing_code(church.standing_phone_session_id)
                church.standing_phone_enabled = False
                church.standing_phone_code_hash = None
                church.standing_phone_session_id = None
                session.commit()
        return redirect("/audio")

    @router.post("/audio/guest/dropbox/rotate")
    async def dropbox_rotate(
        request: Request, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        result = validate_guest_control(request, csrf_token, admin_only=True)
        if isinstance(result, Response):
            return result
        user = result
        token = generate_guest_token()
        with session_factory() as session:
            church = ensure_church(session)
            church.dropbox_enabled = True
            church.dropbox_token_hash = hash_dropbox_token(token, settings.secret_key)
            session.commit()
        flash = (
            f"Standing drop-box link enabled: {settings.base_url}/drop/{token} — "
            "copy it now; it will not be shown again."
        )
        return render_audio_page(request, user, flash=flash)

    @router.post("/audio/guest/dropbox/disable")
    async def dropbox_disable(
        request: Request, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        result = validate_guest_control(request, csrf_token, admin_only=True)
        if isinstance(result, Response):
            return result
        with session_factory() as session:
            church = get_church(session)
            if church is not None:
                church.dropbox_enabled = False
                church.dropbox_token_hash = None
                session.commit()
        return redirect("/audio")

    @router.post("/audio/guest/requests/create")
    async def recording_request_create(
        request: Request,
        csrf_token: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
        speaker_name: Annotated[str, Form()] = "",
        ttl_hours: Annotated[int, Form()] = 24,
    ) -> Response:
        result = validate_guest_control(request, csrf_token)
        if isinstance(result, Response):
            return result
        user = result
        if ttl_hours not in (24, 48, 72):
            return Response(status_code=422, content="invalid TTL")
        token = generate_guest_token()
        row = RecordingRequest(
            token_hash=hash_request_token(token, settings.secret_key),
            title=title or None,
            speaker_name=speaker_name or None,
            expires_at=datetime.now(UTC) + timedelta(hours=ttl_hours),
            created_by_id=user.id,
        )
        with session_factory() as session:
            session.add(row)
            session.commit()
        flash = (
            f"One-off recording link created: {settings.base_url}/record/{token} — "
            "copy it now; it will not be shown again."
        )
        return render_audio_page(request, user, flash=flash)

    @router.post("/audio/guest/requests/{request_id}/revoke")
    async def recording_request_revoke(
        request: Request,
        request_id: str,
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        result = validate_guest_control(request, csrf_token)
        if isinstance(result, Response):
            return result
        with session_factory() as session:
            row = session.get(RecordingRequest, request_id)
            if row is None:
                return Response(status_code=404)
            if row.status == RecordingRequestStatus.ACTIVE:
                row.status = RecordingRequestStatus.REVOKED
                row.revoked_at = datetime.now(UTC)
                session.commit()
        return redirect("/audio")

    @router.post("/audio/inbox/{submission_id}/approve")
    async def inbox_approve(
        request: Request,
        submission_id: str,
        csrf_token: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
    ) -> Response:
        result = validate_guest_control(request, csrf_token)
        if isinstance(result, Response):
            return result
        user = result
        with session_factory() as session:
            row = session.get(RecordingSubmission, submission_id)
            if row is None:
                return Response(status_code=404)
            if title.strip():
                row.title = title.strip()[:255]
            try:
                guest_service.approve(session, row, user.id)
            except GuestSubmissionError:
                return Response(status_code=409, content="submission is not pending")
            session.commit()
        return redirect("/audio")

    @router.post("/audio/inbox/{submission_id}/discard")
    async def inbox_discard(
        request: Request,
        submission_id: str,
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        result = validate_guest_control(request, csrf_token)
        if isinstance(result, Response):
            return result
        user = result
        with session_factory() as session:
            row = session.get(RecordingSubmission, submission_id)
            if row is None:
                return Response(status_code=404)
            try:
                guest_service.discard(session, row, user.id)
            except GuestSubmissionError:
                return Response(status_code=409, content="submission is not pending")
            session.commit()
        return redirect("/audio")

    async def _save_audio(
        request: Request,
        file: UploadFile | None,
        title: str,
        source: AudioSource,
    ) -> Response:
        user = require_user(request)
        form = await request.form()
        try:
            verify_csrf_or_403(request, str(form.get("csrf_token") or ""))
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if user.role not in (UserRole.SENDER, UserRole.ADMIN):
            return Response(status_code=403, content="insufficient role")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        if file is None or not file.filename:
            return redirect("/audio")
        # Bounded read: never allocate more than the service cap plus one byte,
        # so oversized uploads are rejected without buffering them in memory.
        content = await file.read(audio_service.max_bytes + 1)
        try:
            with session_factory() as session:
                audio_service.save(
                    session,
                    file.filename,
                    content,
                    source,
                    title=title or None,
                    created_by_id=user.id,
                )
                session.commit()
        except AudioValidationError:
            return Response(status_code=422, content="audio validation failed")
        return redirect("/audio")

    @router.post("/audio/upload")
    async def audio_upload(
        request: Request,
        file: UploadFile | None = None,
        title: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            return await _save_audio(request, file, title, AudioSource.UPLOAD)
        except RedirectToLoginError:
            return redirect("/login")

    @router.post("/audio/record")
    async def audio_record(
        request: Request,
        file: UploadFile | None = None,
        title: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            return await _save_audio(request, file, title, AudioSource.RECORDING)
        except RedirectToLoginError:
            return redirect("/login")

    @router.post("/audio/{asset_id}/test-call")
    async def audio_test_call(
        request: Request,
        asset_id: str,
        to_number: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            user = require_user(request)
        except RedirectToLoginError:
            return redirect("/login")
        if user.role not in (UserRole.SENDER, UserRole.ADMIN):
            return Response(status_code=403, content="insufficient role")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        def audio_error(message: str) -> Response:
            # Messages here are always free of raw phone numbers and secrets,
            # so they are safe to carry in a redirect query string.
            return redirect("/audio?error=" + urllib.parse.quote(message))

        with session_factory() as session:
            church = get_church(session)
            caller = decrypt_or_none(church.default_caller_id) if church else None
            asset = session.get(AudioAsset, asset_id)
            if asset is None:
                return Response(status_code=404)
            if normalize_phone(to_number) is None:
                return Response(status_code=422, content="invalid destination number")
            if not caller:
                return audio_error(
                    "No Caller ID is configured yet. An administrator needs to set up "
                    "and verify the church phone number under "
                    "Settings → Telephony & Caller ID."
                )
            try:
                await orchestrator.send_test_message(
                    session,
                    BlastChannel.VOICE,
                    to_number,
                    caller,
                    telephony_resolver(),
                    audio_asset_id=asset.id,
                )
            except ValueError:
                return Response(status_code=422, content="invalid destination number")
            except httpx.HTTPStatusError as exc:
                return audio_error(_test_call_provider_error(exc, church))
            except RuntimeError:
                return audio_error(
                    "Test call failed: the telephony provider is not configured. "
                    "Check Settings → Telephony & Caller ID."
                )
            except httpx.HTTPError:
                return audio_error(
                    "Test call failed: the telephony provider could not be reached. "
                    "Check your network connection and try again."
                )
            except Exception:
                logger.exception("test call failed with unexpected error")
                return audio_error("Test call failed due to an unexpected error. Please try again.")
            if church is not None and church.first_test_call_sent_at is None:
                church.first_test_call_sent_at = datetime.now(UTC)
                session.commit()
        return redirect("/audio?flash=" + urllib.parse.quote("Test call initiated."))

    # -- blasts --------------------------------------------------------------

    def ten_dlc_status() -> str:
        with session_factory() as session:
            church = get_church(session)
            return church.sms_10dlc_status.value if church else "unconfigured"

    @router.get("/blasts/new", response_class=HTMLResponse)
    def blast_new_page(request: Request) -> Response:
        try:
            user = require_role(request, UserRole.SENDER)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        with session_factory() as session:
            assets = list(
                session.execute(select(AudioAsset).order_by(AudioAsset.created_at.desc()))
                .scalars().all()
            )
            session.expunge_all()
        return templates.TemplateResponse(
            request,
            "blast_new.html",
            context(
                request,
                user,
                assets=assets,
                error=None,
                flash=None,
                ten_dlc_status=ten_dlc_status(),
            ),
        )

    @router.post("/blasts/draft")
    async def blast_draft(request: Request) -> Response:
        try:
            user = require_role(request, UserRole.SENDER)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        form = await request.form()
        try:
            verify_csrf_or_403(request, str(form.get("csrf_token") or ""))
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")

        title = str(form.get("title") or "").strip()
        channel_raw = str(form.get("channel") or "voice")
        channel = BlastChannel.VOICE if channel_raw == "voice" else BlastChannel.SMS
        if channel == BlastChannel.SMS and not settings.sms_enabled:
            return Response(status_code=403, content="SMS blasts are disabled in this deployment")
        recipient_method = str(form.get("recipient_method") or "paste")

        candidates: list[RecipientCandidate] = []
        parse_notes: list[str] = []
        if recipient_method == "csv":
            upload = form.get("csv_file")
            csv_text = ""
            if isinstance(upload, StarletteUploadFile) and upload.filename:
                csv_text = (await upload.read()).decode("utf-8", errors="replace")
            filter_raw = str(form.get("phone_filter") or "primary_preferred")
            try:
                filter_mode = PhoneFilterMode(filter_raw)
            except ValueError:
                filter_mode = PhoneFilterMode.PRIMARY_PREFERRED
            realm = RealmCsvProvider(csv_text, filter_mode=filter_mode)
            if realm.detect() is not None:
                try:
                    candidates, errors = realm.parse_rows()
                    parse_notes = [f"row {e.row_number}: {e.reason}" for e in errors][:10]
                except ValueError:
                    candidates = []
            else:
                generic = GenericCsvProvider(csv_text)
                if generic.is_configured():
                    candidates = await generic.fetch_recipients()
        else:
            pasted = str(form.get("pasted_text") or "")
            candidates = extract_from_text(pasted)

        sms_body = str(form.get("sms_body") or "")
        audio_asset_id = str(form.get("audio_asset_id") or "") or None
        append_footer = str(form.get("append_opt_out_footer") or "") == "yes"

        with session_factory() as session:
            summary = dnc_service.filter_recipients(session, candidates, channel)
            stats = {
                "duplicates": summary.duplicate_count,
                "invalid": len(summary.invalid_entries) + len(parse_notes),
                "notes": parse_notes,
            }
            church = get_church(session)
            caller = decrypt_or_none(church.default_caller_id) if church else None
            if channel == BlastChannel.SMS and church is not None:
                caller = decrypt_or_none(church.sms_from_number) or caller
            if not caller:
                return templates.TemplateResponse(
                    request,
                    "blast_new.html",
                    context(
                        request, user, assets=[], flash=None,
                        error="Configure a caller ID / SMS from number in Settings first.",
                        ten_dlc_status=ten_dlc_status(),
                    ),
                    status_code=422,
                )
            try:
                # Church-configured caps tighten (never loosen) the startup caps.
                church_recipient_cap = (
                    church.max_recipients_per_blast if church is not None else None
                )
                if church_recipient_cap is not None and len(candidates) > church_recipient_cap:
                    raise BlastCapExceededError(
                        "candidate count exceeds church recipient cap",
                        cap=float(church_recipient_cap),
                        requested=float(len(candidates)),
                        kind="recipients",
                    )
                church_spend_cap = (
                    church.max_spend_usd_per_blast if church is not None else None
                )
                blast = orchestrator.create_draft(
                    session,
                    title or "Untitled blast",
                    channel,
                    candidates,
                    caller,
                    audio_asset_id=audio_asset_id if channel == BlastChannel.VOICE else None,
                    sms_body=sms_body if channel == BlastChannel.SMS else None,
                    append_opt_out_footer=append_footer,
                    max_spend_usd=church_spend_cap,
                    created_by_id=user.id,
                )
                session.commit()
            except BlastCapExceededError as exc:
                session.rollback()
                return Response(status_code=422, content=f"blast cap exceeded: {exc}")
            except ValueError as exc:
                session.rollback()
                return Response(status_code=422, content=str(exc))
            blast_id = blast.id
            # Stash parse notes for the confirmation page in a short-lived cookie.
            response = redirect(f"/blasts/{blast_id}/confirm")
            response.set_cookie(
                "herald_parse_notes",
                json.dumps(stats),
                max_age=600,
                httponly=True,
            )
            return response

    def _confirmation_context(
        request: Request, user: User, blast_id: str
    ) -> tuple[Blast, object, dict[str, object]] | Response:
        with session_factory() as session:
            blast = session.get(Blast, blast_id)
            if blast is None:
                return Response(status_code=404)
            if blast.channel == BlastChannel.SMS and not settings.sms_enabled:
                return Response(
                    status_code=403, content="SMS blasts are disabled in this deployment"
                )
            try:
                preview = orchestrator.prepare_confirmation(session, blast_id)
            except BlastStateError as exc:
                return Response(status_code=422, content=str(exc))
            session.expunge_all()
        notes: list[str] = []
        duplicates = 0
        invalid = 0
        raw_notes = request.cookies.get("herald_parse_notes")
        if raw_notes:
            try:
                data = json.loads(raw_notes)
                if isinstance(data, dict):
                    notes = [str(n) for n in data.get("notes", [])]
                    duplicates = int(data.get("duplicates", 0))
                    invalid = int(data.get("invalid", 0))
            except (ValueError, TypeError):
                notes = []
        extra: dict[str, object] = {
            "blast": blast,
            "preview": preview,
            "duplicates_removed": duplicates,
            "invalid_count": invalid,
            "invalid_entries": notes,
            "error": None,
            "flash": None,
        }
        return blast, preview, extra

    @router.get("/blasts/{blast_id}/confirm", response_class=HTMLResponse)
    def blast_confirm_page(request: Request, blast_id: str) -> Response:
        try:
            user = require_role(request, UserRole.SENDER)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        result = _confirmation_context(request, user, blast_id)
        if isinstance(result, Response):
            return result
        _blast, _preview, extra = result
        response = templates.TemplateResponse(
            request,
            "blast_confirm.html", context(request, user, **extra)
        )
        response.delete_cookie("herald_parse_notes")
        return response

    @router.post("/blasts/{blast_id}/confirm")
    async def blast_confirm_submit(
        request: Request,
        blast_id: str,
        confirmation_token: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        opt_in_attested: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            user = require_role(request, UserRole.SENDER)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_send_blasts:
            return Response(status_code=403, content="entitlement suspended: read-only mode")

        with session_factory() as session:
            blast = session.get(Blast, blast_id)
            if blast is None:
                return Response(status_code=404)
            if blast.channel == BlastChannel.SMS and not settings.sms_enabled:
                return Response(
                    status_code=403, content="SMS blasts are disabled in this deployment"
                )
            try:
                await orchestrator.confirm_and_start(
                    session,
                    blast_id,
                    confirmation_token,
                    telephony_resolver(),
                    opt_in_attested=opt_in_attested == "yes",
                )
                session.commit()
            except BlastStateError as exc:
                session.rollback()
                return Response(status_code=422, content=str(exc))
        return redirect(f"/blasts/{blast_id}")

    @router.get("/blasts/{blast_id}", response_class=HTMLResponse)
    def blast_detail(request: Request, blast_id: str) -> Response:
        user = current_user(request)
        if user is None:
            return redirect("/login")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        status_param = request.query_params.get("status", "")
        valid_statuses = {s.value for s in RecipientStatus}
        status_filter = status_param if status_param in valid_statuses else ""
        with session_factory() as session:
            blast = session.get(Blast, blast_id)
            if blast is None:
                return Response(status_code=404)
            rows = session.execute(
                select(BlastRecipient.status, func.count())
                .where(BlastRecipient.blast_id == blast_id)
                .group_by(BlastRecipient.status)
            ).all()
            breakdown = sorted(
                ((status.value, count) for status, count in rows), key=lambda x: x[0]
            )
            active_states = {
                RecipientStatus.DIALING,
                RecipientStatus.ANSWERED,
                RecipientStatus.VOICEMAIL_RESTARTED,
            }
            has_active_calls = any(status in active_states and count for status, count in rows)
            recipient_query = select(BlastRecipient).where(
                BlastRecipient.blast_id == blast_id
            )
            if status_filter:
                recipient_query = recipient_query.where(
                    BlastRecipient.status == RecipientStatus(status_filter)
                )
            recipient_query = recipient_query.order_by(
                BlastRecipient.status, BlastRecipient.display_name, BlastRecipient.id
            )
            recipients = list(session.execute(recipient_query).scalars().all())
            recipient_rows = []
            any_purged = False
            purge_after = blast.purge_recipients_after
            if purge_after is not None and purge_after.tzinfo is None:
                purge_after = purge_after.replace(tzinfo=UTC)
            pii_expired = purge_after is not None and purge_after <= utc_now()
            for recipient in recipients:
                if recipient.phone_e164_enc == b"" or pii_expired:
                    phone_display = "(purged)"
                    any_purged = True
                else:
                    decrypted = decrypt_or_none(recipient.phone_e164_enc)
                    phone_display = (
                        format_phone_display(decrypted) if decrypted else "(unavailable)"
                    )
                recipient_rows.append(
                    {
                        "display_name": recipient.display_name or "—",
                        "phone": phone_display,
                        "status": recipient.status.value,
                        "restart_count": recipient.restart_count,
                        "billed_amount_usd": recipient.billed_amount_usd,
                        "error_message": recipient.error_message or "—",
                    }
                )
            is_voice = blast.channel.value == "voice"
            session.expunge_all()
        cancellable = blast.status in (
            BlastStatus.RUNNING,
            BlastStatus.CONFIRMED,
            BlastStatus.DRAFT,
        ) or has_active_calls
        response = templates.TemplateResponse(
            request,
            "blast_detail.html",
            context(
                request,
                user,
                blast=blast,
                status_breakdown=breakdown,
                cancellable=cancellable,
                recipients=recipient_rows,
                any_purged=any_purged,
                is_voice=is_voice,
                status_filter=status_filter,
                flash=None,
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.post("/blasts/{blast_id}/cancel")
    async def blast_cancel(
        request: Request,
        blast_id: str,
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            require_role(request, UserRole.SENDER)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        with session_factory() as session:
            try:
                await orchestrator.cancel_blast(session, blast_id, telephony_resolver())
                session.commit()
            except BlastStateError:
                return Response(status_code=404)
        return redirect(f"/blasts/{blast_id}")

    # -- DNC -----------------------------------------------------------------

    @router.get("/dnc", response_class=HTMLResponse)
    def dnc_page(request: Request) -> Response:
        user = current_user(request)
        if user is None:
            return redirect("/login")
        gate = setup_gate_response(request, user)
        if gate is not None:
            return gate
        with session_factory() as session:
            entries = dnc_service.list_entries(session, active_only=True)
            for entry in entries:
                entry.masked_phone = DncService.mask_phone(  # type: ignore[attr-defined]
                    dnc_service.decrypt_phone(entry)
                )
            session.expunge_all()
        return templates.TemplateResponse(
            request,
            "dnc.html",
            context(
                request,
                user,
                entries=entries,
                is_admin=user.role == UserRole.ADMIN,
                error=None,
                flash=None,
            ),
        )

    @router.post("/dnc/add")
    def dnc_add(
        request: Request,
        phone: Annotated[str, Form()] = "",
        channel: Annotated[str, Form()] = "all",
        reason: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            require_role(request, UserRole.ADMIN)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_mutate_settings:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        try:
            dnc_channel = DncChannel(channel)
        except ValueError:
            dnc_channel = DncChannel.ALL
        if dnc_channel == DncChannel.SMS and not settings.sms_enabled:
            return Response(status_code=403, content="SMS is disabled in this deployment")
        with session_factory() as session:
            try:
                dnc_service.add_opt_out(
                    session, phone, dnc_channel, DncSource.MANUAL, reason=reason or None
                )
                session.commit()
            except ValueError:
                return Response(status_code=422, content="invalid phone number")
        return redirect("/dnc")

    @router.post("/dnc/{entry_id}/remove")
    def dnc_remove(
        request: Request,
        entry_id: str,
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            require_role(request, UserRole.ADMIN)
        except RedirectToLoginError:
            return redirect("/login")
        except PermissionError:
            return Response(status_code=403, content="insufficient role")
        try:
            verify_csrf_or_403(request, csrf_token)
        except PermissionError:
            return Response(status_code=403, content="invalid CSRF token")
        if not entitlement().can_mutate_settings:
            return Response(status_code=403, content="entitlement suspended: read-only mode")
        with session_factory() as session:
            from herald.db.models import DncEntry

            entry = session.get(DncEntry, entry_id)
            if entry is None:
                return Response(status_code=404)
            entry.is_active = False
            session.commit()
        return redirect("/dnc")

    @router.get("/dnc/export.csv")
    def dnc_export(request: Request) -> Response:
        # DNC export stays available even when the entitlement is suspended
        # (DEC-003 §5: restrictive but non-destructive).
        user = current_user(request)
        if user is None:
            return redirect("/login")
        with session_factory() as session:
            csv_text = dnc_service.export_csv(session, masked=True, active_only=False)
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=dnc-export.csv"},
        )

    return router


__all__ = [
    "RedirectToLoginError",
    "create_ui_router",
    "csrf_token_for",
]
