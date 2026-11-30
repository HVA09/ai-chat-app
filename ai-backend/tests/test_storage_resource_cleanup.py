"""Tests for persistent cleanup fences shared with parser admission."""
import pytest

from app.models.storage_profile import StorageProfile
from app.models.storage_resource_guard import StorageResourceGuard
from app.services.durable_parser_holds import (
    ParserAdmissionBlockedError,
    acquire_durable_parser_hold,
)
from app.services.storage_resource_cleanup import (
    ActiveDurableParserHoldError,
    ResourceCleanupFence,
    ResourceCleanupInProgressError,
    StaleResourceCleanupFenceError,
    begin_storage_cleanup,
    mark_storage_cleanup_complete,
)


PROFILE_ID = "storage-cleanup-fence-test-profile"


def _profile(db_session):
    db_session.add(
        StorageProfile(
            id=PROFILE_ID,
            provider="s3",
            bucket="cleanup-fence-test",
            endpoint_url="https://storage.invalid",
            region="test-region",
            root_path=None,
            credential_ref="test-credential-reference",
        )
    )
    db_session.flush()


def _object_hold(db_session, namespace_key="users/62001/", object_key="users/62001/a.txt"):
    return acquire_durable_parser_hold(
        db_session,
        storage_profile_id=PROFILE_ID,
        namespace_key=namespace_key,
        object_key=object_key,
        processing_job_id="cleanup-fence-test-job",
    )


def test_file_cleanup_is_blocked_by_preparing_parser_hold(db_session):
    _profile(db_session)
    _object_hold(db_session)

    with pytest.raises(ActiveDurableParserHoldError):
        begin_storage_cleanup(
            db_session,
            storage_profile_id=PROFILE_ID,
            namespace_key="users/62001/",
            object_key="users/62001/a.txt",
            cleanup_outbox_id=62001,
        )


def test_prefix_cleanup_is_blocked_by_unresolved_hold_on_any_object(db_session):
    _profile(db_session)
    hold = _object_hold(
        db_session,
        namespace_key="users/62002/",
        object_key="users/62002/other.txt",
    )
    hold.state = "unresolved"
    db_session.flush()

    with pytest.raises(ActiveDurableParserHoldError):
        begin_storage_cleanup(
            db_session,
            storage_profile_id=PROFILE_ID,
            namespace_key="users/62002/",
            cleanup_outbox_id=62002,
        )


def test_object_cleanup_persists_deleting_fence_and_blocks_new_parser_holds(db_session):
    _profile(db_session)
    fence = begin_storage_cleanup(
        db_session,
        storage_profile_id=PROFILE_ID,
        namespace_key="users/62003/",
        object_key="users/62003/a.txt",
        cleanup_outbox_id=62003,
    )

    guard = db_session.get(StorageResourceGuard, fence.guard_id)
    assert guard is not None
    assert guard.state == "deleting"
    assert guard.generation == fence.generation
    assert guard.transition_token == fence.transition_token

    with pytest.raises(ParserAdmissionBlockedError, match="object"):
        acquire_durable_parser_hold(
            db_session,
            storage_profile_id=PROFILE_ID,
            namespace_key="users/62003/",
            object_key="users/62003/a.txt",
        )


def test_cleanup_completion_requires_exact_generation_and_token(db_session):
    _profile(db_session)
    fence = begin_storage_cleanup(
        db_session,
        storage_profile_id=PROFILE_ID,
        namespace_key="users/62004/",
        object_key="users/62004/a.txt",
        cleanup_outbox_id=62004,
    )
    stale = ResourceCleanupFence(
        guard_id=fence.guard_id,
        scope=fence.scope,
        generation=fence.generation,
        transition_token="stale-transition-token",
    )

    with pytest.raises(StaleResourceCleanupFenceError):
        mark_storage_cleanup_complete(db_session, stale)

    mark_storage_cleanup_complete(db_session, fence)
    guard = db_session.get(StorageResourceGuard, fence.guard_id)
    assert guard.state == "deleted"
    assert guard.transition_token is None


