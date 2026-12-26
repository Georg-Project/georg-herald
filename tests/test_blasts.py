from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from herald.blasts.orchestrator import (
    BlastCapExceededError,
    BlastOrchestrator,
    BlastStateError,
)
from herald.config import HeraldSettings
from herald.db.models import (
    AudioAsset,
    AudioSource,
    Blast,
    BlastChannel,
    BlastRecipient,
    BlastStatus,
    DncChannel,
    DncSource,
    RecipientStatus,
)
from herald.db.session import create_database_engine, create_session_factory
from herald.dnc.service import DncService
from herald.providers.chms import RecipientCandidate
from herald.providers.telephony import MockTelephonyProvider
from herald.security.crypto import SecretBox, hash_phone

PHONE1 = "+1" + "202" + "555" + "0141"
PHONE2 = "+1" + "202" + "555" + "0143"
PHONE3 = "+1" + "202" + "555" + "0144"
CALLER = "+1" + "202" + "555" + "0142"


def candidate(phone: str, name: str = "Test") -> RecipientCandidate:
    return RecipientCandidate(
        display_name=name, phone_raw=phone, phone_type="mobile", source="test"
    )


@pytest.fixture()
def env(tmp_path: Path):
    settings = HeraldSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        base_url="https://herald.test",
        default_cps=1000.0,  # fast tests
        sms_enabled=True,
        max_recipients_per_blast=5,
        max_spend_usd_per_blast=25.0,
        recipient_retention_days=14,
    )
    engine = create_database_engine(settings)
    from herald.db.models import Base

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    orch = BlastOrchestrator(settings)
    yield settings, factory, orch
    engine.dispose()


@pytest.fixture()
def audio_asset(env):
    settings, factory, orch = env
    with factory() as session:
        asset = AudioAsset(
            title="Greeting",
            original_filename="greeting.mp3",
            file_path="/tmp/greeting.mp3",
            duration_seconds=30.0,
            source=AudioSource.UPLOAD,
        )
        session.add(asset)
        session.commit()
        return asset.id


def test_create_draft_voice(env, audio_asset) -> None:
    settings, factory, orch = env
    with factory() as session:
        blast = orch.create_draft(
            session,
            "Sunday update",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2), candidate(PHONE1)],  # dupe removed
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        assert blast.status == BlastStatus.DRAFT
        assert blast.recipient_count == 2
        # 30s -> 1 billable minute each, 2 recipients * 0.0115
        assert blast.estimated_cost_usd == pytest.approx(0.023)
        assert blast.purge_recipients_after is not None

        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
            ).scalars()
        )
        assert len(recipients) == 2
        box = SecretBox(settings.secret_key)
        phones = sorted(box.decrypt(r.phone_e164_enc) for r in recipients)
        assert phones == sorted([PHONE1, PHONE2])
        assert all(
            r.phone_hash == hash_phone(box.decrypt(r.phone_e164_enc), settings.secret_key)
            for r in recipients
        )


def test_create_draft_excludes_dnc(env, audio_asset) -> None:
    settings, factory, orch = env
    with factory() as session:
        dnc = DncService(settings.secret_key)
        dnc.add_opt_out(session, PHONE1, DncChannel.VOICE, DncSource.MANUAL)
        session.commit()

        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        assert blast.recipient_count == 1
        assert blast.dnc_excluded_count == 1


def test_recipient_cap_enforced(env, audio_asset) -> None:
    settings, factory, orch = env
    with factory() as session:
        candidates = [candidate(f"+1202555{1000 + i}") for i in range(6)]
        # use valid synthetic range numbers
        candidates = [candidate("+1" + "202" + "555" + f"01{20 + i}") for i in range(6)]
        with pytest.raises(BlastCapExceededError) as exc_info:
            orch.create_draft(
                session,
                "t",
                BlastChannel.VOICE,
                candidates,
                CALLER,
                audio_asset_id=audio_asset,
            )
        assert exc_info.value.kind == "recipients"


def test_spend_cap_enforced(env, audio_asset) -> None:
    settings, factory, orch = env
    with factory() as session:
        with pytest.raises(BlastCapExceededError) as exc_info:
            orch.create_draft(
                session,
                "t",
                BlastChannel.VOICE,
                [candidate(PHONE1)],
                CALLER,
                audio_asset_id=audio_asset,
                max_spend_usd=0.001,
            )
        assert exc_info.value.kind == "spend"


