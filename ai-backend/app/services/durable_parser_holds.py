"""Fail-closed durable parser-hold state transitions; no runtime integration."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.durable_parser_hold import DurableParserHold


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
    file_attachment_id: int
    owner_id: int
    object_key_sha256: str
    upload_lease_id: str
    upload_lease_generation: int
    hold_generation: int
    parser_invocation_id: str
    job_id: str
    claim_token_hash: str
    job_claim_generation: int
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


def create_durable_parser_hold(
    db: Session,
    *,
    file_attachment_id: int,
    owner_id: int,
    object_key: str,
    upload_lease_id: str,
    upload_lease_generation: int,
    hold_generation: int,
    parser_invocation_id: str,
    job_id: str,
    claim_token: str,
    job_claim_generation: int,
    host_id: str,
    boot_id: str,
    cgroup_id: str,
    nonce: str,
) -> DurableParserHold:
    """Insert preparing hold in caller transaction; caller commits before any source I/O."""
    if min(file_attachment_id, owner_id, upload_lease_generation, hold_generation, job_claim_generation) <= 0:
        raise ValueError("attachment, owner, and all generation values must be positive")
    hold = DurableParserHold(
        id=str(uuid4()),
        file_attachment_id=file_attachment_id,
        owner_id=owner_id,
        object_key_sha256=sha256(_required(object_key, "object_key", 4096).encode()).hexdigest(),
        upload_lease_id=_required(upload_lease_id, "upload_lease_id", 36),
        upload_lease_generation=upload_lease_generation,
        hold_generation=hold_generation,
        parser_invocation_id=_required(parser_invocation_id, "parser_invocation_id", 36),
        job_id=_required(job_id, "job_id", 36),
        claim_token_hash=sha256(_required(claim_token, "claim_token", 512).encode()).hexdigest(),
        job_claim_generation=job_claim_generation,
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
        upload_lease_id=hold.upload_lease_id,
        upload_lease_generation=hold.upload_lease_generation,
        hold_generation=hold.hold_generation,
        parser_invocation_id=hold.parser_invocation_id,
        job_id=hold.job_id,
        claim_token_hash=hold.claim_token_hash,
        job_claim_generation=hold.job_claim_generation,
        host_id=hold.host_id,
        boot_id=hold.boot_id,
        cgroup_id=hold.cgroup_id,
        nonce=hold.nonce,
    )


def activate_durable_parser_hold(db: Session, *, hold_id: str, expected_version: int, evidence: PlacementEvidence) -> int:
    hold = db.query(DurableParserHold).filter(DurableParserHold.id == hold_id).with_for_update().populate_existing().first()
    if hold is None or evidence.identity != hold_identity(hold):
        raise HoldTransitionRejected("placement evidence does not match the complete hold identity")
    if not evidence.evidence_id or not _verify_placement_evidence(evidence):
        raise HoldTransitionRejected("placement evidence verification failed")
    identity = evidence.identity
    result = db.execute(
        update(DurableParserHold)
        .where(
            DurableParserHold.id == hold_id,
            DurableParserHold.file_attachment_id == identity.file_attachment_id,
            DurableParserHold.owner_id == identity.owner_id,
            DurableParserHold.object_key_sha256 == identity.object_key_sha256,
            DurableParserHold.upload_lease_id == identity.upload_lease_id,
            DurableParserHold.upload_lease_generation == identity.upload_lease_generation,
            DurableParserHold.hold_generation == identity.hold_generation,
            DurableParserHold.parser_invocation_id == identity.parser_invocation_id,
            DurableParserHold.job_id == identity.job_id,
            DurableParserHold.claim_token_hash == identity.claim_token_hash,
            DurableParserHold.job_claim_generation == identity.job_claim_generation,
            DurableParserHold.host_id == identity.host_id,
            DurableParserHold.boot_id == identity.boot_id,
            DurableParserHold.cgroup_id == identity.cgroup_id,
            DurableParserHold.nonce == identity.nonce,
            DurableParserHold.state == "preparing",
            DurableParserHold.version == expected_version,
            DurableParserHold.source_retained.is_(True),
        )
        .values(state="active", version=DurableParserHold.version + 1)
    )
    if result.rowcount != 1:
        raise HoldTransitionRejected("activation compare-and-swap rejected")
    return expected_version + 1


def mark_durable_parser_hold_unresolved(db: Session, *, hold_id: str, expected_version: int) -> int:
    result = db.execute(
        update(DurableParserHold)
        .where(
            DurableParserHold.id == hold_id,
            DurableParserHold.state.in_(("preparing", "active")),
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
    db: Session,
    *,
    hold_id: str,
    expected_file_attachment_id: int,
    expected_owner_id: int,
    expected_object_key_sha256: str,
    expected_upload_lease_id: str,
    expected_upload_lease_generation: int,
    expected_hold_generation: int,
    expected_parser_invocation_id: str,
    expected_job_claim_generation: int,
) -> bool:
    """Lock and match full source/claim/invocation identity through source-open."""
    hold = db.query(DurableParserHold).filter(DurableParserHold.id == hold_id).with_for_update().populate_existing().first()
    if (
        hold is None or hold.state != "active" or not hold.source_retained
        or hold.file_attachment_id != expected_file_attachment_id
        or hold.owner_id != expected_owner_id
        or hold.object_key_sha256 != expected_object_key_sha256
        or hold.upload_lease_id != expected_upload_lease_id
        or hold.upload_lease_generation != expected_upload_lease_generation
        or hold.hold_generation != expected_hold_generation
        or hold.parser_invocation_id != expected_parser_invocation_id
        or hold.job_claim_generation != expected_job_claim_generation
    ):
        raise HoldTransitionRejected("source access requires an active hold for the exact source, lease, and invocation")
    return True


def release_durable_parser_hold(*_args, **_kwargs) -> None:
    raise HoldReleaseDisabled("verified release is disabled; retain source until independent review")
