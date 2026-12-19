"""initial schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column(
            "role",
            sa.Enum("admin", "sender", "viewer", name="userrole", native_enum=False),
            nullable=False,
        ),
        sa.Column("oidc_sub", sa.String(length=255), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("email"),
        sa.UniqueConstraint("oidc_sub"),
    )
    op.create_index("ix_users_email", "users", ["email"])

    op.create_table(
        "church_settings",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("church_name", sa.String(length=255), nullable=False),
        sa.Column("default_caller_id", sa.String(length=32), nullable=True),
        sa.Column(
            "caller_id_attestation",
            sa.Enum(
                "plivo_did",
                "verified_external",
                "unknown",
                name="calleridattestation",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("sms_from_number", sa.String(length=32), nullable=True),
        sa.Column(
            "sms_10dlc_status",
            sa.Enum(
                "unconfigured", "pending", "verified", name="sms10dlcstatus", native_enum=False
            ),
            nullable=False,
        ),
        sa.Column("plivo_auth_id_enc", sa.LargeBinary(), nullable=True),
        sa.Column("plivo_auth_token_enc", sa.LargeBinary(), nullable=True),
        sa.Column("realm_config_enc", sa.LargeBinary(), nullable=True),
        sa.Column("max_recipients_per_blast", sa.Integer(), nullable=False),
        sa.Column("max_spend_usd_per_blast", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "audio_assets",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column(
            "source",
            sa.Enum("upload", "recording", name="audiosource", native_enum=False),
            nullable=False,
        ),
        sa.Column("created_by_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "dnc_entries",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("phone_hash", sa.String(length=64), nullable=False),
        sa.Column("phone_e164_enc", sa.LargeBinary(), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("voice", "sms", "all", name="dncchannel", native_enum=False),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "source",
            sa.Enum("manual", "dtmf", "sms_stop", name="dncsource", native_enum=False),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_dnc_entries_phone_hash", "dnc_entries", ["phone_hash"])

    op.create_table(
        "blasts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("voice", "sms", name="blastchannel", native_enum=False),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "draft",
                "confirmed",
                "running",
                "completed",
                "cancelled",
                "failed",
                name="blaststatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column(
            "audio_asset_id", sa.String(length=36), sa.ForeignKey("audio_assets.id"), nullable=True
        ),
        sa.Column("sms_body", sa.Text(), nullable=True),
        sa.Column("caller_id", sa.String(length=32), nullable=True),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
        sa.Column("dnc_excluded_count", sa.Integer(), nullable=False),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=True),
        sa.Column("actual_cost_usd", sa.Float(), nullable=True),
        sa.Column("max_spend_usd", sa.Float(), nullable=True),
        sa.Column("created_by_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purge_recipients_after", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "blast_recipients",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("blast_id", sa.String(length=36), sa.ForeignKey("blasts.id"), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("phone_hash", sa.String(length=64), nullable=False),
        sa.Column("phone_e164_enc", sa.LargeBinary(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "dialing",
                "answered",
                "voicemail_restarted",
                "completed",
                "sent",
                "delivered",
                "failed",
                "cancelled",
                "dnc_skipped",
                name="recipientstatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("provider_call_uuid", sa.String(length=128), nullable=True),
        sa.Column("provider_message_uuid", sa.String(length=128), nullable=True),
        sa.Column("mpc_name", sa.String(length=128), nullable=True),
        sa.Column("restart_count", sa.Integer(), nullable=False),
        sa.Column("billed_amount_usd", sa.Float(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_blast_recipients_blast_id", "blast_recipients", ["blast_id"])
    op.create_index("ix_blast_recipients_phone_hash", "blast_recipients", ["phone_hash"])


def downgrade() -> None:
    op.drop_table("blast_recipients")
    op.drop_table("blasts")
    op.drop_table("dnc_entries")
    op.drop_table("audio_assets")
    op.drop_table("church_settings")
    op.drop_table("users")
