"""Tabbed Settings UI: rendering, per-tab saves, redirects, and OIDC recovery."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from _telnyxmock import autoconfigure_transport
from herald.auth.entitlements import Entitlement, EntitlementStatus
from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import CallerIdAttestation, ChurchSettings, User, UserRole
from herald.security.crypto import SecretBox
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-tabs"
ISSUER = "https://id.example.org"
CLIENT_ID = "herald-client"


@pytest.fixture()
def env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        sms_enabled=True,
    )
    app = create_app(settings)
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory
    with factory() as session:
        session.add(
            User(
                email="admin@example.org",
                password_hash=hash_password("admin-password-1"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.commit()
    yield settings, app, client, factory


def login_admin(client: TestClient) -> None:
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={"email": "admin@example.org", "password": "admin-password-1", "csrf_token": token},
    )
    assert response.status_code == 303


def csrf(client: TestClient) -> str:
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return csrf_token_for(cookie, SECRET)


def seed_ready_church(factory, caller: str = "+12025550142") -> None:
    box = SecretBox(SECRET)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        if church is None:
            church = ChurchSettings(church_name="Test Church")
            session.add(church)
        church.telephony_provider = "telnyx"
        church.telnyx_api_key_enc = box.encrypt("telnyx-key")
        church.telnyx_connection_id = "conn-1"
        church.default_caller_id = box.encrypt(caller)
        church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
        session.commit()


# -- tab rendering -----------------------------------------------------------


def test_settings_renders_all_five_tabs(env) -> None:
    _s, _a, client, factory = env
    login_admin(client)
    seed_ready_church(factory)

    general = client.get("/settings?tab=general")
    assert general.status_code == 200
    assert 'aria-label="Settings sections"' in general.text
    assert 'name="church_name"' in general.text
    assert 'name="max_recipients_per_blast"' in general.text
    assert 'name="telnyx_api_key"' not in general.text
    assert "Single Sign-On (OIDC)" not in general.text
    assert 'name="tab" value="general"' in general.text

    telephony = client.get("/settings?tab=telephony")
    assert telephony.status_code == 200
    assert 'name="telnyx_api_key"' in telephony.text
    assert "Voice caller ID" in telephony.text
    assert "<h2>SMS</h2>" in telephony.text
    assert 'name="tab" value="telephony"' in telephony.text
    assert 'name="church_name"' not in telephony.text

    oidc = client.get("/settings?tab=oidc")
    assert oidc.status_code == 200
    assert "Single Sign-On (OIDC)" in oidc.text
    assert 'name="tab" value="oidc"' in oidc.text
    assert 'name="telnyx_api_key"' not in oidc.text

    integrations = client.get("/settings?tab=integrations")
    assert integrations.status_code == 200
    assert "Awaiting ACS Realm partner API credentials" in integrations.text

    advanced = client.get("/settings?tab=advanced")
    assert advanced.status_code == 200
    assert "should not normally be needed" in advanced.text
    assert 'name="telnyx_connection_id"' in advanced.text
    assert 'name="tab" value="advanced"' in advanced.text
    # Manual fields moved out of the telephony tab.
    assert 'name="telnyx_connection_id"' not in telephony.text
    assert 'name="autoconfigure_did"' not in telephony.text


def test_settings_default_and_invalid_tab_fall_back_to_general(env) -> None:
    _s, _a, client, factory = env
    login_admin(client)
    seed_ready_church(factory)
    for url in ("/settings", "/settings?tab=bogus", "/settings?tab="):
        page = client.get(url)
        assert page.status_code == 200
        assert 'name="church_name"' in page.text
        assert 'name="telnyx_api_key"' not in page.text


# -- per-tab saves do not clobber other tabs ----------------------------------


def test_general_tab_save_preserves_telephony_and_oidc(env) -> None:
    _s, _a, client, factory = env
    login_admin(client)
    box = SecretBox(SECRET)
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="Original Church",
                telnyx_api_key_enc=box.encrypt("telnyx-key"),
                telnyx_connection_id="conn-1",
                oidc_provider="custom",
                oidc_issuer=ISSUER,
                oidc_client_id=CLIENT_ID,
                oidc_client_secret_enc=box.encrypt("oidc-secret"),
            )
        )
        session.commit()

    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "general",
            "church_name": "Renamed Church",
            "max_recipients_per_blast": "250",
            "max_spend_usd_per_blast": "10",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=general"
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.church_name == "Renamed Church"
        assert church.max_recipients_per_blast == 250
        # Telephony and OIDC values untouched.
        assert box.decrypt(church.telnyx_api_key_enc) == "telnyx-key"
        assert church.telnyx_connection_id == "conn-1"
        assert church.oidc_provider == "custom"
        assert church.oidc_issuer == ISSUER
        assert church.oidc_client_id == CLIENT_ID
        assert box.decrypt(church.oidc_client_secret_enc) == "oidc-secret"


def test_oidc_tab_save_preserves_general_and_telephony(env) -> None:
    _s, _a, client, factory = env
    login_admin(client)
    box = SecretBox(SECRET)
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="Keepme Church",
                max_recipients_per_blast=111,
                telnyx_api_key_enc=box.encrypt("telnyx-key"),
                telnyx_connection_id="conn-1",
            )
        )
        session.commit()

    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "oidc",
            "oidc_provider": "custom",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_client_secret": "new-secret",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=oidc"
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_provider == "custom"
        assert box.decrypt(church.oidc_client_secret_enc) == "new-secret"
        # General and telephony values untouched.
        assert church.church_name == "Keepme Church"
        assert church.max_recipients_per_blast == 111
        assert box.decrypt(church.telnyx_api_key_enc) == "telnyx-key"


def test_telephony_tab_save_preserves_general_and_oidc(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _s, _a, client, factory = env
    login_admin(client)
    # Saving a new Telnyx key triggers auto-configure; mock the Telnyx API.
    real_client_cls = httpx.AsyncClient
    autoconf_client, _requests = autoconfigure_transport(existing=False, with_did=False)

    def client_factory(*args, **kwargs):
        headers = kwargs.get("headers") or {}
        if "Authorization" in headers:
            return autoconf_client
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    box = SecretBox(SECRET)
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="Keepme Church",
                max_spend_usd_per_blast=7.5,
                oidc_provider="custom",
                oidc_issuer=ISSUER,
                oidc_client_id=CLIENT_ID,
                oidc_client_secret_enc=box.encrypt("oidc-secret"),
            )
        )
        session.commit()

    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "telephony",
            "telephony_provider": "telnyx",
            "telnyx_api_key": "fresh-key",
            "church_phone_number": "+12025550142",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings?tab=telephony")
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert box.decrypt(church.telnyx_api_key_enc) == "fresh-key"
        # General and OIDC values untouched.
        assert church.church_name == "Keepme Church"
        assert church.max_spend_usd_per_blast == 7.5
        assert church.oidc_provider == "custom"
        assert church.oidc_issuer == ISSUER
        assert box.decrypt(church.oidc_client_secret_enc) == "oidc-secret"


def test_legacy_full_form_post_still_redirects_to_bare_settings(env) -> None:
    _s, _a, client, factory = env
    login_admin(client)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "church_name": "Legacy Church",
            "max_recipients_per_blast": "500",
            "max_spend_usd_per_blast": "25",
            "oidc_provider": "disabled",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.church_name == "Legacy Church"


# -- telephony action redirects -----------------------------------------------


def test_caller_id_actions_redirect_to_telephony_tab(env) -> None:
    _s, _a, client, _f = env
    login_admin(client)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "initiate_caller_id",
            "tab": "telephony",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=telephony"

    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "verify_caller_id",
            "tab": "telephony",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=telephony"

    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "check_10dlc",
            "tab": "telephony",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=telephony"


def test_autoconfigure_error_renders_on_telephony_tab(env) -> None:
    _s, _a, client, _f = env
    login_admin(client)
    # No API key saved: the error re-render must stay on the telephony tab.
    response = client.post(
        "/settings/telnyx/autoconfigure",
        data={"csrf_token": csrf(client)},
    )
    assert response.status_code == 200
    assert 'name="telnyx_api_key"' in response.text
    assert "Save your Telnyx API key first" in response.text
    assert 'name="tab" value="telephony"' in response.text


# -- OIDC recovery mode -------------------------------------------------------


def _recovery_client(tmp_path: Path, name: str):
    class SuspendedEntitlements:
        def current(self):
            return Entitlement.from_status(EntitlementStatus.SUSPENDED)

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/{name}.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
    )
    app = create_app(settings, entitlement_client=SuspendedEntitlements())
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory
    with factory() as session:
        session.add(
            User(
                email="admin@example.org",
                password_hash=hash_password("break-glass-password"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.add(
            ChurchSettings(
                church_name="Test Church",
                oidc_provider="georg",
                oidc_issuer=ISSUER,
                oidc_client_id=CLIENT_ID,
                oidc_platform_org_id="wrong-org",
            )
        )
        session.commit()
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    assert (
        client.post(
            "/login",
            data={
                "email": "admin@example.org",
                "password": "break-glass-password",
                "csrf_token": token,
            },
        ).status_code
        == 303
    )
    return client, factory


def test_oidc_recovery_rejects_general_and_telephony_tab_saves(tmp_path: Path) -> None:
    client, _factory = _recovery_client(tmp_path, "recovery-reject")
    for tab in ("general", "telephony"):
        response = client.post(
            "/settings",
            data={
                "csrf_token": csrf(client),
                "action": "save",
                "tab": tab,
                "church_name": "Test Church",
                "max_recipients_per_blast": "500",
                "max_spend_usd_per_blast": "25",
            },
        )
        assert response.status_code == 403, tab


def test_oidc_recovery_allows_oidc_tab_save(tmp_path: Path) -> None:
    client, factory = _recovery_client(tmp_path, "recovery-allow")
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "oidc",
            "oidc_provider": "georg",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_platform_org_id": "org-fixed",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=oidc"
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_platform_org_id == "org-fixed"
        # Untouched non-OIDC fields retain their saved values.
        assert church.church_name == "Test Church"


def test_oidc_recovery_rejects_save_when_no_settings_row(tmp_path: Path) -> None:
    """Recovery may correct OIDC on an existing row only; creating a fresh row
    would smuggle a submitted church name past the OIDC-only write boundary."""
    class SuspendedEntitlements:
        def current(self):
            return Entitlement.from_status(EntitlementStatus.SUSPENDED)

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/recovery-empty.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        # Environment-managed Georg OIDC makes the runtime provider georg even
        # with no church settings row, activating break-glass recovery mode.
        oidc_provider="georg",
        oidc_client_id=CLIENT_ID,
    )
    app = create_app(settings, entitlement_client=SuspendedEntitlements())
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory
    with factory() as session:
        session.add(
            User(
                email="admin@example.org",
                password_hash=hash_password("break-glass-password"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        # No ChurchSettings row.
        session.commit()
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    assert (
        client.post(
            "/login",
            data={
                "email": "admin@example.org",
                "password": "break-glass-password",
                "csrf_token": token,
            },
        ).status_code
        == 303
    )
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf(client),
            "action": "save",
            "tab": "oidc",
            "church_name": "Smuggled Name",
            "oidc_provider": "georg",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
        },
    )
    assert response.status_code == 403
    with factory() as session:
        assert session.execute(select(ChurchSettings)).scalars().first() is None
