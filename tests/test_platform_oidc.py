import base64
import hashlib
import json
import time

import pytest

from herald.auth.entitlements import EntitlementClient, EntitlementStatus
from herald.auth.platform_oidc import (
    JWKSCache,
    OIDCError,
    StateStore,
    build_authorization_url,
    build_logout_url,
    generate_pkce_pair,
    map_platform_role,
    validate_id_token,
)
from herald.config import HeraldSettings
from herald.db.models import UserRole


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
        "kid": "test-key-1",
        "alg": "RS256",
        "n": _int_b64(numbers.n),
        "e": _int_b64(numbers.e),
    }
    return private_key, jwk


def _sign_rs256(private_key, claims: dict, kid: str = "test-key-1") -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    ).encode()
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode()}.{_b64url(signature)}"


ISSUER = "https://platform.example.org"
CLIENT_ID = "herald-client-1"
ORG_ID = "org-stpaul"


def _platform_settings() -> HeraldSettings:
    return HeraldSettings(
        secret_key="test-secret",
        platform_oidc_issuer=ISSUER,
        platform_oidc_client_id=CLIENT_ID,
        platform_oidc_client_secret="secret",
        platform_org_id=ORG_ID,
        platform_api_url="https://api.platform.example.org",
    )


def _valid_claims(now: int | None = None) -> dict:
    current = int(time.time()) if now is None else now
    return {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "user-abc",
        "exp": current + 600,
        "iat": current,
        "org_id": ORG_ID,
        "nonce": "nonce-123",
        "org_role": "admin",
    }


class _StubJWKSCache(JWKSCache):
    """JWKS cache stub that serves a fixed key with zero network access."""

    def __init__(self, jwk: dict):
        super().__init__(jwks_uri="https://unused.example.org/jwks")
        self._keys = {jwk["kid"]: jwk}
        self._fetched_at = time.time()

    def _fetch(self) -> None:  # never hit network in tests
        self._fetched_at = time.time()


def test_pkce_s256_generation() -> None:
    verifier, challenge = generate_pkce_pair()
    assert len(verifier) >= 43
    expected = _b64url(hashlib.sha256(verifier.encode()).digest())
    assert challenge == expected
    # Pairs are unique per call.
    assert generate_pkce_pair() != (verifier, challenge)


def test_state_store_validates_and_consumes() -> None:
    store = StateStore()
    entry = store.issue(now=1000.0)
    consumed = store.consume(entry.state, now=1000.0 + 120)  # > 90s TTL honored
    assert consumed.nonce == entry.nonce
    # Single-use: second consume fails.
    with pytest.raises(OIDCError):
        store.consume(entry.state, now=1000.0 + 121)


def test_state_store_expired_rejected() -> None:
    store = StateStore()
    entry = store.issue(now=1000.0)
    with pytest.raises(OIDCError):
        store.consume(entry.state, now=1000.0 + store.ttl_seconds + 1)


def test_state_store_unknown_rejected() -> None:
    with pytest.raises(OIDCError):
        StateStore().consume("no-such-state")


def test_authorization_url_contains_pkce_params() -> None:
    store = StateStore()
    entry = store.issue()
    url = build_authorization_url(
        _platform_settings(), entry, "https://platform.example.org/authorize", "https://h/cb"
    )
    assert "code_challenge=" in url
    assert "code_challenge_method=S256" in url
    assert f"state={entry.state}" in url
    assert f"nonce={entry.nonce}" in url
    expected_challenge = _b64url(hashlib.sha256(entry.code_verifier.encode()).digest())
    assert f"code_challenge={expected_challenge}" in url


