"""Fail-closed durable parser-hold state transitions.

This module is not wired to upload routes, workers, schedulers, or cleanup.
There is intentionally no verified-release implementation.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.durable_parser_hold import DurableParserHold


class DurableParserHoldError(RuntimeError):
    """Base exception for parser-hold lifecycle failures."""


class HoldVerificationUnavailable(DurableParserHoldError):
    """No independently authenticated placement verifier is configured."""


class HoldTransitionRejected(DurableParserHoldError):
    """A hold transition failed its state/version/identity compare-and-swap."""


class HoldReleaseDisabled(DurableParserHoldError):
    """Release remains disabled until a production-grade verifier is reviewed."""


@dataclass(frozen=True)
class HoldIdentity:
    hold_id: str
    file_attachment_id: int
    owner_id: int
    object_key_sha256: str
    job_id: str
    claim_token_hash: str
    generation: int
    host_id: str
    boot_id: str
    cgroup_id: str
    nonce: str


@dataclass(frozen=True)
class PlacementEvidence:
    """Opaque evidence envelope; validation must be supplied by an independent verifier."""

    identity: HoldIdentity
    evidence_id: str


def _verify_placement_evidence(_evidence: PlacementEvidence) -> bool:
    """No trusted guardian verifier is implemented; activation stays disabled."""
    raise HoldVerificationUnavailable("trusted guardian evidence verifier is not implemented")


def _required(value: str, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{field} must be a non-empty string of at most {maximum} characters")
    return value


def create_durable_parser_hold(
    db: Session,
    *,
    file_attachment_id: int,
    owner_id: int,
    object_key: str,
    job_id: str,
    claim_token: str,
    generation: int,
    host_id: str,
    boot_id: str,
    cgroup_id: str,
    nonce: str,
) -> DurableParserHold:
    """Insert a preparing hold in the caller's transaction; caller must commit it before I/O."""
    if file_attachment_id <= 0 or owner_id <= 0 or generation <= 0:
        raise ValueError("attachment, owner, and generation must be positive")
    hold = DurableParserHold(
        id=str(uuid4()),
        file_attachment_id=file_attachment_id,
        owner_id=owner_id,
        object_key_sha256=sha256(_required(object_key, "object_key", 4096).encode()).hexdigest(),
        job_id=_required(job_id, "job_id", 36),
        claim_token_hash=sha256(_required(claim_token, "claim_token", 512).encode()).hexdigest(),
        generation=generation,
        host_id=_required(host_id, "host_id", 128),
        boot_id=_required(boot_id, "boot_id", 128),
        cgroup_id=_required(cgroup_id, "cgroup_id", 512),
        nonce=_required(nonce, "nonce", 128),
        state="preparing",
        version=0,
        source_retained=True,
    )
    db.add(hold)
    db.flush()
    return hold


def hold_identity(hold: DurableParserHold) -> HoldIdentity:
    return HoldIdentity(
        hold_id=hold.id,
        file_attachment_id=hold.file_attachment_id,
        owner_id=hold.owner_id,
        object_key_sha256=hold.object_key_sha256,
        job_id=hold.job_id,
        claim_token_hash=hold.claim_token_hash,
        generation=hold.generation,
        host_id=hold.host_id,
        boot_id=hold.boot_id,
        cgroup_id=hold.cgroup_id,
        nonce=hold.nonce,
    )


def activate_durable_parser_hold(
    db: Session,
    *,
    hold_id: str,
    expected_version: int,
    evidence: PlacementEvidence,
) -> int:
    """Activate only after the service's trusted verifier authenticates placement evidence."""
    hold = (
        db.query(DurableParserHold)
        .filter(DurableParserHold.id == hold_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if hold is None or evidence.identity != hold_identity(hold):
        raise HoldTransitionRejected("placement evidence does not match the hold identity")
    if not evidence.evidence_id or not _verify_placement_evidence(evidence):
        raise HoldTransitionRejected("placement evidence verification failed")
    result = db.execute(
        update(DurableParserHold)
        .where(
            DurableParserHold.id == hold_id,
            DurableParserHold.file_attachment_id == evidence.identity.file_attachment_id,
            DurableParserHold.owner_id == evidence.identity.owner_id,
            DurableParserHold.object_key_sha256 == evidence.identity.object_key_sha256,
            DurableParserHold.job_id == evidence.identity.job_id,
            DurableParserHold.claim_token_hash == evidence.identity.claim_token_hash,
            DurableParserHold.generation == evidence.identity.generation,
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


def mark_durable_parser_hold_unresolved(
    db: Session, *, hold_id: str, expected_version: int
) -> int:
    """Fail closed: retain source and move preparing/active holds to unresolved."""
    result = db.execute(
        update(DurableParserHold)
        .where(
            DurableParserHold.id == hold_id,
            DurableParserHold.state.in_(("preparing", "active")),
            DurableParserHold.version == expected_version,
            DurableParserHold.source_retained.is_(True),
        )
        .values(
            state="unresolved",
            version=DurableParserHold.version + 1,
            source_retained=True,
        )
        .execution_options(synchronize_session="fetch")
    )
    if result.rowcount != 1:
        raise HoldTransitionRejected("unresolved compare-and-swap rejected")
    return expected_version + 1


def authorize_parser_source_access(
    db: Session,
    *,
    hold_id: str,
    expected_file_attachment_id: int,
    expected_owner_id: int,
    expected_object_key_sha256: str,
) -> bool:
    """Lock and match the exact source identity through source-open.

    Caller must keep this transaction open until the source-open operation completes.
    """
    hold = (
        db.query(DurableParserHold)
        .filter(DurableParserHold.id == hold_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if (
        hold is None
        or hold.state != "active"
        or not hold.source_retained
        or hold.file_attachment_id != expected_file_attachment_id
        or hold.owner_id != expected_owner_id
        or hold.object_key_sha256 != expected_object_key_sha256
    ):
        raise HoldTransitionRejected("source access requires an active hold for the exact source identity")
    return True


def release_durable_parser_hold(*_args, **_kwargs) -> None:
    """There is deliberately no release path until trusted guardian evidence is implemented."""
    raise HoldReleaseDisabled(
        "verified release is disabled; retain source and hold until independent review"
    )
