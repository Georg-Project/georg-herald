"""Break-glass local admin bootstrap CLI (DEC-002 §7).

Usage::

    python -m herald.auth.cli create-admin --email admin@example.org

The password is read interactively (or from the ``HERALD_ADMIN_PASSWORD``
environment variable for scripted recovery) — never as a command-line
argument, which would expose it in process listings and shell history.
"""

import argparse
import getpass
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from herald.auth.passwords import hash_password
from herald.config import HeraldSettings
from herald.db.models import User, UserRole
from herald.db.session import create_database_engine, create_session_factory


def run_migrations(settings: HeraldSettings) -> None:
    """Bring the database to alembic head so the migration ledger stays authoritative."""
    config = Config()
    script_location = Path(__file__).parents[1] / "db" / "alembic"
    # Alembic config values go through ConfigParser interpolation, so literal
    # percent signs (e.g. URL-encoded passwords in the database URL) must be escaped.
    config.set_main_option("script_location", str(script_location).replace("%", "%%"))
    config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    command.upgrade(config, "head")


def create_admin(email: str, password: str, settings: HeraldSettings) -> str:
    """Create or reactivate a local admin user; returns a status message."""
    run_migrations(settings)
    engine = create_database_engine(settings)
    factory = create_session_factory(engine)
    with factory() as session:
        existing = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if existing is not None:
            existing.password_hash = hash_password(password)
            existing.role = UserRole.ADMIN
            existing.is_active = True
            session.commit()
            return f"updated existing user {email} to admin"
        user = User(
            email=email,
            password_hash=hash_password(password),
            role=UserRole.ADMIN,
            is_active=True,
        )
        session.add(user)
        session.commit()
        return f"created admin user {email}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="herald.auth.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-admin", help="Create or reset a local admin user")
    create.add_argument("--email", required=True)
    args = parser.parse_args(argv)

    if args.command == "create-admin":
        password = os.environ.get("HERALD_ADMIN_PASSWORD")
        if password is None:
            password = getpass.getpass("Password: ")
            confirm = getpass.getpass("Confirm password: ")
            if password != confirm:
                print("passwords do not match", file=sys.stderr)
                return 1
        if len(password) < 12:
            print("password must be at least 12 characters", file=sys.stderr)
            return 1
        message = create_admin(args.email, password, HeraldSettings())
        print(message)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
