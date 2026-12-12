"""Lease-bound durable parser-hold identity and transition tests; no runtime integration."""
from hashlib import sha256

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import FileAttachment, UploadLease, User
from app.services.durable_parser_holds import (
    HoldReleaseDisabled,
    HoldTransitionRejected,
    HoldVerificationUnavailable,
    PlacementEvidence,
    activate_durable_parser_hold,
    authorize_parser_source_access,
    open_parser_source_with_hold,
    create_durable_parser_hold,
    finalize_durable_parser_hold,
    hold_identity,
    mark_durable_parser_hold_unresolved,
    release_durable_parser_hold,
)
from app.services.upload_leases import claim_upload_lease, create_upload_lease, queue_upload_lease


def make_claim(db_session, email="parser-hold@example.com", object_key=None):
    # Keep these service-level tests independent of FastAPI's HTTP telemetry
    # middleware; authentication/route behavior is covered by the API suite.
    user = User(email=email, hashed_password="test-only-not-a-login-credential")
    db_session.add(user)
    db_session.flush()
    lease, ingress_token = create_upload_lease(
        db_session, user_id=user.id,
        object_key=object_key or f"users/{user.id}/parser-source.bin",
    )
    assert queue_upload_lease(db_session, lease_id=lease.id, generation=1, owner_token=ingress_token)
    claim = claim_upload_lease(db_session, lease_id=lease.id, lease_seconds=90)
    assert claim is not None
    generation, worker_token = claim
    db_session.flush()
    return user, lease, generation, worker_token


def make_hold(db_session, **kwargs):
    user, lease, generation, token = make_claim(
        db_session, email=kwargs.pop("email", "parser-hold@example.com")
    )
    hold = create_durable_parser_hold(
        db_session, upload_lease_id=lease.id, upload_lease_generation=generation,
        owner_token=token, hold_generation=kwargs.pop("hold_generation", 1),
        parser_invocation_id=kwargs.pop("parser_invocation_id", "parser-invocation-1"),
        host_id="lab-host-a", boot_id="boot-a", cgroup_id="/delegated/hold-a",
        nonce="nonce-a",
    )
    return user, lease, generation, token, hold


def test_admission_binds_real_processing_lease_and_leaves_attachment_unbound(db_session):
    user, lease, generation, token, hold = make_hold(db_session)
    assert hold.file_attachment_id is None
    assert hold.owner_id == user.id
    assert hold.upload_lease_id == lease.id
    assert hold.upload_lease_generation == generation
    assert hold.object_key_sha256 == sha256(lease.object_key.encode()).hexdigest()
    assert hold.claim_token_hash == sha256(token.encode()).hexdigest()
    assert hold.state == "preparing" and hold.source_retained is True


@pytest.mark.parametrize("wrong_token", ["wrong-token", ""])
def test_admission_rejects_wrong_or_missing_live_claim(db_session, wrong_token):
    user, lease, generation, token = make_claim(db_session, email="wrong-claim@example.com")
    with pytest.raises((HoldTransitionRejected, ValueError)):
        create_durable_parser_hold(
            db_session, upload_lease_id=lease.id, upload_lease_generation=generation,
            owner_token=wrong_token, hold_generation=1, parser_invocation_id="wrong-claim-invocation",
            host_id="host", boot_id="boot", cgroup_id="/cg", nonce="nonce",
        )


def test_admission_rejects_stale_generation_and_non_processing_lease(db_session):
    user, lease, generation, token = make_claim(db_session, email="stale-claim@example.com")
    with pytest.raises(HoldTransitionRejected):
        create_durable_parser_hold(
            db_session, upload_lease_id=lease.id, upload_lease_generation=generation - 1,
            owner_token=token, hold_generation=1, parser_invocation_id="stale-invocation",
            host_id="host", boot_id="boot", cgroup_id="/cg", nonce="nonce",
        )
    lease.status = "queued"
    db_session.flush()
    with pytest.raises(HoldTransitionRejected):
        create_durable_parser_hold(
            db_session, upload_lease_id=lease.id, upload_lease_generation=generation,
            owner_token=token, hold_generation=1, parser_invocation_id="queued-invocation",
            host_id="host", boot_id="boot", cgroup_id="/cg", nonce="nonce",
        )