def test_prepare_confirmation_voice(env, audio_asset) -> None:
    settings, factory, orch = env
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        preview = orch.prepare_confirmation(session, blast.id)
        assert preview.recipient_count == 1
        assert preview.audio_duration_seconds == pytest.approx(30.0)
        assert preview.caller_id_masked == "########0142"
        assert preview.confirmation_token
        assert preview.ten_dlc_warning is None
        assert preview.max_spend_usd == pytest.approx(25.0)


def test_prepare_confirmation_sms_warns_10dlc(env) -> None:
    settings, factory, orch = env
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.SMS,
            [candidate(PHONE1)],
            CALLER,
            sms_body="Service at 6pm",
        )
        preview = orch.prepare_confirmation(session, blast.id)
        assert preview.sms_segments == 1
        assert preview.sms_encoding == "gsm7"
        assert preview.ten_dlc_warning is not None


async def test_confirm_requires_valid_token(env, audio_asset) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        with pytest.raises(BlastStateError):
            await orch.confirm_and_start(session, blast.id, "bogus.token", telephony)
        preview = orch.prepare_confirmation(session, blast.id)
        expires, sig = preview.confirmation_token.split(".", 1)
        tampered = f"{expires}.{sig[:-2]}xx"
        with pytest.raises(BlastStateError):
            await orch.confirm_and_start(session, blast.id, tampered, telephony)
        expired = f"1.{sig}"
        with pytest.raises(BlastStateError):
            await orch.confirm_and_start(session, blast.id, expired, telephony)


async def test_confirm_and_start_voice_dispatch(env, audio_asset) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        preview = orch.prepare_confirmation(session, blast.id)
        result = await orch.confirm_and_start(
            session, blast.id, preview.confirmation_token, telephony
        )
        assert result.status == BlastStatus.COMPLETED
        assert len(telephony.calls) == 2
        assert all(c["caller_id"] == CALLER for c in telephony.calls)

        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
            ).scalars()
        )
        assert all(r.status == RecipientStatus.DIALING for r in recipients)
        assert all(r.mpc_name and r.provider_call_uuid for r in recipients)


async def test_sms_requires_opt_in_attestation(env) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.SMS,
            [candidate(PHONE1)],
            CALLER,
            sms_body="Hello",
        )
        session.commit()
        preview = orch.prepare_confirmation(session, blast.id)
        with pytest.raises(BlastStateError):
            await orch.confirm_and_start(
                session, blast.id, preview.confirmation_token, telephony
            )
        result = await orch.confirm_and_start(
            session, blast.id, preview.confirmation_token, telephony, opt_in_attested=True
        )
        assert result.status == BlastStatus.COMPLETED
        assert len(telephony.messages) == 1
        assert "Reply STOP to opt out" in telephony.messages[0]["body"]


async def test_spend_cap_mid_blast_abort(env, audio_asset) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2), candidate(PHONE3)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        # tighten the runtime cap after estimation (simulates billed-cost drift);
        # one unit of 0.0115 fits, the second doesn't
        blast.max_spend_usd = 0.012
        session.commit()
        preview = orch.prepare_confirmation(session, blast.id)
        await orch.confirm_and_start(session, blast.id, preview.confirmation_token, telephony)
        assert len(telephony.calls) == 1
        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
            ).scalars()
        )
        statuses = sorted(r.status for r in recipients)
        assert statuses.count(RecipientStatus.CANCELLED) == 2
        assert statuses.count(RecipientStatus.DIALING) == 1


async def test_cancel_blast(env, audio_asset) -> None:
    settings, factory, orch = env

    class TrackingMock(MockTelephonyProvider):
        def __init__(self) -> None:
            super().__init__()
            self.ended: list[str] = []

        async def end_mpc(self, mpc_name: str) -> None:
            self.ended.append(mpc_name)

    telephony = TrackingMock()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        # simulate one active call, one still queued
        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
            ).scalars()
        )
        recipients[0].status = RecipientStatus.DIALING
        recipients[0].mpc_name = "mpc-active-1"
        session.commit()

        cancelled = await orch.cancel_blast(session, blast.id, telephony)
        assert cancelled == 1
        assert telephony.ended == ["mpc-active-1"]
        session.refresh(blast)
        assert blast.status == BlastStatus.CANCELLED


