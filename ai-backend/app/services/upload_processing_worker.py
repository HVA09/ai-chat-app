"""Durable upload extraction worker logic with a supervised parser boundary.

This module is intentionally not wired to an API route, scheduler, broker
consumer, or application startup. Extraction runs in the standalone spawned
parser supervisor with a hard deadline and a bounded, independently-sessioned
heartbeat. Indexing is a separate durable stage. A later cutover must still
create the job atomically with attachment finalization and obtain the remaining
independent review before invoking this worker from production.
"""
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, commit_and_release_connection
from app.models.file_attachment import FileAttachment, extracted_text_fingerprint
from app.services.embeddings import EmbeddingServiceError
from app.services.rag import persist_file_index, prepare_file_index
from app.models.upload_lease import UploadLease
from app.models.upload_processing_job import UploadProcessingJob
from app.services.file_read_leases import leased_materialize_file
from app.services.file_extraction_supervisor import (
    ExtractionSupervisorError,
    extract_text_isolated,
)
from app.services.file_text_extractor import FileTextExtractionError
from app.services.storage import PreserveMaterializedFile, StorageError
from app.services.upload_processing_jobs import (
    claim_upload_processing_job,
    complete_upload_processing_job,
    create_upload_processing_job,
    fail_upload_processing_job,
    heartbeat_upload_processing_job,
    retry_upload_processing_job,
)

PROCESSING_LEASE_SECONDS = 300
MAX_JOB_LIFETIME_SECONDS = 600
EXTRACTION_TIMEOUT_SECONDS = 60.0
EXTRACTION_HEARTBEAT_INTERVAL_SECONDS = 5.0
EXTRACTION_HEARTBEAT_TIMEOUT_SECONDS = 10.0
STORAGE_RETRY_DELAY_SECONDS = 30


class UploadProcessingWorkerError(RuntimeError):
    """A safe, non-sensitive worker failure."""


def _renew_processing_fence(
    *,
    job_id: str,
    generation: int,
    owner_token: str,
) -> bool:
    """Renew a processing claim in a dedicated short-lived Session.

    The supervisor invokes this from its bounded heartbeat thread. It must not
    reuse the worker's Session: a stalled heartbeat is abandoned by the
    supervisor while the worker's main Session remains usable for the final
    fenced result write. Any database failure is reported as a lost fence, not
    as retry/reclaim authority.
    """
    heartbeat_db = SessionLocal()
    try:
        renewed = heartbeat_upload_processing_job(
            heartbeat_db,
            job_id=job_id,
            generation=generation,
            owner_token=owner_token,
            lease_seconds=PROCESSING_LEASE_SECONDS,
        )
        heartbeat_db.commit()
        return renewed
    except Exception:
        heartbeat_db.rollback()
        return False
    finally:
        heartbeat_db.close()


def _lifetime_exceeded(db: Session, job_id: str) -> bool:
    """Apply a hard wall-clock lifetime based on the job's first start."""
    started_at = db.execute(
        select(UploadProcessingJob.started_at).where(
            UploadProcessingJob.id == job_id
        )
    ).scalar_one_or_none()
    if started_at is None:
        return False
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return (
        datetime.now(timezone.utc) - started_at
    ).total_seconds() > MAX_JOB_LIFETIME_SECONDS


