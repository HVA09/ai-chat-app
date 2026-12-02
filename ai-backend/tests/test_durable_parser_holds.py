"""Admission tests for durable parser holds and namespace/object locking order."""
import pytest
from uuid import uuid4

from app.models.user import User
from app.models.file_attachment import FileAttachment
from app.models.upload_processing_job import UploadProcessingJob
from app.models.storage_profile import StorageProfile
from app.services.upload_leases import (
    claim_upload_lease,
    create_upload_lease,
    finalize_upload_lease,
    queue_upload_lease,
)
from app.services.upload_processing_jobs import (
    claim_upload_processing_job,
    create_upload_processing_job,
)
from app.models.storage_resource_guard import DurableParserHold, StorageResourceGuard
from app.services.durable_parser_holds import (
    ParserAdmissionBlockedError,
    acquire_durable_parser_hold,
)



def _claim_kwargs(db_session, job):
    claim = getattr(job, "_worker_claim", None)
    if claim is None:
        claim = claim_upload_processing_job(db_session, job_id=job.id)
        assert claim is not None
        job._worker_claim = claim
    generation, owner_token = claim
    return {
        "processing_job_generation": generation,
        "processing_job_owner_token": owner_token,
    }


def _profile(db_session):
    db_session.add(
        StorageProfile(
            id="durable-hold-admission-profile",
            provider="s3",
            bucket="durable-hold-test",
            endpoint_url="https://storage.invalid",
            region="test-region",
            root_path=None,
            credential_ref="test-credential-reference",
        )
    )
    db_session.flush()


def _queued_extraction_job(db_session, *, label):
    user = User(
        email=f"durable-hold-{label}-{uuid4().hex}@example.test",
        hashed_password="test-only",
    )
    db_session.add(user)
    db_session.flush()
    object_key = f"users/{user.id}/{label}.txt"
    lease, token = create_upload_lease(
        db_session, user_id=user.id, object_key=object_key
    )
    assert queue_upload_lease(
        db_session, lease_id=lease.id, generation=1, owner_token=token
    )
    claimed = claim_upload_lease(db_session, lease_id=lease.id, lease_seconds=300)
    assert claimed is not None
    generation, processing_token = claimed
    attachment = FileAttachment(
        user_id=user.id,
        original_filename=f"{label}.txt",
        stored_filename=f"{uuid4().hex}.txt",
        object_key=object_key,
        storage_profile_id="durable-hold-admission-profile",
        content_type="text/plain",
        size_bytes=1,
    )
    db_session.add(attachment)
    db_session.flush()
    assert finalize_upload_lease(
        db_session,
        lease_id=lease.id,
        generation=generation,
        owner_token=processing_token,
        attachment_id=attachment.id,
    )
    db_session.flush()
    db_session.refresh(lease)
    job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="extract"
    )
    assert created
    return user, lease, job


def test_admission_creates_namespace_and_object_guards_and_persistent_hold(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="admission")

    hold = acquire_durable_parser_hold(
        db_session,
        storage_profile_id="durable-hold-admission-profile",
        namespace_key=f"users/{user.id}/",
        object_key=lease.object_key,
        processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
    )

    assert hold.state == "preparing"
    assert hold.processing_job_id == job.id
    assert hold.token
    assert hold.generation == 1

    guards = (
        db_session.query(StorageResourceGuard)
        .filter(
            StorageResourceGuard.storage_profile_id == "durable-hold-admission-profile"
        )
        .order_by(StorageResourceGuard.scope)
        .all()
    )
    assert [guard.scope for guard in guards] == ["namespace", "object"]
    assert all(guard.state == "active" for guard in guards)
    assert hold.storage_resource_guard_id == next(
        guard.id for guard in guards if guard.scope == "object"
    )


