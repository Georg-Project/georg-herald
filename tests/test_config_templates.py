"""Validate config templates against HeraldSettings and required invariants.

Uses synthetic fixtures for negative tests — never real credentials.
"""

import re
from pathlib import Path

from herald.config import HeraldSettings

REPO_ROOT = Path(__file__).resolve().parent.parent

ENV_KEY_RE = re.compile(r"^#?\s*(HERALD_[A-Z0-9_]+)=", re.MULTILINE)

# HERALD_DOMAIN is the Caddy Compose substitution variable in
# deploy/.env.prod.example, not a HeraldSettings field.
PROD_EXTRA_ALLOWED = {"HERALD_DOMAIN"}

LEGACY_VARS = {
    "HERALD_PLATFORM_OIDC_ISSUER",
    "HERALD_PLATFORM_OIDC_CLIENT_ID",
    "HERALD_PLATFORM_OIDC_CLIENT_SECRET",
}

REQUIRED_CADDY_HEADERS = [
    "Strict-Transport-Security",
    "X-Content-Type-Options",
    "X-Frame-Options",
    "Referrer-Policy",
]


def settings_env_keys() -> set[str]:
    return {f"HERALD_{name.upper()}" for name in HeraldSettings.model_fields}


def validate_env_template(text: str, extra_allowed: set[str] | None = None) -> list[str]:
    """Return errors for any HERALD_* key (active or commented) that does not
    correspond to a HeraldSettings field, and for legacy OIDC vars."""
    allowed = settings_env_keys() | (extra_allowed or set())
    errors = []
    for key in ENV_KEY_RE.findall(text):
        if key in LEGACY_VARS:
            errors.append(f"legacy OIDC variable advertised: {key}")
        elif key not in allowed:
            errors.append(f"unknown HERALD_* key with no HeraldSettings field: {key}")
    return errors


def validate_caddyfile(text: str) -> list[str]:
    errors = []
    for header in REQUIRED_CADDY_HEADERS:
        if header not in text:
            errors.append(f"missing security header: {header}")
    if "max_size 25MB" not in text:
        errors.append("missing 25MB upload limit")
    if "script-src 'self' 'unsafe-inline'" not in text:
        errors.append("missing recorder CSP script-src allowance")
    if "media-src 'self' blob:" not in text:
        errors.append("missing recorder CSP media-src blob allowance")
    return errors


# ---- Real repo templates ----


def test_env_example_keys_valid():
    text = (REPO_ROOT / ".env.example").read_text()
    assert validate_env_template(text) == []


def test_env_prod_example_keys_valid():
    text = (REPO_ROOT / "deploy/.env.prod.example").read_text()
    errors = validate_env_template(text, extra_allowed=PROD_EXTRA_ALLOWED)
    assert errors == []


def test_env_prod_example_has_no_legacy_oidc_vars():
    text = (REPO_ROOT / "deploy/.env.prod.example").read_text()
    for var in LEGACY_VARS:
        assert var not in text


def test_caddyfile_invariants():
    text = (REPO_ROOT / "deploy/Caddyfile").read_text()
    assert validate_caddyfile(text) == []


# ---- Synthetic failing fixtures ----


def test_unknown_herald_key_caught():
    text = "# HERALD_TOTALLY_MADE_UP_SETTING=1\nHERALD_SECRET_KEY=x\n"
    errors = validate_env_template(text)
    assert any("HERALD_TOTALLY_MADE_UP_SETTING" in e for e in errors)


def test_legacy_platform_oidc_vars_caught():
    text = "# HERALD_PLATFORM_OIDC_ISSUER=https://id.georg.church\n"
    errors = validate_env_template(text)
    assert any("legacy OIDC variable" in e for e in errors)


def test_stripped_csp_caught():
    drifted = """
{$HERALD_DOMAIN} {
	reverse_proxy herald:8000
	request_body {
		max_size 25MB
	}
	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		Referrer-Policy "strict-origin-when-cross-origin"
	}
}
"""
    errors = validate_caddyfile(drifted)
    assert any("script-src" in e for e in errors)
    assert any("media-src" in e for e in errors)


def test_missing_security_header_caught():
    errors = validate_caddyfile("")
    assert any("Strict-Transport-Security" in e for e in errors)
    assert any("25MB" in e for e in errors)
