"""Track whether streamed provider usage completed or was interrupted.

Revision ID: 0092_usage_log_completion_status
Revises: 0091_posthog_analytics_consent
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0092_usage_log_completion_status"
down_revision: Union[str, None] = "0091_posthog_analytics_consent"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing rows have no reliable stream lifecycle evidence. Preserve that
    # uncertainty explicitly instead of treating historical rows as completed.
    op.add_column(
        "usage_logs",
        sa.Column(
            "completion_status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'unknown'"),
        ),
    )
    op.create_check_constraint(
        "ck_usage_logs_completion_status",
        "usage_logs",
        "completion_status IN ('completed', 'partial', 'unknown')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_usage_logs_completion_status",
        "usage_logs",
        type_="check",
    )
    op.drop_column("usage_logs", "completion_status")
