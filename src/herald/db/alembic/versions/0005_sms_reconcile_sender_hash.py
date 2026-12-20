"""add sms reconciliation sender hash to church settings

Revision ID: 0005_sms_reconcile_sender_hash
Revises: 0004_sms_reconcile_watermark
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_sms_reconcile_sender_hash"
down_revision = "0004_sms_reconcile_watermark"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column("last_sms_reconcile_sender_hash", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("church_settings", "last_sms_reconcile_sender_hash")
