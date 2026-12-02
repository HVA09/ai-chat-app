"""Database invariants for durable parser holds and hierarchical storage guards."""

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from app.models.file_attachment import FileAttachment
from app.models.storage_profile import StorageProfile
from app.models.storage_resource_guard import DurableParserHold, StorageResourceGuard
from app.models.user import User
from app.services.upload_leases import claim_upload_lease, create_upload_lease, finalize_upload_lease, queue_upload_lease
from app.services.upload_processing_jobs import create_upload_processing_job


def _storage_profile(db_session, profile_id="guard-test-profile"):
    profile = StorageProfile(
        id=profile_id,
        provider="s3",
        bucket="guard-test-bucket",
        endpoint_url="https://storage.invalid",
        region="test-region",
        root_path=None,
        credential_ref="test-credential-reference",
    )
    db_session.add(profile)
    db_session.flush()
    return profile


def _namespace_guard(db_session, profile_id, namespace_key="users/42/"):
    guard = StorageResourceGuard(
        storage_profile_id=profile_id,
        identity_version=1,
        scope="namespace",
        namespace_key=namespace_key,
        state="active",
        generation=0,
    )
    db_session.add(guard)
    db_session.flush()
    return guard


def test_namespace_guard_identity_is_unique(db_session):
    _storage_profile(db_session)
    _namespace_guard(db_session, "guard-test-profile")

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            _namespace_guard(db_session, "guard-test-profile")


def test_deleting_guard_requires_transition_token(db_session):
    _storage_profile(db_session)
    guard = _namespace_guard(db_session, "guard-test-profile")
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            guard.state = "deleting"
            db_session.flush()


def test_released_parser_hold_requires_verifiable_evidence(db_session):
    _storage_profile(db_session)
    namespace = _namespace_guard(db_session, "guard-test-profile")
    object_guard = StorageResourceGuard(
        storage_profile_id="guard-test-profile",
        identity_version=1,
        scope="object",
        namespace_key=namespace.namespace_key,
        object_key="users/42/file.txt",
        state="active",
        generation=0,
    )
    db_session.add(object_guard)
    db_session.flush()
    hold = DurableParserHold(
        storage_resource_guard_id=object_guard.id,
        generation=1,
        state="active",
    )
    db_session.add(hold)
    db_session.flush()

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            hold.state = "released_verified"
            db_session.flush()


def test_caller_supplied_release_label_cannot_release_parser_hold(db_session):
    _storage_profile(db_session)
    namespace = _namespace_guard(db_session, "guard-test-profile")
    object_guard = StorageResourceGuard(
        storage_profile_id="guard-test-profile",
        identity_version=1,
        scope="object",
        namespace_key=namespace.namespace_key,
        object_key="users/42/evidence.txt",
        state="active",
        generation=0,
    )
    db_session.add(object_guard)
    db_session.flush()

    # Even populated evidence fields are untrusted caller input. Until a
    # verifier-issued proof API exists, the database rejects every release.
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(DurableParserHold(
                storage_resource_guard_id=object_guard.id,
                generation=1,
                state="released_verified",
                release_evidence_code="cgroup_empty_verified",
                release_verified_at=__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ),
            ))
            db_session.flush()


def test_hold_and_guard_survive_user_and_attachment_cascades(db_session):
    user = User(
        email="durable-parser-hold-cascade@example.com",
        hashed_password="test-hash",
    )
    db_session.add(user)
    db_session.flush()
    profile = _storage_profile(db_session, "guard-cascade-profile")
    attachment = FileAttachment(
        user_id=user.id,
        original_filename="source.txt",
        stored_filename="durable-hold-cascade.txt",
        object_key=f"users/{user.id}/source.txt",
        storage_profile_id=profile.id,
        content_type="text/plain",
        size_bytes=12,
    )
    db_session.add(attachment)
    db_session.flush()
    lease, ingress_token = create_upload_lease(
        db_session, user_id=user.id, object_key=attachment.object_key
    )
    assert queue_upload_lease(
        db_session, lease_id=lease.id, generation=1, owner_token=ingress_token
    )
    claimed = claim_upload_lease(db_session, lease_id=lease.id, lease_seconds=300)
    assert claimed is not None
    lease_generation, processing_token = claimed
    assert finalize_upload_lease(
        db_session, lease_id=lease.id, generation=lease_generation,
        owner_token=processing_token, attachment_id=attachment.id,
    )
    db_session.flush()
    job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="extract"
    )
    assert created

    namespace = _namespace_guard(db_session, profile.id, f"users/{user.id}/")
    object_guard = StorageResourceGuard(
        storage_profile_id=profile.id,
        identity_version=1,
        scope="object",
        namespace_key=namespace.namespace_key,
        object_key=attachment.object_key,
        state="active",
        generation=0,
    )
    db_session.add(object_guard)
    db_session.flush()
    hold = DurableParserHold(
        storage_resource_guard_id=object_guard.id,
        processing_job_id=job.id,
        generation=1,
        state="unresolved",
    )
    db_session.add(hold)
    db_session.flush()
    user_id, attachment_id, guard_id, hold_id = (
        user.id, attachment.id, object_guard.id, hold.id
    )

    db_session.execute(delete(User).where(User.id == user_id))
    db_session.flush()
    db_session.expire_all()

    assert db_session.get(User, user_id) is None
    assert db_session.get(FileAttachment, attachment_id) is None
    assert db_session.get(StorageResourceGuard, guard_id) is not None
    persisted_hold = db_session.get(DurableParserHold, hold_id)
    assert persisted_hold is not None
    assert persisted_hold.state == "unresolved"


def test_guard_cannot_be_deleted_while_hold_references_it(db_session):
    _storage_profile(db_session)
    namespace = _namespace_guard(db_session, "guard-test-profile")
    object_guard = StorageResourceGuard(
        storage_profile_id="guard-test-profile",
        identity_version=1,
        scope="object",
        namespace_key=namespace.namespace_key,
        object_key="users/42/protected.txt",
        state="active",
        generation=0,
    )
    db_session.add(object_guard)
    db_session.flush()
    hold = DurableParserHold(
        storage_resource_guard_id=object_guard.id,
        generation=1,
        state="unresolved",
    )
    db_session.add(hold)
    db_session.flush()

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.delete(object_guard)
            db_session.flush()
