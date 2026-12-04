"""Create fail-closed durable parser holds.

Revision ID: 0092_durable_parser_holds
Revises: 0091_posthog_analytics_consent
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0092_durable_parser_holds"
down_revision: Union[str, None] = "0091_posthog_analytics_consent"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "durable_parser_holds",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("file_attachment_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("object_key_sha256", sa.String(length=64), nullable=False),
        sa.Column("upload_lease_id", sa.String(length=36), nullable=False),
        sa.Column("upload_lease_generation", sa.Integer(), nullable=False),
        sa.Column("hold_generation", sa.Integer(), nullable=False),
        sa.Column("parser_invocation_id", sa.String(length=36), nullable=False),
        sa.Column("job_id", sa.String(length=36), nullable=False),
        sa.Column("claim_token_hash", sa.String(length=64), nullable=False),
        sa.Column("job_claim_generation", sa.Integer(), nullable=False),
        sa.Column("host_id", sa.String(length=128), nullable=False),
        sa.Column("boot_id", sa.String(length=128), nullable=False),
        sa.Column("cgroup_id", sa.String(length=512), nullable=False),
        sa.Column("nonce", sa.String(length=128), nullable=False),
        sa.Column("state", sa.String(length=24), nullable=False, server_default="preparing"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_retained", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("job_id", "claim_token_hash", "job_claim_generation", name="uq_durable_parser_holds_job_claim_generation"),
        sa.UniqueConstraint("upload_lease_id", "upload_lease_generation", "hold_generation", name="uq_durable_parser_holds_lease_hold_generation"),
        sa.UniqueConstraint("parser_invocation_id", name="uq_durable_parser_holds_parser_invocation"),
        sa.CheckConstraint("state IN ('preparing', 'active', 'unresolved')", name="ck_durable_parser_holds_state_release_disabled"),
        sa.CheckConstraint("job_claim_generation > 0", name="ck_durable_parser_holds_job_claim_generation_positive"),
        sa.CheckConstraint("upload_lease_generation > 0", name="ck_durable_parser_holds_upload_lease_generation_positive"),
        sa.CheckConstraint("hold_generation > 0", name="ck_durable_parser_holds_hold_generation_positive"),
        sa.CheckConstraint("version >= 0", name="ck_durable_parser_holds_version_nonnegative"),
        sa.CheckConstraint("source_retained = TRUE", name="ck_durable_parser_holds_source_retained_until_verified_release"),
    )
    op.create_index("ix_durable_parser_holds_attachment_state", "durable_parser_holds", ["file_attachment_id", "state"])
    op.create_index("ix_durable_parser_holds_owner_state", "durable_parser_holds", ["owner_id", "state"])
    op.create_index("ix_durable_parser_holds_upload_lease_state", "durable_parser_holds", ["upload_lease_id", "state"])


def downgrade() -> None:
    op.drop_index("ix_durable_parser_holds_upload_lease_state", table_name="durable_parser_holds")
    op.drop_index("ix_durable_parser_holds_owner_state", table_name="durable_parser_holds")
    op.drop_index("ix_durable_parser_holds_attachment_state", table_name="durable_parser_holds")
    op.drop_table("durable_parser_holds")
