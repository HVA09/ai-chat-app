"""Durable namespace/object deletion fences shared with parser admission.

The caller must commit begin_storage_cleanup() before physical storage I/O. On
ambiguous or failed I/O, leave the guard in 'deleting'; never reset it to active.
Only a confirmed storage deletion may be followed by mark_storage_cleanup_complete().
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.storage_resource_guard import DurableParserHold, StorageResourceGuard
from app.services.durable_parser_holds import _lock_or_create_guard


_BLOCKING_HOLD_STATES = ("preparing", "active", "unresolved")


class ActiveDurableParserHoldError(RuntimeError):
    """Physical deletion is blocked by a durable parser source-use hold."""


class ResourceCleanupInProgressError(RuntimeError):
    """Another cleanup generation already owns this persistent resource fence."""


class StaleResourceCleanupFenceError(RuntimeError):
    """A stale cleanup owner cannot finalize a newer resource generation."""


@dataclass(frozen=True)
class ResourceCleanupFence:
    guard_id: str
    scope: str
    generation: int
    transition_token: str | None
    already_deleted: bool = False


def _has_blocking_holds(
    db: Session,
    *,
    storage_profile_id: str,
    namespace_key: str,
    object_guard_id: str | None,
) -> bool:
    statement = select(DurableParserHold.id).join(
        StorageResourceGuard,
        StorageResourceGuard.id == DurableParserHold.storage_resource_guard_id,
    ).where(
        StorageResourceGuard.storage_profile_id == storage_profile_id,
        StorageResourceGuard.identity_version == 1,
        StorageResourceGuard.namespace_key == namespace_key,
        StorageResourceGuard.scope == "object",
        DurableParserHold.state.in_(_BLOCKING_HOLD_STATES),
    )
    if object_guard_id is not None:
        statement = statement.where(StorageResourceGuard.id == object_guard_id)
    return db.execute(statement.limit(1)).first() is not None


def begin_storage_cleanup(
    db: Session,
    *,
    storage_profile_id: str,
    namespace_key: str,
    object_key: str | None = None,
    cleanup_outbox_id: int | None = None,
) -> ResourceCleanupFence:
    """Lock namespace then object, reject holds, and persist 'deleting'.

    A prefix cleanup fences the namespace and checks every object hold in it.
    A single-object cleanup fences only that object after taking the namespace
    lock. Repeated delivery of the same outbox row reuses its existing fence;
    a different cleanup row cannot silently take over an in-progress deletion.
    """
    scope = "namespace" if object_key is None else "object"
    namespace_guard = _lock_or_create_guard(
        db,
        storage_profile_id=storage_profile_id,
        namespace_key=namespace_key,
        scope="namespace",
    )

    if namespace_guard.state == "deleted":
        return ResourceCleanupFence(
            guard_id=namespace_guard.id,
            scope="namespace",
            generation=namespace_guard.generation,
            transition_token=None,
            already_deleted=True,
        )
    if namespace_guard.state == "deleting":
        if cleanup_outbox_id is not None and namespace_guard.cleanup_outbox_id == cleanup_outbox_id:
            return ResourceCleanupFence(
                guard_id=namespace_guard.id,
                scope="namespace",
                generation=namespace_guard.generation,
                transition_token=namespace_guard.transition_token,
            )
        raise ResourceCleanupInProgressError("Namespace cleanup is already in progress")

    target_guard = namespace_guard
    if object_key is not None:
        target_guard = _lock_or_create_guard(
            db,
            storage_profile_id=storage_profile_id,
            namespace_key=namespace_key,
            scope="object",
            object_key=object_key,
        )
        if target_guard.state == "deleted":
            return ResourceCleanupFence(
                guard_id=target_guard.id,
                scope="object",
                generation=target_guard.generation,
                transition_token=None,
                already_deleted=True,
            )
        if target_guard.state == "deleting":
            if cleanup_outbox_id is not None and target_guard.cleanup_outbox_id == cleanup_outbox_id:
                return ResourceCleanupFence(
                    guard_id=target_guard.id,
                    scope="object",
                    generation=target_guard.generation,
                    transition_token=target_guard.transition_token,
                )
            raise ResourceCleanupInProgressError("Object cleanup is already in progress")

    if scope == "namespace":
        object_cleanup_in_progress = db.execute(
            select(StorageResourceGuard.id)
            .where(
                StorageResourceGuard.storage_profile_id == storage_profile_id,
                StorageResourceGuard.identity_version == 1,
                StorageResourceGuard.namespace_key == namespace_key,
                StorageResourceGuard.scope == "object",
                StorageResourceGuard.state == "deleting",
            )
            .limit(1)
        ).first()
        if object_cleanup_in_progress is not None:
            raise ResourceCleanupInProgressError(
                "An object cleanup is already in progress in this namespace"
            )

    if _has_blocking_holds(
        db,
        storage_profile_id=storage_profile_id,
        namespace_key=namespace_key,
        object_guard_id=target_guard.id if scope == "object" else None,
    ):
        raise ActiveDurableParserHoldError(
            "Storage cleanup blocked while a durable parser hold is unresolved"
        )

    target_guard.state = "deleting"
    target_guard.generation += 1
    target_guard.transition_token = str(uuid4())
    target_guard.cleanup_outbox_id = cleanup_outbox_id
    db.flush()
    return ResourceCleanupFence(
        guard_id=target_guard.id,
        scope=scope,
        generation=target_guard.generation,
        transition_token=target_guard.transition_token,
    )


def mark_storage_cleanup_complete(
    db: Session,
    fence: ResourceCleanupFence,
) -> None:
    """Mark deletion complete only for the exact persisted generation/token."""
    if fence.already_deleted:
        return
    guard = db.execute(
        select(StorageResourceGuard)
        .where(StorageResourceGuard.id == fence.guard_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if (
        guard is None
        or guard.state != "deleting"
        or guard.generation != fence.generation
        or not fence.transition_token
        or guard.transition_token != fence.transition_token
    ):
        raise StaleResourceCleanupFenceError("Cleanup completion fence is stale")
    guard.state = "deleted"
    guard.transition_token = None
    db.flush()