def test_same_outbox_retry_reuses_persisted_cleanup_fence(db_session):
    _profile(db_session)
    kwargs = {
        "storage_profile_id": PROFILE_ID,
        "namespace_key": "users/62005/",
        "object_key": "users/62005/a.txt",
        "cleanup_outbox_id": 62005,
    }

    first = begin_storage_cleanup(db_session, **kwargs)
    second = begin_storage_cleanup(db_session, **kwargs)

    assert second.guard_id == first.guard_id
    assert second.generation == first.generation
    assert second.transition_token == first.transition_token


def test_different_cleanup_cannot_take_over_deleting_object(db_session):
    _profile(db_session)
    begin_storage_cleanup(
        db_session,
        storage_profile_id=PROFILE_ID,
        namespace_key="users/62006/",
        object_key="users/62006/a.txt",
        cleanup_outbox_id=62006,
    )

    with pytest.raises(ResourceCleanupInProgressError):
        begin_storage_cleanup(
            db_session,
            storage_profile_id=PROFILE_ID,
            namespace_key="users/62006/",
            object_key="users/62006/a.txt",
            cleanup_outbox_id=99999,
        )


def test_prefix_cleanup_waits_for_object_cleanup_in_progress(db_session):
    _profile(db_session)
    begin_storage_cleanup(
        db_session,
        storage_profile_id=PROFILE_ID,
        namespace_key="users/62007/",
        object_key="users/62007/a.txt",
        cleanup_outbox_id=62007,
    )

    with pytest.raises(ResourceCleanupInProgressError, match="object cleanup"):
        begin_storage_cleanup(
            db_session,
            storage_profile_id=PROFILE_ID,
            namespace_key="users/62007/",
            cleanup_outbox_id=72007,
        )

def test_object_cleanup_rejects_empty_object_identity(db_session):
    _profile(db_session)

    with pytest.raises(ValueError, match="non-empty"):
        begin_storage_cleanup(
            db_session,
            storage_profile_id=PROFILE_ID,
            namespace_key="users/62008/",
            object_key="",
            cleanup_outbox_id=62008,
        )

def test_file_cleanup_worker_persists_fence_before_io_and_completes_it(
    db_session, monkeypatch, tmp_path
):
    from sqlalchemy.orm import sessionmaker

    from app import tasks
    from app.config import settings
    from app.models.storage_resource_guard import StorageResourceGuard
    from app.services import storage

    profile_id = "worker-cleanup-local-profile"
    db_session.add(
        StorageProfile(
            id=profile_id,
            provider="local",
            bucket=None,
            endpoint_url=None,
            region=None,
            root_path=str(tmp_path),
            credential_ref=None,
        )
    )
    db_session.flush()

    connection = db_session.connection()
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(
        "app.services.storage_profiles.active_storage_profile_identity",
        lambda: (profile_id, {"provider": "local", "root_path": str(tmp_path)}),
    )
    deleted = []
    monkeypatch.setattr(storage, "delete_file", lambda key, path: deleted.append((key, path)))

    tasks._perform_storage_cleanup(
        "delete_file",
        None,
        "users/62009/a.txt",
        "62009/a.txt",
        profile_id,
        None,
        62009,
    )

    guard = (
        db_session.query(StorageResourceGuard)
        .filter(
            StorageResourceGuard.storage_profile_id == profile_id,
            StorageResourceGuard.scope == "object",
            StorageResourceGuard.object_key == "users/62009/a.txt",
        )
        .one()
    )
    assert guard.state == "deleted"
    assert guard.transition_token is None
    assert len(deleted) == 1
    assert deleted[0][0] == "users/62009/a.txt"


def test_failed_file_cleanup_keeps_fence_and_retry_reuses_same_generation(
    db_session, monkeypatch, tmp_path
):
    from sqlalchemy.orm import sessionmaker

    from app import tasks
    from app.config import settings
    from app.models.storage_resource_guard import StorageResourceGuard
    from app.services import storage

    profile_id = "worker-cleanup-retry-profile"
    db_session.add(
        StorageProfile(
            id=profile_id,
            provider="local",
            bucket=None,
            endpoint_url=None,
            region=None,
            root_path=str(tmp_path),
            credential_ref=None,
        )
    )
    db_session.flush()

    connection = db_session.connection()
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(
        "app.services.storage_profiles.active_storage_profile_identity",
        lambda: (profile_id, {"provider": "local", "root_path": str(tmp_path)}),
    )
    calls = {"count": 0}

    def fail_once(_key, _path):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("simulated storage failure")

    monkeypatch.setattr(storage, "delete_file", fail_once)
    args = (
        "delete_file",
        None,
        "users/62010/a.txt",
        "62010/a.txt",
        profile_id,
        None,
        62010,
    )
    with pytest.raises(OSError, match="simulated storage failure"):
        tasks._perform_storage_cleanup(*args)

    guard = (
        db_session.query(StorageResourceGuard)
        .filter(
            StorageResourceGuard.storage_profile_id == profile_id,
            StorageResourceGuard.scope == "object",
            StorageResourceGuard.object_key == "users/62010/a.txt",
        )
        .one()
    )
    assert guard.state == "deleting"
    first_generation = guard.generation
    first_token = guard.transition_token

    tasks._perform_storage_cleanup(*args)
    db_session.refresh(guard)
    assert guard.state == "deleted"
    assert guard.generation == first_generation
    assert guard.transition_token is None
    assert calls["count"] == 2

