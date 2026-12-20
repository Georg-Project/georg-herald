import sqlite3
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


def test_alembic_includes_oidc_settings_columns(tmp_path: Path) -> None:
    engine = migrated_engine(tmp_path)
    with engine.connect() as connection:
        columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(church_settings)")).all()
        }
    assert {
        "oidc_provider",
        "oidc_issuer",
        "oidc_client_id",
        "oidc_client_secret_enc",
        "oidc_allowed_domain",
        "oidc_platform_org_id",
        "oidc_platform_api_url",
    }.issubset(columns)
    engine.dispose()


def test_alembic_upgrades_existing_0002_database_to_head(tmp_path: Path) -> None:
    db_path = tmp_path / "existing.db"
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "0002_blast_sms_append_footer")
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO church_settings ("
            "id, church_name, caller_id_attestation, sms_10dlc_status, "
            "max_recipients_per_blast, max_spend_usd_per_blast, updated_at"
            ") VALUES ("
            "'church-1', 'Existing Church', 'unknown', 'unconfigured', 500, 25.0, "
            "'2026-01-01 00:00:00+00:00'"
            ")"
        )
    command.upgrade(config, "head")
    settings = HeraldSettings(database_url=f"sqlite:///{db_path}", secret_key="test-secret")
    engine = create_database_engine(settings)
    with engine.connect() as connection:
        provider = connection.execute(
            text("SELECT oidc_provider FROM church_settings LIMIT 1")
        ).first()
        columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(church_settings)")).all()
        }
    assert "oidc_client_secret_enc" in columns
    assert "last_sms_reconciled_at" in columns
    assert "last_sms_reconcile_sender_hash" in columns
    assert provider == ("disabled",)
    engine.dispose()


def test_alembic_onboarding_columns_present_on_scratch_and_upgrade(tmp_path: Path) -> None:
    engine = migrated_engine(tmp_path)
    with engine.connect() as connection:
        columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(church_settings)")).all()
        }
    assert "onboarding_dismissed" in columns
    assert "first_test_call_sent_at" in columns
    engine.dispose()

    db_path = tmp_path / "pre0006.db"
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "0005_sms_reconcile_sender_hash")
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO church_settings ("
            "id, church_name, caller_id_attestation, sms_10dlc_status, "
            "max_recipients_per_blast, max_spend_usd_per_blast, updated_at"
            ") VALUES ("
            "'church-1', 'Existing Church', 'unknown', 'unconfigured', 500, 25.0, "
            "'2026-01-01 00:00:00+00:00'"
            ")"
        )
    command.upgrade(config, "head")
    settings = HeraldSettings(database_url=f"sqlite:///{db_path}", secret_key="test-secret")
    engine = create_database_engine(settings)
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT onboarding_dismissed, first_test_call_sent_at "
                "FROM church_settings LIMIT 1"
            )
        ).first()
    assert row is not None
    assert row[0] in (0, False)
    assert row[1] is None
    engine.dispose()
