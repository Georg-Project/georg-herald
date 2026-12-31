"""DEC-003 v2 tests: provider resolution, custom OIDC validation, UI and E2E login."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.auth.oidc_config import (
    GEORG_OIDC_ISSUER,
    GEORG_PLATFORM_API_URL,
    OIDCRuntimeConfig,
    resolve_oidc_config,
)
from herald.auth.passwords import hash_password
from herald.auth.platform_oidc import JWKSCache, OIDCError, validate_oidc_id_token
from herald.auth.sessions import SESSION_COOKIE_NAME, encode_session
from herald.config import HeraldSettings
from herald.db.models import ChurchSettings, User, UserRole
from herald.security.crypto import SecretBox
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "oidc-v2-test-secret"
ISSUER = "https://idp.example.org"
CLIENT_ID = "herald-custom"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


@pytest.fixture
def rsa_keypair():
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private_key.public_key().public_numbers()

    def _int_b64(n: int) -> str:
        length = (n.bit_length() + 7) // 8
        return _b64url(n.to_bytes(length, "big"))

    jwk = {
        "kty": "RSA",
        "kid": "custom-key-1",
        "alg": "RS256",
        "n": _int_b64(numbers.n),
        "e": _int_b64(numbers.e),
    }
    return private_key, jwk


def _sign_rs256(private_key, claims: dict, kid: str = "custom-key-1") -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    ).encode()
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode()}.{_b64url(signature)}"


class _StubJWKSCache(JWKSCache):
    def __init__(self, jwk: dict):
        super().__init__(jwks_uri="https://unused.invalid/jwks")
        self._keys = {jwk["kid"]: jwk}
        self._fetched_at = time.time()

    def _fetch(self) -> None:
        self._fetched_at = time.time()


def _custom_config(domain: str | None = "example.org") -> OIDCRuntimeConfig:
    return OIDCRuntimeConfig(
        provider="custom",
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret="secret",
        allowed_domain=domain,
    )


def _claims(**overrides) -> dict:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "custom-sub-1",
        "exp": now + 600,
        "iat": now,
        "nonce": "nonce-1",
        "email": "person@example.org",
        "email_verified": True,
    }
    claims.update(overrides)
    return claims


def test_custom_oidc_validation_requires_email_verified(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    cache = _StubJWKSCache(jwk)
    valid = validate_oidc_id_token(
        _sign_rs256(private_key, _claims()), _custom_config(), cache, expected_nonce="nonce-1"
    )
    assert valid["email"] == "person@example.org"

    for value in (False, None, "true"):
        claims = _claims()
        if value is None:
            del claims["email_verified"]
        else:
            claims["email_verified"] = value
        with pytest.raises(OIDCError, match="email_verified"):
            validate_oidc_id_token(_sign_rs256(private_key, claims), _custom_config(), cache)


def test_custom_oidc_allowed_domain_enforcement(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    cache = _StubJWKSCache(jwk)
    with pytest.raises(OIDCError, match="domain"):
        validate_oidc_id_token(
            _sign_rs256(private_key, _claims(email="person@evil.example.com")),
            _custom_config(),
            cache,
        )
    # No configured domain means any verified email domain is acceptable.
    assert (
        validate_oidc_id_token(
            _sign_rs256(private_key, _claims(email="person@other.example.com")),
            _custom_config(domain=None),
            cache,
        )["sub"]
        == "custom-sub-1"
    )


def test_georg_preset_defaults_to_canonical_issuer(tmp_path: Path) -> None:
    assert GEORG_OIDC_ISSUER == "https://id.georg.church"
    assert GEORG_PLATFORM_API_URL == "https://api.georg.church"
    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/canon.db",
        oidc_provider="georg",
        oidc_client_id=CLIENT_ID,
        platform_org_id="org-1",
    )
    config = resolve_oidc_config(settings)
    assert config.provider == "georg"
    assert config.issuer == "https://id.georg.church"
    assert config.platform_api_url == "https://api.georg.church"
    assert config.enabled
    assert config.mode == "platform"


def test_georg_preset_explicit_issuer_overrides_canonical_default(tmp_path: Path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/override.db",
        oidc_provider="georg",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        platform_org_id="org-1",
        platform_api_url="https://api.example.org",
    )
    config = resolve_oidc_config(settings)
    assert config.issuer == ISSUER
    assert config.platform_api_url == "https://api.example.org"


def test_georg_preset_database_config_defaults_to_canonical_issuer(tmp_path: Path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/dbcanon.db",
        data_dir=tmp_path / "data",
    )
    app = create_app(settings)
    factory = app.state.session_factory
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="Test",
                oidc_provider="georg",
                oidc_client_id=CLIENT_ID,
                oidc_platform_org_id="org-1",
            )
        )
        session.commit()
    config = resolve_oidc_config(settings, factory)
    assert config.provider == "georg"
    assert config.issuer == "https://id.georg.church"
    assert config.platform_api_url == "https://api.georg.church"


def test_georg_preset_whitespace_new_issuer_falls_back_to_legacy(tmp_path: Path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/ws.db",
        oidc_provider="georg",
        oidc_issuer="   ",
        platform_oidc_issuer="https://legacy-idp.example.org",
        oidc_client_id=CLIENT_ID,
        platform_org_id="org-1",
    )
    config = resolve_oidc_config(settings)
    assert config.issuer == "https://legacy-idp.example.org"


def test_legacy_env_without_endpoints_uses_canonical_defaults(tmp_path: Path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/legacydefaults.db",
        platform_oidc_client_id="legacy-client",
        platform_org_id="org-1",
    )
    config = resolve_oidc_config(settings)
    assert config.provider == "georg"
    assert config.source == "legacy-env"
    assert config.issuer == "https://id.georg.church"
    assert config.platform_api_url == "https://api.georg.church"
    assert settings.platform_enabled


def _login_admin(client: TestClient) -> str:
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    client.post(
        "/login",
        data={
            "email": "admin@example.org",
            "password": "break-glass-password",
            "csrf_token": token,
        },
    )
    session_cookie = client.cookies.get(SESSION_COOKIE_NAME)
    return csrf_token_for(session_cookie, SECRET)


def test_clearing_canonical_georg_issuer_keeps_client_secret(tmp_path: Path) -> None:
    from herald.auth.entitlements import Entitlement, EntitlementStatus

    class PaidEntitlements:
        def current(self):
            return Entitlement.from_status(EntitlementStatus.PAID)

    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/ui.db",
        data_dir=tmp_path / "data",
        base_url="http://herald.test",
    )
    app = create_app(settings, entitlement_client=PaidEntitlements())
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
                church_name="Test",
                oidc_provider="georg",
                oidc_issuer="https://id.georg.church",
                oidc_client_id=CLIENT_ID,
                oidc_client_secret_enc=SecretBox(SECRET).encrypt("georg-secret"),
                oidc_platform_org_id="org-1",
            )
        )
        session.commit()
    csrf = _login_admin(client)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf,
            "action": "save",
            "church_name": "Test Church",
            "max_recipients_per_blast": "500",
            "max_spend_usd_per_blast": "25",
            "oidc_provider": "georg",
            "oidc_issuer": "",
            "oidc_client_id": CLIENT_ID,
            "oidc_client_secret": "",
            "oidc_platform_org_id": "org-1",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_issuer is None
        assert church.oidc_client_secret_enc is not None
        assert SecretBox(SECRET).decrypt(church.oidc_client_secret_enc) == "georg-secret"
    config = resolve_oidc_config(settings, factory)
    assert config.issuer == "https://id.georg.church"


def test_whitespace_legacy_values_do_not_trigger_georg_backcompat(tmp_path: Path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/wslegacy.db",
        platform_oidc_client_id="   ",
        platform_org_id="org-1",
    )
    assert not settings.platform_enabled
    assert resolve_oidc_config(settings).provider == "disabled"


def test_custom_oidc_does_not_require_platform_fields() -> None:
    config = _custom_config()
    assert config.enabled
    assert not config.platform_enabled
    assert config.mode == "standalone"


def test_env_provider_resolution_and_legacy_backcompat(tmp_path: Path) -> None:
    custom = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/x.db",
        oidc_provider="custom",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        oidc_client_secret="secret",
        oidc_allowed_domain="example.org",
    )
    config = resolve_oidc_config(custom)
    assert config.provider == "custom"
    assert config.source == "env"
    assert config.mode == "standalone"
    assert custom.mode == "standalone"

    legacy = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/y.db",
        platform_oidc_issuer="https://platform.example.org",
        platform_oidc_client_id="legacy-client",
        platform_org_id="org-1",
        platform_api_url="https://api.example.org",
    )
    legacy_config = resolve_oidc_config(legacy)
    assert legacy_config.provider == "georg"
    assert legacy_config.source == "legacy-env"
    assert legacy_config.mode == "platform"

    disabled = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/z.db",
        oidc_provider="disabled",
        platform_oidc_issuer="https://platform.example.org",
        platform_oidc_client_id="legacy-client",
        platform_org_id="org-1",
        platform_api_url="https://api.example.org",
    )
    assert resolve_oidc_config(disabled).provider == "disabled"
    assert disabled.mode == "standalone"

    georg = HeraldSettings(
        secret_key=SECRET,
        database_url=f"sqlite:///{tmp_path}/g.db",
        oidc_provider="georg",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        platform_org_id="org-1",
        platform_api_url="https://api.example.org",
    )
    assert georg.mode == "platform"


@pytest.fixture
def custom_env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        oidc_provider="custom",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        oidc_client_secret="client-secret+with space",
        oidc_allowed_domain="example.org",
    )
    app = create_app(settings)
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
        session.commit()
    from _setup import mark_church_ready

    mark_church_ready(factory, SECRET)
    return settings, app, client, factory


def test_login_page_shows_sso_and_break_glass_local_login(custom_env) -> None:
    _settings, _app, client, _factory = custom_env
    assert client.get("/healthz").json()["mode"] == "standalone"
    page = client.get("/login")
    assert page.status_code == 200
    assert "Sign in with SSO" in page.text
    assert 'type="password" name="password"' in page.text

    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={
            "email": "admin@example.org",
            "password": "break-glass-password",
            "csrf_token": token,
        },
    )
    assert response.status_code == 303
    assert client.get("/").status_code == 200


class _Response:
    def __init__(self, payload: dict):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


def _install_fake_idp(
    monkeypatch,
    private_key,
    jwk: dict,
    extra_claims=None,
    expected_secret="client-secret+with space",
) -> None:
    discovery = {
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "jwks_uri": f"{ISSUER}/jwks",
        "end_session_endpoint": f"{ISSUER}/logout",
    }
    token_holder: dict[str, str] = {}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            assert url == f"{ISSUER}/.well-known/openid-configuration"
            return _Response(discovery)

        async def post(self, url, data, headers=None):
            assert url == f"{ISSUER}/token"
            assert data["client_id"] == CLIENT_ID
            assert "client_secret" not in data
            assert headers is not None
            basic = base64.b64decode(headers["Authorization"].removeprefix("Basic ")).decode()
            assert basic == f"herald-custom:{quote_plus(expected_secret, safe='')}"
            assert data["code_verifier"]
            token_holder["data"] = dict(data)
            claims = _claims(nonce=token_holder["nonce"])
            if extra_claims:
                claims.update(extra_claims)
            return _Response({"id_token": _sign_rs256(private_key, claims)})

    import httpx

    class ClientFactory:
        def __call__(self, *args, **kwargs):
            return FakeAsyncClient(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", ClientFactory())
    monkeypatch.setattr(httpx, "get", lambda url, timeout=0: _Response({"keys": [jwk]}))

    # Stash the nonce when the authorization redirect is generated.
    import herald.web.routes as routes

    original_build = routes.build_authorization_url

    def capture_build(settings, entry, authorization_endpoint, redirect_uri, client_id=None):
        token_holder["nonce"] = entry.nonce
        return original_build(settings, entry, authorization_endpoint, redirect_uri, client_id)

    monkeypatch.setattr(routes, "build_authorization_url", capture_build)


def test_custom_oidc_e2e_login_provisions_viewer_fail_closed(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(monkeypatch, private_key, jwk)
    _settings, _app, client, factory = custom_env

    start = client.get("/auth/oidc/login")
    assert start.status_code == 303
    auth_url = start.headers["location"]
    parsed = urlparse(auth_url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "idp.example.org"
    query = parse_qs(parsed.query)
    assert query["code_challenge_method"] == ["S256"]
    state = query["state"][0]

    callback = client.get(f"/auth/oidc/callback?code=auth-code&state={state}")
    assert callback.status_code == 303
    assert callback.headers["location"] == "/"
    assert client.get("/").status_code == 200
    with factory() as session:
        user = session.execute(select(User).where(User.email == "person@example.org")).scalar_one()
        assert user.role is UserRole.VIEWER
        assert user.oidc_sub is None


def test_custom_oidc_preserves_existing_local_admin_role(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(monkeypatch, private_key, jwk)
    _settings, _app, client, factory = custom_env
    # The fake IdP issues person@example.org. Pre-provision that user as admin;
    # custom OIDC must not demote or grant roles from token claims.
    with factory() as session:
        session.add(
            User(
                email="person@example.org",
                password_hash=hash_password("local-password"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.commit()

    start = client.get("/auth/oidc/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    assert client.get(f"/auth/oidc/callback?code=auth-code&state={state}").status_code == 303
    with factory() as session:
        user = session.execute(select(User).where(User.email == "person@example.org")).scalar_one()
        assert user.role is UserRole.ADMIN


def test_authorization_url_preserves_existing_endpoint_query() -> None:
    from herald.auth.platform_oidc import StateStore, build_authorization_url

    entry = StateStore().issue()
    url = build_authorization_url(
        HeraldSettings(secret_key=SECRET),
        entry,
        f"{ISSUER}/authorize?prompt=consent",
        "http://herald.test/auth/oidc/callback",
        client_id=CLIENT_ID,
    )
    assert "?prompt=consent&response_type=code" in url
    assert url.count("?") == 1


def test_custom_oidc_prefers_exact_email_with_case_variant_accounts(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(monkeypatch, private_key, jwk, {"email": "Case@example.org"})
    _settings, _app, client, factory = custom_env
    with factory() as session:
        session.add_all(
            [
                User(email="Case@example.org", role=UserRole.ADMIN, is_active=True),
                User(email="case@EXAMPLE.org", role=UserRole.VIEWER, is_active=True),
            ]
        )
        session.commit()

    start = client.get("/auth/oidc/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    response = client.get(f"/auth/oidc/callback?code=auth-code&state={state}")
    assert response.status_code == 303
    with factory() as session:
        user = session.execute(select(User).where(User.email == "Case@example.org")).scalar_one()
        assert user.role is UserRole.ADMIN


def test_custom_oidc_matches_exact_internationalized_email(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    email = "JOSÉ@example.org"
    _install_fake_idp(monkeypatch, private_key, jwk, {"email": email})
    _settings, _app, client, factory = custom_env
    with factory() as session:
        session.add(User(email=email, role=UserRole.SENDER, is_active=True))
        session.commit()

    start = client.get("/auth/oidc/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    response = client.get(f"/auth/oidc/callback?code=auth-code&state={state}")
    assert response.status_code == 303
    with factory() as session:
        users = session.execute(select(User).where(User.email == email)).scalars().all()
        assert len(users) == 1
        assert users[0].role is UserRole.SENDER


def test_custom_oidc_does_not_match_subject_across_issuers(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(monkeypatch, private_key, jwk)
    _settings, _app, client, factory = custom_env
    with factory() as session:
        session.add(
            User(
                email="victim@example.org",
                role=UserRole.ADMIN,
                oidc_sub="custom-sub-1",
                is_active=True,
            )
        )
        session.commit()

    start = client.get("/auth/oidc/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    assert client.get(f"/auth/oidc/callback?code=auth-code&state={state}").status_code == 303
    with factory() as session:
        victim = session.execute(
            select(User).where(User.email == "victim@example.org")
        ).scalar_one()
        assert victim.email == "victim@example.org"
        person = session.execute(
            select(User).where(User.email == "person@example.org")
        ).scalar_one()
        assert person.id != victim.id
        assert person.role is UserRole.VIEWER


def test_custom_oidc_matches_existing_email_case_insensitively(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(monkeypatch, private_key, jwk)
    _settings, _app, client, factory = custom_env
    with factory() as session:
        session.add(
            User(
                email="Person@Example.ORG",
                password_hash=hash_password("local-password"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.commit()

    start = client.get("/auth/oidc/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    assert client.get(f"/auth/oidc/callback?code=auth-code&state={state}").status_code == 303
    with factory() as session:
        users = list(
            session.execute(
                select(User).where(User.email.in_(["Person@Example.ORG", "person@example.org"]))
            )
            .scalars()
            .all()
        )
        assert len(users) == 1
        assert users[0].role is UserRole.ADMIN


def test_settings_ui_persists_oidc_with_encrypted_secret(tmp_path: Path) -> None:
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/ui.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
    )
    app = create_app(settings)
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory
    with factory() as session:
        session.add(
            User(
                email="admin@example.org",
                password_hash=hash_password("admin-password"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.commit()

    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    assert (
        client.post(
            "/login",
            data={"email": "admin@example.org", "password": "admin-password", "csrf_token": token},
        ).status_code
        == 303
    )
    session_cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert session_cookie
    csrf = csrf_token_for(session_cookie, SECRET)
    response = client.post(
        "/settings",
        data={
            "csrf_token": csrf,
            "action": "save",
            "church_name": "Test Church",
            "max_recipients_per_blast": "500",
            "max_spend_usd_per_blast": "25",
            "oidc_provider": "custom",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_client_secret": "super-secret-client-value",
            "oidc_allowed_domain": "example.org",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_provider == "custom"
        assert church.oidc_client_secret_enc is not None
        assert b"super-secret-client-value" not in church.oidc_client_secret_enc
        assert (
            SecretBox(SECRET).decrypt(church.oidc_client_secret_enc) == "super-secret-client-value"
        )

    rendered = client.get("/settings?tab=oidc")
    assert rendered.status_code == 200
    assert "Single Sign-On (OIDC)" in rendered.text
    assert "http://herald.test/auth/oidc/callback" in rendered.text
    assert f'value="{ISSUER}"' in rendered.text
    assert f'value="{CLIENT_ID}"' in rendered.text
    assert "super-secret-client-value" not in rendered.text
    assert resolve_oidc_config(settings, factory).provider == "custom"

    base_form = {
        "csrf_token": csrf,
        "action": "save",
        "church_name": "Test Church",
        "max_recipients_per_blast": "500",
        "max_spend_usd_per_blast": "25",
        "oidc_client_id": CLIENT_ID,
        "oidc_allowed_domain": "example.org",
    }
    response = client.post(
        "/settings",
        data={
            **base_form,
            "oidc_provider": "custom",
            "oidc_issuer": "https://replacement.example.org",
            "oidc_client_secret": "",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_client_secret_enc is None

    response = client.post(
        "/settings",
        data={
            **base_form,
            "oidc_provider": "custom",
            "oidc_issuer": "https://replacement.example.org",
            "oidc_client_secret": "replacement-secret",
        },
    )
    assert response.status_code == 303
    response = client.post(
        "/settings",
        data={
            **base_form,
            "oidc_provider": "disabled",
            "oidc_issuer": "https://replacement.example.org",
            "oidc_client_secret": "",
        },
    )
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_provider == "disabled"
        assert church.oidc_client_secret_enc is not None
        assert SecretBox(SECRET).decrypt(church.oidc_client_secret_enc) == "replacement-secret"

    settings.oidc_provider = "disabled"
    assert resolve_oidc_config(settings, factory).provider == "disabled"


def test_georg_oidc_e2e_login_maps_platform_role(tmp_path: Path, monkeypatch, rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(
        monkeypatch,
        private_key,
        jwk,
        extra_claims={"org_id": "org-stpaul", "org_role": "admin"},
        expected_secret="client-secret",
    )
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/georg.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        oidc_provider="georg",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        oidc_client_secret="client-secret",
        platform_org_id="org-stpaul",
        platform_api_url="https://api.example.org",
    )
    app = create_app(settings)
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory

    page = client.get("/login")
    assert "Sign in with Georg" in page.text
    start = client.get("/auth/oidc/login")
    assert start.status_code == 303
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/oidc/callback?code=auth-code&state={state}")
    assert callback.status_code == 303
    with factory() as session:
        user = session.execute(select(User).where(User.email == "person@example.org")).scalar_one()
        assert user.role is UserRole.ADMIN

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["mode"] == "platform"


def test_dynamic_georg_entitlement_enforcement_uses_runtime_config(monkeypatch) -> None:
    from herald.auth.entitlements import EntitlementClient, EntitlementStatus

    config = OIDCRuntimeConfig(
        provider="georg",
        issuer=ISSUER,
        client_id=CLIENT_ID,
        platform_org_id="org-stpaul",
        platform_api_url="https://api.example.org",
    )
    calls: list[str] = []

    class Response:
        status_code = 200
        headers: dict[str, str] = {}

        def json(self):
            return {"status": "paid"}

        def raise_for_status(self):
            return None

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return Response()

    monkeypatch.setattr("httpx.get", fake_get)
    client = EntitlementClient(
        HeraldSettings(secret_key=SECRET), runtime_config_resolver=lambda: config
    )
    entitlement = client.current()
    assert entitlement.status is EntitlementStatus.PAID
    assert calls == ["https://api.example.org/v1/orgs/org-stpaul/entitlements/herald"]

    custom_calls: list[str] = []
    monkeypatch.setattr(
        "httpx.get", lambda *args, **kwargs: custom_calls.append(args) or Response()
    )
    custom_client = EntitlementClient(
        HeraldSettings(secret_key=SECRET), runtime_config_resolver=_custom_config
    )
    assert custom_client.current().status is EntitlementStatus.STANDALONE
    assert custom_calls == []


def test_georg_namespaced_org_claim_and_conflicting_duplicates(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    cache = _StubJWKSCache(jwk)
    georg = OIDCRuntimeConfig(
        provider="georg",
        issuer=ISSUER,
        client_id=CLIENT_ID,
        platform_org_id="org-stpaul",
        platform_api_url="https://api.example.org",
    )
    claims = _claims(org_id="org-stpaul")
    del claims["org_id"]
    claims["https://georg.org/claims/org_id"] = "org-stpaul"
    assert (
        validate_oidc_id_token(_sign_rs256(private_key, claims), georg, cache)[
            "https://georg.org/claims/org_id"
        ]
        == "org-stpaul"
    )

    claims["org_id"] = "org-stpaul"
    claims["https://georg.org/claims/org_id"] = "org-other"
    with pytest.raises(OIDCError, match="conflicting"):
        validate_oidc_id_token(_sign_rs256(private_key, claims), georg, cache)


def test_custom_oidc_e2e_rejects_disallowed_domain_fail_closed(
    custom_env, monkeypatch, rsa_keypair
) -> None:
    private_key, jwk = rsa_keypair
    _install_fake_idp(
        monkeypatch,
        private_key,
        jwk,
        extra_claims={"email": "person@evil.example.com"},
    )
    _settings, _app, client, factory = custom_env
    start = client.get("/auth/oidc/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/oidc/callback?code=auth-code&state={state}")
    assert callback.status_code == 401
    with factory() as session:
        assert (
            session.execute(select(User).where(User.email == "person@evil.example.com")).first()
            is None
        )


def test_custom_oidc_validates_es256_jwks() -> None:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    private_key = ec.generate_private_key(ec.SECP256R1())
    numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "kid": "ec-key-1",
        "alg": "ES256",
        "x": _b64url(numbers.x.to_bytes(32, "big")),
        "y": _b64url(numbers.y.to_bytes(32, "big")),
    }
    header = {"alg": "ES256", "typ": "JWT", "kid": "ec-key-1"}
    claims = _claims()
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    ).encode()
    der_signature = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_signature)
    token = f"{signing_input.decode()}.{_b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"

    validated = validate_oidc_id_token(
        token,
        _custom_config(),
        _StubJWKSCache(jwk),
        expected_nonce="nonce-1",
    )
    assert validated["sub"] == "custom-sub-1"


def test_entitlement_cache_does_not_cross_georg_organizations(monkeypatch) -> None:
    from herald.auth.entitlements import EntitlementClient, EntitlementStatus

    current_org = {"value": "org-a"}
    statuses = {"org-a": "paid", "org-b": "suspended"}
    calls: list[str] = []

    class Response:
        status_code = 200
        headers: dict[str, str] = {}

        def __init__(self, status: str):
            self.status = status

        def json(self):
            return {"status": self.status}

        def raise_for_status(self):
            return None

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        org = "org-a" if "/orgs/org-a/" in url else "org-b"
        return Response(statuses[org])

    def runtime_config() -> OIDCRuntimeConfig:
        return OIDCRuntimeConfig(
            provider="georg",
            issuer=ISSUER,
            client_id=CLIENT_ID,
            platform_org_id=current_org["value"],
            platform_api_url="https://api.example.org",
        )

    monkeypatch.setattr("httpx.get", fake_get)
    client = EntitlementClient(
        HeraldSettings(secret_key=SECRET), runtime_config_resolver=runtime_config
    )
    assert client.current().status is EntitlementStatus.PAID
    current_org["value"] = "org-b"
    assert client.current().status is EntitlementStatus.SUSPENDED
    assert len(calls) == 2


def test_undecryptable_georg_secret_fails_closed_instead_of_standalone(tmp_path: Path) -> None:
    from herald.auth.entitlements import EntitlementClient, EntitlementStatus

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/corrupt.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
    )
    app = create_app(settings)
    factory = app.state.session_factory
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="Test Church",
                oidc_provider="georg",
                oidc_issuer=ISSUER,
                oidc_client_id=CLIENT_ID,
                oidc_client_secret_enc=SecretBox("different-secret").encrypt("secret"),
                oidc_platform_org_id="org-stpaul",
                oidc_platform_api_url="https://api.example.org",
            )
        )
        session.commit()

    config = resolve_oidc_config(settings, factory)
    assert config.provider == "georg"
    assert config.configuration_error
    assert not config.enabled
    entitlement = EntitlementClient(settings, runtime_config_resolver=lambda: config).current()
    assert entitlement.status is EntitlementStatus.UNKNOWN
    assert not entitlement.can_send_blasts


def test_break_glass_admin_can_repair_georg_oidc_when_read_only(tmp_path: Path) -> None:
    from herald.auth.entitlements import Entitlement, EntitlementStatus

    class SuspendedEntitlements:
        def current(self):
            return Entitlement.from_status(EntitlementStatus.SUSPENDED)

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/recovery.db",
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
                oidc_platform_api_url="https://api.example.org",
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
    session_cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert session_cookie
    csrf = csrf_token_for(session_cookie, SECRET)
    form = {
        "csrf_token": csrf,
        "action": "save",
        "church_name": "Test Church",
        "max_recipients_per_blast": "500",
        "max_spend_usd_per_blast": "25",
        "oidc_provider": "georg",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_platform_org_id": "org-stpaul",
        "oidc_platform_api_url": "https://api.example.org",
    }
    assert client.post("/settings", data={**form, "plivo_auth_token": "mutate"}).status_code == 403
    response = client.post("/settings", data=form)
    assert response.status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_platform_org_id == "org-stpaul"
        admin = session.execute(
            select(User).where(User.email == "admin@example.org")
        ).scalar_one()
        admin_id = admin.id

    oidc_cookie = encode_session(admin_id, SECRET, auth_method="oidc")
    client.cookies.set(SESSION_COOKIE_NAME, oidc_cookie)
    response = client.post(
        "/settings",
        data={**form, "csrf_token": csrf_token_for(oidc_cookie, SECRET)},
    )
    assert response.status_code == 403


def test_oidc_recovery_preserves_prefilled_caller_id_and_blocks_changes(tmp_path: Path) -> None:
    """In read-only OIDC recovery, unchanged pre-filled church/verify numbers
    must not block OIDC saves, while changing church_phone_number must be 403."""
    from herald.auth.entitlements import Entitlement, EntitlementStatus
    from herald.security.crypto import SecretBox

    class SuspendedEntitlements:
        def current(self):
            return Entitlement.from_status(EntitlementStatus.SUSPENDED)

    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/recovery-caller.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
    )
    app = create_app(settings, entitlement_client=SuspendedEntitlements())
    client = TestClient(app, follow_redirects=False)
    factory = app.state.session_factory
    box = SecretBox(SECRET)
    saved_caller = "+15125550100"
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
                oidc_platform_api_url="https://api.example.org",
                default_caller_id=box.encrypt(saved_caller),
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
    session_cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert session_cookie
    csrf = csrf_token_for(session_cookie, SECRET)
    form = {
        "csrf_token": csrf,
        "action": "save",
        "church_name": "Test Church",
        "max_recipients_per_blast": "500",
        "max_spend_usd_per_blast": "25",
        "church_phone_number": saved_caller,
        "verify_number": saved_caller,
        "oidc_provider": "georg",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_platform_org_id": "org-stpaul",
        "oidc_platform_api_url": "https://api.example.org",
    }
    # Changing church_phone_number in OIDC recovery must be rejected.
    assert (
        client.post(
            "/settings",
            data={**form, "church_phone_number": "512-555-0199"},
        ).status_code
        == 403
    )
    # Submitting the unchanged pre-filled church/verify numbers succeeds.
    assert client.post("/settings", data=form).status_code == 303
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.oidc_platform_org_id == "org-stpaul"
        assert church.default_caller_id is not None
        assert box.decrypt(church.default_caller_id) == saved_caller