def test_user_prefix_cleanup_worker_fences_namespace_and_completes(
    db_session, monkeypatch, tmp_path
):
    from sqlalchemy.orm import sessionmaker

    from app import tasks
    from app.config import settings
    from app.models.storage_resource_guard import StorageResourceGuard
    from app.services import file_read_leases, storage

    profile_id = "worker-prefix-local-profile"
    db_session.add(
        StorageProfile(
            id=profile_id,
            provider="local",
            bucket=None,
            endpoint_url=None,
            region=None,
            root_path=str(tmp_path),
            credential_ref=None,
        )
    )
    db_session.flush()
    connection = db_session.connection()
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(
        "app.services.storage_profiles.active_storage_profile_identity",
        lambda: (profile_id, {"provider": "local", "root_path": str(tmp_path)}),
    )
    monkeypatch.setattr(file_read_leases, "has_active_user_read_leases", lambda _user_id: False)
    storage_calls = []
    monkeypatch.setattr(storage, "delete_user_objects", lambda user_id: storage_calls.append(user_id))

    tasks._perform_storage_cleanup(
        "delete_user_prefix", 62011, None, None, profile_id, None, 62011
    )

    guard = (
        db_session.query(StorageResourceGuard)
        .filter(
            StorageResourceGuard.storage_profile_id == profile_id,
            StorageResourceGuard.scope == "namespace",
            StorageResourceGuard.namespace_key == "users/62011/",
        )
        .one()
    )
    assert guard.state == "deleted"
    assert guard.transition_token is None
    assert storage_calls == [62011]


def test_user_prefix_cleanup_keeps_fence_when_reader_is_active_then_retries(
    db_session, monkeypatch, tmp_path
):
    from sqlalchemy.orm import sessionmaker

    from app import tasks
    from app.config import settings
    from app.models.storage_resource_guard import StorageResourceGuard
    from app.services import file_read_leases, storage

    profile_id = "worker-prefix-retry-profile"
    db_session.add(
        StorageProfile(
            id=profile_id,
            provider="local",
            bucket=None,
            endpoint_url=None,
            region=None,
            root_path=str(tmp_path),
            credential_ref=None,
        )
    )
    db_session.flush()
    connection = db_session.connection()
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(
        "app.services.storage_profiles.active_storage_profile_identity",
        lambda: (profile_id, {"provider": "local", "root_path": str(tmp_path)}),
    )
    active = {"value": True}
    monkeypatch.setattr(
        file_read_leases, "has_active_user_read_leases",
        lambda _user_id: active["value"],
    )
    calls = []
    monkeypatch.setattr(storage, "delete_user_objects", lambda user_id: calls.append(user_id))
    args = ("delete_user_prefix", 62012, None, None, profile_id, None, 62012)

    with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
        tasks._perform_storage_cleanup(*args)

    guard = (
        db_session.query(StorageResourceGuard)
        .filter(
            StorageResourceGuard.storage_profile_id == profile_id,
            StorageResourceGuard.scope == "namespace",
            StorageResourceGuard.namespace_key == "users/62012/",
        )
        .one()
    )
    assert guard.state == "deleting"
    generation = guard.generation
    token = guard.transition_token
    assert calls == []

    active["value"] = False
    tasks._perform_storage_cleanup(*args)
    db_session.refresh(guard)
    assert guard.state == "deleted"
    assert guard.generation == generation
    assert guard.transition_token is None
    assert calls == [62012]
