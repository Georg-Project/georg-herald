from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from herald.blasts.orchestrator import BlastOrchestrator, BlastStateError
from herald.config import HeraldSettings
from herald.db.models import (
    Blast,
    BlastChannel,
    BlastRecipient,
    BlastStatus,
    ChurchSettings,
    DncChannel,
    RecipientStatus,
)
from herald.db.session import create_database_engine, create_session_factory
from herald.dnc.service import DncService
from herald.idle import evaluate_idle_readiness
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import InboundSmsRecord, MockTelephonyProvider
from herald.security.crypto import SecretBox
from herald.sms.reconcile import reconcile_inbound_sms

PHONE = "+12025550141"
CALLER = "+12025550142"


def make_env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
        default_cps=1000.0,
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    return settings, engine, factory


def add_church(factory, secret_key: str) -> None:
    box = SecretBox(secret_key)
    with factory() as session:
        session.add(
            ChurchSettings(
                church_name="Test Church",
                plivo_auth_id_enc=box.encrypt("auth-id"),
                plivo_auth_token_enc=box.encrypt("auth-token"),
                sms_from_number=box.encrypt(CALLER),
            )
        )
        session.commit()


def record(text: str, when: datetime, uuid: str = "") -> InboundSmsRecord:
    return InboundSmsRecord(
        from_number=PHONE,
        text=text,
        message_time=when,
        message_uuid=uuid or f"uuid-{text.lower()}",
    )


async def test_reconcile_stop_then_unstop_and_watermark(tmp_path: Path) -> None:
    settings, engine, factory = make_env(tmp_path)
    add_church(factory, settings.secret_key)
    telephony = MockTelephonyProvider()
    base = datetime.now(UTC) - timedelta(days=2)
    telephony.inbound_messages = [
        record("UNSTOP", base + timedelta(minutes=2), "u"),
        record("STOP", base + timedelta(minutes=1), "s"),
    ]
    with factory() as session:
        result = await reconcile_inbound_sms(session, settings, telephony)
        session.commit()
        assert result.fetched_count == 2
        assert result.applied_count == 2
        dnc = DncService(settings.secret_key)
        assert not dnc.is_opted_out(session, PHONE, BlastChannel.SMS)
        church = session.execute(select(ChurchSettings)).scalar_one()
        assert church.last_sms_reconciled_at is not None
    engine.dispose()


async def test_reconcile_unstop_then_stop_leaves_opt_out(tmp_path: Path) -> None:
    settings, engine, factory = make_env(tmp_path)
    add_church(factory, settings.secret_key)
    telephony = MockTelephonyProvider()
    base = datetime.now(UTC) - timedelta(days=2)
    telephony.inbound_messages = [
        record("STOP", base + timedelta(minutes=2), "s"),
        record("UNSTOP", base + timedelta(minutes=1), "u"),
    ]
    with factory() as session:
        await reconcile_inbound_sms(session, settings, telephony)
        session.commit()
        assert DncService(settings.secret_key).is_opted_out(session, PHONE, BlastChannel.SMS)
        entries = DncService(settings.secret_key).list_entries(session, active_only=False)
        assert entries[0].channel == DncChannel.SMS
    engine.dispose()


class FailingInboundProvider(MockTelephonyProvider):
    async def list_inbound_messages(self, since: datetime) -> list[InboundSmsRecord]:
        raise RuntimeError("plivo unavailable")


async def test_sms_blast_fails_closed_when_reconciliation_errors(tmp_path: Path) -> None:
    settings, engine, factory = make_env(tmp_path)
    add_church(factory, settings.secret_key)
    orchestrator = BlastOrchestrator(settings)
    telephony = FailingInboundProvider()
    with factory() as session:
        blast = orchestrator.create_draft(
            session,
            "sms",
            BlastChannel.SMS,
            [
                RecipientCandidate(
                    display_name="A", phone_raw=PHONE, phone_type="mobile", source="test"
                )
            ],
            CALLER,
            sms_body="hello",
        )
        session.commit()
        preview = orchestrator.prepare_confirmation(session, blast.id)
        with pytest.raises(BlastStateError, match="reconciliation failed"):
            await orchestrator.confirm_and_start(
                session, blast.id, preview.confirmation_token, telephony, opt_in_attested=True
            )
        session.refresh(blast)
        assert blast.status == BlastStatus.DRAFT
    engine.dispose()


