"""store auto-provisioned telnyx dial-in number

Revision ID: 0010_telnyx_dialin_number
Revises: 0009_telnyx_provider
Create Date: 2026-12-31
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_telnyx_dialin_number"
down_revision = "0009_telnyx_provider"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column("telnyx_dialin_number_enc", sa.LargeBinary(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("church_settings", "telnyx_dialin_number_enc")
