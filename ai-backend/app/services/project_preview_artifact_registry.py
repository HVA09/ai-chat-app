"""Persistent lifecycle and cleanup helpers for project preview artifacts."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.project_preview_artifact import ProjectPreviewArtifact
from app.models.storage_profile import StorageProfile
from app.services.project_preview_artifacts import PreviewArtifactError, PublishedPreview


ACTIVE = "active"
SUPERSEDED = "superseded"
EXPIRED = "expired"


def _enqueue_preview_cleanup(db: Session, artifacts: list[ProjectPreviewArtifact]) -> int:
    """Record cleanup for artifacts with known storage provenance in the caller transaction."""
    from app.services.storage_cleanup_outbox import enqueue_preview_artifact_cleanup

    queued = 0
    for artifact in artifacts:
        # Legacy rows remain available for explicit reconciliation; never guess
        # which storage backend owns their object keys.
        if not artifact.storage_profile_id:
            continue
        queued += enqueue_preview_artifact_cleanup(db, artifact.project_id, artifact)
    return queued


def register_preview_artifact(
    db: Session,
    project_id: int,
    published: PublishedPreview,
    size_bytes: int,
    file_paths: list[str],
) -> None:
    if not published.storage_profile_id:
        raise PreviewArtifactError(
            "Published preview has no captured storage binding"
        )
    storage_profile = db.get(StorageProfile, published.storage_profile_id)
    if storage_profile is None:
        raise PreviewArtifactError(
            "Captured preview storage binding is not registered"
        )
    existing = (
        db.query(ProjectPreviewArtifact)
        .filter(
            ProjectPreviewArtifact.project_id == project_id,
            ProjectPreviewArtifact.artifact_id == published.artifact_id,
        )
        .first()
    )
    if (
        existing is not None
        and existing.storage_profile_id != published.storage_profile_id
    ):
        raise PreviewArtifactError(
            "Artifact ID is already bound to a different storage profile; "
            "refusing to relabel existing objects"
        )

    superseded = (
        db.query(ProjectPreviewArtifact)
        .filter(
            ProjectPreviewArtifact.project_id == project_id,
            ProjectPreviewArtifact.status == ACTIVE,
            ProjectPreviewArtifact.artifact_id != published.artifact_id,
        )
        .with_for_update()
        .all()
    )
    for artifact in superseded:
        artifact.status = SUPERSEDED

    artifact_root = (
        published.entrypoint.rsplit("/", 1)[0]
        if "/" in published.entrypoint
        else ""
    )
    if existing is None:
        existing = ProjectPreviewArtifact(
            project_id=project_id,
            artifact_id=published.artifact_id,
            storage_profile_id=published.storage_profile_id,
            entrypoint=published.entrypoint,
            artifact_root=artifact_root,
            size_bytes=size_bytes,
            file_count=len(file_paths),
            files_manifest=sorted(file_paths),
            status=ACTIVE,
            expires_at=datetime.fromtimestamp(published.expires_at, tz=timezone.utc),
        )
        db.add(existing)
    else:
        existing.storage_profile_id = published.storage_profile_id
        existing.entrypoint = published.entrypoint
        existing.artifact_root = artifact_root
        existing.size_bytes = size_bytes
        existing.file_count = len(file_paths)
        existing.files_manifest = sorted(file_paths)
        existing.status = ACTIVE
        existing.expires_at = datetime.fromtimestamp(
            published.expires_at,
            tz=timezone.utc,
        )

    queued = _enqueue_preview_cleanup(db, superseded)
    db.commit()
    if queued:
        from app.services.storage_cleanup_outbox import dispatch_storage_cleanup

        dispatch_storage_cleanup()


def expire_preview_artifacts(
    db: Session,
    project_id: int,
    now: datetime | None = None,
) -> None:
    """Mark expired artifacts and atomically enqueue their object cleanup."""
    now = now or datetime.now(timezone.utc)
    expired = (
        db.query(ProjectPreviewArtifact)
        .filter(
            ProjectPreviewArtifact.project_id == project_id,
            ProjectPreviewArtifact.status == ACTIVE,
            ProjectPreviewArtifact.expires_at <= now,
        )
        .with_for_update()
        .all()
    )
    if not expired:
        return

    for artifact in expired:
        artifact.status = EXPIRED
    queued = _enqueue_preview_cleanup(db, expired)
    db.commit()
    if queued:
        from app.services.storage_cleanup_outbox import dispatch_storage_cleanup

        dispatch_storage_cleanup()


def delete_preview_artifact(
    db: Session,
    artifact: ProjectPreviewArtifact,
) -> None:
    if not artifact.storage_profile_id:
        raise PreviewArtifactError(
            "Preview artifact storage provenance is missing; reconcile before deletion"
        )
    from app.services.storage_cleanup_outbox import (
        dispatch_storage_cleanup,
        enqueue_preview_artifact_cleanup,
    )

    enqueue_preview_artifact_cleanup(db, artifact.project_id, artifact)
    db.delete(artifact)
    db.commit()
    dispatch_storage_cleanup()