async def test_voice_blast_unaffected_when_reconciliation_would_error(tmp_path: Path) -> None:
    settings, engine, factory = make_env(tmp_path)
    add_church(factory, settings.secret_key)
    orchestrator = BlastOrchestrator(settings)
    telephony = FailingInboundProvider()
    with factory() as session:
        from herald.db.models import AudioAsset, AudioSource

        asset = AudioAsset(
            title="a",
            original_filename="a.mp3",
            file_path="/tmp/a.mp3",
            duration_seconds=1.0,
            source=AudioSource.UPLOAD,
        )
        session.add(asset)
        session.flush()
        blast = orchestrator.create_draft(
            session,
            "voice",
            BlastChannel.VOICE,
            [
                RecipientCandidate(
                    display_name="A", phone_raw=PHONE, phone_type="mobile", source="test"
                )
            ],
            CALLER,
            audio_asset_id=asset.id,
        )
        session.commit()
        preview = orchestrator.prepare_confirmation(session, blast.id)
        await orchestrator.confirm_and_start(
            session, blast.id, preview.confirmation_token, telephony
        )
        assert blast.status == BlastStatus.COMPLETED
    engine.dispose()


def test_idle_readiness_busy_quiescent_and_wedged(tmp_path: Path) -> None:
    _settings, engine, factory = make_env(tmp_path)
    now = datetime.now(UTC)
    with factory() as session:
        active = Blast(
            title="active",
            channel=BlastChannel.VOICE,
            status=BlastStatus.RUNNING,
            started_at=now - timedelta(minutes=5),
        )
        session.add(active)
        session.flush()
        session.add(
            BlastRecipient(
                blast_id=active.id,
                phone_hash="a" * 64,
                phone_e164_enc=b"x",
                status=RecipientStatus.DIALING,
            )
        )
        session.flush()
        readiness = evaluate_idle_readiness(session, sanity_timeout_minutes=120, now=now)
        assert not readiness.idle_safe
        assert readiness.active_blasts == 1
        assert readiness.in_flight_recipients == 1

        active.status = BlastStatus.COMPLETED
        active_recipient = session.execute(
            select(BlastRecipient).where(BlastRecipient.blast_id == active.id)
        ).scalar_one()
        active_recipient.status = RecipientStatus.COMPLETED
        session.flush()
        readiness = evaluate_idle_readiness(session, sanity_timeout_minutes=120, now=now)
        assert readiness.idle_safe
        assert readiness.active_blasts == 0

        wedged = Blast(
            title="wedged",
            channel=BlastChannel.VOICE,
            status=BlastStatus.RUNNING,
            started_at=now - timedelta(minutes=121),
        )
        session.add(wedged)
        session.flush()
        session.add(
            BlastRecipient(
                blast_id=wedged.id,
                phone_hash="b" * 64,
                phone_e164_enc=b"x",
                status=RecipientStatus.DIALING,
            )
        )
        session.flush()
        readiness = evaluate_idle_readiness(session, sanity_timeout_minutes=120, now=now)
        assert readiness.idle_safe
        assert readiness.wedged_blasts == 1
    engine.dispose()


def test_idle_readiness_completed_blast_with_live_call_is_busy(tmp_path: Path) -> None:
    _settings, engine, factory = make_env(tmp_path)
    now = datetime.now(UTC)
    with factory() as session:
        blast = Blast(
            title="dispatch finished",
            channel=BlastChannel.VOICE,
            status=BlastStatus.COMPLETED,
            started_at=now - timedelta(minutes=2),
            completed_at=now - timedelta(minutes=1),
        )
        session.add(blast)
        session.flush()
        session.add(
            BlastRecipient(
                blast_id=blast.id,
                phone_hash="c" * 64,
                phone_e164_enc=b"x",
                status=RecipientStatus.ANSWERED,
            )
        )
        session.flush()
        readiness = evaluate_idle_readiness(session, sanity_timeout_minutes=120, now=now)
        assert not readiness.idle_safe
        assert readiness.active_blasts == 1
        assert readiness.in_flight_recipients == 1
    engine.dispose()


