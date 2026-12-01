"""Bind durable parser holds to persisted upload-processing jobs.

Revision ID: 0094_durable_parser_hold_job_fk
Revises: 0093_merge_upload_heads
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0094_durable_parser_hold_job_fk"
down_revision: Union[str, None] = "0093_merge_upload_heads"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Never silently rewrite or discard historical job references. If a prior
    # deployment contains orphaned IDs, stop and require an explicit repair plan.
    orphan_count = op.get_bind().execute(
        sa.text(
            """
            SELECT count(*)
            FROM durable_parser_holds AS hold
            LEFT JOIN upload_processing_jobs AS job
              ON job.id = hold.processing_job_id
            WHERE hold.processing_job_id IS NOT NULL
              AND job.id IS NULL
            """
        )
    ).scalar_one()
    if orphan_count:
        raise RuntimeError(
            f"Cannot add durable parser hold job FK: {orphan_count} orphan reference(s) found"
        )

    op.create_index(
        "ix_durable_parser_holds_processing_job_id",
        "durable_parser_holds",
        ["processing_job_id"],
    )
    op.create_foreign_key(
        "fk_durable_parser_holds_processing_job_id_upload_processing_jobs",
        "durable_parser_holds",
        "upload_processing_jobs",
        ["processing_job_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_durable_parser_holds_processing_job_id_upload_processing_jobs",
        "durable_parser_holds",
        type_="foreignkey",
    )
    op.drop_index(
        "ix_durable_parser_holds_processing_job_id",
        table_name="durable_parser_holds",
    )
