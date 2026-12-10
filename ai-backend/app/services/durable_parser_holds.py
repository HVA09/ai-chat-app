"""Fail-closed durable parser holds bound to the real UploadLease claim."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Callable, TypeVar
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.durable_parser_hold import DurableParserHold
from app.models.file_attachment import FileAttachment
from app.models.upload_lease import UploadLease
from app.services.project_file_retention import lock_user_for_update
from app.services.upload_leases import finalize_upload_lease

_SourceHandle = TypeVar("_SourceHandle")


class DurableParserHoldError(RuntimeError):
    pass


class HoldVerificationUnavailable(DurableParserHoldError):
    pass


class HoldTransitionRejected(DurableParserHoldError):
    pass


class HoldReleaseDisabled(DurableParserHoldError):
    pass


@dataclass(frozen=True)
class HoldIdentity:
    hold_id: str
    file_attachment_id: int | None
    owner_id: int
    object_key_sha256: str
    upload_lease_id: str
    upload_lease_generation: int
    hold_generation: int
    parser_invocation_id: str
    claim_token_hash: str
    host_id: str
    boot_id: str
    cgroup_id: str
    nonce: str


@dataclass(frozen=True)
class PlacementEvidence:
    identity: HoldIdentity
    evidence_id: str


def _verify_placement_evidence(_evidence: PlacementEvidence) -> bool:
    raise HoldVerificationUnavailable("trusted guardian evidence verifier is not implemented")


def _required(value: str, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{field} must be a non-empty string of at most {maximum} characters")
    return value


def _lock_current_lease(db: Session, *, lease_id: str, generation: int, owner_token: str) -> UploadLease:
    # Lock order is mandatory: User row first, then the current UploadLease row.
    candidate = db.query(UploadLease.user_id).filter(UploadLease.id == lease_id).first()
    if candidate is None or candidate[0] is None:
        raise HoldTransitionRejected("upload lease is missing or has no live owner")
    owner_id = candidate[0]
    if not lock_user_for_update(db, owner_id):
        raise HoldTransitionRejected("upload lease owner no longer exists")
    lease = (
        db.query(UploadLease)
        .filter(UploadLease.id == lease_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    expected_hash = sha256(_required(owner_token, "owner_token", 512).encode()).hexdigest()
    if (
        lease is None or lease.user_id != owner_id or lease.status != "processing"
        or lease.generation != generation or lease.owner_token_hash != expected_hash
    ):
        raise HoldTransitionRejected("upload lease is not the caller's current processing claim")
    return lease


def _lock_lease_for_hold_identity(db: Session, identity: HoldIdentity) -> UploadLease:
    """Revalidate the same live lease claim before accepting placement evidence."""
    candidate = db.query(UploadLease.user_id).filter(
        UploadLease.id == identity.upload_lease_id
    ).first()
    if candidate is None or candidate[0] is None:
        raise HoldTransitionRejected("upload lease is missing or has no live owner")
    owner_id = candidate[0]
    if owner_id != identity.owner_id or not lock_user_for_update(db, owner_id):
        raise HoldTransitionRejected("upload lease owner changed or no longer exists")
    lease = (
        db.query(UploadLease)
        .filter(UploadLease.id == identity.upload_lease_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if (
        lease is None or lease.user_id != identity.owner_id
        or lease.status != "processing"
        or lease.generation != identity.upload_lease_generation
        or lease.owner_token_hash != identity.claim_token_hash
        or sha256(lease.object_key.encode()).hexdigest() != identity.object_key_sha256
    ):
        raise HoldTransitionRejected("placement evidence is not bound to the current live upload claim")
    return lease


def create_durable_parser_hold(
    db: Session, *, upload_lease_id: str, upload_lease_generation: int,
    owner_token: str, hold_generation: int, parser_invocation_id: str,
    host_id: str, boot_id: str, cgroup_id: str, nonce: str,
) -> DurableParserHold:
    """Insert a preparing hold from the authoritative processing lease in caller transaction."""
    if upload_lease_generation <= 0 or hold_generation <= 0:
        raise ValueError("lease and hold generations must be positive")
    lease = _lock_current_lease(
        db, lease_id=_required(upload_lease_id, "upload_lease_id", 36),
        generation=upload_lease_generation, owner_token=owner_token,
    )
    hold = DurableParserHold(
        id=str(uuid4()), file_attachment_id=None, owner_id=lease.user_id,
        object_key_sha256=sha256(lease.object_key.encode()).hexdigest(),
        upload_lease_id=lease.id, upload_lease_generation=lease.generation,
        hold_generation=hold_generation,
        parser_invocation_id=_required(parser_invocation_id, "parser_invocation_id", 36),
        claim_token_hash=sha256(owner_token.encode()).hexdigest(),
        host_id=_required(host_id, "host_id", 128),
        boot_id=_required(boot_id, "boot_id", 128),
        cgroup_id=_required(cgroup_id, "cgroup_id", 512),
        nonce=_required(nonce, "nonce", 128),
        state="preparing", version=0, source_retained=True,
    )
    db.add(hold)
    db.flush()
    return hold


def hold_identity(hold: DurableParserHold) -> HoldIdentity:
    return HoldIdentity(
        hold_id=hold.id, file_attachment_id=hold.file_attachment_id,
        owner_id=hold.owner_id, object_key_sha256=hold.object_key_sha256,
        upload_lease_id=hold.upload_lease_id,
        upload_lease_generation=hold.upload_lease_generation,
        hold_generation=hold.hold_generation,
        parser_invocation_id=hold.parser_invocation_id,
        claim_token_hash=hold.claim_token_hash, host_id=hold.host_id,
        boot_id=hold.boot_id, cgroup_id=hold.cgroup_id, nonce=hold.nonce,
    )


def activate_durable_parser_hold(db: Session, *, hold_id: str, expected_version: int, evidence: PlacementEvidence) -> int:
    # Preserve the global lock order: User -> UploadLease -> DurableParserHold.
    candidate = db.query(DurableParserHold).filter(DurableParserHold.id == hold_id).first()
    if candidate is None or evidence.identity.hold_id != hold_id:
        raise HoldTransitionRejected("hold not found or evidence identity mismatch")
    _lock_lease_for_hold_identity(db, evidence.identity)
    hold = (
        db.query(DurableParserHold).filter(DurableParserHold.id == hold_id)
        .with_for_update().populate_existing().first()
    )
    if hold is None or evidence.identity != hold_identity(hold):
        raise HoldTransitionRejected("placement evidence does not match the complete hold identity")
    if hold.state != "preparing" or hold.version != expected_version or not hold.source_retained:
        raise HoldTransitionRejected("only the current retained preparing hold can be activated")
    if not evidence.evidence_id or not _verify_placement_evidence(evidence):
        raise HoldTransitionRejected("placement evidence verification failed")
    result = db.execute(
        update(DurableParserHold)
        .where(
            DurableParserHold.id == hold_id,
            DurableParserHold.owner_id == evidence.identity.owner_id,
            DurableParserHold.object_key_sha256 == evidence.identity.object_key_sha256,
            DurableParserHold.upload_lease_id == evidence.identity.upload_lease_id,
            DurableParserHold.upload_lease_generation == evidence.identity.upload_lease_generation,
            DurableParserHold.hold_generation == evidence.identity.hold_generation,
            DurableParserHold.parser_invocation_id == evidence.identity.parser_invocation_id,
            DurableParserHold.claim_token_hash == evidence.identity.claim_token_hash,
            DurableParserHold.host_id == evidence.identity.host_id,
            DurableParserHold.boot_id == evidence.identity.boot_id,
            DurableParserHold.cgroup_id == evidence.identity.cgroup_id,
            DurableParserHold.nonce == evidence.identity.nonce,
            DurableParserHold.state == "preparing",
            DurableParserHold.version == expected_version,
            DurableParserHold.source_retained.is_(True),
        )
        .values(state="active", version=DurableParserHold.version + 1)
    )
    if result.rowcount != 1:
        raise HoldTransitionRejected("activation compare-and-swap rejected")
    return expected_version + 1


def finalize_durable_parser_hold(
    db: Session, *, hold_id: str, owner_token: str, attachment_id: int,
) -> None:
    """Bind the output once and commit the same authoritative lease in caller transaction."""
    hold_candidate = db.query(DurableParserHold).filter(DurableParserHold.id == hold_id).first()
    if hold_candidate is None:
        raise HoldTransitionRejected("hold not found")
    lease = _lock_current_lease(
        db, lease_id=hold_candidate.upload_lease_id,
        generation=hold_candidate.upload_lease_generation, owner_token=owner_token,
    )
    hold = (
        db.query(DurableParserHold).filter(DurableParserHold.id == hold_id)
        .with_for_update().populate_existing().first()
    )
    expected_token_hash = sha256(_required(owner_token, "owner_token", 512).encode()).hexdigest()
    if (
        hold is None or hold.state != "active" or hold.file_attachment_id is not None
        or hold.upload_lease_id != lease.id
        or hold.upload_lease_generation != lease.generation
        or hold.owner_id != lease.user_id
        or hold.object_key_sha256 != sha256(lease.object_key.encode()).hexdigest()
        or hold.claim_token_hash != expected_token_hash
        or not hold.source_retained
    ):
        raise HoldTransitionRejected("attachment binding requires the active hold to match the complete live lease identity")
    # Lock the attachment after User -> UploadLease -> DurableParserHold.
    # A deletion-pending attachment must never be bound to a retained parser hold.
    attachment = (
        db.query(FileAttachment).filter(FileAttachment.id == attachment_id)
        .with_for_update().populate_existing().first()
    )
    if (
        attachment is None or attachment.user_id != lease.user_id
        or attachment.deletion_status != "available"
        or attachment.object_key != lease.object_key
        or sha256(attachment.object_key.encode()).hexdigest() != hold.object_key_sha256
    ):
        raise HoldTransitionRejected("final attachment owner, deletion state, or object key does not match the lease")
    if not finalize_upload_lease(
        db, lease_id=lease.id, generation=lease.generation,
        owner_token=owner_token, attachment_id=attachment.id,
    ):
        raise HoldTransitionRejected("authoritative upload lease finalization rejected")
    hold.file_attachment_id = attachment.id
    db.flush()


def mark_durable_parser_hold_unresolved(db: Session, *, hold_id: str, expected_version: int) -> int:
    # Serialize against activation/finalization before evaluating the expected version.
    # A direct UPDATE with version=expected_version can miss an in-flight transition:
    # PostgreSQL may evaluate the predicate against the older visible tuple and return
    # rowcount=0 without waiting for the concurrent row update to commit.
    hold = (
        db.query(DurableParserHold)
        .filter(DurableParserHold.id == hold_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if (
        hold is None
        or hold.state not in ("preparing", "active")
        or hold.version != expected_version
        or not hold.source_retained
    ):
        raise HoldTransitionRejected("unresolved compare-and-swap rejected")
    result = db.execute(
        update(DurableParserHold)
        .where(
            DurableParserHold.id == hold_id,
            DurableParserHold.state == hold.state,
            DurableParserHold.version == expected_version,
            DurableParserHold.source_retained.is_(True),
        )
        .values(state="unresolved", version=DurableParserHold.version + 1, source_retained=True)
        .execution_options(synchronize_session="fetch")
    )
    if result.rowcount != 1:
        raise HoldTransitionRejected("unresolved compare-and-swap rejected")
    return expected_version + 1


def authorize_parser_source_access(
    db: Session, *, hold_id: str, owner_token: str,
    expected_hold_generation: int, expected_parser_invocation_id: str,
) -> bool:
    """Authorize source access under row locks; caller must keep this Session transaction open through open()."""
    candidate = db.query(DurableParserHold).filter(DurableParserHold.id == hold_id).first()
    if candidate is None:
        raise HoldTransitionRejected("hold not found")
    lease = _lock_current_lease(
        db, lease_id=candidate.upload_lease_id,
        generation=candidate.upload_lease_generation, owner_token=owner_token,
    )
    hold = (
        db.query(DurableParserHold).filter(DurableParserHold.id == hold_id)
        .with_for_update().populate_existing().first()
    )
    if (
        hold is None or hold.state != "active" or not hold.source_retained
        or hold.upload_lease_id != lease.id
        or hold.upload_lease_generation != lease.generation
        or hold.owner_id != lease.user_id
        or hold.object_key_sha256 != sha256(lease.object_key.encode()).hexdigest()
        or hold.claim_token_hash != sha256(owner_token.encode()).hexdigest()
        or hold.hold_generation != expected_hold_generation
        or hold.parser_invocation_id != expected_parser_invocation_id
    ):
        raise HoldTransitionRejected("source access requires the active hold for the current lease claim")
    return True


def open_parser_source_with_hold(
    db: Session, *, hold_id: str, owner_token: str,
    expected_hold_generation: int, expected_parser_invocation_id: str,
    source_opener: Callable[[], _SourceHandle],
) -> _SourceHandle:
    """Invoke the real source opener before the lease/hold row-lock transaction ends.

    The caller supplies only the operation that opens the already-selected source;
    it is not a placement verifier. The opened handle is returned only if the same
    SQLAlchemy transaction that acquired the lease/hold locks remains active for
    the entire source-open call. The caller must not commit/rollback that Session
    transaction before this function invokes source_opener.
    """
    authorize_parser_source_access(
        db, hold_id=hold_id, owner_token=owner_token,
        expected_hold_generation=expected_hold_generation,
        expected_parser_invocation_id=expected_parser_invocation_id,
    )
    transaction = db.get_transaction()
    if transaction is None or not transaction.is_active:
        raise HoldTransitionRejected("source open requires the active lease/hold lock transaction")
    opened = source_opener()
    if db.get_transaction() is not transaction or not transaction.is_active:
        close = getattr(opened, "close", None)
        if callable(close):
            close()
        raise HoldTransitionRejected("source-open operation ended the lease/hold lock transaction")
    return opened


def release_durable_parser_hold(*_args, **_kwargs) -> None:
    raise HoldReleaseDisabled("verified release is disabled; retain source until independent review")
