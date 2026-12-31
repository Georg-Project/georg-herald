"""add telnyx byo telephony provider settings

Revision ID: 0009_telnyx_provider
Revises: 0008_guest_recording_submissions
Create Date: 2026-12-30
"""

import sqlalchemy as sa
from alembic import op

revision = "0009_telnyx_provider"
down_revision = "0008_guest_recording_submissions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column(
            "telephony_provider",
            sa.String(length=16),
            nullable=False,
            server_default="telnyx",
        ),
    )
    # Existing installs with Plivo credentials already configured keep Plivo as
    # their provider so they do not silently break; everyone else (and all new
    # installs) defaults to Telnyx (owner decision, 2026-12-31).
    op.execute(
        "UPDATE church_settings SET telephony_provider = 'plivo' "
        "WHERE plivo_auth_id_enc IS NOT NULL"
    )
    op.add_column(
        "church_settings",
        sa.Column("telnyx_api_key_enc", sa.LargeBinary(), nullable=True),
    )
    op.add_column(
        "church_settings",
        sa.Column("telnyx_connection_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "church_settings",
        sa.Column("telnyx_public_key_enc", sa.LargeBinary(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("church_settings", "telnyx_public_key_enc")
    op.drop_column("church_settings", "telnyx_connection_id")
    op.drop_column("church_settings", "telnyx_api_key_enc")
    op.drop_column("church_settings", "telephony_provider")
