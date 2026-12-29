"""Tests for durable storage cleanup processing and safe local paths."""
from datetime import datetime, timedelta, timezone

import pytest

from app import tasks
from app.config import settings as app_settings
from app.models.storage_cleanup_outbox import StorageCleanupOutbox
from app.models.upload_cleanup_intent import UploadCleanupIntent
from app.models.upload_lease import UploadLease




def _clear_pending_cleanup_rows(db):
    """Keep worker tests isolated from durable intents created by API tests."""
    db.query(StorageCleanupOutbox).filter(
        StorageCleanupOutbox.status.in_(("pending", "running"))
    ).update(
        {"status": "completed", "locked_at": None, "lease_token": None},
        synchronize_session=False,
    )
    db.commit()


def _worker_session_factory(db_session):
    from sqlalchemy.orm import sessionmaker

    connection = db_session.connection()
    factory = sessionmaker(
        bind=connection,
        join_transaction_mode="create_savepoint",
    )
    return factory



def _active_storage_profile_id(db):
    """Persist the active profile so worker fixtures satisfy the provenance FK."""
    from app.models.storage_profile import StorageProfile
    from app.services.storage_profiles import active_storage_profile_identity

    profile_id, identity = active_storage_profile_identity()
    if db.get(StorageProfile, profile_id) is None:
        db.add(StorageProfile(id=profile_id, **identity))
        db.flush()
    return profile_id


def test_storage_cleanup_worker_marks_successful_item_completed(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654321,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    performed = []
    monkeypatch.setattr(
        tasks,
        "_perform_storage_cleanup",
        lambda *args: performed.append(args),
    )

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "completed"
    assert saved.completed_at is not None
    assert saved.attempt_count == 1
    assert len(performed) == 1


def test_storage_cleanup_worker_schedules_retry_after_storage_failure(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654322,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))

    def fail_storage(*_args):
        raise OSError("temporary storage outage")

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", fail_storage)

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "pending"
    assert saved.locked_at is None
    assert saved.attempt_count == 1
    assert saved.available_at > datetime.now(timezone.utc)
    assert "temporary storage outage" in saved.last_error


def test_storage_cleanup_rejects_local_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    try:
        tasks._storage_cleanup_fallback_path("../outside.txt")
    except RuntimeError as exc:
        assert "escaped UPLOAD_DIR" in str(exc)
    else:
        raise AssertionError("path traversal should be rejected")


def test_local_user_prefix_cleanup_removes_only_user_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    user_dir = tmp_path / "42"
    user_dir.mkdir()
    (user_dir / "upload.bin").write_bytes(b"temporary")
    other_dir = tmp_path / "43"
    other_dir.mkdir()
    (other_dir / "keep.bin").write_bytes(b"keep")
    from app.services.storage_profiles import active_storage_profile_identity
    profile_id, _identity = active_storage_profile_identity()

    tasks._perform_storage_cleanup("delete_user_prefix", 42, None, None, profile_id)

    assert not user_dir.exists()
    assert (other_dir / "keep.bin").exists()



def test_user_prefix_cleanup_defers_when_reader_lease_is_active(tmp_path, monkeypatch):
    from app.services import file_read_leases, storage

    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    user_dir = tmp_path / "42"
    user_dir.mkdir()
    (user_dir / "active.bin").write_bytes(b"keep while reading")
    monkeypatch.setattr(file_read_leases, "has_active_user_read_leases", lambda _user_id: True)
    storage_calls = []
    monkeypatch.setattr(storage, "delete_user_objects", lambda user_id, **_kwargs: storage_calls.append(user_id))
    from app.services.storage_profiles import active_storage_profile_identity
    profile_id, _identity = active_storage_profile_identity()

    with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
        tasks._perform_storage_cleanup(
            "delete_user_prefix", 42, None, None, profile_id
        )

    assert user_dir.exists()
    assert (user_dir / "active.bin").exists()
    assert storage_calls == []


