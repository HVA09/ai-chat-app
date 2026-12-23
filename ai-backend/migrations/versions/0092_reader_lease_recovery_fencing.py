"""Add durable reader lifecycle state and per-file fencing generations.

Revision ID: 0092_reader_lease_recovery_fencing
Revises: 0091_posthog_analytics_consent
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0092_reader_lease_recovery_fencing"
down_revision: Union[str, None] = "0091_posthog_analytics_consent"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing leases have no trustworthy close evidence. Preserve them as
    # unresolved instead of assuming that an old TTL proves reader termination.
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="unresolved"),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("unresolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("unresolved_reason", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("close_evidence", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("reader_instance_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("termination_attestation_ref", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("termination_attested_by", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("termination_attested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "file_attachment_read_leases",
        sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default="0"),
    )

    op.execute(
        sa.text(
            """
            UPDATE file_attachment_read_leases
            SET status = 'unresolved',
                heartbeat_at = created_at,
                unresolved_at = CURRENT_TIMESTAMP,
                unresolved_reason = 'legacy_lease_requires_termination_attestation'
            """
        )
    )
    op.alter_column(
        "file_attachment_read_leases",
        "heartbeat_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    )
    op.alter_column(
        "file_attachment_read_leases",
        "status",
        existing_type=sa.String(length=16),
        server_default="active",
    )
    op.create_check_constraint(
        "ck_file_attachment_read_leases_status",
        "file_attachment_read_leases",
        "status IN ('active', 'unresolved', 'released')",
    )
    op.create_check_constraint(
        "ck_file_attachment_read_leases_fencing_token",
        "file_attachment_read_leases",
        "fencing_token >= 0",
    )
    op.create_index(
        "ix_file_attachment_read_leases_file_status",
        "file_attachment_read_leases",
        ["file_attachment_id", "status"],
    )
    op.create_index(
        "ix_file_attachment_read_leases_user_status",
        "file_attachment_read_leases",
        ["user_id", "status"],
    )
    op.create_index(
        "ix_file_attachment_read_leases_reader_instance_status",
        "file_attachment_read_leases",
        ["reader_instance_id", "status"],
    )

    # This table deliberately has no FK: its monotonically increasing
    # generation must outlive deletion of the FileAttachment row.
    op.create_table(
        "file_read_lease_fence_counters",
        sa.Column("file_attachment_id", sa.Integer(), primary_key=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("generation > 0", name="ck_file_read_lease_fence_generation"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    remaining = bind.execute(
        sa.text("SELECT COUNT(*) FROM file_attachment_read_leases")
    ).scalar_one()
    if remaining:
        raise RuntimeError(
            "Refusing to downgrade reader lease recovery while lease evidence exists"
        )

    op.drop_table("file_read_lease_fence_counters")
    op.drop_index(
        "ix_file_attachment_read_leases_reader_instance_status",
        table_name="file_attachment_read_leases",
    )
    op.drop_index(
        "ix_file_attachment_read_leases_user_status",
        table_name="file_attachment_read_leases",
    )
    op.drop_index(
        "ix_file_attachment_read_leases_file_status",
        table_name="file_attachment_read_leases",
    )
    op.drop_constraint(
        "ck_file_attachment_read_leases_fencing_token",
        "file_attachment_read_leases",
        type_="check",
    )
    op.drop_constraint(
        "ck_file_attachment_read_leases_status",
        "file_attachment_read_leases",
        type_="check",
    )
    for column in (
        "fencing_token",
        "termination_attested_at",
        "termination_attested_by",
        "termination_attestation_ref",
        "reader_instance_id",
        "close_evidence",
        "closed_at",
        "unresolved_reason",
        "unresolved_at",
        "heartbeat_at",
        "status",
    ):
        op.drop_column("file_attachment_read_leases", column)
