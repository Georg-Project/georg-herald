"""add guest and standing recording submissions

Revision ID: 0008_guest_recording_submissions
Revises: 0007_dialin_recording_sessions
Create Date: 2026-12-29
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_guest_recording_submissions"
down_revision = "0007_dialin_recording_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column(
            "standing_phone_enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "church_settings",
        sa.Column("standing_phone_code_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "church_settings",
        sa.Column("standing_phone_session_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "church_settings",
        sa.Column("dropbox_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "church_settings",
        sa.Column("dropbox_token_hash", sa.String(length=64), nullable=True),
    )

    op.create_table(
        "recording_requests",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("speaker_name", sa.String(length=255), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "ACTIVE",
                "SUBMITTED",
                "REVOKED",
                "EXPIRED",
                name="recordingrequeststatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_by_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_recording_requests_token_hash", "recording_requests", ["token_hash"], unique=True
    )

    with op.batch_alter_table("dialin_recording_sessions") as batch:
        batch.add_column(
            sa.Column(
                "is_inbox_submission", sa.Boolean(), nullable=False, server_default=sa.false()
            )
        )
        batch.add_column(sa.Column("request_id", sa.String(length=36), nullable=True))
        batch.add_column(sa.Column("submission_channel", sa.String(length=16), nullable=True))
        batch.create_foreign_key(
            "fk_dialin_recording_sessions_request_id",
            "recording_requests",
            ["request_id"],
            ["id"],
        )

    op.create_table(
        "recording_submissions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("reference_code", sa.String(length=3), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("guest_name", sa.String(length=255), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("source_channel", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "PENDING",
                "APPROVED",
                "DISCARDED",
                "EXPIRED",
                name="recordingsubmissionstatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column(
            "request_id",
            sa.String(length=36),
            sa.ForeignKey("recording_requests.id"),
            nullable=True,
        ),
        sa.Column(
            "dialin_session_id",
            sa.String(length=36),
            sa.ForeignKey("dialin_recording_sessions.id"),
            nullable=True,
        ),
        sa.Column(
            "audio_asset_id",
            sa.String(length=36),
            sa.ForeignKey("audio_assets.id"),
            nullable=True,
        ),
        sa.Column(
            "reviewed_by_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_recording_submissions_reference_code",
        "recording_submissions",
        ["reference_code"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_recording_submissions_reference_code", table_name="recording_submissions"
    )
    op.drop_table("recording_submissions")
    with op.batch_alter_table("dialin_recording_sessions") as batch:
        batch.drop_column("submission_channel")
        batch.drop_column("request_id")
        batch.drop_column("is_inbox_submission")
    op.drop_index("ix_recording_requests_token_hash", table_name="recording_requests")
    op.drop_table("recording_requests")
    op.drop_column("church_settings", "dropbox_token_hash")
    op.drop_column("church_settings", "dropbox_enabled")
    op.drop_column("church_settings", "standing_phone_session_id")
    op.drop_column("church_settings", "standing_phone_code_hash")
    op.drop_column("church_settings", "standing_phone_enabled")