def test_duplicate_lease_generation_and_parser_invocation_are_rejected(db_session):
    _, lease, generation, token, hold = make_hold(db_session, email="duplicate-hold@example.com")
    with pytest.raises(IntegrityError):
        create_durable_parser_hold(
            db_session, upload_lease_id=lease.id, upload_lease_generation=generation,
            owner_token=token, hold_generation=1, parser_invocation_id="another-invocation",
            host_id="host", boot_id="boot", cgroup_id="/cg", nonce="nonce",
        )
    db_session.rollback()


def test_activation_fails_closed_without_trusted_placement_verifier(db_session):
    _, _, _, _, hold = make_hold(db_session, email="activation-failclosed@example.com")
    with pytest.raises(HoldVerificationUnavailable):
        activate_durable_parser_hold(
            db_session, hold_id=hold.id, expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "caller-claimed-proof"),
        )
    assert hold.state == "preparing" and hold.source_retained is True


def _activate_with_test_verifier(db_session, monkeypatch, hold):
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )


def test_activation_rejects_lease_that_is_no_longer_processing(db_session, monkeypatch):
    _, lease, _, _, hold = make_hold(db_session, email="activation-stale-lease@example.com")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    lease.status = "queued"
    db_session.flush()
    with pytest.raises(HoldTransitionRejected):
        activate_durable_parser_hold(
            db_session, hold_id=hold.id, expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
        )
    assert hold.state == "preparing" and hold.source_retained is True


def test_activation_rejects_replaced_live_claim_token(db_session, monkeypatch):
    _, lease, _, _, hold = make_hold(db_session, email="activation-replaced-token@example.com")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    lease.owner_token_hash = sha256(b"replacement-worker-token").hexdigest()
    db_session.flush()
    with pytest.raises(HoldTransitionRejected):
        activate_durable_parser_hold(
            db_session, hold_id=hold.id, expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
        )
    assert hold.state == "preparing" and hold.source_retained is True


