"""Opt-in Georg Platform OIDC seam: Authorization Code + PKCE, offline JWT
validation against a cached JWKS, single-org pinning, and fail-closed role mapping.

All functions are inert unless ``settings.platform_enabled`` is true. JWT
verification is implemented directly on ``cryptography`` (RS256/ES256) so no new
dependencies are required.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from herald.auth.oidc_config import OIDCRuntimeConfig
from herald.config import HeraldSettings
from herald.db.models import UserRole

STATE_TTL_SECONDS = 300  # >= 90s per DEC-003; five minutes for usability
JWKS_CACHE_TTL_SECONDS = 3600

_ES256_CURVES = {ec.SECP256R1}


class OIDCError(Exception):
    """Raised for any OIDC validation failure (fail-closed)."""


def generate_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    return verifier, challenge


@dataclass
class OIDCState:
    state: str
    nonce: str
    code_verifier: str
    issued_at: float


@dataclass
class StateStore:
    """In-memory state/nonce store with TTL validation."""

    ttl_seconds: int = STATE_TTL_SECONDS
    _states: dict[str, OIDCState] = field(default_factory=dict)

    def issue(self, now: float | None = None) -> OIDCState:
        verifier, _challenge = generate_pkce_pair()
        entry = OIDCState(
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            code_verifier=verifier,
            issued_at=time.time() if now is None else now,
        )
        self._states[entry.state] = entry
        return entry

    def consume(self, state: str, now: float | None = None) -> OIDCState:
        """Validate state and TTL; consume on success (single-use). Raises on failure."""
        current = time.time() if now is None else now
        entry = self._states.pop(state, None)
        if entry is None:
            raise OIDCError("unknown or reused state")
        if current - entry.issued_at > self.ttl_seconds:
            raise OIDCError("expired state")
        return entry


def build_authorization_url(
    settings: HeraldSettings,
    entry: OIDCState,
    authorization_endpoint: str,
    redirect_uri: str,
    client_id: str | None = None,
) -> str:
    from urllib.parse import urlencode

    # Derive the S256 challenge from the verifier stored in the entry.
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(entry.code_verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    params = {
        "response_type": "code",
        "client_id": client_id or settings.platform_oidc_client_id,
        "redirect_uri": redirect_uri,
        "scope": "openid profile email",
        "state": entry.state,
        "nonce": entry.nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    separator = "&" if "?" in authorization_endpoint else "?"
    return f"{authorization_endpoint}{separator}{urlencode(params)}"


def _b64url_decode(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded)


def _jwk_to_public_key(jwk: dict[str, Any]) -> Any:
    kty = jwk.get("kty")
    if kty == "RSA":
        n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
        e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
        return rsa.RSAPublicNumbers(e, n).public_key()
    if kty == "EC" and jwk.get("crv") == "P-256":
        x = int.from_bytes(_b64url_decode(jwk["x"]), "big")
        y = int.from_bytes(_b64url_decode(jwk["y"]), "big")
        return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    raise OIDCError(f"unsupported jwk kty/crv: {kty}/{jwk.get('crv')}")


@dataclass
class JWKSCache:
    """Cached JWKS fetched from the issuer, keyed by kid."""

    jwks_uri: str
    ttl_seconds: int = JWKS_CACHE_TTL_SECONDS
    _keys: dict[str, dict[str, Any]] = field(default_factory=dict)
    _fetched_at: float = 0.0

    def _fetch(self) -> None:
        response = httpx.get(self.jwks_uri, timeout=10.0)
        response.raise_for_status()
        data = response.json()
        self._keys = {kid: jwk for jwk in data.get("keys", []) if (kid := jwk.get("kid"))}
        self._fetched_at = time.time()

    def get_key(self, kid: str | None) -> dict[str, Any]:
        expired = time.time() - self._fetched_at > self.ttl_seconds
        if expired or not self._keys:
            self._fetch()
        if kid is not None and kid in self._keys:
            return self._keys[kid]
        if kid is None and len(self._keys) == 1:
            return next(iter(self._keys.values()))
        # Unknown kid: force one refresh in case keys rotated, then fail closed.
        self._fetch()
        if kid is not None and kid in self._keys:
            return self._keys[kid]
        raise OIDCError("no matching jwk for kid")


def _verify_rs256(public_key: Any, signature: bytes, signing_input: bytes) -> bool:
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        return False
    return True


def _verify_es256(public_key: Any, signature: bytes, signing_input: bytes) -> bool:
    if len(signature) != 64:
        return False
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    der = encode_dss_signature(r, s)
    try:
        public_key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
    except Exception:
        return False
    return True


def _verify_signature(
    alg: str, jwk: dict[str, Any], signing_input: bytes, signature: bytes
) -> bool:
    key = _jwk_to_public_key(jwk)
    if alg == "RS256":
        return _verify_rs256(key, signature, signing_input)
    if alg == "ES256":
        return _verify_es256(key, signature, signing_input)
    raise OIDCError(f"unsupported alg: {alg}")


def _claim_value(claims: dict[str, Any], name: str) -> Any:
    """Return a flat or Georg-namespaced claim value, rejecting conflicting duplicates."""
    flat = claims.get(name)
    namespaced = claims.get(f"https://georg.org/claims/{name}")
    if flat is not None and namespaced is not None and flat != namespaced:
        raise OIDCError(f"conflicting {name} claims")
    return flat if flat is not None else namespaced


def validate_oidc_id_token(
    token: str,
    config: OIDCRuntimeConfig,
    jwks_cache: JWKSCache,
    expected_nonce: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Validate an OIDC id_token offline for a runtime provider configuration.

    Enforces signature (RS256/ES256), issuer, audience, expiry, and nonce. Georg
    additionally pins ``org_id``; custom providers require ``email_verified`` and
    enforce the configured email domain when present.
    """
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
    except ValueError as exc:
        raise OIDCError("malformed jwt") from exc
    try:
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(signature_b64)
    except (ValueError, json.JSONDecodeError) as exc:
        raise OIDCError("malformed jwt segments") from exc

    alg = header.get("alg")
    if alg not in ("RS256", "ES256"):
        raise OIDCError("unexpected alg")
    jwk = jwks_cache.get_key(header.get("kid"))
    signing_input = f"{header_b64}.{payload_b64}".encode()
    if not _verify_signature(alg, jwk, signing_input, signature):
        raise OIDCError("invalid signature")

    current = int(time.time()) if now is None else now
    if claims.get("iss") != config.issuer:
        raise OIDCError("issuer mismatch")
    if int(claims.get("exp", 0)) < current:
        raise OIDCError("token expired")
    aud = claims.get("aud")
    client_id = config.client_id
    if isinstance(aud, list):
        if client_id not in aud:
            raise OIDCError("audience mismatch")
    elif aud != client_id:
        raise OIDCError("audience mismatch")
    if config.provider == "georg":
        # Single-org pinning: fail closed on missing or mismatched org_id.
        if not config.platform_org_id or _claim_value(claims, "org_id") != config.platform_org_id:
            raise OIDCError("org_id mismatch")
    elif config.provider == "custom":
        if claims.get("email_verified") is not True:
            raise OIDCError("email_verified required")
        domain = (config.allowed_domain or "").strip().lower().lstrip("@")
        if domain:
            email = str(claims.get("email") or "").lower()
            if not email.endswith(f"@{domain}"):
                raise OIDCError("email domain mismatch")
    if expected_nonce is not None and claims.get("nonce") != expected_nonce:
        raise OIDCError("nonce mismatch")
    return dict(claims)