async def test_sms_blast_does_not_override_cancel_during_reconciliation(tmp_path: Path) -> None:
    settings, engine, factory = make_env(tmp_path)
    add_church(factory, settings.secret_key)
    orchestrator = BlastOrchestrator(settings)

    class CancellingInboundProvider(MockTelephonyProvider):
        blast_id = ""

        async def list_inbound_messages(self, since: datetime) -> list[InboundSmsRecord]:
            with factory() as other_session:
                await orchestrator.cancel_blast(other_session, self.blast_id, self)
                other_session.commit()
            return []

    telephony = CancellingInboundProvider()
    with factory() as session:
        blast = orchestrator.create_draft(
            session,
            "sms",
            BlastChannel.SMS,
            [
                RecipientCandidate(
                    display_name="A", phone_raw=PHONE, phone_type="mobile", source="test"
                )
            ],
            CALLER,
            sms_body="hello",
        )
        session.commit()
        telephony.blast_id = blast.id
        preview = orchestrator.prepare_confirmation(session, blast.id)
        with pytest.raises(BlastStateError, match="changed state"):
            await orchestrator.confirm_and_start(
                session, blast.id, preview.confirmation_token, telephony, opt_in_attested=True
            )
        session.refresh(blast)
        assert blast.status == BlastStatus.CANCELLED
    engine.dispose()


def test_idle_readiness_ignores_unsent_draft_recipients(tmp_path: Path) -> None:
    _settings, engine, factory = make_env(tmp_path)
    with factory() as session:
        draft = Blast(
            title="draft",
            channel=BlastChannel.SMS,
            status=BlastStatus.DRAFT,
        )
        session.add(draft)
        session.flush()
        session.add(
            BlastRecipient(
                blast_id=draft.id,
                phone_hash="d" * 64,
                phone_e164_enc=b"x",
                status=RecipientStatus.QUEUED,
            )
        )
        session.flush()
        readiness = evaluate_idle_readiness(session, sanity_timeout_minutes=120)
        assert readiness.idle_safe
        assert readiness.active_blasts == 0
        assert readiness.in_flight_recipients == 0
    engine.dispose()


async def test_running_blast_is_visible_before_first_provider_send(tmp_path: Path) -> None:
    settings, engine, factory = make_env(tmp_path)
    orchestrator = BlastOrchestrator(settings)

    class ObservingProvider(MockTelephonyProvider):
        observed_status = None

        async def start_mpc_call(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            with factory() as other_session:
                blast = other_session.execute(select(Blast)).scalar_one()
                self.observed_status = blast.status
            return await super().start_mpc_call(*args, **kwargs)

    telephony = ObservingProvider()
    with factory() as session:
        from herald.db.models import AudioAsset, AudioSource

        asset = AudioAsset(
            title="a",
            original_filename="a.mp3",
            file_path="/tmp/a.mp3",
            duration_seconds=1.0,
            source=AudioSource.UPLOAD,
        )
        session.add(asset)
        session.flush()
        blast = orchestrator.create_draft(
            session,
            "voice",
            BlastChannel.VOICE,
            [
                RecipientCandidate(
                    display_name="A", phone_raw=PHONE, phone_type="mobile", source="test"
                )
            ],
            CALLER,
            audio_asset_id=asset.id,
        )
        session.commit()
        preview = orchestrator.prepare_confirmation(session, blast.id)
        await orchestrator.confirm_and_start(
            session, blast.id, preview.confirmation_token, telephony
        )
        assert telephony.observed_status == BlastStatus.RUNNING
    engine.dispose()
