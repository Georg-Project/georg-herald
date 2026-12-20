"""add onboarding checklist state to church settings

Revision ID: 0006_onboarding_checklist
Revises: 0005_sms_reconcile_sender_hash
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_onboarding_checklist"
down_revision = "0005_sms_reconcile_sender_hash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column(
            "onboarding_dismissed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "church_settings",
        sa.Column("first_test_call_sent_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("church_settings", "first_test_call_sent_at")
    op.drop_column("church_settings", "onboarding_dismissed")
