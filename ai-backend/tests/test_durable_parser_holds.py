"""Admission tests for durable parser holds and namespace/object locking order."""
import pytest

from app.models.storage_profile import StorageProfile
from app.models.storage_resource_guard import DurableParserHold, StorageResourceGuard
from app.services.durable_parser_holds import (
    ParserAdmissionBlockedError,
    acquire_durable_parser_hold,
)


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


def test_admission_creates_namespace_and_object_guards_and_persistent_hold(db_session):
    _profile(db_session)

    hold = acquire_durable_parser_hold(
        db_session,
        storage_profile_id="durable-hold-admission-profile",
        namespace_key="users/51001/",
        object_key="users/51001/source.txt",
        processing_job_id="job-51001",
    )

    assert hold.state == "preparing"
    assert hold.processing_job_id == "job-51001"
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
    kwargs = {
        "storage_profile_id": "durable-hold-admission-profile",
        "namespace_key": "users/51002/",
        "object_key": "users/51002/shared.txt",
    }

    first = acquire_durable_parser_hold(db_session, **kwargs)
    second = acquire_durable_parser_hold(db_session, **kwargs)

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
            StorageResourceGuard.object_key == "users/51002/shared.txt",
        )
        .count()
        == 1
    )


def test_namespace_deleting_state_blocks_parser_admission(db_session):
    _profile(db_session)
    namespace = StorageResourceGuard(
        storage_profile_id="durable-hold-admission-profile",
        identity_version=1,
        scope="namespace",
        namespace_key="users/51003/",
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
            namespace_key="users/51003/",
            object_key="users/51003/source.txt",
        )


def test_object_deleting_state_blocks_parser_admission(db_session):
    _profile(db_session)
    namespace = StorageResourceGuard(
        storage_profile_id="durable-hold-admission-profile",
        identity_version=1,
        scope="namespace",
        namespace_key="users/51004/",
        state="active",
        generation=0,
    )
    db_session.add(namespace)
    db_session.flush()
    object_guard = StorageResourceGuard(
        storage_profile_id="durable-hold-admission-profile",
        identity_version=1,
        scope="object",
        namespace_key="users/51004/",
        object_key="users/51004/source.txt",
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
            namespace_key="users/51004/",
            object_key="users/51004/source.txt",
        )



def test_concurrent_admissions_create_one_guard_pair_and_two_holds(db_session):
    """Independent PostgreSQL sessions serialize on namespace then object rows."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    engine = db_session.get_bind().engine
    profile_id = f"concurrent-{uuid4().hex}"
    setup = sessionmaker(bind=engine)()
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
    setup.commit()
    setup.close()

    barrier = Barrier(2)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def admit(job_id):
        session = factory()
        try:
            barrier.wait(timeout=5)
            hold = acquire_durable_parser_hold(
                session,
                storage_profile_id=profile_id,
                namespace_key="users/concurrent/",
                object_key="users/concurrent/shared.bin",
                processing_job_id=job_id,
            )
            result = (hold.id, hold.storage_resource_guard_id)
            session.commit()
            return result
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(admit, "concurrent-job-1")
        second_future = pool.submit(admit, "concurrent-job-2")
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
    finally:
        verify.close()
