"""Merge upload-processing and durable-storage-guard migration heads.

Revision ID: 0093_merge_upload_jobs_and_resource_guards
Revises: 0092_storage_profile_guard, 0092_resource_guards
"""

from typing import Sequence, Union


revision: str = "0093_merge_upload_jobs_and_resource_guards"
down_revision: Union[str, tuple[str, str], None] = (
    "0092_storage_profile_guard",
    "0092_resource_guards",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # This is a graph-only merge revision. Both parent migrations own their
    # schema changes; this revision only joins their Alembic ancestry.
    pass


def downgrade() -> None:
    # Alembic may traverse both parents when downgrading from this merge point.
    pass
