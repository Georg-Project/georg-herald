"""add sms_append_footer to blasts

Revision ID: 0002_blast_sms_append_footer
Revises: 0001_initial
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_blast_sms_append_footer"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "blasts",
        sa.Column("sms_append_footer", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("blasts", "sms_append_footer")
