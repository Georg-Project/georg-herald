"""Vendored HTMX progressive-enhancement checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from herald.auth.passwords import hash_password
from herald.auth.sessions import SESSION_COOKIE_NAME
from herald.config import HeraldSettings
from herald.db.models import CallerIdAttestation, ChurchSettings, User, UserRole
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import SecretBox
from herald.web.app import create_app
from herald.web.routes import csrf_token_for

SECRET = "test-secret-htmx"
CALLER = "+1" + "202" + "555" + "0142"


class FakeRunner:
    def run(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "ffprobe":
            return 0, json.dumps({"format": {"duration": "42.5"}})
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"normalized-mp3-bytes")
            return 0, ""
        return 1, "unknown command"


@pytest.fixture()
def env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key=SECRET,
        base_url="http://herald.test",
        default_cps=1000.0,
    )
    telephony = MockTelephonyProvider()
    app = create_app(
        settings,
        telephony_factory=lambda: telephony,
        audio_runner=FakeRunner(),
    )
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
        box = SecretBox(SECRET)
        session.add(
            ChurchSettings(
                church_name="Test Church",
                telephony_provider="telnyx",
                telnyx_api_key_enc=box.encrypt("test-telnyx-key"),
                telnyx_connection_id="conn-test",
                default_caller_id=box.encrypt(CALLER),
                sms_from_number=box.encrypt(CALLER),
                caller_id_attestation=CallerIdAttestation.VERIFIED_EXTERNAL,
            )
        )
        session.commit()
    yield settings, app, client, factory


def login(client: TestClient) -> None:
    page = client.get("/login")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    response = client.post(
        "/login",
        data={"email": "admin@example.org", "password": "admin-password-1", "csrf_token": token},
    )
    assert response.status_code == 303


def test_static_htmx_served(env) -> None:
    _, _, client, _ = env
    response = client.get("/static/htmx.min.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert len(response.content) > 10000
    assert b"htmx" in response.content


def test_base_template_loads_vendored_htmx(env) -> None:
    _, _, client, _ = env
    login(client)
    page = client.get("/")
    assert page.status_code == 200
    assert 'src="/static/htmx.min.js"' in page.text
    # No external CDN references anywhere in the rendered shell.
    for cdn in ("unpkg.com", "jsdelivr", "cdnjs", "googleapis"):
        assert cdn not in page.text
    assert 'hx-boost="true"' in page.text


def test_boost_optouts_present(env) -> None:
    _, _, client, _ = env
    login(client)
    page = client.get("/")
    assert '<a href="/source.tar.gz" hx-boost="false">' in page.text
    logout_form = 'action="/logout" class="inline-form" hx-boost="false"'
    assert logout_form in page.text


def test_oidc_login_link_optout() -> None:
    template = Path("src/herald/web/templates/login.html").read_text()
    assert 'href="/auth/oidc/login" hx-boost="false"' in template


def test_dnc_export_optout(env) -> None:
    _, _, client, _ = env
    login(client)
    page = client.get("/dnc")
    assert page.status_code == 200
    assert 'href="/dnc/export.csv" hx-boost="false"' in page.text


def test_routes_work_identically_with_hx_request_header(env) -> None:
    """Progressive enhancement: HX-Request header must not change routing."""
    _, app, client, _ = env
    login(client)
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    token = csrf_token_for(cookie, SECRET)
    plain = client.get("/settings")
    boosted = client.get("/settings", headers={"HX-Request": "true"})
    assert plain.status_code == boosted.status_code == 200
    assert plain.text == boosted.text
    # POST endpoints accept boosted submissions identically (303 redirect).
    response = client.post(
        "/settings",
        headers={"HX-Request": "true"},
        data={"csrf_token": token, "tab": "general", "church_name": "Htmx Church"},
    )
    assert response.status_code in (200, 303)


def test_wheel_static_asset_in_source_tree() -> None:
    path = Path("src/herald/web/static/htmx.min.js")
    assert path.is_file()
    assert path.stat().st_size > 10000
    license_path = Path("src/herald/web/static/HTMX-LICENSE.txt")
    assert license_path.is_file()


def test_template_scripts_iife_wrapped() -> None:
    """Inline scripts must be IIFE-wrapped so repeated HTMX swaps never throw."""
    templates = Path("src/herald/web/templates")
    for template in templates.glob("*.html"):
        text = template.read_text()
        idx = 0
        while True:
            start = text.find("<script>", idx)
            if start == -1:
                break
            body = text[start + len("<script>"): text.find("</script>", start)]
            assert "(function" in body, f"{template.name} has a non-IIFE inline script"
            idx = start + 1


def test_confirmation_prompts_htmx_safe() -> None:
    """Confirmations must use hx-confirm; any onsubmit fallback must defer to
    hx-confirm when HTMX is loaded so boosted forms never double-prompt."""
    templates = Path("src/herald/web/templates")
    for template in templates.glob("*.html"):
        text = template.read_text()
        idx = 0
        while True:
            idx = text.find("onsubmit", idx)
            if idx == -1:
                break
            end = text.find('"', idx + len('onsubmit="') + 1)
            snippet = text[idx:end]
            assert "window.htmx" in snippet, f"{template.name} has an unguarded onsubmit"
            idx = end
