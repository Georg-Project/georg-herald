from pathlib import Path

import pytest
from sqlalchemy import select

from herald.db.models import BlastChannel, DncChannel, DncEntry, DncSource
from herald.db.session import create_session_factory
from herald.dnc.service import DncService
from herald.ingestion.normalize import normalize_phone
from herald.providers.chms import RecipientCandidate
from herald.security.crypto import hash_phone
from test_db import migrated_engine

SECRET = "test-secret"

PHONE_A = "+1" + "202" + "555" + "0141"
PHONE_B = "+1" + "202" + "555" + "0147"
PHONE_C = "+1" + "202" + "555" + "0155"


@pytest.fixture
def session_factory(tmp_path: Path):
    engine = migrated_engine(tmp_path)
    factory = create_session_factory(engine)
    yield factory
    engine.dispose()


@pytest.fixture
def service() -> DncService:
    return DncService(SECRET)


def candidate(phone: str, name: str | None = None) -> RecipientCandidate:
    return RecipientCandidate(
        display_name=name, phone_raw=phone, phone_type=None, source="test"
    )


class TestAddOptOut:
    def test_add_and_is_opted_out(self, session_factory, service) -> None:
        with session_factory() as session:
            entry = service.add_opt_out(
                session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL, reason="requested"
            )
            session.commit()
            assert entry.phone_hash == hash_phone(PHONE_A, SECRET)
            assert service.is_opted_out(session, PHONE_A, BlastChannel.VOICE)
            assert not service.is_opted_out(session, PHONE_A, BlastChannel.SMS)

    def test_idempotent_upsert(self, session_factory, service) -> None:
        with session_factory() as session:
            first = service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL)
            second = service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.DTMF)
            session.commit()
            assert first.id == second.id
            entries = session.execute(select(DncEntry)).scalars().all()
            assert len(entries) == 1
            assert entries[0].source == DncSource.DTMF

    def test_all_upgrades_voice_and_sms(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.DTMF)
            service.add_opt_out(session, PHONE_A, DncChannel.SMS, DncSource.SMS_STOP)
            all_entry = service.add_opt_out(
                session, PHONE_A, DncChannel.ALL, DncSource.MANUAL
            )
            session.commit()
            entries = session.execute(select(DncEntry)).scalars().all()
            active = [e for e in entries if e.is_active]
            assert len(active) == 1
            assert active[0].id == all_entry.id
            assert active[0].channel == DncChannel.ALL

    def test_all_blocks_both_channels(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.ALL, DncSource.MANUAL)
            session.commit()
            assert service.is_opted_out(session, PHONE_A, BlastChannel.VOICE)
            assert service.is_opted_out(session, PHONE_A, BlastChannel.SMS)

    def test_voice_after_all_returns_all_entry(self, session_factory, service) -> None:
        with session_factory() as session:
            all_entry = service.add_opt_out(session, PHONE_A, DncChannel.ALL, DncSource.MANUAL)
            voice_entry = service.add_opt_out(
                session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL
            )
            assert voice_entry.id == all_entry.id

    def test_invalid_phone_raises(self, session_factory, service) -> None:
        with session_factory() as session, pytest.raises(ValueError):
            service.add_opt_out(session, "not-a-phone", DncChannel.VOICE, DncSource.MANUAL)


class TestChannelIsolation:
    def test_voice_does_not_block_sms(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.DTMF)
            session.commit()
            assert service.is_opted_out(session, PHONE_A, BlastChannel.VOICE)
            assert not service.is_opted_out(session, PHONE_A, BlastChannel.SMS)

    def test_sms_does_not_block_voice(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.SMS, DncSource.SMS_STOP)
            session.commit()
            assert service.is_opted_out(session, PHONE_A, BlastChannel.SMS)
            assert not service.is_opted_out(session, PHONE_A, BlastChannel.VOICE)


