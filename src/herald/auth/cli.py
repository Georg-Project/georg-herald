"""Break-glass local admin bootstrap CLI (DEC-002 §7).

Usage::

    python -m herald.auth.cli create-admin --email admin@example.org
    python -m herald.auth.cli create-admin --email admin@example.org --password ...
"""

import argparse
import getpass
import sys

from sqlalchemy import select

from herald.auth.passwords import hash_password
from herald.config import HeraldSettings
from herald.db.models import Base, User, UserRole
from herald.db.session import create_database_engine, create_session_factory


def create_admin(email: str, password: str, settings: HeraldSettings) -> str:
    """Create or reactivate a local admin user; returns a status message."""
    engine = create_database_engine(settings)
    Base.metadata.create_all(engine)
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
    create.add_argument("--password", default=None, help="omit for interactive prompt")
    args = parser.parse_args(argv)

    if args.command == "create-admin":
        password = args.password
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
