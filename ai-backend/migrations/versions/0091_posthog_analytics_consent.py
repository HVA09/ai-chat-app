"""Persist explicit per-account consent for PostHog analytics.

Revision ID: 0091_posthog_analytics_consent
Revises: 0090_durable_file_read_leases
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0091_posthog_analytics_consent"
down_revision: Union[str, None] = "0090_durable_file_read_leases"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("analytics_consent", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "users",
        sa.Column("analytics_consent_updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "analytics_consent_updated_at")
    op.drop_column("users", "analytics_consent")