class TestRemoveOptOut:
    def test_unstop_reactivates_sms(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.SMS, DncSource.SMS_STOP)
            session.commit()
            assert service.is_opted_out(session, PHONE_A, BlastChannel.SMS)
            removed = service.remove_opt_out(session, PHONE_A, DncChannel.SMS)
            session.commit()
            assert removed == 1
            assert not service.is_opted_out(session, PHONE_A, BlastChannel.SMS)

    def test_remove_all_channels_when_none(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL)
            service.add_opt_out(session, PHONE_B, DncChannel.VOICE, DncSource.MANUAL)
            removed = service.remove_opt_out(session, PHONE_A)
            session.commit()
            assert removed == 1
            assert not service.is_opted_out(session, PHONE_A, BlastChannel.VOICE)
            assert service.is_opted_out(session, PHONE_B, BlastChannel.VOICE)

    def test_stop_start_cycle(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.SMS, DncSource.SMS_STOP)
            service.remove_opt_out(session, PHONE_A, DncChannel.SMS)
            re_added = service.add_opt_out(session, PHONE_A, DncChannel.SMS, DncSource.SMS_STOP)
            session.commit()
            assert re_added.is_active
            assert service.is_opted_out(session, PHONE_A, BlastChannel.SMS)
            entries = session.execute(select(DncEntry)).scalars().all()
            assert len(entries) == 1

    def test_remove_invalid_phone_returns_zero(self, session_factory, service) -> None:
        with session_factory() as session:
            assert service.remove_opt_out(session, "junk") == 0


class TestFilterRecipients:
    def test_dedup_and_dnc_exclusion(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_B, DncChannel.ALL, DncSource.MANUAL)
            session.commit()
            candidates = [
                candidate("202-555-0141", "John Smith"),
                candidate("(202) 555-0141", "John Smith dupe"),
                candidate("202-555-0147", "Opted Out"),
                candidate("garbage", "Bad Row"),
                candidate("202-555-0155", "Mary Jones"),
            ]
            summary = service.filter_recipients(session, candidates, BlastChannel.VOICE)
            assert summary.valid_count == 2
            phones = {r.phone_e164 for r in summary.recipients}
            assert phones == {normalize_phone("202-555-0141"), normalize_phone("202-555-0155")}
            assert summary.duplicate_count == 1
            assert summary.dnc_excluded_count == 1
            assert len(summary.invalid_entries) == 1
            snippet = summary.invalid_entries[0].redacted_snippet
            assert not any(c.isdigit() for c in snippet)

    def test_channel_isolation_in_filter(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.SMS, DncSource.SMS_STOP)
            session.commit()
            candidates = [candidate("202-555-0141")]
            voice_summary = service.filter_recipients(session, candidates, BlastChannel.VOICE)
            sms_summary = service.filter_recipients(session, candidates, BlastChannel.SMS)
            assert voice_summary.valid_count == 1
            assert sms_summary.valid_count == 0
            assert sms_summary.dnc_excluded_count == 1

    def test_recipients_keyed_by_hash(self, session_factory, service) -> None:
        with session_factory() as session:
            summary = service.filter_recipients(
                session, [candidate("202-555-0141")], BlastChannel.VOICE
            )
            recipient = summary.recipients[0]
            assert recipient.phone_hash == hash_phone(normalize_phone("202-555-0141"), SECRET)


class TestListAndExport:
    def test_list_entries_active_only(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL)
            service.add_opt_out(session, PHONE_B, DncChannel.SMS, DncSource.SMS_STOP)
            service.remove_opt_out(session, PHONE_B, DncChannel.SMS)
            session.commit()
            active = service.list_entries(session, active_only=True)
            all_entries = service.list_entries(session, active_only=False)
            assert len(active) == 1
            assert len(all_entries) == 2

    def test_csv_export_masked(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL)
            session.commit()
            csv_text = service.export_csv(session, masked=True)
            assert PHONE_A not in csv_text
            assert "0141" in csv_text
            assert "phone,channel,source" in csv_text

    def test_csv_export_full_for_admin(self, session_factory, service) -> None:
        with session_factory() as session:
            service.add_opt_out(session, PHONE_A, DncChannel.VOICE, DncSource.MANUAL)
            session.commit()
            csv_text = service.export_csv(session, masked=False)
            assert PHONE_A in csv_text
