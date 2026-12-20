"""add sms reconciliation watermark to church settings

Revision ID: 0004_sms_reconcile_watermark
Revises: 0003_oidc_provider_settings
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_sms_reconcile_watermark"
down_revision = "0003_oidc_provider_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column("last_sms_reconciled_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("church_settings", "last_sms_reconciled_at")