def test_finalization_binds_once_and_commits_same_upload_lease(db_session, monkeypatch):
    user, lease, generation, token, hold = make_hold(db_session, email="finalize-hold@example.com")
    with pytest.raises(HoldTransitionRejected):
        finalize_durable_parser_hold(db_session, hold_id=hold.id, owner_token=token, attachment_id=1)
    _activate_with_test_verifier(db_session, monkeypatch, hold)
    attachment = FileAttachment(
        user_id=user.id, original_filename="source.csv", stored_filename="source-final.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()
    finalize_durable_parser_hold(db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id)
    db_session.flush()
    db_session.refresh(hold)
    db_session.refresh(lease)
    assert hold.file_attachment_id == attachment.id
    assert lease.status == "committed" and lease.attachment_id == attachment.id
    with pytest.raises(HoldTransitionRejected):
        finalize_durable_parser_hold(db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id)


def test_finalization_rejects_wrong_owner_or_object(db_session, monkeypatch):
    user, lease, generation, token, hold = make_hold(db_session, email="wrong-finalize@example.com")
    _activate_with_test_verifier(db_session, monkeypatch, hold)
    other_user = User(email="wrong-finalize-owner@example.com", hashed_password="test-only-not-a-login-credential")
    db_session.add(other_user)
    db_session.flush()
    attachment = FileAttachment(
        user_id=other_user.id, original_filename="wrong.csv", stored_filename="wrong-final.csv",
        object_key="other/object.csv", content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()
    with pytest.raises(HoldTransitionRejected):
        finalize_durable_parser_hold(db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id)
    assert hold.file_attachment_id is None and lease.status == "processing"


@pytest.mark.parametrize("identity_drift", ["claim_token_hash", "object_key_sha256", "owner_id", "upload_lease_generation"])
def test_finalization_rejects_hold_identity_drift_after_activation(db_session, monkeypatch, identity_drift):
    user, lease, generation, token, hold = make_hold(
        db_session, email=f"hold-identity-drift-{identity_drift}@example.com"
    )
    _activate_with_test_verifier(db_session, monkeypatch, hold)
    if identity_drift == "claim_token_hash":
        hold.claim_token_hash = sha256(b"rotated-worker-token").hexdigest()
    elif identity_drift == "object_key_sha256":
        hold.object_key_sha256 = sha256(b"other-object-key").hexdigest()
    elif identity_drift == "owner_id":
        hold.owner_id = user.id + 10000
    else:
        hold.upload_lease_generation = generation + 1
    db_session.flush()

    attachment = FileAttachment(
        user_id=user.id, original_filename="source.csv", stored_filename=f"source-drift-{identity_drift}.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()

    with pytest.raises(HoldTransitionRejected):
        finalize_durable_parser_hold(
            db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id
        )

    assert hold.file_attachment_id is None
    assert lease.status == "processing"
    assert lease.attachment_id is None


def test_source_access_rechecks_live_claim_and_active_hold(db_session, monkeypatch):
    _, lease, generation, token, hold = make_hold(db_session, email="source-access@example.com")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )
    assert authorize_parser_source_access(
        db_session, hold_id=hold.id, owner_token=token,
        expected_hold_generation=1, expected_parser_invocation_id=hold.parser_invocation_id,
    )
    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(
            db_session, hold_id=hold.id, owner_token="stale-token",
            expected_hold_generation=1, expected_parser_invocation_id=hold.parser_invocation_id,
        )
    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(
            db_session, hold_id=hold.id, owner_token=token,
            expected_hold_generation=2, expected_parser_invocation_id=hold.parser_invocation_id,
        )


def test_guarded_source_open_runs_before_lease_hold_transaction_ends(db_session, monkeypatch):
    _, _, _, token, hold = make_hold(db_session, email="guarded-source-open@example.com")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )
    opened_inside_transaction = []

    def source_opener():
        opened_inside_transaction.append(db_session.in_transaction())
        return "opened-source-handle"

    handle = open_parser_source_with_hold(
        db_session, hold_id=hold.id, owner_token=token,
        expected_hold_generation=1,
        expected_parser_invocation_id=hold.parser_invocation_id,
        source_opener=source_opener,
    )

    assert handle == "opened-source-handle"
    assert opened_inside_transaction == [True]
    assert db_session.in_transaction()


def test_finalization_rejects_deletion_pending_attachment(db_session, monkeypatch):
    user, lease, _, token, hold = make_hold(db_session, email="finalize-deletion-pending@example.com")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )
    attachment = FileAttachment(
        user_id=user.id, original_filename="pending.csv", stored_filename="pending-final.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
        deletion_status="deletion_pending",
    )
    db_session.add(attachment)
    db_session.flush()

    with pytest.raises(HoldTransitionRejected):
        finalize_durable_parser_hold(
            db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id
        )

    assert hold.file_attachment_id is None
    assert lease.status == "processing" and lease.attachment_id is None


def _inject_hold_lease_identity_drift_after_lease_lock(
    db_session, monkeypatch, hold, *, field, value,
):
    from app.services import durable_parser_holds

    original_lock = durable_parser_holds._lock_current_lease

    def lock_then_drift(db, **kwargs):
        lease = original_lock(db, **kwargs)
        setattr(hold, field, value)
        db.flush()
        return lease

    monkeypatch.setattr(durable_parser_holds, "_lock_current_lease", lock_then_drift)


