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
    # Recover storage provenance for old leases only when an existing
    # cleanup intent explicitly recorded the exact profile.
    op.execute(
        sa.text(
            "UPDATE upload_leases AS lease SET storage_profile_id = intent.storage_profile_id "
            "FROM upload_cleanup_intents AS intent "
            "WHERE intent.lease_id = lease.id "
            "AND intent.generation = lease.generation "
            "AND intent.storage_profile_id IS NOT NULL "
            "AND lease.storage_profile_id IS NULL"
        )
    )
    # Legacy pending compensation intents had no worker. Reconstitute them as
    # single-object outbox work only when the recorded profile and canonical
    # user object-key shape are both known.
    op.execute(
        sa.text(
            "UPDATE upload_leases AS lease SET status = 'cleanup_pending', "
            "owner_token_hash = NULL, expires_at = NULL "
            "WHERE lease.status IN ('receiving', 'queued', 'processing') "
            "AND EXISTS (SELECT 1 FROM upload_cleanup_intents AS intent "
            "WHERE intent.lease_id = lease.id "
            "AND intent.generation = lease.generation "
            "AND intent.status = 'pending' "
            "AND intent.storage_profile_id IS NOT NULL)"
        )
    )
    op.execute(
        sa.text(
            "INSERT INTO storage_cleanup_outbox "
            "(user_id, file_attachment_id, storage_profile_id, operation, object_key, "
            "fallback_path, status, attempt_count, available_at, locked_at, lease_token, "
            "completed_at, last_error, created_at) "
            "SELECT NULL, NULL, intent.storage_profile_id, 'delete_file', intent.object_key, "
            "split_part(intent.object_key, '/', 2) || '/' || "
            "substring(intent.object_key from '^users/[0-9]+/(.*)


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
), "
            "'pending', 0, intent.next_attempt_at, NULL, NULL, NULL, "
            "'Recovered legacy pending upload cleanup intent', intent.created_at "
            "FROM upload_cleanup_intents AS intent "
            "WHERE intent.status = 'pending' "
            "AND intent.storage_profile_id IS NOT NULL "
            "AND intent.object_key ~ '^users/[0-9]+/[^/]+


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
 "
            "AND NOT EXISTS (SELECT 1 FROM storage_cleanup_outbox AS outbox "
            "WHERE outbox.operation = 'delete_file' "
            "AND outbox.object_key = intent.object_key "
            "AND outbox.storage_profile_id = intent.storage_profile_id)"
        )
    )
    # Historical leases/intents without a known profile remain blocked.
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
