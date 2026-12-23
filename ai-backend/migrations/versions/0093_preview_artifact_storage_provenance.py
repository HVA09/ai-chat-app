"""Persist the storage backend identity used by each preview artifact.

Revision ID: 0093_preview_artifact_storage_provenance
Revises: 0092_reader_lease_recovery_fencing
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0093_preview_artifact_storage_provenance"
down_revision: Union[str, None] = "0092_reader_lease_recovery_fencing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "project_preview_artifacts",
        sa.Column("storage_profile_id", sa.String(length=64), nullable=True),
    )
    op.create_foreign_key(
        "fk_project_preview_artifacts_storage_profile_id",
        "project_preview_artifacts",
        "storage_profiles",
        ["storage_profile_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_project_preview_artifacts_storage_profile_id",
        "project_preview_artifacts",
        ["storage_profile_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_project_preview_artifacts_storage_profile_id",
        table_name="project_preview_artifacts",
    )
    op.drop_constraint(
        "fk_project_preview_artifacts_storage_profile_id",
        "project_preview_artifacts",
        type_="foreignkey",
    )
    op.drop_column("project_preview_artifacts", "storage_profile_id")
