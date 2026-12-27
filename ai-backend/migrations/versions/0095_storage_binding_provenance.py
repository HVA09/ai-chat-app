"""Add credential-version provenance and unresolved cleanup quarantine.

Revision ID: 0095_storage_binding_provenance
Revises: 0094_preview_artifact_storage_provenance
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0095_storage_binding_provenance"
down_revision: Union[str, None] = "0094_preview_artifact_storage_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "storage_profiles",
        sa.Column("credential_version_ref", sa.String(length=128), nullable=True),
    )
    # Outbox provenance was present in the ORM contract but had not yet been
    # persisted by the prior storage-profile migration.
    op.add_column(
        "storage_cleanup_outbox",
        sa.Column("storage_profile_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "upload_cleanup_intents",
        sa.Column("storage_profile_id", sa.String(length=64), nullable=True),
    )
    op.create_foreign_key(
        "fk_upload_cleanup_intents_storage_profile_id",
        "upload_cleanup_intents",
        "storage_profiles",
        ["storage_profile_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_upload_cleanup_intents_storage_profile_id",
        "upload_cleanup_intents",
        ["storage_profile_id"],
    )
    op.create_foreign_key(
        "fk_storage_cleanup_outbox_storage_profile_id",
        "storage_cleanup_outbox",
        "storage_profiles",
        ["storage_profile_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_storage_cleanup_outbox_storage_profile_id",
        "storage_cleanup_outbox",
        ["storage_profile_id"],
    )
    op.drop_constraint(
        "ck_storage_cleanup_outbox_status",
        "storage_cleanup_outbox",
        type_="check",
    )
    op.create_check_constraint(
        "ck_storage_cleanup_outbox_status",
        "storage_cleanup_outbox",
        "status IN ('pending', 'running', 'completed', 'failed', 'unresolved')",
    )
    # Historical rows with unknown backend provenance must never be executed
    # against whichever backend happens to be configured after this migration.
    op.execute(
        sa.text(
            "UPDATE storage_cleanup_outbox "
            "SET status = 'unresolved', locked_at = NULL, lease_token = NULL, "
            "last_error = 'Legacy cleanup has no verified storage provenance' "
            "WHERE storage_profile_id IS NULL"
        )
    )
    op.execute(
        sa.text(
            "UPDATE upload_cleanup_intents "
            "SET status = 'blocked', "
            "last_error_code = 'missing_storage_provenance' "
            "WHERE storage_profile_id IS NULL AND status = 'pending'"
        )
    )


def downgrade() -> None:
    protected_cleanup = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM storage_cleanup_outbox "
            "WHERE status = 'unresolved' OR storage_profile_id IS NOT NULL"
        )
    ).scalar_one()
    protected_upload_cleanup = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM upload_cleanup_intents "
            "WHERE storage_profile_id IS NOT NULL"
        )
    ).scalar_one()
    versioned_profiles = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM storage_profiles "
            "WHERE credential_version_ref IS NOT NULL"
        )
    ).scalar_one()
    if protected_cleanup or protected_upload_cleanup or versioned_profiles:
        raise RuntimeError(
            "Cannot downgrade while cleanup or storage credential provenance "
            "would be lost; reconcile/archive those records first"
        )
    op.drop_constraint(
        "ck_storage_cleanup_outbox_status",
        "storage_cleanup_outbox",
        type_="check",
    )
    op.create_check_constraint(
        "ck_storage_cleanup_outbox_status",
        "storage_cleanup_outbox",
        "status IN ('pending', 'running', 'completed', 'failed')",
    )
    op.drop_index(
        "ix_upload_cleanup_intents_storage_profile_id",
        table_name="upload_cleanup_intents",
    )
    op.drop_constraint(
        "fk_upload_cleanup_intents_storage_profile_id",
        "upload_cleanup_intents",
        type_="foreignkey",
    )
    op.drop_column("upload_cleanup_intents", "storage_profile_id")
    op.drop_index(
        "ix_storage_cleanup_outbox_storage_profile_id",
        table_name="storage_cleanup_outbox",
    )
    op.drop_constraint(
        "fk_storage_cleanup_outbox_storage_profile_id",
        "storage_cleanup_outbox",
        type_="foreignkey",
    )
    op.drop_column("storage_cleanup_outbox", "storage_profile_id")
    op.drop_column("storage_profiles", "credential_version_ref")
