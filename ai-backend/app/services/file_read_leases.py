"""Transactional reader leases for attachment content access."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
from threading import Event, Thread
from typing import Iterator
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.database import SessionLocal, commit_and_release_connection
from app.models.file_attachment import FileAttachment
from app.models.file_attachment_read_lease import (
    FileAttachmentReadLease,
    FileReadLeaseFenceCounter,
)
from app.models.user import User
from app.models.project import WorkspaceProject
from app.models.workspace import WorkspaceMember
from app.services.project_access import can_read_project
from app.services.project_file_retention import lock_workspaces_for_update


class FileUnavailableError(RuntimeError):
    """The attachment is missing or has entered deletion."""


class ActiveFileReadLeaseError(RuntimeError):
    """Physical cleanup must wait for an active reader."""


class ReaderLeaseHandle(str):
    """Opaque lease ID carrying the monotonic fencing generation."""

    fencing_token: int

    def __new__(cls, lease_id: str, fencing_token: int):
        value = super().__new__(cls, lease_id)
        value.fencing_token = int(fencing_token)
        return value


# Celery prefork workers inherit module globals from the parent. Refresh the
# instance identity after a PID change so each actual process has its own ID.
_READER_INSTANCE_PID = os.getpid()
_READER_INSTANCE_ID = uuid4().hex


def _current_reader_instance_id() -> str:
    global _READER_INSTANCE_PID, _READER_INSTANCE_ID
    process_id = os.getpid()
    if process_id != _READER_INSTANCE_PID:
        _READER_INSTANCE_PID = process_id
        _READER_INSTANCE_ID = uuid4().hex
    return _READER_INSTANCE_ID


_VALID_CLOSE_EVIDENCE = {
    "reader_context_closed",
    "stream_body_close_confirmed",
    "materialization_context_closed",
    "storage_open_failed_before_stream",
}


def _lease_fencing_token(lease_id: str, fencing_token: int | None) -> int | None:
    if fencing_token is not None:
        return int(fencing_token)
    value = getattr(lease_id, "fencing_token", None)
    return int(value) if value is not None else None


def _require_attachment_reader(
    attachment: FileAttachment,
    reader_user_id: int | None,
    db: Session,
) -> None:
    """Revalidate the reader against the attachment's current, canonical scope."""
    if reader_user_id is None:
        if attachment.project_id is not None:
            raise FileUnavailableError("Project attachment reader identity is unavailable")
        return

    reader = db.get(User, reader_user_id)
    if reader is None:
        raise FileUnavailableError("Attachment reader account is unavailable")

    if attachment.project_id is None:
        if attachment.workspace_id is None:
            if attachment.user_id != reader_user_id:
                raise FileUnavailableError("Private attachment is unavailable for reading")
            return
        membership = (
            db.query(WorkspaceMember.id)
            .filter(
                WorkspaceMember.workspace_id == attachment.workspace_id,
                WorkspaceMember.user_id == reader_user_id,
            )
            .first()
        )
        if membership is None:
            raise FileUnavailableError("Workspace attachment is unavailable for reading")
        return

    if attachment.workspace_id is None:
        raise FileUnavailableError("Project attachment scope is invalid")
    project = (
        db.query(WorkspaceProject)
        .filter(
            WorkspaceProject.id == attachment.project_id,
            WorkspaceProject.workspace_id == attachment.workspace_id,
        )
        .populate_existing()
        .first()
    )
    if project is None or not can_read_project(project, reader, db):
        raise FileUnavailableError("Project attachment is unavailable for reading")


