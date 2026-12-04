"""Fail-closed durable parser-hold identity and transition tests; no runtime integration."""
from dataclasses import replace
from hashlib import sha256

import pytest
from sqlalchemy.exc import IntegrityError

from app.services.durable_parser_holds import (
    HoldReleaseDisabled,
    HoldTransitionRejected,
    HoldVerificationUnavailable,
    PlacementEvidence,
    activate_durable_parser_hold,
    authorize_parser_source_access,
    create_durable_parser_hold,
    hold_identity,
    mark_durable_parser_hold_unresolved,
    release_durable_parser_hold,
)


def make_hold(db_session, **overrides):
    values = dict(
        file_attachment_id=501,
        owner_id=77,
        object_key="users/77/attachment-501.bin",
        upload_lease_id="lease-501",
        upload_lease_generation=4,
        hold_generation=2,
        parser_invocation_id="parser-invocation-501",
        job_id="job-501",
        claim_token="claim-secret-not-stored",
        job_claim_generation=8,
        host_id="lab-host-a",
        boot_id="boot-a",
        cgroup_id="/delegated/hold-501",
        nonce="nonce-501",
    )
    values.update(overrides)
    return create_durable_parser_hold(db_session, **values)


def source_identity_kwargs(hold):
    return {
        "expected_file_attachment_id": hold.file_attachment_id,
        "expected_owner_id": hold.owner_id,
        "expected_object_key_sha256": hold.object_key_sha256,
        "expected_upload_lease_id": hold.upload_lease_id,
        "expected_upload_lease_generation": hold.upload_lease_generation,
        "expected_hold_generation": hold.hold_generation,
        "expected_parser_invocation_id": hold.parser_invocation_id,
        "expected_job_claim_generation": hold.job_claim_generation,
    }


def test_create_persists_complete_identity_and_hashes_sensitive_values(db_session):
    hold = make_hold(db_session)
    assert hold.state == "preparing"
    assert hold.version == 0
    assert hold.source_retained is True
    assert hold.upload_lease_id == "lease-501"
    assert hold.upload_lease_generation == 4
    assert hold.hold_generation == 2
    assert hold.parser_invocation_id == "parser-invocation-501"
    assert hold.job_claim_generation == 8
    assert hold.claim_token_hash == sha256(b"claim-secret-not-stored").hexdigest()
    assert hold.object_key_sha256 == sha256(b"users/77/attachment-501.bin").hexdigest()
    assert "claim-secret-not-stored" not in repr(hold)


def test_activation_fails_closed_without_independent_verifier(db_session):
    hold = make_hold(db_session)
    with pytest.raises(HoldVerificationUnavailable):
        activate_durable_parser_hold(
            db_session, hold_id=hold.id, expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "signed-placement-proof"),
        )
    assert hold.state == "preparing"
    assert hold.source_retained is True


def test_activation_rejects_every_identity_domain_mismatch(db_session):
    hold = make_hold(db_session)
    identity = hold_identity(hold)
    mismatches = (
        {"file_attachment_id": identity.file_attachment_id + 1},
        {"owner_id": identity.owner_id + 1},
        {"object_key_sha256": "f" * 64},
        {"upload_lease_id": "other-lease"},
        {"upload_lease_generation": identity.upload_lease_generation + 1},
        {"hold_generation": identity.hold_generation + 1},
        {"parser_invocation_id": "other-parser-invocation"},
        {"job_id": "other-job"},
        {"claim_token_hash": "f" * 64},
        {"job_claim_generation": identity.job_claim_generation + 1},
        {"host_id": "other-host"},
        {"boot_id": "different-boot"},
        {"cgroup_id": "/different/target"},
        {"nonce": "different-nonce"},
    )
    for changed_fields in mismatches:
        with pytest.raises(HoldTransitionRejected):
            activate_durable_parser_hold(
                db_session, hold_id=hold.id, expected_version=0,
                evidence=PlacementEvidence(replace(identity, **changed_fields), "signed-placement-proof"),
            )
    assert hold.state == "preparing"


def test_source_access_requires_exact_source_lease_claim_and_invocation(db_session, monkeypatch):
    hold = make_hold(db_session)
    expected = source_identity_kwargs(hold)
    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(db_session, hold_id=hold.id, **expected)

    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda e: e.evidence_id == "signed-placement-proof")
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "signed-placement-proof"),
    )
    assert authorize_parser_source_access(db_session, hold_id=hold.id, **expected) is True

    mismatch_fields = (
        ("expected_file_attachment_id", hold.file_attachment_id + 1),
        ("expected_owner_id", hold.owner_id + 1),
        ("expected_object_key_sha256", "0" * 64),
        ("expected_upload_lease_id", "stale-lease"),
        ("expected_upload_lease_generation", hold.upload_lease_generation - 1),
        ("expected_hold_generation", hold.hold_generation + 1),
        ("expected_parser_invocation_id", "other-invocation"),
        ("expected_job_claim_generation", hold.job_claim_generation - 1),
    )
    for field, value in mismatch_fields:
        with pytest.raises(HoldTransitionRejected):
            authorize_parser_source_access(db_session, hold_id=hold.id, **{**expected, field: value})

    mark_durable_parser_hold_unresolved(db_session, hold_id=hold.id, expected_version=1)
    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(db_session, hold_id=hold.id, **expected)


def test_unresolved_transition_retains_source_and_is_fail_closed(db_session):
    hold = make_hold(db_session)
    assert mark_durable_parser_hold_unresolved(db_session, hold_id=hold.id, expected_version=0) == 1
    assert hold.state == "unresolved"
    assert hold.source_retained is True


def test_compare_and_swap_rejects_stale_activation_version(db_session, monkeypatch):
    hold = make_hold(db_session)
    evidence = PlacementEvidence(hold_identity(hold), "signed-placement-proof")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(db_session, hold_id=hold.id, expected_version=0, evidence=evidence)
    with pytest.raises(HoldTransitionRejected):
        activate_durable_parser_hold(db_session, hold_id=hold.id, expected_version=0, evidence=evidence)
    assert hold.state == "active"
    assert hold.version == 1


def test_release_is_explicitly_disabled_even_with_caller_supplied_arguments():
    with pytest.raises(HoldReleaseDisabled):
        release_durable_parser_hold(verifier_id="guardian", evidence_id="claimed-proof", cgroup_populated=0)


def test_database_constraint_rejects_unverified_release_state(db_session):
    hold = make_hold(db_session)
    hold.state = "released_verified"
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_duplicate_job_claim_generation_is_rejected(db_session):
    make_hold(db_session)
    with pytest.raises(IntegrityError):
        make_hold(db_session, parser_invocation_id="parser-invocation-502", hold_generation=3)
    db_session.rollback()


def test_duplicate_lease_hold_generation_is_rejected(db_session):
    make_hold(db_session)
    with pytest.raises(IntegrityError):
        make_hold(db_session, job_id="job-502", claim_token="other-claim", job_claim_generation=1,
                   parser_invocation_id="parser-invocation-502")
    db_session.rollback()


def test_duplicate_parser_invocation_is_rejected(db_session):
    make_hold(db_session)
    with pytest.raises(IntegrityError):
        make_hold(db_session, upload_lease_id="lease-502", upload_lease_generation=1,
                   hold_generation=1, job_id="job-502", claim_token="other-claim",
                   job_claim_generation=1)
    db_session.rollback()


def test_generation_values_must_be_positive(db_session):
    with pytest.raises(ValueError):
        make_hold(db_session, upload_lease_generation=0)