def process_upload_extraction_job(db: Session, *, job_id: str) -> bool:
    """Claim and execute one extraction job; return False for duplicate delivery.

    This function owns its Session transaction boundaries: it commits the
    durable claim before external I/O and commits the final result atomically.
    Callers must supply a clean, dedicated Session with no pending ORM writes;
    this prevents worker commits/rollbacks from affecting unrelated work.
    No storage deletion or lease reclamation is performed here.
    """
    if db.new or db.dirty or db.deleted:
        raise UploadProcessingWorkerError(
            "worker requires a clean session with no pending ORM changes"
        )

    locator = db.execute(
        select(UploadProcessingJob.stage).where(UploadProcessingJob.id == job_id)
    ).scalar_one_or_none()
    if locator != "extract":
        db.rollback()
        return False

    claim = claim_upload_processing_job(
        db, job_id=job_id, lease_seconds=PROCESSING_LEASE_SECONDS
    )
    if claim is None:
        # A failed claim is either a duplicate/no-op or a max-attempts
        # transition to failed_terminal. The clean-session precondition makes
        # this commit safe: there can be no unrelated pending ORM writes.
        db.commit()
        return False
    generation, owner_token = claim
    if _lifetime_exceeded(db, job_id):
        # A hard lifetime is not retry authority. The job becomes terminal
        # rather than being reclaimed on a later duplicate delivery.
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="job_lifetime_exceeded",
        ):
            db.commit()
        else:
            db.rollback()
        return False
    db.commit()

    snapshot = db.execute(
        select(UploadLease, FileAttachment)
        .join(FileAttachment, FileAttachment.id == UploadLease.attachment_id)
        .where(
            UploadLease.id == select(UploadProcessingJob.lease_id)
            .where(UploadProcessingJob.id == job_id)
            .scalar_subquery(),
            UploadLease.status == "committed",
        )
    ).one_or_none()
    if snapshot is None:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="attachment_missing",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    lease, attachment = snapshot
    user_id = lease.user_id
    if user_id is None or attachment.user_id != user_id:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="attachment_owner_mismatch",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    fallback_path = (
        Path(settings.UPLOAD_DIR) / str(user_id) / attachment.stored_filename
    )
    object_key = lease.object_key
    content_type = attachment.content_type

    # Release the DB checkout before materializing remote storage or parsing.
    commit_and_release_connection(db)
    try:
        with leased_materialize_file(attachment, db, fallback_path) as local_path:
            extracted = extract_text_isolated(
                local_path,
                content_type,
                heartbeat=lambda: _renew_processing_fence(
                    job_id=job_id,
                    generation=generation,
                    owner_token=owner_token,
                ),
                timeout_seconds=EXTRACTION_TIMEOUT_SECONDS,
                heartbeat_interval_seconds=EXTRACTION_HEARTBEAT_INTERVAL_SECONDS,
                heartbeat_timeout_seconds=EXTRACTION_HEARTBEAT_TIMEOUT_SECONDS,
            )
    except StorageError:
        db.rollback()
        if retry_upload_processing_job(
            db, job_id=job_id, generation=generation, owner_token=owner_token,
            error_code="storage_read_failed", delay_seconds=STORAGE_RETRY_DELAY_SECONDS,
        ):
            db.commit()
        else:
            db.rollback()
        return False
    except FileNotFoundError:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="source_file_missing",
        ):
            db.commit()
        else:
            db.rollback()
        return False
    except PreserveMaterializedFile:
        # The parser may still own/read the materialized source. Preserve the
        # durable processing claim and let the explicit recovery protocol decide.
        db.rollback()
        raise
    except ExtractionSupervisorError as exc:
        # The supervisor has already stopped and reaped the child before
        # raising. A heartbeat loss is still not retry/reclaim authority: mark
        # the job terminal only while the current fence is provably ours.
        db.rollback()
        if exc.code in {"parser_timeout", "heartbeat_timeout"}:
            error_code = "extraction_timeout"
        elif exc.code in {"heartbeat_lost", "heartbeat_failed"}:
            error_code = "processing_fence_lost"
        else:
            error_code = "document_extraction_invalid"
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code=error_code,
        ):
            db.commit()
        else:
            db.rollback()
        return False
    except FileTextExtractionError:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="document_extraction_invalid",
        ):
            db.commit()
        else:
            db.rollback()
        return False
    except Exception:
        # Do not strand a job in processing for an unclassified local failure.
        # Keep the source and record only a bounded, non-sensitive error code.
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="extraction_internal_error",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    # Revalidate the worker fence before any result write. The helper acquires
    # User -> Lease -> Job locks; the attachment row is then locked in that
    # transaction and checked against the committed lease snapshot.
    try:
        fence_is_current = heartbeat_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, lease_seconds=PROCESSING_LEASE_SECONDS,
        )
    except Exception:
        # A database failure after parsing is not retry or reclaim authority.
        # Leave the durable job in processing for explicit recovery.
        db.rollback()
        return False
    if not fence_is_current:
        db.rollback()
        return False
    if _lifetime_exceeded(db, job_id):
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="job_lifetime_exceeded",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    try:
        current = db.execute(
            select(FileAttachment)
            .where(
                FileAttachment.id == attachment.id,
                FileAttachment.user_id == user_id,
                FileAttachment.object_key == attachment.object_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        current_lease = db.execute(
            select(UploadLease).where(
                UploadLease.id == lease.id,
                UploadLease.user_id == user_id,
                UploadLease.status == "committed",
                UploadLease.attachment_id == attachment.id,
                UploadLease.object_key == object_key,
            )
        ).scalar_one_or_none()
        if current is None or current_lease is None:
            db.rollback()
            return False

        current.extracted_text = extracted
        if not complete_upload_processing_job(
            db, job_id=job_id, generation=generation, owner_token=owner_token
        ):
            db.rollback()
            return False

        if extracted and extracted.strip():
            create_upload_processing_job(
                db, lease_id=lease.id, stage="index", stage_revision=1
            )
        db.commit()
        return True
    except Exception:
        # A database/connection fault while committing the result is
        # fail-closed: the job stays in processing and no retry/reclaim is
        # inferred from this failure.
        db.rollback()
        return False


def process_upload_index_job(db: Session, *, job_id: str) -> bool:
    """Claim and execute one durable index stage; return False for no-ops.

    Embedding preparation happens after the database checkout is released and
    its result is applied only while the original fencing token and source
    fingerprint are still current. No lease reclamation or storage deletion is
    performed here. This runtime is intentionally not wired to production.
    """
    if db.new or db.dirty or db.deleted:
        raise UploadProcessingWorkerError(
            "worker requires a clean session with no pending ORM changes"
        )

    locator = db.execute(
        select(UploadProcessingJob.stage).where(UploadProcessingJob.id == job_id)
    ).scalar_one_or_none()
    if locator != "index":
        db.rollback()
        return False

    claim = claim_upload_processing_job(
        db, job_id=job_id, lease_seconds=PROCESSING_LEASE_SECONDS
    )
    if claim is None:
        db.commit()
        return False
    generation, owner_token = claim
    if _lifetime_exceeded(db, job_id):
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="job_lifetime_exceeded",
        ):
            db.commit()
        else:
            db.rollback()
        return False
    db.commit()

    snapshot = db.execute(
        select(UploadLease, FileAttachment)
        .join(FileAttachment, FileAttachment.id == UploadLease.attachment_id)
        .where(
            UploadLease.id == select(UploadProcessingJob.lease_id)
            .where(UploadProcessingJob.id == job_id)
            .scalar_subquery(),
            UploadLease.status == "committed",
        )
    ).one_or_none()
    if snapshot is None:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="attachment_missing",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    lease, attachment = snapshot
    user_id = lease.user_id
    if user_id is None or attachment.user_id != user_id:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="attachment_owner_mismatch",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    source_text = (attachment.extracted_text or "").strip()
    if not source_text:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="index_source_missing",
        ):
            db.commit()
        else:
            db.rollback()
        return False
    expected_fingerprint = extracted_text_fingerprint(source_text)
    lease_id = lease.id
    attachment_id = attachment.id
    object_key = attachment.object_key

    commit_and_release_connection(db)
    try:
        prepared = prepare_file_index(source_text)
    except EmbeddingServiceError:
        db.rollback()
        if retry_upload_processing_job(
            db, job_id=job_id, generation=generation, owner_token=owner_token,
            error_code="embedding_unavailable",
            delay_seconds=STORAGE_RETRY_DELAY_SECONDS,
        ):
            db.commit()
        else:
            db.rollback()
        return False
    except Exception:
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="index_internal_error",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    # The embedding provider call is an external wait. Enforce the same hard
    # lifetime again before any index write; exceeding it is terminal and not
    # retry or reclaim authority.
    if _lifetime_exceeded(db, job_id):
        db.rollback()
        if fail_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, error_code="job_lifetime_exceeded",
        ):
            db.commit()
        else:
            db.rollback()
        return False

    try:
        if not heartbeat_upload_processing_job(
            db, job_id=job_id, generation=generation,
            owner_token=owner_token, lease_seconds=PROCESSING_LEASE_SECONDS,
        ):
            db.rollback()
            return False
        current = db.execute(
            select(FileAttachment)
            .where(
                FileAttachment.id == attachment_id,
                FileAttachment.user_id == user_id,
                FileAttachment.object_key == object_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        current_lease = db.execute(
            select(UploadLease).where(
                UploadLease.id == lease_id,
                UploadLease.user_id == user_id,
                UploadLease.status == "committed",
                UploadLease.attachment_id == attachment_id,
            )
        ).scalar_one_or_none()
        if (
            current is None
            or current_lease is None
            or extracted_text_fingerprint(current.extracted_text) != expected_fingerprint
        ):
            db.rollback()
            return False
        persist_file_index(db, current, prepared)
        if not complete_upload_processing_job(
            db, job_id=job_id, generation=generation, owner_token=owner_token
        ):
            db.rollback()
            return False
        db.commit()
        return True
    except Exception:
        # Provider or database faults never replace an existing index without
        # a fresh source/fence check, and never authorize retry/reclaim here.
        db.rollback()
        return False
