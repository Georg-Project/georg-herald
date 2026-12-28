"""add dial-in recording sessions

Revision ID: 0007_dialin_recording_sessions
Revises: 0006_onboarding_checklist
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_dialin_recording_sessions"
down_revision = "0006_onboarding_checklist"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dialin_recording_sessions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("pin_hash", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column(
            "created_by_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column(
            "status",
            sa.Enum(
                "PENDING", "RECORDING", "SAVED", "EXPIRED", "CANCELLED",
                name="dialinsessionstatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("call_uuid", sa.String(length=128), nullable=True),
        sa.Column("pending_audio_path", sa.String(length=1024), nullable=True),
        sa.Column(
            "audio_asset_id",
            sa.String(length=36),
            sa.ForeignKey("audio_assets.id"),
            nullable=True,
        ),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_dialin_recording_sessions_pin_hash",
        "dialin_recording_sessions",
        ["pin_hash"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_dialin_recording_sessions_pin_hash", table_name="dialin_recording_sessions"
    )
    op.drop_table("dialin_recording_sessions")