def test_multiple_parser_holds_can_share_one_object_guard(db_session):
    _profile(db_session)
    user, lease, first_job = _queued_extraction_job(db_session, label="shared")
    second_job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="extract", stage_revision=2
    )
    assert created
    kwargs = {
        "storage_profile_id": "durable-hold-admission-profile",
        "namespace_key": f"users/{user.id}/",
        "object_key": lease.object_key,
    }

    first = acquire_durable_parser_hold(db_session, processing_job_id=first_job.id,
        **_claim_kwargs(db_session, first_job), **kwargs)
    second = acquire_durable_parser_hold(db_session, processing_job_id=second_job.id,
        **_claim_kwargs(db_session, second_job), **kwargs)

    assert first.id != second.id
    assert first.storage_resource_guard_id == second.storage_resource_guard_id
    assert (
        db_session.query(DurableParserHold)
        .filter(
            DurableParserHold.storage_resource_guard_id
            == first.storage_resource_guard_id
        )
        .count()
        == 2
    )
    assert (
        db_session.query(StorageResourceGuard)
        .filter(
            StorageResourceGuard.scope == "object",
            StorageResourceGuard.object_key == lease.object_key,
        )
        .count()
        == 1
    )


def test_namespace_deleting_state_blocks_parser_admission(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="namespace-blocked")
    namespace_key = f"users/{user.id}/"
    namespace = StorageResourceGuard(
        storage_profile_id="durable-hold-admission-profile",
        identity_version=1,
        scope="namespace",
        namespace_key=namespace_key,
        state="deleting",
        generation=1,
        transition_token="cleanup-transition-token",
    )
    db_session.add(namespace)
    db_session.flush()

    with pytest.raises(ParserAdmissionBlockedError, match="namespace"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=namespace_key,
            object_key=lease.object_key,
            processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
        )


def test_object_deleting_state_blocks_parser_admission(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="object-blocked")
    namespace_key = f"users/{user.id}/"
    namespace = StorageResourceGuard(
        storage_profile_id="durable-hold-admission-profile",
        identity_version=1,
        scope="namespace",
        namespace_key=namespace_key,
        state="active",
        generation=0,
    )
    db_session.add(namespace)
    db_session.flush()
    object_guard = StorageResourceGuard(
        storage_profile_id="durable-hold-admission-profile",
        identity_version=1,
        scope="object",
        namespace_key=namespace_key,
        object_key=lease.object_key,
        state="deleting",
        generation=1,
        transition_token="object-cleanup-token",
    )
    db_session.add(object_guard)
    db_session.flush()

    with pytest.raises(ParserAdmissionBlockedError, match="object"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=namespace_key,
            object_key=lease.object_key,
            processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
        )