async def test_send_test_message(env) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        uuid = await orch.send_test_message(
            session, BlastChannel.VOICE, "202-555-0141", CALLER, telephony
        )
        assert uuid.startswith("mock-call-")
        assert telephony.calls[0]["to"] == PHONE1

        msg_uuid = await orch.send_test_message(
            session, BlastChannel.SMS, PHONE1, CALLER, telephony, sms_body="Hi"
        )
        assert msg_uuid.startswith("mock-message-")

        with pytest.raises(ValueError):
            await orch.send_test_message(
                session, BlastChannel.VOICE, "not-a-phone", CALLER, telephony
            )


def test_purge_expired_recipients(env, audio_asset) -> None:
    settings, factory, orch = env
    with factory() as session:
        dnc = DncService(settings.secret_key)
        dnc.add_opt_out(session, PHONE3, DncChannel.VOICE, DncSource.MANUAL)
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        blast_id = blast.id

        # not yet expired
        assert orch.purge_expired_recipients(session) == 0

        future = datetime.now(UTC) + timedelta(days=15)
        purged = orch.purge_expired_recipients(session, now=future)
        assert purged == 2

        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast_id)
            ).scalars()
        )
        assert all(r.phone_e164_enc == b"" for r in recipients)
        assert all(r.display_name is None for r in recipients)
        # hashes preserved for dedup audit, aggregate stats preserved
        assert all(r.phone_hash for r in recipients)
        session.refresh(blast)
        assert blast.recipient_count == 2
        # DNC entries untouched
        assert len(dnc.list_entries(session)) == 1
        # idempotent
        assert orch.purge_expired_recipients(session, now=future) == 0


async def test_dispatch_rechecks_dnc_added_after_draft(env, audio_asset) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        # opt-out lands after drafting but before confirmation
        DncService(settings.secret_key).add_opt_out(
            session, PHONE1, DncChannel.VOICE, DncSource.MANUAL
        )
        session.commit()
        preview = orch.prepare_confirmation(session, blast.id)
        await orch.confirm_and_start(session, blast.id, preview.confirmation_token, telephony)
        assert len(telephony.calls) == 1
        recipients = list(
            session.execute(
                select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
            ).scalars()
        )
        statuses = sorted(r.status for r in recipients)
        assert RecipientStatus.DNC_SKIPPED in statuses
        assert RecipientStatus.DIALING in statuses


async def test_dispatch_survives_purged_recipient(env, audio_asset) -> None:
    settings, factory, orch = env
    telephony = MockTelephonyProvider()
    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        recipient = session.execute(
            select(BlastRecipient).where(BlastRecipient.blast_id == blast.id)
        ).scalar_one()
        recipient.phone_e164_enc = b""
        session.commit()
        preview = orch.prepare_confirmation(session, blast.id)
        result = await orch.confirm_and_start(
            session, blast.id, preview.confirmation_token, telephony
        )
        assert not telephony.calls
        session.refresh(recipient)
        assert recipient.status == RecipientStatus.CANCELLED
        assert result.status == BlastStatus.COMPLETED


async def test_emergency_cancel_stops_running_dispatch(env, audio_asset) -> None:
    settings, factory, orch = env

    class CancellingMock(MockTelephonyProvider):
        def __init__(self, session, blast_id_holder):
            super().__init__()
            self._session = session
            self._blast_id_holder = blast_id_holder

        async def start_mpc_call(self, to_e164, caller_id, answer_url, stay_alone=True):
            result = await super().start_mpc_call(to_e164, caller_id, answer_url, stay_alone)
            blast = self._session.get(Blast, self._blast_id_holder[0])
            blast.status = BlastStatus.CANCELLED
            self._session.commit()
            return result

    with factory() as session:
        blast = orch.create_draft(
            session,
            "t",
            BlastChannel.VOICE,
            [candidate(PHONE1), candidate(PHONE2), candidate(PHONE3)],
            CALLER,
            audio_asset_id=audio_asset,
        )
        session.commit()
        holder = [blast.id]
        telephony = CancellingMock(session, holder)
        preview = orch.prepare_confirmation(session, blast.id)
        # un-cancel for dispatch start; the mock cancels after the first call
        result = await orch.confirm_and_start(
            session, blast.id, preview.confirmation_token, telephony
        )
        assert len(telephony.calls) == 1
        assert result.status == BlastStatus.CANCELLED
