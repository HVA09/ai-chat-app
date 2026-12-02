"""Transactional admission of non-expiring parser holds.

Callers must commit the returned hold before materializing or exposing source bytes
to a parser. This module intentionally does not release holds; release requires a
separately implemented and verified host-containment proof.
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.file_attachment import FileAttachment
from app.models.storage_resource_guard import DurableParserHold, StorageResourceGuard
from app.models.upload_lease import UploadLease
from app.services.upload_processing_jobs import lock_owned_upload_processing_job


class ParserAdmissionBlockedError(RuntimeError):
    """Storage cleanup has fenced the namespace or object against new readers."""


def _lock_or_create_guard(
    db: Session,
    *,
    storage_profile_id: str,
    namespace_key: str,
    scope: str,
    object_key: str | None = None,
) -> StorageResourceGuard:
    """Create-or-lock a canonical guard row using its partial unique identity index."""
    if scope not in {"namespace", "object"}:
        raise ValueError("Unsupported storage guard scope")
    if not storage_profile_id or not namespace_key:
        raise ValueError("Storage profile and namespace identity are required")
    if (scope == "object") != (object_key is not None):
        raise ValueError("Object guard requires exactly one object key")
    if scope == "object" and not object_key:
        raise ValueError("Object guard key must be non-empty")

    identity = {
        "storage_profile_id": storage_profile_id,
        "identity_version": 1,
        "scope": scope,
        "namespace_key": namespace_key,
        "object_key": object_key,
    }
    if scope == "namespace":
        index_columns = [
            StorageResourceGuard.storage_profile_id,
            StorageResourceGuard.identity_version,
            StorageResourceGuard.namespace_key,
        ]
        index_predicate = text("scope = 'namespace'")
    else:
        index_columns = [
            StorageResourceGuard.storage_profile_id,
            StorageResourceGuard.identity_version,
            StorageResourceGuard.namespace_key,
            StorageResourceGuard.object_key,
        ]
        index_predicate = text("scope = 'object'")

    db.execute(
        insert(StorageResourceGuard)
        .values(id=str(uuid4()), **identity)
        .on_conflict_do_nothing(
            index_elements=index_columns,
            index_where=index_predicate,
        )
    )
    statement = (
        select(StorageResourceGuard)
        .where(
            StorageResourceGuard.storage_profile_id == storage_profile_id,
            StorageResourceGuard.identity_version == 1,
            StorageResourceGuard.scope == scope,
            StorageResourceGuard.namespace_key == namespace_key,
            StorageResourceGuard.object_key.is_(None)
            if object_key is None
            else StorageResourceGuard.object_key == object_key,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    guard = db.execute(statement).scalar_one_or_none()
    if guard is None:
        raise RuntimeError("Storage guard row could not be created or locked")
    return guard


def acquire_durable_parser_hold(
    db: Session,
    *,
    storage_profile_id: str,
    namespace_key: str,
    object_key: str,
    processing_job_id: str | None = None,
    processing_job_generation: int | None = None,
    processing_job_owner_token: str | None = None,
) -> DurableParserHold:
    """Lock namespace then object, then persist a non-expiring preparing hold.

    The caller must commit this transaction before source materialization or parser
    process creation. The preparing state blocks cleanup just like active/unresolved.
    """
    if not object_key:
        raise ValueError("Object identity is required")
    if not processing_job_id:
        raise ValueError("A persisted extraction processing job is required")

    if processing_job_generation is None or not processing_job_owner_token:
        raise ValueError("A current processing-job claim token and generation are required")
    processing_job = lock_owned_upload_processing_job(
        db,
        job_id=processing_job_id,
        generation=processing_job_generation,
        owner_token=processing_job_owner_token,
    )
    if processing_job is None:
        raise ValueError("Processing job claim is not current or not owned by this worker")
    # The claim verifier already locked User -> UploadLease -> UploadProcessingJob.
    # Reuse the locked lease before taking storage-guard locks.
    lease = db.get(UploadLease, processing_job.lease_id)
    if lease is None:
        raise ValueError("Processing job lease does not exist")
    if processing_job.stage != "extract":
        raise ValueError("Parser holds require an extraction processing job")
    if lease.user_id is None or lease.object_key != object_key:
        raise ValueError("Processing job does not own the requested source object")
    if lease.status != "committed" or lease.attachment_id is None:
        raise ValueError("Parser holds require a finalized attachment-backed lease")
    attachment = db.get(FileAttachment, lease.attachment_id)
    if attachment is None:
        raise ValueError("Finalized upload attachment does not exist")
    if (
        attachment.user_id != lease.user_id
        or attachment.object_key != object_key
        or attachment.storage_profile_id != storage_profile_id
    ):
        raise ValueError("Finalized attachment identity does not match the parser source")
    expected_namespace = f"users/{lease.user_id}/"
    if namespace_key != expected_namespace or not object_key.startswith(expected_namespace):
        raise ValueError("Processing job does not own the requested source namespace")

    # Every parser admission and cleanup path must preserve this lock order.
    namespace_guard = _lock_or_create_guard(
        db,
        storage_profile_id=storage_profile_id,
        namespace_key=namespace_key,
        scope="namespace",
    )
    if namespace_guard.state != "active":
        raise ParserAdmissionBlockedError(
            f"Parser admission blocked by namespace guard state: {namespace_guard.state}"
        )

    object_guard = _lock_or_create_guard(
        db,
        storage_profile_id=storage_profile_id,
        namespace_key=namespace_key,
        scope="object",
        object_key=object_key,
    )
    if object_guard.state != "active":
        raise ParserAdmissionBlockedError(
            f"Parser admission blocked by object guard state: {object_guard.state}"
        )

    hold = DurableParserHold(
        id=str(uuid4()),
        storage_resource_guard_id=object_guard.id,
        token=str(uuid4()),
        generation=1,
        processing_job_id=processing_job_id,
        state="preparing",
    )
    db.add(hold)
    db.flush()
    return hold
