"""Persist account ownership and storage provenance for upload cleanup barriers.

Revision ID: 0096_upload_admission_barrier
Revises: 0095_storage_binding_provenance
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0096_upload_admission_barrier"
down_revision: Union[str, None] = "0095_storage_binding_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "upload_leases",
        sa.Column("account_user_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "upload_leases",
        sa.Column("storage_profile_id", sa.String(length=64), nullable=True),
    )
    op.create_foreign_key(
        "fk_upload_leases_storage_profile_id",
        "upload_leases",
        "storage_profiles",
        ["storage_profile_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_upload_leases_account_user_id",
        "upload_leases",
        ["account_user_id"],
    )
    op.create_index(
        "ix_upload_leases_storage_profile_id",
        "upload_leases",
        ["storage_profile_id"],
    )
    op.execute(
        sa.text(
            "UPDATE upload_leases SET account_user_id = user_id "
            "WHERE account_user_id IS NULL AND user_id IS NOT NULL"
        )
    )
    # Recover owner identity for legacy leases whose user FK was already nulled.
    op.execute(
        sa.text(
            "UPDATE upload_leases SET account_user_id = "
            "substring(object_key from '^users/([0-9]+)/')::integer "
            "WHERE account_user_id IS NULL AND object_key ~ '^users/[0-9]+/'"
        )
    )
    # Historical leases without a known profile remain provenance-unknown.
    # They must not be used to authorize destructive cleanup.


def downgrade() -> None:
    protected = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM upload_leases "
            "WHERE account_user_id IS NOT NULL OR storage_profile_id IS NOT NULL "
            "OR status IN ('receiving', 'queued', 'processing', 'cleanup_pending')"
        )
    ).scalar_one()
    if protected:
        raise RuntimeError(
            "Cannot downgrade while upload ownership or cleanup-barrier evidence remains"
        )
    op.drop_index("ix_upload_leases_storage_profile_id", table_name="upload_leases")
    op.drop_index("ix_upload_leases_account_user_id", table_name="upload_leases")
    op.drop_constraint(
        "fk_upload_leases_storage_profile_id", "upload_leases", type_="foreignkey"
    )
    op.drop_column("upload_leases", "storage_profile_id")
    op.drop_column("upload_leases", "account_user_id")
