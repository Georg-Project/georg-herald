from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select, text

from _phones import SYNTHETIC_PHONE
from herald.config import HeraldSettings
from herald.db.models import Blast, BlastChannel, DncChannel, DncEntry, DncSource, User, UserRole
from herald.db.session import create_database_engine, create_session_factory
from herald.security.crypto import SecretBox, hash_phone


def migrated_engine(tmp_path: Path):
    db_path = tmp_path / "herald.db"
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "head")
    settings = HeraldSettings(database_url=f"sqlite:///{db_path}", secret_key="test-secret")
    return create_database_engine(settings)


def test_alembic_wal_and_orm_crud(tmp_path: Path) -> None:
    engine = migrated_engine(tmp_path)
    factory = create_session_factory(engine)
    with factory() as session:
        journal_mode = session.execute(text("PRAGMA journal_mode")).scalar_one()
        foreign_keys = session.execute(text("PRAGMA foreign_keys")).scalar_one()
        assert str(journal_mode).lower() == "wal"
        assert foreign_keys == 1

        user = User(email="admin@example.test", role=UserRole.ADMIN, password_hash="hash")
        session.add(user)
        box = SecretBox("test-secret")
        phone = SYNTHETIC_PHONE
        dnc = DncEntry(
            phone_hash=hash_phone(phone, "test-secret"),
            phone_e164_enc=box.encrypt(phone),
            channel=DncChannel.ALL,
            source=DncSource.MANUAL,
        )
        blast = Blast(title="Christmas Eve", channel=BlastChannel.SMS, sms_body="Service at 6pm")
        session.add_all([dnc, blast])
        session.commit()

        saved_user = session.execute(
            select(User).where(User.email == "admin@example.test")
        ).scalar_one()
        assert saved_user.id == user.id
        assert session.execute(select(DncEntry)).scalar_one().phone_hash == hash_phone(
            phone, "test-secret"
        )
        assert session.execute(select(Blast)).scalar_one().title == "Christmas Eve"
    engine.dispose()
