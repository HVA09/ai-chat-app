"""Fail-closed durable parser-hold foundation tests; no worker/runtime integration."""
from dataclasses import replace
from hashlib import sha256

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.durable_parser_hold import DurableParserHold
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
        job_id="job-501",
        claim_token="claim-secret-not-stored",
        generation=1,
        host_id="lab-host-a",
        boot_id="boot-a",
        cgroup_id="/delegated/hold-501",
        nonce="nonce-501",
    )
    values.update(overrides)
    return create_durable_parser_hold(db_session, **values)


def test_create_persists_preparing_hold_and_only_hashes_sensitive_identifiers(db_session):
    hold = make_hold(db_session)
    assert hold.state == "preparing"
    assert hold.version == 0
    assert hold.source_retained is True
    assert hold.claim_token_hash == sha256(b"claim-secret-not-stored").hexdigest()
    assert hold.object_key_sha256 == sha256(b"users/77/attachment-501.bin").hexdigest()
    assert "claim-secret-not-stored" not in repr(hold)


def test_activation_fails_closed_without_independent_verifier(db_session):
    hold = make_hold(db_session)
    evidence = PlacementEvidence(hold_identity(hold), "signed-placement-proof")
    with pytest.raises(HoldVerificationUnavailable):
        activate_durable_parser_hold(
            db_session, hold_id=hold.id, expected_version=0, evidence=evidence
        )
    assert hold.state == "preparing"
    assert hold.source_retained is True


def test_activation_rejects_mismatched_host_boot_cgroup_or_nonce(db_session):
    hold = make_hold(db_session)
    identity = hold_identity(hold)
    mismatches = (
        {"job_id": "other-job"},
        {"claim_token_hash": "f" * 64},
        {"generation": identity.generation + 1},
        {"host_id": "other-host"},
        {"boot_id": "different-boot"},
        {"cgroup_id": "/different/target"},
        {"nonce": "different-nonce"},
    )
    for changed_fields in mismatches:
        with pytest.raises(HoldTransitionRejected):
            activate_durable_parser_hold(
                db_session,
                hold_id=hold.id,
                expected_version=0,
                evidence=PlacementEvidence(replace(identity, **changed_fields), "signed-placement-proof"),
            )
    assert hold.state == "preparing"

def test_source_access_is_allowed_only_after_verified_activation(db_session, monkeypatch):
    hold = make_hold(db_session)
    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(db_session, hold_id=hold.id)

    from app.services import durable_parser_holds

    monkeypatch.setattr(
        durable_parser_holds,
        "_verify_placement_evidence",
        lambda evidence: evidence.evidence_id == "signed-placement-proof",
    )
    activate_durable_parser_hold(
        db_session,
        hold_id=hold.id,
        expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "signed-placement-proof"),
    )
    assert authorize_parser_source_access(db_session, hold_id=hold.id) is True

    mark_durable_parser_hold_unresolved(db_session, hold_id=hold.id, expected_version=1)
    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(db_session, hold_id=hold.id)


def test_unresolved_transition_retains_source_and_is_fail_closed(db_session):
    hold = make_hold(db_session)
    assert mark_durable_parser_hold_unresolved(
        db_session, hold_id=hold.id, expected_version=0
    ) == 1
    assert hold.state == "unresolved"
    assert hold.source_retained is True


def test_compare_and_swap_rejects_stale_activation_version(db_session, monkeypatch):
    hold = make_hold(db_session)
    evidence = PlacementEvidence(hold_identity(hold), "signed-placement-proof")
    from app.services import durable_parser_holds

    monkeypatch.setattr(
        durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True
    )
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0, evidence=evidence,
    )
    with pytest.raises(HoldTransitionRejected):
        activate_durable_parser_hold(
            db_session, hold_id=hold.id, expected_version=0, evidence=evidence,
        )
    assert hold.state == "active"
    assert hold.version == 1


def test_release_is_explicitly_disabled_even_with_caller_supplied_arguments():
    with pytest.raises(HoldReleaseDisabled):
        release_durable_parser_hold(
            verifier_id="guardian",
            evidence_id="claimed-proof",
            cgroup_populated=0,
        )


def test_database_constraint_rejects_unverified_release_state(db_session):
    hold = make_hold(db_session)
    hold.state = "released_verified"
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_same_job_claim_generation_cannot_create_duplicate_holds(db_session):
    make_hold(db_session)
    with pytest.raises(IntegrityError):
        make_hold(db_session)
    db_session.rollback()