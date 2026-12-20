"""add oidc provider settings to church settings

Revision ID: 0003_oidc_provider_settings
Revises: 0002_blast_sms_append_footer
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_oidc_provider_settings"
down_revision = "0002_blast_sms_append_footer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "church_settings",
        sa.Column("oidc_provider", sa.String(length=16), nullable=False, server_default="disabled"),
    )
    op.add_column(
        "church_settings", sa.Column("oidc_issuer", sa.String(length=1024), nullable=True)
    )
    op.add_column(
        "church_settings", sa.Column("oidc_client_id", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "church_settings", sa.Column("oidc_client_secret_enc", sa.LargeBinary(), nullable=True)
    )
    op.add_column(
        "church_settings", sa.Column("oidc_allowed_domain", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "church_settings", sa.Column("oidc_platform_org_id", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "church_settings", sa.Column("oidc_platform_api_url", sa.String(length=1024), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("church_settings", "oidc_platform_api_url")
    op.drop_column("church_settings", "oidc_platform_org_id")
    op.drop_column("church_settings", "oidc_allowed_domain")
    op.drop_column("church_settings", "oidc_client_secret_enc")
    op.drop_column("church_settings", "oidc_client_id")
    op.drop_column("church_settings", "oidc_issuer")
    op.drop_column("church_settings", "oidc_provider")
