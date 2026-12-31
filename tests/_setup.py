"""Test helper: mark a church row fully configured and caller-ID verified.

Tests for app pages (dashboard, audio, blasts, DNC) assume an already-set-up
installation; the 2-step setup funnel would otherwise gate every page behind
the telephony setup and caller-ID verification steps.
"""

from __future__ import annotations

from sqlalchemy import select

from _phones import SYNTHETIC_CALLER_ID
from herald.db.models import CallerIdAttestation, ChurchSettings
from herald.security.crypto import SecretBox


def mark_church_ready(factory, secret: str, caller: str = SYNTHETIC_CALLER_ID) -> None:
    """Configure telephony + verified caller ID on the first church row."""
    box = SecretBox(secret)
    with factory() as session:
        church = session.execute(select(ChurchSettings)).scalars().first()
        if church is None:
            church = ChurchSettings(church_name="Test Church")
            session.add(church)
        if not church.telnyx_api_key_enc:
            church.telnyx_api_key_enc = box.encrypt("test-telnyx-key")
        if not church.telnyx_connection_id:
            church.telnyx_connection_id = "conn-test"
        if not church.default_caller_id:
            church.default_caller_id = box.encrypt(caller)
        church.caller_id_attestation = CallerIdAttestation.VERIFIED_EXTERNAL
        session.commit()