def test_source_access_rejects_hold_lease_id_drift_after_lock_reload(db_session, monkeypatch):
    _, lease, generation, token, hold = make_hold(
        db_session, email="source-access-lease-id-drift@example.com"
    )
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )
    original_lease_id = lease.id
    original_generation = lease.generation
    _, other_lease, _, _, _ = make_hold(
        db_session,
        email="source-access-lease-id-drift-target@example.com",
        hold_generation=2,
        parser_invocation_id="lease-id-drift-target",
    )
    assert other_lease.id != lease.id
    _inject_hold_lease_identity_drift_after_lease_lock(
        db_session, monkeypatch, hold,
        field="upload_lease_id", value=other_lease.id,
    )

    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(
            db_session, hold_id=hold.id, owner_token=token,
            expected_hold_generation=1, expected_parser_invocation_id=hold.parser_invocation_id,
        )

    assert hold.upload_lease_id != lease.id
    assert hold.state == "active" and hold.source_retained is True
    assert lease.id == original_lease_id and lease.generation == original_generation
    assert lease.status == "processing" and lease.attachment_id is None


def test_source_access_rejects_hold_lease_generation_drift_after_lock_reload(db_session, monkeypatch):
    _, lease, generation, token, hold = make_hold(
        db_session, email="source-access-lease-generation-drift@example.com"
    )
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )
    original_lease_id = lease.id
    original_generation = lease.generation
    _inject_hold_lease_identity_drift_after_lease_lock(
        db_session, monkeypatch, hold,
        field="upload_lease_generation", value=generation + 1,
    )

    with pytest.raises(HoldTransitionRejected):
        authorize_parser_source_access(
            db_session, hold_id=hold.id, owner_token=token,
            expected_hold_generation=1, expected_parser_invocation_id=hold.parser_invocation_id,
        )

    assert hold.upload_lease_id == lease.id
    assert hold.upload_lease_generation != lease.generation
    assert hold.state == "active" and hold.source_retained is True
    assert lease.id == original_lease_id and lease.generation == original_generation
    assert lease.status == "processing" and lease.attachment_id is None


def test_unresolved_transition_retains_source_and_release_remains_disabled(db_session):
    _, _, _, _, hold = make_hold(db_session, email="unresolved-hold@example.com")
    assert mark_durable_parser_hold_unresolved(db_session, hold_id=hold.id, expected_version=0) == 1
    assert hold.state == "unresolved" and hold.source_retained is True
    with pytest.raises(HoldReleaseDisabled):
        release_durable_parser_hold(verifier_id="guardian", evidence_id="claimed-proof")


def test_database_rejects_unverified_release_state(db_session):
    _, _, _, _, hold = make_hold(db_session, email="release-state@example.com")
    hold.state = "released_verified"
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()



