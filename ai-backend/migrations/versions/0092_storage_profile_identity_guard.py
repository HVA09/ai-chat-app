"""Enforce immutable storage backend identity at the database boundary.

Revision ID: 0092_storage_profile_identity_guard
Revises: 0091_upload_processing_jobs
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0092_storage_profile_identity_guard"
down_revision: Union[str, None] = "0091_upload_processing_jobs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION reject_storage_profile_identity_update()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF ROW(
                NEW.id,
                NEW.provider,
                NEW.bucket,
                NEW.endpoint_url,
                NEW.region,
                NEW.root_path,
                NEW.credential_ref
            ) IS DISTINCT FROM ROW(
                OLD.id,
                OLD.provider,
                OLD.bucket,
                OLD.endpoint_url,
                OLD.region,
                OLD.root_path,
                OLD.credential_ref
            ) THEN
                RAISE EXCEPTION 'storage profile identity is immutable'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_storage_profiles_identity_immutable
        BEFORE UPDATE OF
            id, provider, bucket, endpoint_url, region, root_path, credential_ref
        ON storage_profiles
        FOR EACH ROW
        EXECUTE FUNCTION reject_storage_profile_identity_update();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER trg_storage_profiles_identity_immutable ON storage_profiles"
    )
    op.execute("DROP FUNCTION reject_storage_profile_identity_update()")
