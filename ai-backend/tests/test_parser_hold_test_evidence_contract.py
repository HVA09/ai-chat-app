"""Test-only cryptographic contract for synthetic parser placement evidence.

This module is deliberately isolated from production services. It uses an ephemeral
software test key, synthetic identities, and caller-supplied replay state. Passing
these tests does not establish Guardian authenticity, host attestation, cgroup
containment, or production placement verification.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import hmac
import json

import pytest

from app.services.durable_parser_holds import HoldIdentity

TEST_POLICY_VERSION = "parser-placement-test-policy-v1"
_TEST_ONLY_KEY = b"test-only-ephemeral-software-key-not-for-production"


@dataclass(frozen=True)
class TestPlacementEnvelope:
    identity: HoldIdentity
    evidence_id: str
    issued_at: int
    expires_at: int
    policy_version: str
    signature: str


def _canonical_payload(
    identity: HoldIdentity,
    evidence_id: str,
    issued_at: int,
    expires_at: int,
    policy_version: str,
) -> bytes:
    payload = {
        "identity": asdict(identity),
        "evidence_id": evidence_id,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "policy_version": policy_version,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sign_test_evidence(
    identity: HoldIdentity,
    *,
    evidence_id: str = "synthetic-evidence-001",
    issued_at: int = 1_000,
    expires_at: int = 1_300,
    policy_version: str = TEST_POLICY_VERSION,
) -> TestPlacementEnvelope:
    """Create synthetic evidence using a deterministic test-only HMAC key."""
    payload = _canonical_payload(identity, evidence_id, issued_at, expires_at, policy_version)
    signature = hmac.new(_TEST_ONLY_KEY, payload, hashlib.sha256).hexdigest()
    return TestPlacementEnvelope(identity, evidence_id, issued_at, expires_at, policy_version, signature)


def verify_test_evidence(
    envelope: TestPlacementEnvelope,
    *,
    expected_identity: HoldIdentity,
    now: int,
    consumed_evidence_ids: frozenset[str] = frozenset(),
) -> bool:
    """Verify signature, complete identity binding, policy, validity window, and replay."""
    if envelope.identity != expected_identity:
        return False
    if envelope.policy_version != TEST_POLICY_VERSION:
        return False
    if not envelope.evidence_id or envelope.evidence_id in consumed_evidence_ids:
        return False
    if envelope.issued_at < 0 or envelope.expires_at <= envelope.issued_at:
        return False
    if now < envelope.issued_at or now >= envelope.expires_at:
        return False
    payload = _canonical_payload(
        envelope.identity, envelope.evidence_id, envelope.issued_at,
        envelope.expires_at, envelope.policy_version,
    )
    expected_signature = hmac.new(_TEST_ONLY_KEY, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(envelope.signature, expected_signature)


@pytest.fixture
def synthetic_identity() -> HoldIdentity:
    return HoldIdentity(
        hold_id="synthetic-hold-001",
        file_attachment_id=41,
        owner_id=73,
        object_key_sha256=hashlib.sha256(b"synthetic/object/key").hexdigest(),
        upload_lease_id="synthetic-lease-001",
        upload_lease_generation=4,
        hold_generation=2,
        parser_invocation_id="synthetic-parser-invocation-001",
        claim_token_hash=hashlib.sha256(b"synthetic-claim-token").hexdigest(),
        host_id="synthetic-host",
        boot_id="synthetic-boot",
        cgroup_id="/synthetic/parser.slice/job-1",
        nonce="synthetic-nonce-001",
    )


def test_accepts_valid_signed_synthetic_evidence(synthetic_identity):
    envelope = sign_test_evidence(synthetic_identity)
    assert verify_test_evidence(
        envelope, expected_identity=synthetic_identity, now=1_100,
    )


def test_rejects_signature_tampering(synthetic_identity):
    envelope = sign_test_evidence(synthetic_identity)
    tampered = replace(envelope, signature="0" * 64)
    assert not verify_test_evidence(tampered, expected_identity=synthetic_identity, now=1_100)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("hold_id", "other-hold"),
        ("file_attachment_id", 42),
        ("owner_id", 74),
        ("object_key_sha256", hashlib.sha256(b"other-object").hexdigest()),
        ("upload_lease_id", "other-lease"),
        ("upload_lease_generation", 5),
        ("hold_generation", 3),
        ("parser_invocation_id", "other-invocation"),
        ("claim_token_hash", hashlib.sha256(b"other-token").hexdigest()),
        ("host_id", "other-host"),
        ("boot_id", "other-boot"),
        ("cgroup_id", "/other/cgroup"),
        ("nonce", "other-nonce"),
    ],
)
def test_rejects_cross_identity_or_binding_mismatch(synthetic_identity, field, replacement):
    envelope = sign_test_evidence(synthetic_identity)
    mismatched = replace(synthetic_identity, **{field: replacement})
    assert not verify_test_evidence(envelope, expected_identity=mismatched, now=1_100)


@pytest.mark.parametrize(
    ("issued_at", "expires_at", "now"),
    [
        (1_000, 1_300, 999),
        (1_000, 1_300, 1_300),
        (1_000, 1_000, 1_000),
        (-1, 1_300, 1_100),
    ],
)
def test_rejects_expired_future_or_invalid_time_window(synthetic_identity, issued_at, expires_at, now):
    envelope = sign_test_evidence(
        synthetic_identity, issued_at=issued_at, expires_at=expires_at,
    )
    assert not verify_test_evidence(envelope, expected_identity=synthetic_identity, now=now)


def test_rejects_replayed_evidence_id(synthetic_identity):
    envelope = sign_test_evidence(synthetic_identity, evidence_id="already-consumed")
    assert not verify_test_evidence(
        envelope, expected_identity=synthetic_identity, now=1_100,
        consumed_evidence_ids=frozenset({"already-consumed"}),
    )


def test_rejects_unknown_policy_version(synthetic_identity):
    envelope = sign_test_evidence(synthetic_identity, policy_version="unrecognized-policy")
    assert not verify_test_evidence(envelope, expected_identity=synthetic_identity, now=1_100)


def test_evidence_signature_binds_policy_and_validity_fields(synthetic_identity):
    envelope = sign_test_evidence(synthetic_identity)
    assert not verify_test_evidence(
        replace(envelope, expires_at=envelope.expires_at + 1),
        expected_identity=synthetic_identity, now=1_100,
    )
    assert not verify_test_evidence(
        replace(envelope, policy_version="parser-placement-test-policy-v2"),
        expected_identity=synthetic_identity, now=1_100,
    )