def test_concurrent_admissions_create_one_guard_pair_and_two_holds(db_session):
    """Independent PostgreSQL sessions serialize on namespace then object rows."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    engine = db_session.get_bind().engine
    profile_id = f"concurrent-{uuid4().hex}"
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    setup = factory()
    try:
        setup.add(
            StorageProfile(
                id=profile_id,
                provider="s3",
                bucket="concurrent-guard-test",
                endpoint_url="https://storage.invalid",
                region="test-region",
                root_path=None,
                credential_ref="test-credential-reference",
            )
        )
        user = User(
            email=f"durable-hold-concurrent-{uuid4().hex}@example.test",
            hashed_password="test-only",
        )
        setup.add(user)
        setup.flush()
        object_key = f"users/{user.id}/shared.bin"
        namespace_key = f"users/{user.id}/"
        lease, owner_token = create_upload_lease(
            setup, user_id=user.id, object_key=object_key
        )
        assert queue_upload_lease(
            setup, lease_id=lease.id, generation=1, owner_token=owner_token
        )
        claimed = claim_upload_lease(setup, lease_id=lease.id, lease_seconds=300)
        assert claimed is not None
        lease_generation, processing_token = claimed
        attachment = FileAttachment(
            user_id=user.id,
            original_filename="shared.bin",
            stored_filename=f"{uuid4().hex}.bin",
            object_key=object_key,
            storage_profile_id=profile_id,
            content_type="application/octet-stream",
            size_bytes=1,
        )
        setup.add(attachment)
        setup.flush()
        assert finalize_upload_lease(
            setup, lease_id=lease.id, generation=lease_generation,
            owner_token=processing_token, attachment_id=attachment.id,
        )
        setup.flush()
        first_job, _ = create_upload_processing_job(
            setup, lease_id=lease.id, stage="extract", stage_revision=1
        )
        second_job, _ = create_upload_processing_job(
            setup, lease_id=lease.id, stage="extract", stage_revision=2
        )
        first_claim = claim_upload_processing_job(setup, job_id=first_job.id)
        second_claim = claim_upload_processing_job(setup, job_id=second_job.id)
        assert first_claim is not None and second_claim is not None
        setup.commit()
    finally:
        setup.close()

    barrier = Barrier(2)

    def admit(job_id, claim):
        session = factory()
        try:
            barrier.wait(timeout=5)
            hold = acquire_durable_parser_hold(
                session,
                storage_profile_id=profile_id,
                namespace_key=namespace_key,
                object_key=object_key,
                processing_job_id=job_id,
                processing_job_generation=claim[0],
                processing_job_owner_token=claim[1],
            )
            result = (hold.id, hold.storage_resource_guard_id)
            session.commit()
            return result
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(admit, first_job.id, first_claim)
        second_future = pool.submit(admit, second_job.id, second_claim)
        first = first_future.result(timeout=20)
        second = second_future.result(timeout=20)

    assert first[0] != second[0]
    assert first[1] == second[1]

    verify = factory()
    try:
        assert (
            verify.query(StorageResourceGuard)
            .filter(StorageResourceGuard.storage_profile_id == profile_id)
            .count()
            == 2
        )
        assert (
            verify.query(DurableParserHold)
            .filter(DurableParserHold.storage_resource_guard_id == first[1])
            .count()
            == 2
        )
        assert (
            verify.query(UploadProcessingJob)
            .filter(UploadProcessingJob.id.in_([first_job.id, second_job.id]))
            .count()
            == 2
        )
    finally:
        verify.close()



def test_admission_rejects_stale_generation_and_wrong_worker_token(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="claim-fence")
    claim = _claim_kwargs(db_session, job)
    base = {
        "storage_profile_id": "durable-hold-admission-profile",
        "namespace_key": f"users/{user.id}/",
        "object_key": lease.object_key,
        "processing_job_id": job.id,
    }

    with pytest.raises(ValueError, match="claim is not current"):
        acquire_durable_parser_hold(
            db_session,
            **base,
            processing_job_generation=claim["processing_job_generation"] + 1,
            processing_job_owner_token=claim["processing_job_owner_token"],
        )

    with pytest.raises(ValueError, match="claim is not current"):
        acquire_durable_parser_hold(
            db_session,
            **base,
            processing_job_generation=claim["processing_job_generation"],
            processing_job_owner_token="not-the-worker-token",
        )


def test_admission_rejects_missing_or_mismatched_processing_job(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="identity")

    with pytest.raises(ValueError, match="claim is not current"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=f"users/{user.id}/",
            object_key=lease.object_key,
            processing_job_id="00000000-0000-0000-0000-000000000000",
            **_claim_kwargs(db_session, job),
        )

    with pytest.raises(ValueError, match="does not own"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=f"users/{user.id}/",
            object_key=f"users/{user.id}/different.txt",
            processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
        )


def test_admission_rejects_lease_without_finalized_attachment(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="missing-attachment")
    lease.attachment_id = None
    db_session.flush()

    with pytest.raises(ValueError, match="finalized attachment-backed lease"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=f"users/{user.id}/",
            object_key=lease.object_key,
            processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
        )


def test_admission_rejects_attachment_storage_profile_mismatch(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="profile-mismatch")

    with pytest.raises(ValueError, match="attachment identity"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="different-storage-profile",
            namespace_key=f"users/{user.id}/",
            object_key=lease.object_key,
            processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
        )


def test_admission_rejects_attachment_object_identity_mismatch(db_session):
    _profile(db_session)
    user, lease, job = _queued_extraction_job(db_session, label="attachment-object")
    attachment = db_session.get(FileAttachment, lease.attachment_id)
    attachment.object_key = f"users/{user.id}/other-object.txt"
    db_session.flush()

    with pytest.raises(ValueError, match="attachment identity"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=f"users/{user.id}/",
            object_key=lease.object_key,
            processing_job_id=job.id,
        **_claim_kwargs(db_session, job),
        )

def test_preserve_materialized_file_releases_read_lease_but_keeps_durable_hold(
    db_session, monkeypatch
):
    """An uncertain parser stop must remain protected after the read context exits."""
    from contextlib import contextmanager
    from pathlib import Path

    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.services import file_read_leases, storage
    from app.services.durable_parser_holds import acquire_durable_parser_hold
    from app.services.storage import PreserveMaterializedFile
    from app.services.storage_resource_cleanup import (
        ActiveDurableParserHoldError,
        begin_storage_cleanup,
    )

    _profile(db_session)
    user, lease, job = _queued_extraction_job(
        db_session, label="preserve-read-lease-hold"
    )
    claim_kwargs = _claim_kwargs(db_session, job)
    hold = acquire_durable_parser_hold(
        db_session,
        storage_profile_id="durable-hold-admission-profile",
        namespace_key=f"users/{user.id}/",
        object_key=lease.object_key,
        processing_job_id=job.id,
        **claim_kwargs,
    )
    hold_id = hold.id

    # Reuse the fixture's externally managed connection. A new engine session
    # cannot see rows inside db_session's outer rollback-only transaction.
    session_factory = sessionmaker(
        bind=db_session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)

    @contextmanager
    def materialized_source(*_args, **_kwargs):
        yield Path("/tmp/preserved-parser-source.txt")

    monkeypatch.setattr(storage, "materialize_file", materialized_source)

    attachment = db_session.get(FileAttachment, lease.attachment_id)
    assert attachment is not None

    with pytest.raises(PreserveMaterializedFile):
        with file_read_leases.leased_materialize_file(
            attachment, db_session, Path("/tmp/fallback-parser-source.txt")
        ):
            raise PreserveMaterializedFile(Path("/tmp/preserved-parser-source.txt"))

    # Query through the fixture session so assertions observe the same
    # transaction/savepoint that owns the test's setup rows.
    assert (
        db_session.query(FileAttachmentReadLease)
        .filter(FileAttachmentReadLease.file_attachment_id == lease.attachment_id)
        .count()
        == 0
    )
    # The separate non-expiring hold survives and still fences physical cleanup.
    persisted_hold = db_session.get(DurableParserHold, hold_id)
    assert persisted_hold is not None
    assert persisted_hold.state == "preparing"

    with pytest.raises(ActiveDurableParserHoldError):
        begin_storage_cleanup(
            db_session,
            storage_profile_id="durable-hold-admission-profile",
            namespace_key=f"users/{user.id}/",
            object_key=lease.object_key,
        )
    db_session.rollback()

def test_concurrent_parser_admission_and_cleanup_are_mutually_exclusive(db_session):
    """Independent PostgreSQL sessions must serialize admission against cleanup."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app.services.storage_resource_cleanup import (
        ActiveDurableParserHoldError,
        begin_storage_cleanup,
    )

    engine = db_session.get_bind().engine
    profile_id = f"admission-cleanup-race-{uuid4().hex}"
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    setup = factory()
    try:
        setup.add(
            StorageProfile(
                id=profile_id,
                provider="s3",
                bucket="admission-cleanup-race",
                endpoint_url="https://storage.invalid",
                region="test-region",
                root_path=None,
                credential_ref="test-credential-reference",
            )
        )
        user = User(
            email=f"admission-cleanup-race-{uuid4().hex}@example.test",
            hashed_password="test-only",
        )
        setup.add(user)
        setup.flush()

        object_key = f"users/{user.id}/race.bin"
        namespace_key = f"users/{user.id}/"
        lease, upload_token = create_upload_lease(
            setup, user_id=user.id, object_key=object_key
        )
        assert queue_upload_lease(
            setup, lease_id=lease.id, generation=1, owner_token=upload_token
        )
        upload_claim = claim_upload_lease(
            setup, lease_id=lease.id, lease_seconds=300
        )
        assert upload_claim is not None
        upload_generation, upload_owner_token = upload_claim

        attachment = FileAttachment(
            user_id=user.id,
            original_filename="race.bin",
            stored_filename=f"{uuid4().hex}.bin",
            object_key=object_key,
            storage_profile_id=profile_id,
            content_type="application/octet-stream",
            size_bytes=1,
        )
        setup.add(attachment)
        setup.flush()
        assert finalize_upload_lease(
            setup,
            lease_id=lease.id,
            generation=upload_generation,
            owner_token=upload_owner_token,
            attachment_id=attachment.id,
        )
        job, created = create_upload_processing_job(
            setup, lease_id=lease.id, stage="extract", stage_revision=1
        )
        assert created
        job_claim = claim_upload_processing_job(setup, job_id=job.id)
        assert job_claim is not None
        setup.commit()
    finally:
        setup.close()

    barrier = Barrier(2)

    def admit_parser():
        session = factory()
        try:
            barrier.wait(timeout=5)
            hold = acquire_durable_parser_hold(
                session,
                storage_profile_id=profile_id,
                namespace_key=namespace_key,
                object_key=object_key,
                processing_job_id=job.id,
                processing_job_generation=job_claim[0],
                processing_job_owner_token=job_claim[1],
            )
            session.commit()
            return ("admitted", hold.id)
        except ParserAdmissionBlockedError:
            session.rollback()
            return ("blocked", None)
        finally:
            session.close()

    def start_cleanup():
        session = factory()
        try:
            barrier.wait(timeout=5)
            fence = begin_storage_cleanup(
                session,
                storage_profile_id=profile_id,
                namespace_key=namespace_key,
                object_key=object_key,
            )
            session.commit()
            return ("cleanup_fenced", fence.guard_id)
        except ActiveDurableParserHoldError:
            session.rollback()
            return ("blocked", None)
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        admission_future = pool.submit(admit_parser)
        cleanup_future = pool.submit(start_cleanup)
        admission_result = admission_future.result(timeout=20)
        cleanup_result = cleanup_future.result(timeout=20)

    # Exactly one operation may cross the namespace/object lock boundary.
    assert {admission_result[0], cleanup_result[0]} in (
        {"admitted", "blocked"},
        {"cleanup_fenced", "blocked"},
    )
    assert admission_result[0] != cleanup_result[0]

    verify = factory()
    try:
        if admission_result[0] == "admitted":
            persisted_hold = verify.get(DurableParserHold, admission_result[1])
            assert persisted_hold is not None
            assert persisted_hold.state == "preparing"
            object_guard = verify.query(StorageResourceGuard).filter_by(
                storage_profile_id=profile_id,
                scope="object",
                object_key=object_key,
            ).one()
            assert object_guard.state == "active"
        else:
            object_guard = verify.query(StorageResourceGuard).filter_by(
                storage_profile_id=profile_id,
                scope="object",
                object_key=object_key,
            ).one()
            assert object_guard.state == "deleting"
            assert (
                verify.query(DurableParserHold)
                .filter_by(storage_resource_guard_id=object_guard.id)
                .count()
                == 0
            )
    finally:
        verify.close()

