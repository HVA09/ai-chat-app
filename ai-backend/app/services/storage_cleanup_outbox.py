"""Transactional enqueue helpers for durable object-storage cleanup."""
import logging
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.storage_cleanup_outbox import StorageCleanupOutbox

logger = logging.getLogger(__name__)


def enqueue_user_storage_cleanup(
    db: Session,
    user_id: int,
    *,
    storage_profile_id: str | None = None,
) -> StorageCleanupOutbox:
    """Queue account cleanup only when its backend provenance is explicitly known."""
    row = StorageCleanupOutbox(
        user_id=user_id,
        operation="delete_user_prefix",
        storage_profile_id=storage_profile_id,
        status="pending" if storage_profile_id else "unresolved",
        last_error=(
            None
            if storage_profile_id
            else "Account-prefix cleanup requires per-profile inventory reconciliation"
        ),
    )
    db.add(row)
    return row


def enqueue_account_storage_cleanup(
    db: Session, user_id: int
) -> list[StorageCleanupOutbox]:
    """Enqueue per-profile account cleanup, including admitted upload provenance."""
    from app.models.file_attachment import FileAttachment
    from app.models.upload_cleanup_intent import UploadCleanupIntent
    from app.models.upload_lease import UploadLease

    profile_ids = {
        profile_id
        for (profile_id,) in (
            db.query(FileAttachment.storage_profile_id)
            .filter(FileAttachment.user_id == user_id)
            .distinct()
            .all()
        )
        if profile_id
    }
    upload_leases = (
        db.query(UploadLease)
        .filter(
            or_(
                UploadLease.account_user_id == user_id,
                UploadLease.user_id == user_id,
            )
        )
        .all()
    )
    profile_ids.update(
        lease.storage_profile_id for lease in upload_leases if lease.storage_profile_id
    )
    upload_intents = (
        db.query(UploadCleanupIntent)
        .filter(UploadCleanupIntent.object_key.like(f"users/{user_id}/%"))
        .all()
    )
    profile_ids.update(
        intent.storage_profile_id
        for intent in upload_intents
        if intent.storage_profile_id
    )
    existing_file_cleanup = (
        db.query(StorageCleanupOutbox)
        .filter(
            StorageCleanupOutbox.operation == "delete_file",
            StorageCleanupOutbox.object_key.like(f"users/{user_id}/%"),
        )
        .all()
    )
    profile_ids.update(
        row.storage_profile_id for row in existing_file_cleanup if row.storage_profile_id
    )
    has_unresolved_files = (
        db.query(FileAttachment.id)
        .filter(
            FileAttachment.user_id == user_id,
            FileAttachment.storage_profile_id.is_(None),
        )
        .first()
        is not None
    )
    has_unresolved_uploads = any(
        lease.storage_profile_id is None
        and lease.status in {"receiving", "queued", "processing", "cleanup_pending"}
        for lease in upload_leases
    ) or any(
        intent.storage_profile_id is None and intent.status in {"pending", "blocked"}
        for intent in upload_intents
    ) or any(
        row.storage_profile_id is None and row.status in {"pending", "running", "unresolved"}
        for row in existing_file_cleanup
    )
    rows = [
        enqueue_user_storage_cleanup(db, user_id, storage_profile_id=profile_id)
        for profile_id in sorted(profile_ids)
    ]
    if has_unresolved_files or has_unresolved_uploads or not profile_ids:
        rows.append(enqueue_user_storage_cleanup(db, user_id))
    return rows


def enqueue_file_storage_cleanup(
    db: Session,
    object_key: str,
    fallback_path: Path,
    *,
    storage_profile_id: str | None = None,
    file_attachment_id: int | None = None,
) -> StorageCleanupOutbox:
    """Add a single-object cleanup instruction using a safe relative path."""
    root = Path(settings.UPLOAD_DIR).resolve()
    resolved = Path(fallback_path).resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("Fallback cleanup path must stay inside UPLOAD_DIR") from exc
    row = StorageCleanupOutbox(
        operation="delete_file",
        object_key=object_key,
        fallback_path=relative.as_posix(),
        storage_profile_id=storage_profile_id,
        file_attachment_id=file_attachment_id,
        status="pending" if storage_profile_id else "unresolved",
        last_error=(
            None
            if storage_profile_id
            else "File cleanup has no verified storage provenance"
        ),
    )
    db.add(row)
    return row


def record_file_cleanup_failure(object_key: str, fallback_path: Path) -> None:
    """Persist cleanup after upload rollback; unknown provenance is quarantined."""
    db = SessionLocal()
    try:
        enqueue_file_storage_cleanup(db, object_key, fallback_path)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "Could not persist storage cleanup outbox entry for %s",
            object_key,
        )
    finally:
        db.close()


def dispatch_storage_cleanup() -> None:
    """Best-effort immediate wake-up; the Celery Beat poll is the durable fallback."""
    try:
        from app.tasks import process_storage_cleanup_outbox

        if process_storage_cleanup_outbox is not None:
            process_storage_cleanup_outbox.delay()
    except Exception:
        logger.exception("Could not dispatch storage cleanup worker; outbox remains pending")


def enqueue_preview_artifact_cleanup(db: Session, project_id: int, artifact) -> int:
    """Persist one idempotent delete-file intent per preview object in the caller transaction."""
    from app.services.project_preview_artifacts import _object_key, _safe_zip_path
    from app.services.storage import _local_bytes_path

    # The backend identity must come from publication time, not today's config.
    # Legacy artifacts without provenance fail closed rather than risk deleting
    # a same-named object from a different active bucket/backend.
    if not artifact.storage_profile_id:
        raise RuntimeError(
            "Preview artifact has no persisted storage provenance; cleanup requires reconciliation"
        )

    queued = 0
    for manifest_path in artifact.files_manifest or []:
        safe_path = _safe_zip_path(manifest_path)
        object_key = _object_key(project_id, artifact.artifact_id, safe_path)
        enqueue_file_storage_cleanup(
            db,
            object_key,
            _local_bytes_path(object_key),
            storage_profile_id=artifact.storage_profile_id,
        )
        queued += 1
    return queued
