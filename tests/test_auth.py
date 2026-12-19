import time

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from herald.auth.cli import create_admin
from herald.auth.passwords import hash_password, verify_password
from herald.auth.sessions import (
    SESSION_COOKIE_NAME,
    decode_session,
    encode_session,
    generate_csrf_token,
    get_current_user,
    require_role,
    verify_csrf_token,
)
from herald.config import HeraldSettings
from herald.db.models import User, UserRole
from herald.db.session import create_database_engine, create_session_factory

SECRET = "test-secret-key-for-sessions"


def test_scrypt_hash_roundtrip() -> None:
    stored = hash_password("correct horse battery staple")
    assert stored.startswith("scrypt$")
    assert verify_password("correct horse battery staple", stored)


def test_scrypt_rejects_wrong_password() -> None:
    stored = hash_password("correct horse battery staple")
    assert not verify_password("wrong password", stored)


def test_scrypt_per_user_random_salt() -> None:
    assert hash_password("same-password") != hash_password("same-password")


def test_verify_password_malformed_inputs() -> None:
    assert not verify_password("x", "not-a-hash")
    assert not verify_password("x", "bcrypt$1$2$3$4$5")
    assert not verify_password("x", "scrypt$zz$8$1$aa$bb")
    # Hostile huge N must not burn CPU — rejected as invalid.
    assert not verify_password("x", "scrypt$999999999$8$1$aa$bb")


def test_session_cookie_roundtrip() -> None:
    token = encode_session("user-123", SECRET)
    assert decode_session(token, SECRET) == "user-123"


def test_session_cookie_tampered_rejected() -> None:
    token = encode_session("user-123", SECRET)
    payload, sig = token.split(".", 1)
    tampered_payload = payload[:-1] + ("A" if payload[-1] != "A" else "B")
    assert decode_session(f"{tampered_payload}.{sig}", SECRET) is None
    assert decode_session(f"{payload}.{'0' * len(sig)}", SECRET) is None
    assert decode_session("garbage", SECRET) is None
    assert decode_session(token, "different-secret") is None


def test_session_cookie_expired_rejected() -> None:
    issued = int(time.time()) - 13 * 3600  # beyond 12h max age
    token = encode_session("user-123", SECRET, now=issued)
    assert decode_session(token, SECRET) is None


def test_session_cookie_future_iat_rejected() -> None:
    token = encode_session("user-123", SECRET, now=int(time.time()) + 3600)
    assert decode_session(token, SECRET) is None


def test_csrf_tokens() -> None:
    token = generate_csrf_token()
    assert verify_csrf_token(token, token)
    assert not verify_csrf_token(token, generate_csrf_token())
    assert not verify_csrf_token(None, token)
    assert not verify_csrf_token(token, None)


def _make_app(tmp_path) -> tuple[TestClient, object]:
    settings = HeraldSettings(
        secret_key=SECRET, database_url=f"sqlite:///{tmp_path}/auth-test.db"
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    app = FastAPI()
    app.state.settings = settings
    app.state.session_factory = factory

    from typing import Annotated

    @app.get("/me")
    def me(user: Annotated[User, Depends(get_current_user)]):
        return {"email": user.email, "role": str(user.role)}

    @app.get("/admin-only")
    def admin_only(user: Annotated[User, Depends(require_role(UserRole.ADMIN))]):
        return {"ok": True}

    @app.get("/sender-only")
    def sender_only(user: Annotated[User, Depends(require_role(UserRole.SENDER))]):
        return {"ok": True}

    return TestClient(app), factory


def _insert_user(factory, email: str, role: UserRole) -> str:
    with factory() as session:
        user = User(email=email, role=role, password_hash=hash_password("password1234"))
        session.add(user)
        session.commit()
        return user.id


def test_get_current_user_no_cookie_401(tmp_path) -> None:
    client, _factory = _make_app(tmp_path)
    assert client.get("/me").status_code == 401


def test_get_current_user_valid_cookie(tmp_path) -> None:
    client, factory = _make_app(tmp_path)
    user_id = _insert_user(factory, "admin@example.org", UserRole.ADMIN)
    client.cookies.set(SESSION_COOKIE_NAME, encode_session(user_id, SECRET))
    response = client.get("/me")
    assert response.status_code == 200
    assert response.json()["email"] == "admin@example.org"


def test_role_guard_enforces_minimum_role(tmp_path) -> None:
    client, factory = _make_app(tmp_path)
    viewer_id = _insert_user(factory, "viewer@example.org", UserRole.VIEWER)
    sender_id = _insert_user(factory, "sender@example.org", UserRole.SENDER)
    admin_id = _insert_user(factory, "admin2@example.org", UserRole.ADMIN)

    for uid, expected_admin, expected_sender in (
        (viewer_id, 403, 403),
        (sender_id, 403, 200),
        (admin_id, 200, 200),
    ):
        c = TestClient(client.app)
        c.cookies.set(SESSION_COOKIE_NAME, encode_session(uid, SECRET))
        assert c.get("/admin-only").status_code == expected_admin
        assert c.get("/sender-only").status_code == expected_sender


def test_role_guard_inactive_user_rejected(tmp_path) -> None:
    client, factory = _make_app(tmp_path)
    user_id = _insert_user(factory, "gone@example.org", UserRole.ADMIN)
    with factory() as session:
        user = session.execute(select(User).where(User.id == user_id)).scalar_one()
        user.is_active = False
        session.commit()
    client.cookies.set(SESSION_COOKIE_NAME, encode_session(user_id, SECRET))
    assert client.get("/me").status_code == 401


def test_break_glass_cli_creates_admin(tmp_path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET, database_url=f"sqlite:///{tmp_path}/cli-test.db"
    )
    message = create_admin("office@example.org", "long-enough-password", settings)
    assert "created admin user" in message

    engine = create_database_engine(settings)
    factory = create_session_factory(engine)
    with factory() as session:
        user = session.execute(
            select(User).where(User.email == "office@example.org")
        ).scalar_one()
        assert user.role == UserRole.ADMIN
        assert user.is_active
        assert verify_password("long-enough-password", user.password_hash)


def test_break_glass_cli_resets_existing_user_to_admin(tmp_path) -> None:
    settings = HeraldSettings(
        secret_key=SECRET, database_url=f"sqlite:///{tmp_path}/cli-test.db"
    )
    create_admin("office@example.org", "first-password1", settings)
    engine = create_database_engine(settings)
    factory = create_session_factory(engine)
    with factory() as session:
        user = session.execute(
            select(User).where(User.email == "office@example.org")
        ).scalar_one()
        user.role = UserRole.VIEWER
        user.is_active = False
        session.commit()
    message = create_admin("office@example.org", "second-password1", settings)
    assert "updated existing user" in message
    with factory() as session:
        user = session.execute(
            select(User).where(User.email == "office@example.org")
        ).scalar_one()
        assert user.role == UserRole.ADMIN
        assert user.is_active
        assert verify_password("second-password1", user.password_hash)