def test_active_reader_deferral_does_not_consume_cleanup_retry_budget(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    from app.services.file_read_leases import ActiveFileReadLeaseError

    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654329,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="pending",
        attempt_count=4,
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id
    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    monkeypatch.setattr(
        tasks,
        "_perform_storage_cleanup",
        lambda *_args: (_ for _ in ()).throw(
            ActiveFileReadLeaseError("active reader")
        ),
    )

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "pending"
    assert saved.attempt_count == 4
    assert saved.locked_at is None
    assert saved.available_at > datetime.now(timezone.utc)


def test_storage_cleanup_worker_quarantines_expired_running_lease(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654324,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="running",
        attempt_count=1,
        available_at=datetime.now(timezone.utc) - timedelta(minutes=16),
        locked_at=datetime.now(timezone.utc) - timedelta(minutes=16),
        lease_token="worker-a-lease",
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    performed = []
    monkeypatch.setattr(
        tasks,
        "_perform_storage_cleanup",
        lambda *args: performed.append(args),
    )

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 0
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "unresolved"
    assert saved.attempt_count == 1
    assert saved.locked_at is None
    assert saved.lease_token is None
    assert "external deletion may still be in flight" in saved.last_error
    assert performed == []


def test_local_file_cleanup_is_idempotent_when_object_is_already_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    for name in ("S3_BUCKET", "S3_ENDPOINT_URL", "S3_REGION", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"):
        monkeypatch.setattr(app_settings, name, None)

    missing_path = "42/already-deleted.txt"
    from app.services.storage_profiles import active_storage_profile_identity
    profile_id, _identity = active_storage_profile_identity()
    tasks._perform_storage_cleanup(
        "delete_file", None, "users/42/already-deleted.txt", missing_path, profile_id
    )
    tasks._perform_storage_cleanup(
        "delete_file", None, "users/42/already-deleted.txt", missing_path, profile_id
    )
    assert not (tmp_path / missing_path).exists()

def test_storage_cleanup_moves_repeated_failures_to_dead_letter(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654323,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="pending",
        attempt_count=11,
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    monkeypatch.setattr(
        tasks,
        "_perform_storage_cleanup",
        lambda *_args: (_ for _ in ()).throw(OSError("persistent storage failure")),
    )

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "failed"
    assert saved.attempt_count == 12
    assert saved.locked_at is None


def test_stale_worker_cannot_mark_reclaimed_item_completed(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654325,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id
    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))

    def reclaim_during_storage_io(*_args):
        current = db_session.get(StorageCleanupOutbox, row_id)
        current.status = "running"
        current.lease_token = "worker-b-lease"
        current.locked_at = datetime.now(timezone.utc)
        db_session.commit()

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", reclaim_during_storage_io)
    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "running"
    assert saved.lease_token == "worker-b-lease"
    assert saved.completed_at is None


def test_stale_worker_cannot_schedule_retry_after_lease_reclaim(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654326,
        storage_profile_id=_active_storage_profile_id(db_session),
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id
    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))

    def reclaim_then_fail(*_args):
        current = db_session.get(StorageCleanupOutbox, row_id)
        current.status = "running"
        current.lease_token = "worker-b-lease"
        current.locked_at = datetime.now(timezone.utc)
        db_session.commit()
        raise OSError("stale worker failure")

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", reclaim_then_fail)
    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "running"
    assert saved.lease_token == "worker-b-lease"
    assert saved.last_error is None


def test_postgres_independent_workers_quarantine_expired_cleanup_lease(monkeypatch):
    """A second worker must not repeat external deletion after a timeout."""
    from app.database import SessionLocal as IndependentSessionLocal

    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654327,
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    with IndependentSessionLocal() as setup_db:
        _clear_pending_cleanup_rows(setup_db)
        row.storage_profile_id = _active_storage_profile_id(setup_db)
        setup_db.add(row)
        setup_db.commit()
        row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", IndependentSessionLocal)
    calls = {"count": 0}

    def storage_io(*_args):
        calls["count"] += 1
        if calls["count"] == 1:
            # Expire A's lease from another independent connection. Worker B
            # must quarantine the row, not issue a second external delete.
            with IndependentSessionLocal() as expiry_db:
                current = expiry_db.get(StorageCleanupOutbox, row_id)
                current.locked_at = datetime.now(timezone.utc) - timedelta(minutes=16)
                expiry_db.commit()
            assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 0

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", storage_io)
    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    assert calls["count"] == 1

    with IndependentSessionLocal() as verify_db:
        saved = verify_db.get(StorageCleanupOutbox, row_id)
        assert saved.status == "unresolved"
        assert saved.attempt_count == 1
        assert saved.lease_token is None
        assert saved.locked_at is None
        assert saved.completed_at is None
        assert "external deletion may still be in flight" in saved.last_error


def test_postgres_independent_workers_quarantine_before_stale_failure(monkeypatch):
    """A late failure cannot make an uncertain external delete retryable."""
    from app.database import SessionLocal as IndependentSessionLocal

    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654328,
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    with IndependentSessionLocal() as setup_db:
        _clear_pending_cleanup_rows(setup_db)
        row.storage_profile_id = _active_storage_profile_id(setup_db)
        setup_db.add(row)
        setup_db.commit()
        row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", IndependentSessionLocal)
    calls = {"count": 0}

    def storage_io(*_args):
        calls["count"] += 1
        if calls["count"] == 1:
            with IndependentSessionLocal() as expiry_db:
                current = expiry_db.get(StorageCleanupOutbox, row_id)
                current.locked_at = datetime.now(timezone.utc) - timedelta(minutes=16)
                expiry_db.commit()
            assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 0
            raise OSError("late stale worker failure")

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", storage_io)
    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    assert calls["count"] == 1

    with IndependentSessionLocal() as verify_db:
        saved = verify_db.get(StorageCleanupOutbox, row_id)
        assert saved.status == "unresolved"
        assert saved.attempt_count == 1
        assert saved.lease_token is None
        assert saved.last_error is not None
        assert "external deletion may still be in flight" in saved.last_error
        assert saved.completed_at is None



def test_postgres_two_workers_claim_distinct_outbox_rows_concurrently(monkeypatch):
    """Two real worker threads should claim separate due rows without duplication."""
    from threading import Barrier, Thread

    import pytest
    from app.database import SessionLocal as IndependentSessionLocal

    with IndependentSessionLocal() as setup_db:
        _clear_pending_cleanup_rows(setup_db)
        if setup_db.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL SKIP LOCKED behavior is required")
        active_profile_id = _active_storage_profile_id(setup_db)
        rows = [
            StorageCleanupOutbox(
                operation="delete_user_prefix",
                user_id=987654329 + index,
                storage_profile_id=active_profile_id,
                status="pending",
                available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
            for index in range(2)
        ]
        setup_db.add_all(rows)
        setup_db.commit()
        row_ids = [row.id for row in rows]

    monkeypatch.setattr(tasks, "SessionLocal", IndependentSessionLocal)
    storage_barrier = Barrier(2)
    claimed_user_ids = []
    worker_results = []
    worker_errors = []

    def fake_storage_cleanup(
        _operation, user_id, _object_key, _fallback_path,
        _storage_profile_id=None, _file_attachment_id=None,
    ):
        claimed_user_ids.append(user_id)
        storage_barrier.wait(timeout=15)

    def run_worker():
        try:
            worker_results.append(tasks._run_storage_cleanup_outbox_batch(batch_size=1))
        except BaseException as exc:
            worker_errors.append(exc)

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", fake_storage_cleanup)
    workers = [Thread(target=run_worker, daemon=True) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=25)

        assert all(not worker.is_alive() for worker in workers), "workers did not finish"
        assert worker_errors == []
        assert worker_results == [1, 1]
        assert sorted(claimed_user_ids) == [987654329, 987654330]
        with IndependentSessionLocal() as verify_db:
            saved = (
                verify_db.query(StorageCleanupOutbox)
                .filter(StorageCleanupOutbox.id.in_(row_ids))
                .order_by(StorageCleanupOutbox.id)
                .all()
            )
            assert len(saved) == 2
            assert all(row.status == "completed" for row in saved)
            assert all(row.attempt_count == 1 for row in saved)
    finally:
        storage_barrier.abort()
        for worker in workers:
            worker.join(timeout=5)
        with IndependentSessionLocal() as cleanup_db:
            cleanup_db.query(StorageCleanupOutbox).filter(
                StorageCleanupOutbox.id.in_(row_ids)
            ).delete(synchronize_session=False)
            cleanup_db.commit()



def test_postgres_quarantines_cleanup_after_completion_commit_fails(monkeypatch):
    """An uncertain external delete is quarantined, never automatically repeated."""
    import pytest
    from app.database import SessionLocal as IndependentSessionLocal

    with IndependentSessionLocal() as setup_db:
        if setup_db.get_bind().dialect.name != "postgresql":
            pytest.skip("Independent PostgreSQL sessions are required")
        row = StorageCleanupOutbox(
            operation="delete_user_prefix",
            user_id=987654331,
            storage_profile_id=_active_storage_profile_id(setup_db),
            status="pending",
            available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        setup_db.add(row)
        setup_db.commit()
        row_id = row.id

    try:
        session_count = {"value": 0}

        def fail_completion_commit_once():
            session = IndependentSessionLocal()
            session_count["value"] += 1
            if session_count["value"] == 2:
                original_commit = session.commit

                def fail_once():
                    session.commit = original_commit
                    raise OSError("simulated completion persistence failure")

                session.commit = fail_once
            return session

        cleanup_calls = []
        monkeypatch.setattr(tasks, "SessionLocal", fail_completion_commit_once)
        monkeypatch.setattr(
            tasks,
            "_perform_storage_cleanup",
            lambda *args: cleanup_calls.append(args),
        )

        assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
        with IndependentSessionLocal() as verify_db:
            saved = verify_db.get(StorageCleanupOutbox, row_id)
            assert saved.status == "running"
            assert saved.lease_token
            assert saved.completed_at is None

        # Simulate the worker being unavailable until its 15-minute lease expires.
        with IndependentSessionLocal() as expiry_db:
            saved = expiry_db.get(StorageCleanupOutbox, row_id)
            saved.locked_at = datetime.now(timezone.utc) - timedelta(minutes=16)
            expiry_db.commit()

        monkeypatch.setattr(tasks, "SessionLocal", IndependentSessionLocal)
        assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 0
        assert len(cleanup_calls) == 1

        with IndependentSessionLocal() as verify_db:
            saved = verify_db.get(StorageCleanupOutbox, row_id)
            assert saved.status == "unresolved"
            assert saved.attempt_count == 1
            assert saved.lease_token is None
            assert saved.locked_at is None
            assert saved.completed_at is None
            assert "external deletion may still be in flight" in saved.last_error

    finally:
        with IndependentSessionLocal() as cleanup_db:
            cleanup_db.query(StorageCleanupOutbox).filter(
                StorageCleanupOutbox.id == row_id
            ).delete(synchronize_session=False)
            cleanup_db.commit()
def test_file_cleanup_fails_closed_when_active_profile_changed(
    tmp_path, monkeypatch
):
    """Never delete a persisted object through a different active backend."""
    from app import tasks
    from app.services import storage as storage_service

    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(app_settings, name, "")

    calls = []
    monkeypatch.setattr(
        storage_service,
        "delete_file",
        lambda *args, **_kwargs: calls.append(args),
    )
    try:
        tasks._perform_storage_cleanup(
            "delete_file",
            None,
            "users/42/file.txt",
            "42/file.txt",
            "0" * 64,
        )
    except RuntimeError as exc:
        assert "not active on this worker" in str(exc)
    else:
        raise AssertionError("cleanup must fail closed for a mismatched profile")
    assert calls == []



def test_file_delete_storage_failure_preserves_metadata_until_retry_succeeds(
    client, db_session, tmp_path, monkeypatch
):
    """A failed object deletion keeps the attachment and dependent rows intact."""
    from app.models.conversation import Conversation
    from app.models.conversation_file_link import ConversationFileLink
    from app.models.file_attachment import FileAttachment
    from app.models.file_chunk import FileChunk
    from app.models.storage_cleanup_outbox import StorageCleanupOutbox
    from app.models.user import User
    from app.routers import files as files_router

    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(
        files_router, "dispatch_storage_cleanup", lambda: None
    )

    email = "cleanup-retry-preserves-data@example.com"
    password = "StrongPass123"
    client.post("/auth/register", json={"email": email, "password": password})
    login = client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {client.cookies.get('access_token')}"}

    uploaded = client.post(
        "/files/upload",
        files={"file": ("retry.txt", b"retryable content", "text/plain")},
        headers=headers,
    )
    assert uploaded.status_code == 201, uploaded.text
    file_id = uploaded.json()["id"]

    owner = db_session.query(User).filter_by(email=email).one()
    conversation = Conversation(
        user_id=owner.id,
        workspace_id=owner.owned_workspaces[0].id,
        title="Cleanup retry test",
    )
    db_session.add(conversation)
    db_session.flush()
    db_session.add(
        ConversationFileLink(conversation_id=conversation.id, file_id=file_id)
    )
    db_session.add(
        FileChunk(file_id=file_id, chunk_index=0, content="indexed content")
    )
    db_session.commit()
    conversation_id = conversation.id

    deleted = client.delete(f"/files/{file_id}", headers=headers)
    assert deleted.status_code == 204

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    storage_calls = []

    def fail_once_then_succeed(*args):
        storage_calls.append(args)
        if len(storage_calls) == 1:
            raise OSError("temporary object-store outage")

    monkeypatch.setattr(tasks, "_perform_storage_cleanup", fail_once_then_succeed)

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    db_session.expire_all()

    attachment = db_session.get(FileAttachment, file_id)
    assert attachment is not None
    assert attachment.deletion_status == "deletion_pending"
    assert db_session.query(FileChunk).filter_by(file_id=file_id).count() == 1
    assert (
        db_session.query(ConversationFileLink)
        .filter_by(file_id=file_id, conversation_id=conversation_id)
        .count()
        == 1
    )
    intent = (
        db_session.query(StorageCleanupOutbox)
        .filter_by(file_attachment_id=file_id)
        .one()
    )
    assert intent.status == "pending"
    assert intent.attempt_count == 1
    assert "temporary object-store outage" in intent.last_error

    # Make the scheduled retry due without sleeping through the backoff.
    intent.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    db_session.expire_all()

    assert db_session.get(FileAttachment, file_id) is None
    assert db_session.query(FileChunk).filter_by(file_id=file_id).count() == 0
    assert (
        db_session.query(ConversationFileLink)
        .filter_by(file_id=file_id, conversation_id=conversation_id)
        .count()
        == 0
    )
    completed = (
        db_session.query(StorageCleanupOutbox)
        .filter_by(file_attachment_id=file_id)
        .one()
    )
    assert completed.status == "completed"
    assert completed.attempt_count == 2
    assert completed.completed_at is not None
    assert len(storage_calls) == 2


def test_account_prefix_cleanup_without_profile_is_quarantined(db_session):
    from app.services.storage_cleanup_outbox import enqueue_user_storage_cleanup

    row = enqueue_user_storage_cleanup(db_session, 987654399)
    db_session.flush()

    assert row.storage_profile_id is None
    assert row.status == "unresolved"
    assert "per-profile inventory" in row.last_error


def test_file_cleanup_without_profile_is_quarantined(db_session, tmp_path, monkeypatch):
    from app.services.storage_cleanup_outbox import enqueue_file_storage_cleanup

    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    row = enqueue_file_storage_cleanup(
        db_session,
        "users/987654399/legacy.bin",
        tmp_path / "987654399" / "legacy.bin",
    )
    db_session.flush()

    assert row.storage_profile_id is None
    assert row.status == "unresolved"
    assert "verified storage provenance" in row.last_error


def test_cleanup_worker_quarantines_pending_row_without_profile_before_storage_io(
    db_session, monkeypatch, tmp_path
):
    """A pending legacy intent without provenance must never reach storage I/O."""
    from app.services import storage as storage_service

    _clear_pending_cleanup_rows(db_session)
    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    user_dir = tmp_path / "987654396"
    user_dir.mkdir()
    (user_dir / "keep.bin").write_bytes(b"must remain")
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654396,
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id

    storage_calls = []
    monkeypatch.setattr(
        storage_service, "delete_user_objects",
        lambda user_id, **_kwargs: storage_calls.append(user_id),
    )
    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=1) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "unresolved"
    assert saved.locked_at is None
    assert saved.lease_token is None
    assert "verified storage-profile provenance" in saved.last_error
    assert user_dir.exists()
    assert (user_dir / "keep.bin").read_bytes() == b"must remain"
    assert storage_calls == []


def test_unresolved_cleanup_rows_are_not_claimed(db_session, monkeypatch):
    _clear_pending_cleanup_rows(db_session)
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654398,
        status="unresolved",
        last_error="legacy provenance missing",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    performed = []
    monkeypatch.setattr(
        tasks,
        "_perform_storage_cleanup",
        lambda *args: performed.append(args),
    )

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 0
    db_session.refresh(row)
    assert row.status == "unresolved"
    assert performed == []


def test_user_prefix_cleanup_refuses_missing_or_mismatched_profile(tmp_path, monkeypatch):
    from app import tasks
    from app.services import storage as storage_service

    monkeypatch.setattr(app_settings, "UPLOAD_DIR", str(tmp_path))
    user_dir = tmp_path / "42"
    user_dir.mkdir()
    (user_dir / "keep.bin").write_bytes(b"must remain")
    calls = []
    monkeypatch.setattr(
        storage_service,
        "delete_user_objects",
        lambda user_id, **_kwargs: calls.append(user_id),
    )

    with pytest.raises(RuntimeError, match="without verified storage-profile"):
        tasks._perform_storage_cleanup("delete_user_prefix", 42, None, None)
    with pytest.raises(RuntimeError, match="not active on this worker"):
        tasks._perform_storage_cleanup(
            "delete_user_prefix", 42, None, None, "0" * 64
        )

    assert user_dir.exists()
    assert (user_dir / "keep.bin").exists()
    assert calls == []


def test_cleanup_worker_quarantines_profile_not_available_on_this_worker(
    db_session, monkeypatch
):
    from app.models.storage_profile import StorageProfile

    _clear_pending_cleanup_rows(db_session)
    profile = StorageProfile(
        id="historical-profile-not-active",
        provider="local",
        root_path="/legacy/storage/root",
    )
    db_session.add(profile)
    db_session.flush()  # Persist the referenced profile before the outbox row.
    row = StorageCleanupOutbox(
        operation="delete_user_prefix",
        user_id=987654397,
        storage_profile_id=profile.id,
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.commit()
    row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 1
    db_session.expire_all()
    saved = db_session.get(StorageCleanupOutbox, row_id)
    assert saved.status == "unresolved"
    assert saved.locked_at is None
    assert saved.lease_token is None
    assert "not active on this worker" in saved.last_error



def test_user_prefix_cleanup_defers_while_upload_admission_is_unresolved(
    db_session, monkeypatch, tmp_path
):
    from app.services import file_read_leases, storage_profiles, storage

    profile_id = _active_storage_profile_id(db_session)
    lease = UploadLease(
        id="admitted-upload-barrier-test",
        user_id=None,
        account_user_id=42,
        storage_profile_id=profile_id,
        object_key="users/42/admitted.bin",
        status="receiving",
        generation=1,
    )
    db_session.add(lease)
    db_session.commit()
    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    monkeypatch.setattr(
        file_read_leases, "has_active_user_read_leases", lambda _user_id: False
    )
    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (profile_id, {"root_path": str(tmp_path)}),
    )
    storage_calls = []
    monkeypatch.setattr(
        storage, "delete_user_objects",
        lambda user_id, **_kwargs: storage_calls.append(user_id),
    )

    with pytest.raises(RuntimeError, match="admitted upload or compensation"):
        tasks._perform_storage_cleanup(
            "delete_user_prefix", 42, None, None, profile_id
        )

    assert storage_calls == []


def test_successful_upload_compensation_outbox_releases_lease_and_intent(
    db_session, monkeypatch
):
    from uuid import uuid4

    _clear_pending_cleanup_rows(db_session)
    profile_id = _active_storage_profile_id(db_session)
    object_key = f"users/42/{uuid4().hex}.bin"
    lease_id = str(uuid4())
    lease = UploadLease(
        id=lease_id,
        user_id=None,
        account_user_id=42,
        storage_profile_id=profile_id,
        object_key=object_key,
        status="cleanup_pending",
        generation=1,
    )
    intent = UploadCleanupIntent(
        id=str(uuid4()),
        idempotency_key=uuid4().hex,
        lease_id=lease_id,
        generation=1,
        object_key=object_key,
        storage_profile_id=profile_id,
        status="pending",
    )
    row = StorageCleanupOutbox(
        operation="delete_file",
        object_key=object_key,
        fallback_path=f"42/{object_key.rsplit('/', 1)[-1]}",
        storage_profile_id=profile_id,
        status="pending",
        available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(lease)
    db_session.flush()  # UploadCleanupIntent.lease_id is an immediate FK.
    db_session.add_all([intent, row])
    db_session.commit()
    row_id = row.id

    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    monkeypatch.setattr(tasks, "_perform_storage_cleanup", lambda *_args: None)

    assert tasks._run_storage_cleanup_outbox_batch(batch_size=5) == 1
    db_session.expire_all()
    assert db_session.get(StorageCleanupOutbox, row_id).status == "completed"
    saved_lease = db_session.get(UploadLease, lease_id)
    saved_intent = db_session.get(UploadCleanupIntent, intent.id)
    assert saved_lease.status == "cleaned"
    assert saved_intent.status == "completed"
    assert saved_intent.completed_at is not None


def test_account_cleanup_includes_upload_lease_profile_and_unknown_provenance(
    db_session
):
    from uuid import uuid4

    from app.services.storage_cleanup_outbox import enqueue_account_storage_cleanup

    profile_id = _active_storage_profile_id(db_session)
    known = UploadLease(
        id=str(uuid4()),
        user_id=None,
        account_user_id=54321,
        storage_profile_id=profile_id,
        object_key="users/54321/known.bin",
        status="committed",
        generation=1,
    )
    unknown = UploadLease(
        id=str(uuid4()),
        user_id=None,
        account_user_id=54321,
        storage_profile_id=None,
        object_key="users/54321/unknown.bin",
        status="cleanup_pending",
        generation=1,
    )
    db_session.add_all([known, unknown])
    db_session.flush()

    rows = enqueue_account_storage_cleanup(db_session, 54321)
    db_session.flush()

    assert any(
        row.storage_profile_id == profile_id and row.status == "pending"
        for row in rows
    )
    assert any(
        row.storage_profile_id is None and row.status == "unresolved"
        for row in rows
    )


def test_user_prefix_cleanup_defers_for_pending_upload_cleanup_intent(
    db_session, monkeypatch, tmp_path
):
    from uuid import uuid4

    from app.services import file_read_leases, storage, storage_profiles

    profile_id = _active_storage_profile_id(db_session)
    intent = UploadCleanupIntent(
        id=str(uuid4()),
        idempotency_key=uuid4().hex,
        lease_id=None,
        generation=None,
        object_key="users/43/pending-compensation.bin",
        storage_profile_id=profile_id,
        status="pending",
    )
    db_session.add(intent)
    db_session.commit()
    monkeypatch.setattr(tasks, "SessionLocal", _worker_session_factory(db_session))
    monkeypatch.setattr(
        file_read_leases, "has_active_user_read_leases", lambda _user_id: False
    )
    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (profile_id, {"root_path": str(tmp_path)}),
    )
    storage_calls = []
    monkeypatch.setattr(
        storage, "delete_user_objects",
        lambda user_id, **_kwargs: storage_calls.append(user_id),
    )

    with pytest.raises(RuntimeError, match="admitted upload or compensation"):
        tasks._perform_storage_cleanup("delete_user_prefix", 43, None, None, profile_id)

    assert storage_calls == []