def acquire_file_read_lease(
    file_id: int,
    db: Session,
    lease_seconds: int = 900,
    *,
    reader_user_id: int | None = None,
) -> ReaderLeaseHandle:
    """Acquire a lease at the current per-file fencing epoch under lifecycle locks."""
    lease_id = str(uuid4())
    # Account deletion takes the User row lock before it cascades attachment
    # metadata. The owner lookup is only a hint; revalidate after locking.
    owner_id = (
        db.query(FileAttachment.user_id)
        .filter(FileAttachment.id == file_id)
        .scalar()
    )
    if owner_id is None:
        raise FileUnavailableError("File is unavailable for reading")
    # Lock uploader and reader identities in ascending order before any
    # workspace lock. This serializes admission with either account deletion
    # and preserves the shared User -> Workspace -> FileAttachment order.
    lock_user_ids = {owner_id}
    if reader_user_id is not None:
        lock_user_ids.add(reader_user_id)
    locked_user_ids = {
        user_id
        for (user_id,) in db.query(User.id)
        .filter(User.id.in_(sorted(lock_user_ids)))
        .order_by(User.id.asc())
        .with_for_update()
        .all()
    }
    if owner_id not in locked_user_ids or (
        reader_user_id is not None and reader_user_id not in locked_user_ids
    ):
        raise FileUnavailableError("File is unavailable for reading")

    # Discover the workspace only after the user locks, then serialize the
    # authorization decision with project/workspace membership mutations.
    scope = (
        db.query(FileAttachment.workspace_id, FileAttachment.project_id)
        .filter(FileAttachment.id == file_id, FileAttachment.user_id == owner_id)
        .first()
    )
    if scope is None:
        raise FileUnavailableError("File is unavailable for reading")
    workspace_id, project_id = scope
    if workspace_id is not None and reader_user_id is None:
        raise FileUnavailableError("Shared attachment reader identity is unavailable")
    if project_id is not None and workspace_id is None:
        raise FileUnavailableError("Project attachment scope is invalid")
    if workspace_id is not None and reader_user_id is not None:
        lock_workspaces_for_update(db, [workspace_id])
        db.expire_all()

    attachment = (
        db.query(FileAttachment)
        .filter(FileAttachment.id == file_id, FileAttachment.user_id == owner_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if attachment is None or attachment.deletion_status != "available":
        raise FileUnavailableError("File is unavailable for reading")
    _require_attachment_reader(attachment, reader_user_id, db)
    fencing_token = current_file_read_fence_generation(db, file_id)
    now = datetime.now(timezone.utc)
    db.add(
        FileAttachmentReadLease(
            id=lease_id,
            file_attachment_id=file_id,
            user_id=attachment.user_id,
            expires_at=now + timedelta(seconds=max(30, min(lease_seconds, 3600))),
            status="active",
            heartbeat_at=now,
            reader_instance_id=_current_reader_instance_id(),
            fencing_token=fencing_token,
        )
    )
    return ReaderLeaseHandle(lease_id, fencing_token)


def current_file_read_fence_generation(db: Session, file_id: int) -> int:
    """Read/create the current file epoch while the attachment row is locked.

    Concurrent readers share an epoch. Only a durable delete-intent transition
    advances it, fencing all heartbeats from the prior epoch.
    """
    counter = (
        db.query(FileReadLeaseFenceCounter)
        .filter(FileReadLeaseFenceCounter.file_attachment_id == file_id)
        .with_for_update()
        .first()
    )
    if counter is None:
        counter = FileReadLeaseFenceCounter(file_attachment_id=file_id, generation=1)
        db.add(counter)
        db.flush()
    return int(counter.generation)


def advance_file_read_fence(db: Session, file_id: int) -> int:
    """Fence every existing reader in the same transaction as deletion intent."""
    counter = (
        db.query(FileReadLeaseFenceCounter)
        .filter(FileReadLeaseFenceCounter.file_attachment_id == file_id)
        .with_for_update()
        .first()
    )
    if counter is None:
        counter = FileReadLeaseFenceCounter(file_attachment_id=file_id, generation=1)
        db.add(counter)
        db.flush()
    else:
        counter.generation += 1
        db.flush()
    return int(counter.generation)


def release_file_read_lease(
    lease_id: str,
    *,
    fencing_token: int | None = None,
    close_evidence: str = "reader_context_closed",
) -> None:
    token = _lease_fencing_token(lease_id, fencing_token)
    if token is None:
        raise ValueError("Reader lease release requires its fencing token")
    if close_evidence not in _VALID_CLOSE_EVIDENCE:
        raise ValueError("Unsupported reader lease close evidence")
    db: Session = SessionLocal()
    try:
        conditions = [
            FileAttachmentReadLease.id == str(lease_id),
            FileAttachmentReadLease.status.in_(("active", "unresolved")),
        ]
        if token is not None:
            conditions.append(FileAttachmentReadLease.fencing_token == token)
        db.execute(
            update(FileAttachmentReadLease)
            .where(*conditions)
            .values(
                status="released",
                closed_at=datetime.now(timezone.utc),
                close_evidence=close_evidence[:64],
                unresolved_at=None,
                unresolved_reason=None,
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def mark_file_read_lease_unresolved(
    lease_id: str,
    *,
    fencing_token: int | None = None,
    reason: str,
) -> None:
    """Retain a reader record when local closure cannot be proven."""
    token = _lease_fencing_token(lease_id, fencing_token)
    if token is None:
        raise ValueError("Reader lease unresolved transition requires its fencing token")
    db: Session = SessionLocal()
    try:
        conditions = [
            FileAttachmentReadLease.id == str(lease_id),
            FileAttachmentReadLease.status == "active",
        ]
        if token is not None:
            conditions.append(FileAttachmentReadLease.fencing_token == token)
        now = datetime.now(timezone.utc)
        db.execute(
            update(FileAttachmentReadLease)
            .where(*conditions)
            .values(
                status="unresolved",
                unresolved_at=now,
                unresolved_reason=reason[:128],
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def record_verified_reader_termination(
    lease_id: str,
    *,
    fencing_token: int,
    attestation_ref: str,
    attested_by: str,
) -> bool:
    """Close an active or unresolved lease only after an external supervisor proves termination.

    This is an internal recovery primitive, not an HTTP endpoint. Callers must
    independently verify the referenced process/container termination evidence
    before invoking it; heartbeat expiry alone is never acceptable evidence.
    """
    reference = attestation_ref.strip()
    operator = attested_by.strip()
    if not reference or len(reference) > 256:
        raise ValueError("A bounded termination attestation reference is required")
    if not operator or len(operator) > 128:
        raise ValueError("A bounded attesting operator identity is required")
    db: Session = SessionLocal()
    now = datetime.now(timezone.utc)
    try:
        result = db.execute(
            update(FileAttachmentReadLease)
            .where(
                FileAttachmentReadLease.id == str(lease_id),
                FileAttachmentReadLease.status.in_(("active", "unresolved")),
                FileAttachmentReadLease.fencing_token == int(fencing_token),
            )
            .values(
                status="released",
                closed_at=now,
                close_evidence="process_termination_attested",
                termination_attestation_ref=reference,
                termination_attested_by=operator,
                termination_attested_at=now,
                unresolved_at=None,
                unresolved_reason=None,
            )
        )
        db.commit()
        return result.rowcount == 1
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def renew_file_read_lease(
    lease_id: str,
    lease_seconds: int = 900,
    *,
    reader_user_id: int | None = None,
    fencing_token: int | None = None,
) -> bool:
    """Renew only the active lease generation after current authorization checks."""
    token = _lease_fencing_token(lease_id, fencing_token)
    if token is None:
        return False
    db: Session = SessionLocal()
    instant = datetime.now(timezone.utc)
    expiry = instant + timedelta(seconds=max(30, min(lease_seconds, 3600)))
    current_file_fence = (
        select(1)
        .where(
            FileReadLeaseFenceCounter.file_attachment_id
            == FileAttachmentReadLease.file_attachment_id,
            FileReadLeaseFenceCounter.generation
            == FileAttachmentReadLease.fencing_token,
        )
        .exists()
    )
    lease_conditions = [
        FileAttachmentReadLease.id == str(lease_id),
        FileAttachmentReadLease.status == "active",
        FileAttachmentReadLease.expires_at > instant,
        current_file_fence,
    ]
    if token is not None:
        lease_conditions.append(FileAttachmentReadLease.fencing_token == token)

    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = '10s'"))

        if reader_user_id is None:
            # Identity-free/system heartbeats are allowed only for non-project
            # attachments; the same lease generation must still be current.
            available_nonproject_attachment = (
                select(1)
                .where(
                    FileAttachment.id == FileAttachmentReadLease.file_attachment_id,
                    FileAttachment.project_id.is_(None),
                    FileAttachment.deletion_status == "available",
                )
                .exists()
            )
            result = db.execute(
                update(FileAttachmentReadLease)
                .where(*lease_conditions, available_nonproject_attachment)
                .values(expires_at=expiry, heartbeat_at=instant)
            )
            db.commit()
            return result.rowcount == 1

        scope_query = (
            db.query(
                FileAttachmentReadLease.file_attachment_id,
                FileAttachment.project_id,
                FileAttachment.workspace_id,
            )
            .join(
                FileAttachment,
                FileAttachment.id == FileAttachmentReadLease.file_attachment_id,
            )
            .filter(*lease_conditions)
        )
        scope = scope_query.first()
        if scope is None:
            db.rollback()
            return False

        file_id, project_id, workspace_id = scope
        if project_id is None:
            # Project deletion/account retention can detach an attachment into
            # private uploader-only scope while an old project reader is still
            # streaming. Do not let that scope transition silently downgrade
            # the lease into an identity-free renewal path.
            if workspace_id is None:
                attachment = (
                    db.query(FileAttachment)
                    .filter(
                        FileAttachment.id == file_id,
                        FileAttachment.project_id.is_(None),
                        FileAttachment.workspace_id.is_(None),
                        FileAttachment.deletion_status == "available",
                    )
                    .populate_existing()
                    .first()
                )
                if attachment is None or attachment.user_id != reader_user_id:
                    db.rollback()
                    return False

            # Workspace-only attachments retain their separate established
            # policy; private attachments are strictly uploader-only.
            result = db.execute(
                update(FileAttachmentReadLease)
                .where(*lease_conditions)
                .values(expires_at=expiry, heartbeat_at=instant)
            )
            db.commit()
            return result.rowcount == 1

        if workspace_id is None:
            db.rollback()
            return False

        lock_workspaces_for_update(db, [workspace_id])
        db.expire_all()
        lease = (
            db.query(FileAttachmentReadLease)
            .filter(*lease_conditions)
            .populate_existing()
            .first()
        )
        attachment = (
            db.query(FileAttachment)
            .filter(
                FileAttachment.id == file_id,
                FileAttachment.project_id == project_id,
                FileAttachment.workspace_id == workspace_id,
                FileAttachment.deletion_status == "available",
            )
            .populate_existing()
            .first()
        )
        if lease is None or attachment is None:
            db.rollback()
            return False
        _require_attachment_reader(attachment, reader_user_id, db)
        result = db.execute(
            update(FileAttachmentReadLease)
            .where(*lease_conditions)
            .values(expires_at=expiry, heartbeat_at=instant)
        )
        db.commit()
        return result.rowcount == 1
    except FileUnavailableError:
        db.rollback()
        return False
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()



def stream_file_with_lease(
    body,
    lease_id: str,
    heartbeat_interval: float = 30.0,
    *,
    reader_user_id: int | None = None,
) -> Iterator[bytes]:
    """Keep a lease alive independently of storage reads and client backpressure."""
    stopped = Event()
    lease_lost = Event()
    close_failed = Event()
    # Capture the generation once while the opaque ReaderLeaseHandle is intact.
    # All heartbeat, release, and unresolved transitions must target this exact
    # generation even if the handle crosses iterator/thread boundaries.
    fencing_token = _lease_fencing_token(lease_id, None)
    if fencing_token is None:
        raise ValueError("File stream requires a fenced reader lease handle")

    def heartbeat() -> None:
        while not stopped.wait(heartbeat_interval):
            try:
                renew_kwargs = {"fencing_token": fencing_token}
                if reader_user_id is not None:
                    renew_kwargs["reader_user_id"] = reader_user_id
                renewed = renew_file_read_lease(lease_id, **renew_kwargs)
                if not renewed:
                    lease_lost.set()
                    close = getattr(body, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            close_failed.set()
                    return
            except Exception:
                # Fail closed: stop the underlying stream rather than let cleanup
                # proceed on an expired lease while a reader may still be active.
                lease_lost.set()
                close = getattr(body, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        close_failed.set()
                return

    worker = Thread(target=heartbeat, name="file-read-lease-heartbeat", daemon=True)
    worker.start()
    try:
        for chunk in body:
            if lease_lost.is_set():
                raise RuntimeError("File read lease could not be renewed")
            yield chunk
        if lease_lost.is_set():
            raise RuntimeError("File read lease could not be renewed")
    finally:
        stopped.set()
        close = getattr(body, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                close_failed.set()
        worker.join(timeout=2.0)
        # A stopped heartbeat worker is not enough: the underlying reader
        # must also confirm successful closure before its lease is released.
        # Any close failure leaves a durable unresolved lease for fail-closed
        # cleanup; expiry alone is never evidence that the reader terminated.
        if not worker.is_alive() and not close_failed.is_set():
            release_file_read_lease(
                lease_id,
                fencing_token=fencing_token,
                close_evidence="stream_body_close_confirmed",
            )
        elif worker.is_alive() or close_failed.is_set():
            mark_file_read_lease_unresolved(
                lease_id,
                fencing_token=fencing_token,
                reason=(
                    "stream_body_close_failed"
                    if close_failed.is_set()
                    else "heartbeat_worker_did_not_stop"
                ),
            )


@contextmanager
def leased_materialize_file(
    attachment: FileAttachment,
    db: Session,
    fallback_path: Path,
    *,
    reader_user_id: int | None = None,
) -> Iterator[Path]:
    """Protect storage reads until the attachment has been materialized and consumed."""
    from app.services.storage_profiles import (
        StorageBindingUnavailableError,
        capture_active_storage_binding,
    )

    try:
        active_profile_id, binding = capture_active_storage_binding()
        if active_profile_id != attachment.storage_profile_id:
            raise StorageBindingUnavailableError(
                "Attachment storage provenance does not match the captured backend"
            )
    except StorageBindingUnavailableError as exc:
        raise FileUnavailableError(
            "Attachment storage provenance is unresolved on this worker"
        ) from exc
    lease_id = acquire_file_read_lease(
        attachment.id, db, reader_user_id=reader_user_id
    )
    completed = False
    try:
        # Persist the lease before any potentially slow object-storage operation.
        commit_and_release_connection(db)
        from app.services.storage import materialize_file

        # Rebuild the legacy local fallback from the captured root, never
        # from a mutable process-wide UPLOAD_DIR read after profile validation.
        bound_fallback_path = fallback_path
        if binding.get("root_path") and getattr(attachment, "user_id", None) is not None:
            stored_filename = getattr(attachment, "stored_filename", None)
            if stored_filename:
                bound_fallback_path = (
                    Path(binding["root_path"])
                    / str(attachment.user_id)
                    / stored_filename
                )

        with materialize_file(
            attachment.object_key,
            bound_fallback_path,
            binding=binding,
        ) as path:
            yield path
        # Reaching this point proves both consumer exit and successful
        # materialization context cleanup. On any exception, retain the lease.
        completed = True
    finally:
        if completed:
            release_file_read_lease(
                lease_id,
                close_evidence="materialization_context_closed",
            )
        else:
            mark_file_read_lease_unresolved(
                lease_id,
                reason="materialization_or_consumer_exit_unconfirmed",
            )


def _has_unresolved_reader_leases(
    db: Session,
    *,
    file_id: int | None = None,
    user_id: int | None = None,
    now: datetime | None = None,
) -> bool:
    instant = now or datetime.now(timezone.utc)
    filters = [FileAttachmentReadLease.status == "active"]
    if file_id is not None:
        filters.append(FileAttachmentReadLease.file_attachment_id == file_id)
    if user_id is not None:
        filters.append(FileAttachmentReadLease.user_id == user_id)
    # Expiry changes the record to unresolved; it never deletes the evidence
    # and never makes the resource eligible for destructive cleanup.
    db.execute(
        update(FileAttachmentReadLease)
        .where(*filters, FileAttachmentReadLease.expires_at <= instant)
        .values(
            status="unresolved",
            unresolved_at=instant,
            unresolved_reason="heartbeat_expired_without_termination_attestation",
        )
    )
    db.commit()
    query = select(FileAttachmentReadLease.id).where(
        FileAttachmentReadLease.status.in_(("active", "unresolved"))
    )
    if file_id is not None:
        query = query.where(FileAttachmentReadLease.file_attachment_id == file_id)
    if user_id is not None:
        query = query.where(FileAttachmentReadLease.user_id == user_id)
    return db.execute(query.limit(1)).first() is not None


def has_active_file_read_leases(file_id: int, now: datetime | None = None) -> bool:
    """Return whether a file has any active or unresolved reader evidence."""
    db: Session = SessionLocal()
    try:
        return _has_unresolved_reader_leases(db, file_id=file_id, now=now)
    finally:
        db.close()


def has_active_user_read_leases(user_id: int, now: datetime | None = None) -> bool:
    """Return whether a user has any active or unresolved reader evidence."""
    db: Session = SessionLocal()
    try:
        return _has_unresolved_reader_leases(db, user_id=user_id, now=now)
    finally:
        db.close()