def test_finalization_compare_and_swap_failure_does_not_bind_attachment(db_session, monkeypatch):
    user, lease, _, token, hold = make_hold(db_session, email="finalize-cas-failure@example.com")
    _activate_with_test_verifier(db_session, monkeypatch, hold)
    attachment = FileAttachment(
        user_id=user.id, original_filename="source.csv", stored_filename="source-cas-failure.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "finalize_upload_lease", lambda *_args, **_kwargs: False)

    with pytest.raises(HoldTransitionRejected):
        finalize_durable_parser_hold(
            db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id
        )

    assert hold.file_attachment_id is None
    assert lease.status == "processing"
    assert lease.attachment_id is None


def test_hold_binding_and_lease_commit_rollback_as_one_transaction(db_session, monkeypatch):
    user, lease, _, token, hold = make_hold(db_session, email="finalize-rollback@example.com")
    # Isolate the activation, attachment creation, hold binding, and lease
    # finalization in one savepoint. Rolling back the Session itself would also
    # erase the fixture's outer transaction and make the baseline rows vanish.
    transaction = db_session.begin_nested()
    _activate_with_test_verifier(db_session, monkeypatch, hold)
    attachment = FileAttachment(
        user_id=user.id, original_filename="source.csv", stored_filename="source-rollback.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()

    finalize_durable_parser_hold(
        db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id
    )
    db_session.flush()
    db_session.refresh(hold)
    db_session.refresh(lease)
    assert hold.file_attachment_id == attachment.id
    assert lease.status == "committed"

    transaction.rollback()

    persisted_hold = db_session.query(type(hold)).filter_by(id=hold.id).populate_existing().one()
    persisted_lease = db_session.query(UploadLease).filter_by(id=lease.id).populate_existing().one()
    assert persisted_hold.state == "preparing"
    assert persisted_hold.file_attachment_id is None
    assert persisted_lease.status == "processing"
    assert persisted_lease.attachment_id is None
    assert db_session.query(FileAttachment).filter_by(stored_filename="source-rollback.csv").count() == 0


def test_database_rejects_hold_with_missing_upload_lease(db_session):
    from app.models.durable_parser_hold import DurableParserHold

    user, lease, generation, token = make_claim(db_session, email="orphan-lease-hold@example.com")
    hold = DurableParserHold(
        id="orphan-lease-hold",
        owner_id=user.id,
        object_key_sha256=sha256(lease.object_key.encode()).hexdigest(),
        upload_lease_id="00000000-0000-0000-0000-000000000000",
        upload_lease_generation=generation,
        hold_generation=1,
        parser_invocation_id="orphan-lease-invocation",
        claim_token_hash=sha256(token.encode()).hexdigest(),
        host_id="host", boot_id="boot", cgroup_id="/cg", nonce="nonce",
    )
    db_session.add(hold)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_database_rejects_hold_with_missing_attachment(db_session):
    _, _, _, _, hold = make_hold(db_session, email="orphan-attachment-hold@example.com")
    hold.file_attachment_id = 987654321
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_database_restricts_deleting_lease_referenced_by_hold(db_session):
    _, lease, _, _, hold = make_hold(db_session, email="restrict-lease-delete@example.com")
    db_session.delete(lease)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_database_restricts_deleting_bound_attachment(db_session):
    user, lease, _, _, hold = make_hold(db_session, email="restrict-attachment-delete@example.com")
    attachment = FileAttachment(
        user_id=user.id, original_filename="retained.csv", stored_filename="retained-fk.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()
    hold.file_attachment_id = attachment.id
    db_session.flush()

    db_session.delete(attachment)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()



def test_account_deletion_is_restricted_while_bound_hold_retains_attachment(db_session, monkeypatch):
    user, lease, _, token, hold = make_hold(db_session, email="bound-hold-account-delete@example.com")
    from app.services import durable_parser_holds
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    activate_durable_parser_hold(
        db_session, hold_id=hold.id, expected_version=0,
        evidence=PlacementEvidence(hold_identity(hold), "test-only-verifier"),
    )
    attachment = FileAttachment(
        user_id=user.id, original_filename="retained.csv", stored_filename="retained-bound-account.csv",
        object_key=lease.object_key, content_type="text/csv", size_bytes=10,
    )
    db_session.add(attachment)
    db_session.flush()
    finalize_durable_parser_hold(
        db_session, hold_id=hold.id, owner_token=token, attachment_id=attachment.id
    )
    db_session.flush()

    # source_retained=True plus the hold's RESTRICT FK intentionally blocks account
    # deletion until a future independently verified release lifecycle exists.
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.delete(user)
            db_session.flush()

    db_session.expire_all()
    assert db_session.query(User).filter_by(id=user.id).one()
    assert db_session.query(FileAttachment).filter_by(id=attachment.id).one()
    persisted_hold = db_session.query(type(hold)).filter_by(id=hold.id).one()
    assert persisted_hold.file_attachment_id == attachment.id
    assert persisted_hold.source_retained is True


def test_owner_id_remains_historical_snapshot_after_account_deletion(db_session):
    user, lease, _, _, hold = make_hold(db_session, email="owner-snapshot@example.com")
    original_owner_id = user.id

    db_session.delete(user)
    db_session.flush()
    db_session.refresh(hold)
    db_session.refresh(lease)

    assert hold.owner_id == original_owner_id
    assert lease.user_id is None
    assert db_session.query(UploadLease).filter_by(id=lease.id).one()