def test_validate_rs256_valid_token(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    token = _sign_rs256(private_key, _valid_claims())
    claims = validate_id_token(
        token, _platform_settings(), _StubJWKSCache(jwk), expected_nonce="nonce-123"
    )
    assert claims["sub"] == "user-abc"
    assert claims["org_id"] == ORG_ID


def test_validate_rejects_wrong_org_fail_closed(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    claims = _valid_claims()
    claims["org_id"] = "org-other-tenant"
    token = _sign_rs256(private_key, claims)
    with pytest.raises(OIDCError, match="org_id"):
        validate_id_token(token, _platform_settings(), _StubJWKSCache(jwk))


def test_validate_rejects_missing_org_fail_closed(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    claims = _valid_claims()
    del claims["org_id"]
    token = _sign_rs256(private_key, claims)
    with pytest.raises(OIDCError, match="org_id"):
        validate_id_token(token, _platform_settings(), _StubJWKSCache(jwk))


def test_validate_rejects_bad_signature(rsa_keypair) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key, jwk = rsa_keypair
    token = _sign_rs256(private_key, _valid_claims())
    # Sign with a different key but present the original jwk.
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    evil_token = _sign_rs256(other_key, _valid_claims())
    with pytest.raises(OIDCError, match="signature"):
        validate_id_token(evil_token, _platform_settings(), _StubJWKSCache(jwk))
    # Tampered payload also fails even though signature segment is well-formed.
    header_b64, payload_b64, sig = token.split(".")
    tampered_claims = _valid_claims()
    tampered_claims["org_role"] = "owner"
    bad = f"{header_b64}.{_b64url(json.dumps(tampered_claims).encode())}.{sig}"
    with pytest.raises(OIDCError):
        validate_id_token(bad, _platform_settings(), _StubJWKSCache(jwk))


def test_validate_rejects_expired_and_wrong_issuer_audience_nonce(rsa_keypair) -> None:
    private_key, jwk = rsa_keypair
    settings = _platform_settings()
    cache = _StubJWKSCache(jwk)

    expired = _valid_claims()
    expired["exp"] = int(time.time()) - 10
    with pytest.raises(OIDCError, match="expired"):
        validate_id_token(_sign_rs256(private_key, expired), settings, cache)

    wrong_iss = _valid_claims()
    wrong_iss["iss"] = "https://evil.example.org"
    with pytest.raises(OIDCError, match="issuer"):
        validate_id_token(_sign_rs256(private_key, wrong_iss), settings, cache)

    wrong_aud = _valid_claims()
    wrong_aud["aud"] = "another-client"
    with pytest.raises(OIDCError, match="audience"):
        validate_id_token(_sign_rs256(private_key, wrong_aud), settings, cache)

    with pytest.raises(OIDCError, match="nonce"):
        validate_id_token(
            _sign_rs256(private_key, _valid_claims()), settings, cache, expected_nonce="different"
        )


def test_validate_rejects_malformed(rsa_keypair) -> None:
    _private_key, jwk = rsa_keypair
    with pytest.raises(OIDCError):
        validate_id_token("not-a-jwt", _platform_settings(), _StubJWKSCache(jwk))


def test_role_mapping_fail_closed() -> None:
    assert map_platform_role("owner") is UserRole.ADMIN
    assert map_platform_role("admin") is UserRole.ADMIN
    assert map_platform_role("member") is UserRole.SENDER
    assert map_platform_role("viewer") is UserRole.VIEWER
    for bad in ("superuser", "", None, "root", "ADMIN"):
        with pytest.raises(OIDCError):
            map_platform_role(bad)


def test_logout_url_builder() -> None:
    url = build_logout_url(
        "https://platform.example.org/logout",
        id_token_hint="token123",
        post_logout_redirect_uri="https://herald.stpaulaustin.org/",
        state="st",
    )
    assert url.startswith("https://platform.example.org/logout?")
    assert "id_token_hint=token123" in url
    assert "post_logout_redirect_uri=https%3A%2F%2Fherald.stpaulaustin.org%2F" in url
    assert "state=st" in url
    assert build_logout_url("https://x/logout") == "https://x/logout"


# ---- EntitlementClient ----


def test_entitlement_standalone_zero_network() -> None:
    settings = HeraldSettings(secret_key="test-secret")
    assert not settings.platform_enabled
    client = EntitlementClient(settings)
    entitlement = client.current()
    assert entitlement.status is EntitlementStatus.STANDALONE
    assert entitlement.can_send_blasts
    assert entitlement.can_mutate_settings
    assert entitlement.can_import_recipients


def _mock_httpx(monkeypatch, payload: dict | None, etag: str | None = None, fail=None):
    class Response:
        def __init__(self, status_code: int, data: dict | None, headers: dict):
            self.status_code = status_code
            self._data = data
            self.headers = headers

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                import httpx

                raise httpx.HTTPStatusError("err", request=None, response=None)

    calls: list[dict] = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers or {}})
        if fail is not None:
            raise fail
        if headers and headers.get("If-None-Match") == etag:
            return Response(304, None, {})
        return Response(200, payload, {"etag": etag} if etag else {})

    import httpx

    monkeypatch.setattr(httpx, "get", fake_get)
    return calls


def test_entitlement_fetch_and_status_enforcement(monkeypatch) -> None:
    settings = _platform_settings()
    monkeypatch.setattr(time, "time", time.time)
    _mock_httpx(monkeypatch, {"status": "paid"}, etag='"v1"')
    client = EntitlementClient(settings)
    e = client.current()
    assert e.status is EntitlementStatus.PAID
    assert e.can_send_blasts

    for status, can_send in (("gratis", True), ("paid", True), ("suspended", False)):
        _mock_httpx(monkeypatch, {"status": status}, etag='"x"')
        c = EntitlementClient(settings)
        ent = c.current()
        assert ent.can_send_blasts is can_send
        if status == "suspended":
            # Read-only + export mode; never destructive.
            assert ent.can_view
            assert ent.can_export_dnc
            assert not ent.can_mutate_settings
            assert not ent.can_import_recipients


def test_entitlement_etag_caching(monkeypatch) -> None:
    settings = _platform_settings()
    calls = _mock_httpx(monkeypatch, {"status": "gratis"}, etag='"v1"')
    client = EntitlementClient(settings)
    client.current()
    assert len(calls) == 1
    client.current()  # within 10-minute TTL: no network
    assert len(calls) == 1


def test_entitlement_refetch_sends_etag(monkeypatch) -> None:
    settings = _platform_settings()
    calls = _mock_httpx(monkeypatch, {"status": "gratis"}, etag='"v1"')
    client = EntitlementClient(settings, cache_ttl_seconds=10)
    t0 = 1_000_000.0
    client.current(now=t0)
    client.current(now=t0 + 11)  # past TTL, revalidates with If-None-Match
    assert len(calls) == 2
    assert calls[1]["headers"].get("If-None-Match") == '"v1"'


def test_entitlement_outage_grace_window(monkeypatch) -> None:
    import httpx

    settings = _platform_settings()
    t0 = 1_000_000.0
    _mock_httpx(monkeypatch, {"status": "paid"}, etag='"v1"')
    client = EntitlementClient(settings, cache_ttl_seconds=10)
    assert client.current(now=t0).status is EntitlementStatus.PAID

    # Network down within grace: last cached entitlement honored.
    _mock_httpx(monkeypatch, None, fail=httpx.ConnectError("down"))
    within = client.current(now=t0 + 3600)
    assert within.status is EntitlementStatus.PAID
    assert within.can_send_blasts

    # Network down beyond 24h grace: fail closed read-only.
    beyond = client.current(now=t0 + 25 * 3600)
    assert beyond.status is EntitlementStatus.UNKNOWN
    assert not beyond.can_send_blasts
    assert not beyond.can_mutate_settings


def test_entitlement_never_fetched_and_network_down_fails_closed(monkeypatch) -> None:
    import httpx

    settings = _platform_settings()
    _mock_httpx(monkeypatch, None, fail=httpx.ConnectError("down"))
    client = EntitlementClient(settings)
    ent = client.current()
    assert ent.status is EntitlementStatus.UNKNOWN
    assert not ent.can_send_blasts