def validate_id_token(
    token: str,
    settings: HeraldSettings,
    jwks_cache: JWKSCache,
    expected_nonce: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Backwards-compatible DEC-003 v1 Platform token validation wrapper."""
    config = OIDCRuntimeConfig(
        provider="georg",
        issuer=settings.platform_oidc_issuer,
        client_id=settings.platform_oidc_client_id,
        client_secret=settings.platform_oidc_client_secret,
        platform_org_id=settings.platform_org_id,
        platform_api_url=settings.platform_api_url,
        source="legacy-env",
    )
    return validate_oidc_id_token(token, config, jwks_cache, expected_nonce, now)


def platform_role_from_claims(claims: dict[str, Any]) -> str | None:
    """Extract the Georg platform role, preferring the durable namespaced claim."""
    role = _claim_value(claims, "org_role")
    if role is not None:
        return str(role)
    legacy = claims.get("platform_role") or claims.get("role")
    return str(legacy) if legacy is not None else None


_ROLE_MAP = {
    "owner": UserRole.ADMIN,
    "admin": UserRole.ADMIN,
    "member": UserRole.SENDER,
    "viewer": UserRole.VIEWER,
}


def map_platform_role(platform_role: str | None) -> UserRole:
    """Fail-closed role mapping: unknown or missing roles are rejected."""
    role = _ROLE_MAP.get(platform_role or "")
    if role is None:
        raise OIDCError("unknown platform role")
    return role


def oauth_basic_authorization_header(client_id: str, client_secret: str) -> str:
    """Build an RFC 6749 Basic authorization header with form-encoded parts."""
    userpass = f"{quote_plus(client_id, safe='')}:{quote_plus(client_secret, safe='')}"
    return "Basic " + base64.b64encode(userpass.encode("utf-8")).decode("ascii")


def build_logout_url(
    end_session_endpoint: str,
    id_token_hint: str | None = None,
    post_logout_redirect_uri: str | None = None,
    state: str | None = None,
) -> str:
    """Build an OIDC RP-Initiated Logout URL."""
    from urllib.parse import urlencode

    params: dict[str, str] = {}
    if id_token_hint:
        params["id_token_hint"] = id_token_hint
    if post_logout_redirect_uri:
        params["post_logout_redirect_uri"] = post_logout_redirect_uri
    if state:
        params["state"] = state
    if not params:
        return end_session_endpoint
    return f"{end_session_endpoint}?{urlencode(params)}"


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a, b)
