"""Tests for reader-lease streaming lifecycle."""
from threading import Event, Thread
import time

import pytest

from app.services import file_read_leases
from app.services.file_read_leases import ReaderLeaseHandle


class BlockingBody:
    def __init__(self):
        self.started = Event()
        self.resume = Event()
        self.closed = False
        self.finished = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.finished:
            raise StopIteration
        self.started.set()
        self.resume.wait(timeout=2)
        self.finished = True
        if self.closed:
            raise StopIteration
        return b"chunk"

    def close(self):
        self.closed = True
        self.resume.set()


def test_stream_lease_heartbeat_runs_while_storage_read_is_blocked(monkeypatch):
    body = BlockingBody()
    renewals = []
    releases = []
    monkeypatch.setattr(
        file_read_leases,
        "renew_file_read_lease",
        lambda lease_id, **_kwargs: renewals.append(lease_id) or True,
    )
    monkeypatch.setattr(
        file_read_leases,
        "release_file_read_lease",
        lambda lease_id, **_kwargs: releases.append(lease_id),
    )

    stream = file_read_leases.stream_file_with_lease(body, ReaderLeaseHandle("lease-1", 1), heartbeat_interval=0.01)
    received = []
    consumer = Thread(target=lambda: received.extend(stream))
    consumer.start()
    assert body.started.wait(timeout=1)
    time.sleep(0.06)
    assert renewals
    body.resume.set()
    consumer.join(timeout=1)

    assert not consumer.is_alive()
    assert received == [b"chunk"]
    assert releases == ["lease-1"]
    assert body.closed


def test_stream_stops_when_lease_heartbeat_cannot_renew(monkeypatch):
    body = BlockingBody()
    releases = []
    monkeypatch.setattr(file_read_leases, "renew_file_read_lease", lambda _lease_id, **_kwargs: False)
    monkeypatch.setattr(
        file_read_leases,
        "release_file_read_lease",
        lambda lease_id, **_kwargs: releases.append(lease_id),
    )
    stream = file_read_leases.stream_file_with_lease(body, ReaderLeaseHandle("lease-2", 2), heartbeat_interval=0.01)
    errors = []

    def consume():
        try:
            list(stream)
        except RuntimeError as exc:
            errors.append(str(exc))

    consumer = Thread(target=consume)
    consumer.start()
    assert body.started.wait(timeout=1)
    consumer.join(timeout=1)

    assert not consumer.is_alive()
    assert body.closed
    assert errors == ["File read lease could not be renewed"]
    assert releases == ["lease-2"]



def test_stream_keeps_lease_when_heartbeat_worker_does_not_stop(monkeypatch):
    body = BlockingBody()
    releases = []
    unresolved = []

    class StuckWorker:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            return None

        def join(self, timeout=None):
            assert timeout == 2.0

        def is_alive(self):
            return True

    monkeypatch.setattr(file_read_leases, "Thread", StuckWorker)
    monkeypatch.setattr(
        file_read_leases,
        "release_file_read_lease",
        lambda lease_id, **_kwargs: releases.append(lease_id),
    )
    monkeypatch.setattr(
        file_read_leases,
        "mark_file_read_lease_unresolved",
        lambda lease_id, **kwargs: unresolved.append((lease_id, kwargs["reason"])),
    )

    stream = file_read_leases.stream_file_with_lease(
        body, ReaderLeaseHandle("lease-stuck-heartbeat", 3), heartbeat_interval=0.01
    )
    assert list(stream) == [b"chunk"]
    assert body.closed
    assert releases == []
    assert unresolved == [("lease-stuck-heartbeat", "heartbeat_worker_did_not_stop")]



def test_committed_account_deletion_preserves_reader_lease_until_prefix_cleanup(
    db_session, monkeypatch,
):
    """Verify durable lease evidence across account cascades using committed sessions."""
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    from app.models.file_attachment import FileAttachment
    from app.models.storage_profile import StorageProfile

    # Use the same test-configured engine as the suite, but independent,
    # committed sessions rather than importing pytest's conftest module.
    TestingSessionLocal = sessionmaker(
        bind=engine, autocommit=False, autoflush=False
    )
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.user import User
    from app.routers import users as users_router
    from app.schemas.user import DeleteAccountRequest
    from app.services import file_read_leases
    from app.tasks import _perform_storage_cleanup

    monkeypatch.setattr(file_read_leases, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(users_router, "verify_password", lambda *_args: True)
    profile_id = f"reader-test-{uuid4().hex}"
    from app.services import storage_profiles
    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (profile_id, {"provider": "local", "root_path": "/tmp"}),
    )
    monkeypatch.setattr(users_router, "dispatch_storage_cleanup", lambda: None)

    setup_db = TestingSessionLocal()
    user = User(
        email="reader-lease-account-delete@example.com",
        hashed_password="test-hash",
    )
    setup_db.add(user)
    setup_db.add(StorageProfile(id=profile_id, provider="local", root_path="/tmp"))
    setup_db.flush()
    attachment = FileAttachment(
        user_id=user.id,
        storage_profile_id=profile_id,
        original_filename="active.txt",
        stored_filename="reader-lease-account-delete.txt",
        object_key=f"users/{user.id}/reader-lease-account-delete.txt",
        content_type="text/plain",
        size_bytes=12,
    )
    setup_db.add(attachment)
    setup_db.flush()
    user_id = user.id
    setup_db.add(
        FileAttachmentReadLease(
            id="committed-account-delete-lease",
            file_attachment_id=attachment.id,
            user_id=user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
    )
    setup_db.commit()
    setup_db.close()

    delete_db = TestingSessionLocal()
    try:
        deleting_user = delete_db.get(User, user_id)
        assert deleting_user is not None
        users_router.delete_account(
            DeleteAccountRequest(password="verified-by-test"),
            deleting_user,
            delete_db,
        )
    finally:
        delete_db.close()

    verify_db = TestingSessionLocal()
    try:
        assert verify_db.get(User, user_id) is None
        assert verify_db.query(FileAttachment).filter(
            FileAttachment.user_id == user_id
        ).count() == 0
        lease = verify_db.get(
            FileAttachmentReadLease, "committed-account-delete-lease"
        )
        assert lease is not None
        assert lease.user_id == user_id
    finally:
        verify_db.close()

    with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
        _perform_storage_cleanup("delete_user_prefix", user_id, None, None, storage_profile_id=profile_id)

    assert file_read_leases.has_active_user_read_leases(user_id) is True


def test_account_delete_waits_for_inflight_reader_lease_acquisition_on_postgres(
    db_session, monkeypatch,
):
    """A reader that locks the attachment first commits its lease before account cascades."""
    from datetime import datetime, timedelta, timezone
    from threading import Event, Thread
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    from app.models.file_attachment import FileAttachment
    from app.models.storage_profile import StorageProfile
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.user import User
    from app.routers import users as users_router
    from app.schemas.user import DeleteAccountRequest
    from app.services import file_read_leases
    from app.tasks import _perform_storage_cleanup

    if engine.dialect.name != "postgresql":
        pytest.skip(
            "PostgreSQL row-lock behavior is required for this concurrency test"
        )

    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)
    monkeypatch.setattr(users_router, "verify_password", lambda *_args: True)
    profile_id = f"reader-test-{uuid4().hex}"
    from app.services import storage_profiles
    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (profile_id, {"provider": "local", "root_path": "/tmp"}),
    )
    monkeypatch.setattr(users_router, "dispatch_storage_cleanup", lambda: None)

    suffix = uuid4().hex
    setup_db = session_factory()
    user = User(
        email=f"reader-delete-race-{suffix}@example.test",
        hashed_password="test-only-hash",
    )
    setup_db.add(user)
    setup_db.add(StorageProfile(id=profile_id, provider="local", root_path="/tmp"))
    setup_db.flush()
    attachment = FileAttachment(
        user_id=user.id,
        storage_profile_id=profile_id,
        original_filename="racing-reader.txt",
        stored_filename="racing-reader.txt",
        object_key=f"users/{user.id}/racing-reader.txt",
        content_type="text/plain",
        size_bytes=12,
    )
    setup_db.add(attachment)
    setup_db.commit()
    user_id, file_id = user.id, attachment.id
    setup_db.close()

    lease_locked_attachment = Event()
    allow_lease_commit = Event()
    delete_finished = Event()
    delete_lock_attempted = Event()
    lease_errors = []
    delete_errors = []
    lease_ids = []

    def acquire_and_commit_lease():
        try:
            with session_factory() as lease_db:
                lease_id = file_read_leases.acquire_file_read_lease(file_id, lease_db)
                lease_ids.append(lease_id)
                lease_locked_attachment.set()
                if not allow_lease_commit.wait(10):
                    raise TimeoutError("lease test did not release the attachment lock")
                lease_db.commit()
        except BaseException as exc:
            lease_errors.append(exc)

    def delete_account():
        try:
            with session_factory() as delete_db:
                from sqlalchemy import event

                connection = delete_db.connection()

                def observe_user_lock(_conn, _cursor, statement, _parameters, _context, _many):
                    normalized = statement.lower()
                    if "for update" in normalized and "users" in normalized:
                        delete_lock_attempted.set()

                event.listen(connection, "before_cursor_execute", observe_user_lock)
                deleting_user = delete_db.get(User, user_id)
                users_router.delete_account(
                    DeleteAccountRequest(password="verified-by-test"),
                    deleting_user,
                    delete_db,
                )
        except BaseException as exc:
            delete_errors.append(exc)
        finally:
            delete_finished.set()

    lease_thread = Thread(target=acquire_and_commit_lease, daemon=True)
    delete_thread = Thread(target=delete_account, daemon=True)
    try:
        lease_thread.start()
        assert lease_locked_attachment.wait(10), "reader did not lock the attachment"

        delete_thread.start()
        assert delete_lock_attempted.wait(10), "account deletion did not attempt the user row lock"
        # The deletion must wait at the same user-row lock held by the reader.
        # Observe the actual SQL lock attempt instead of waiting for before_commit,
        # which cannot run until the reader releases its lock.
        assert not delete_finished.wait(0.2), "account deletion bypassed the user row lock"

        allow_lease_commit.set()
        lease_thread.join(timeout=10)
        delete_thread.join(timeout=10)
        assert not lease_thread.is_alive()
        assert not delete_thread.is_alive()
        assert lease_errors == []
        assert delete_errors == []
        assert len(lease_ids) == 1

        with session_factory() as verify_db:
            assert verify_db.get(User, user_id) is None
            assert verify_db.get(FileAttachment, file_id) is None
            lease = verify_db.get(FileAttachmentReadLease, lease_ids[0])
            assert lease is not None
            assert lease.user_id == user_id
            assert lease.expires_at > datetime.now(timezone.utc)

        with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
            _perform_storage_cleanup("delete_user_prefix", user_id, None, None, storage_profile_id=profile_id)
        assert file_read_leases.has_active_user_read_leases(user_id) is True
    finally:
        allow_lease_commit.set()
        lease_thread.join(timeout=10)
        delete_thread.join(timeout=10)
        with session_factory() as cleanup_db:
            cleanup_db.query(FileAttachmentReadLease).filter(
                FileAttachmentReadLease.user_id == user_id
            ).delete()
            cleanup_db.query(User).filter(User.id == user_id).delete()
            cleanup_db.commit()

def test_asgi_client_disconnect_closes_stream_and_releases_reader_lease(monkeypatch):
    """The response must close the lease-owning iterator when ASGI send disconnects."""
    import asyncio

    from starlette.requests import ClientDisconnect

    from app.routers.files import LeaseAwareStreamingResponse

    body = BlockingBody()
    body.resume.set()
    releases = []
    monkeypatch.setattr(
        file_read_leases,
        "renew_file_read_lease",
        lambda _lease_id, **_kwargs: True,
    )
    monkeypatch.setattr(
        file_read_leases,
        "release_file_read_lease",
        lambda lease_id, **_kwargs: releases.append(lease_id),
    )

    stream = file_read_leases.stream_file_with_lease(
        body, ReaderLeaseHandle("lease-asgi-disconnect", 4), heartbeat_interval=60
    )
    response = LeaseAwareStreamingResponse(stream, media_type="text/plain")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("simulated client disconnect")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/files/1",
        "raw_path": b"/files/1",
        "query_string": b"",
        "headers": [],
        "server": ("testserver", 80),
        "client": ("testclient", 12345),
        "state": {},
    }

    with pytest.raises(ClientDisconnect):
        asyncio.run(response(scope, receive, send))

    assert body.closed
    assert releases == ["lease-asgi-disconnect"]

def test_lease_renewal_applies_postgres_statement_timeout(monkeypatch):
    calls = []

    class Bind:
        class dialect:
            name = "postgresql"

    class Result:
        rowcount = 1

    class FakeSession:
        def get_bind(self):
            return Bind()

        def execute(self, statement):
            calls.append(str(statement))
            return None if len(calls) == 1 else Result()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(file_read_leases, "SessionLocal", FakeSession)

    assert file_read_leases.renew_file_read_lease(
        "lease-timeout", fencing_token=7
    ) is True
    assert calls[0] == "SET LOCAL statement_timeout = '10s'"
    assert "UPDATE file_attachment_read_leases" in calls[1]

def test_account_delete_wins_before_reader_lease_acquisition_on_postgres(
    db_session, monkeypatch,
):
    """A reader waiting behind the account cascade cannot lease a deleted attachment."""
    from threading import Event, Thread
    from uuid import uuid4

    from sqlalchemy import event, text
    from sqlalchemy.orm import sessionmaker

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row-lock behavior is required for this concurrency test")

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.user import User
    from app.routers import users as users_router
    from app.schemas.user import DeleteAccountRequest
    from app.services import file_read_leases

    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(users_router, "verify_password", lambda *_args: True)
    monkeypatch.setattr(users_router, "dispatch_storage_cleanup", lambda: None)

    suffix = uuid4().hex
    with session_factory() as setup_db:
        user = User(
            email=f"delete-reader-race-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        setup_db.add(user)
        setup_db.flush()
        attachment = FileAttachment(
            user_id=user.id,
            original_filename="delete-wins.txt",
            stored_filename="delete-wins.txt",
            object_key=f"users/{user.id}/delete-wins.txt",
            content_type="text/plain",
            size_bytes=12,
        )
        setup_db.add(attachment)
        setup_db.commit()
        user_id, file_id = user.id, attachment.id

    deletion_flushed = Event()
    allow_delete_commit = Event()
    delete_finished = Event()
    reader_user_lock_attempted = Event()
    delete_backend_pids = []
    reader_backend_pids = []
    delete_errors = []
    acquisition_errors = []
    acquired_lease_ids = []

    def delete_account():
        try:
            with session_factory() as delete_db:
                delete_backend_pids.append(
                    delete_db.connection().exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                )

                def flush_and_pause(session):
                    # Hold the deleted user's row lock while the reader reaches
                    # its competing SELECT ... FOR UPDATE.
                    session.flush()
                    deletion_flushed.set()
                    if not allow_delete_commit.wait(10):
                        raise TimeoutError("reader test did not release account deletion")

                event.listen(delete_db, "before_commit", flush_and_pause, once=True)
                deleting_user = delete_db.get(User, user_id)
                users_router.delete_account(
                    DeleteAccountRequest(password="verified-by-test"),
                    deleting_user,
                    delete_db,
                )
        except BaseException as exc:
            delete_errors.append(exc)
        finally:
            delete_finished.set()

    def acquire_lease():
        try:
            with session_factory() as lease_db:
                connection = lease_db.connection()
                reader_backend_pids.append(
                    connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                )

                def observe_user_lock(_conn, _cursor, statement, _parameters, _context, _many):
                    normalized = statement.lower()
                    if "for update" in normalized and "users" in normalized:
                        reader_user_lock_attempted.set()

                event.listen(connection, "before_cursor_execute", observe_user_lock)
                acquired_lease_ids.append(
                    file_read_leases.acquire_file_read_lease(file_id, lease_db)
                )
                lease_db.commit()
        except BaseException as exc:
            acquisition_errors.append(exc)

    delete_thread = Thread(target=delete_account, daemon=True)
    reader_thread = Thread(target=acquire_lease, daemon=True)
    try:
        delete_thread.start()
        assert deletion_flushed.wait(10), "account cascade did not flush"
        reader_thread.start()
        assert reader_user_lock_attempted.wait(10), "reader did not attempt the owner row lock"

        # Do not infer lock contention from SQLAlchemy's pre-execution event.
        # PostgreSQL itself must report that the reader backend is blocked by
        # the still-uncommitted account-deletion transaction.
        deadline = time.monotonic() + 10
        reader_is_blocked_by_delete = False
        while time.monotonic() < deadline:
            with engine.connect() as observer:
                blockers = observer.execute(
                    text("SELECT pg_blocking_pids(:reader_pid)"),
                    {"reader_pid": reader_backend_pids[0]},
                ).scalar_one()
            if delete_backend_pids[0] in blockers:
                reader_is_blocked_by_delete = True
                break
            time.sleep(0.02)
        assert reader_is_blocked_by_delete, (
            "PostgreSQL did not report the reader waiting on the account-deletion row lock"
        )

        allow_delete_commit.set()
        delete_thread.join(timeout=10)
        reader_thread.join(timeout=10)
        assert not delete_thread.is_alive()
        assert not reader_thread.is_alive()
        assert delete_errors == []
        assert len(acquisition_errors) == 1
        assert isinstance(acquisition_errors[0], file_read_leases.FileUnavailableError)
        assert acquired_lease_ids == []

        with session_factory() as verify_db:
            assert verify_db.get(User, user_id) is None
            assert verify_db.get(FileAttachment, file_id) is None
            assert (
                verify_db.query(FileAttachmentReadLease)
                .filter(FileAttachmentReadLease.file_attachment_id == file_id)
                .count()
                == 0
            )
    finally:
        allow_delete_commit.set()
        delete_thread.join(timeout=10)
        reader_thread.join(timeout=10)
        with session_factory() as cleanup_db:
            cleanup_db.query(FileAttachmentReadLease).filter(
                FileAttachmentReadLease.file_attachment_id == file_id
            ).delete()
            cleanup_db.query(User).filter(User.id == user_id).delete()
            cleanup_db.commit()




def test_workspace_only_reader_lease_renewal_fails_after_membership_revocation(
    db_session, monkeypatch
):
    """Workspace-only lease renewal revalidates membership under the Workspace lock."""
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
    from app.services.project_file_retention import lock_workspaces_for_update

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)

    owner_id = reader_id = workspace_id = file_id = None
    lease_id = None
    suffix = uuid4().hex
    try:
        with session_factory() as setup_db:
            owner = User(
                email=f"workspace-lease-owner-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            reader = User(
                email=f"workspace-lease-reader-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            setup_db.add_all([owner, reader])
            setup_db.flush()
            workspace = Workspace(
                owner_id=owner.id, name=f"Workspace lease ACL {suffix}"
            )
            setup_db.add(workspace)
            setup_db.flush()
            setup_db.add(
                WorkspaceMember(
                    workspace_id=workspace.id,
                    user_id=reader.id,
                    role=WorkspaceRole.member,
                )
            )
            attachment = FileAttachment(
                user_id=owner.id,
                workspace_id=workspace.id,
                original_filename="workspace-file.txt",
                stored_filename=f"workspace-file-{suffix}.txt",
                object_key=f"users/{owner.id}/workspace-file-{suffix}.txt",
                content_type="text/plain",
                size_bytes=12,
            )
            setup_db.add(attachment)
            setup_db.commit()
            owner_id, reader_id = owner.id, reader.id
            workspace_id, file_id = workspace.id, attachment.id

        with session_factory() as lease_db:
            lease_id = file_read_leases.acquire_file_read_lease(
                file_id, lease_db, reader_user_id=reader_id
            )
            lease_db.commit()

        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is True

        with session_factory() as revoke_db:
            lock_workspaces_for_update(revoke_db, [workspace_id])
            revoke_db.query(WorkspaceMember).filter(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == reader_id,
            ).delete(synchronize_session=False)
            revoke_db.commit()

        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is False

    finally:
        with session_factory() as cleanup_db:
            if lease_id is not None:
                cleanup_db.query(FileAttachmentReadLease).filter(
                    FileAttachmentReadLease.id == lease_id
                ).delete(synchronize_session=False)
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            if reader_id is not None:
                cleanup_db.query(User).filter(User.id == reader_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()



def test_workspace_reader_renewal_serializes_with_membership_revocation_on_postgres(
    db_session, monkeypatch
):
    """Renewal waits behind Workspace revocation, then rejects the revoked reader."""
    from threading import Event, Thread, get_ident
    from time import monotonic, sleep
    from uuid import uuid4

    from sqlalchemy import event, text
    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
    from app.services.project_file_retention import lock_workspaces_for_update

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row-lock behavior is required for this concurrency test")

    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    suffix = uuid4().hex
    owner_id = reader_id = workspace_id = file_id = None
    lease_id = None
    with session_factory() as setup_db:
        owner = User(
            email=f"workspace-renew-race-owner-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        reader = User(
            email=f"workspace-renew-race-reader-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        setup_db.add_all([owner, reader])
        setup_db.flush()
        workspace = Workspace(
            owner_id=owner.id, name=f"Workspace renewal race {suffix}"
        )
        setup_db.add(workspace)
        setup_db.flush()
        setup_db.add(
            WorkspaceMember(
                workspace_id=workspace.id,
                user_id=reader.id,
                role=WorkspaceRole.member,
            )
        )
        attachment = FileAttachment(
            user_id=owner.id,
            workspace_id=workspace.id,
            original_filename="workspace-race.txt",
            stored_filename=f"workspace-race-{suffix}.txt",
            object_key=f"users/{owner.id}/workspace-race-{suffix}.txt",
            content_type="text/plain",
            size_bytes=12,
        )
        setup_db.add(attachment)
        setup_db.commit()
        owner_id, reader_id = owner.id, reader.id
        workspace_id, file_id = workspace.id, attachment.id

    with session_factory() as lease_db:
        lease_id = file_read_leases.acquire_file_read_lease(
            file_id, lease_db, reader_user_id=reader_id
        )
        lease_db.commit()

    membership_revocation_flushed = Event()
    allow_revocation_commit = Event()
    renewal_workspace_lock_attempted = Event()
    revoker_pid = []
    renewal_pid = []
    renewal_thread_ident = []
    revocation_errors = []
    renewal_errors = []
    renewal_results = []

    def revoke_membership():
        try:
            with session_factory() as revoke_db:
                revoker_pid.append(
                    revoke_db.connection().exec_driver_sql(
                        "SELECT pg_backend_pid()"
                    ).scalar_one()
                )
                lock_workspaces_for_update(revoke_db, [workspace_id])
                revoke_db.query(WorkspaceMember).filter(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == reader_id,
                ).delete(synchronize_session=False)
                revoke_db.flush()
                membership_revocation_flushed.set()
                if not allow_revocation_commit.wait(10):
                    raise TimeoutError("test did not release membership revocation")
                revoke_db.commit()
        except BaseException as exc:
            revocation_errors.append(exc)

    def capture_workspace_lock_attempt(
        _conn, _cursor, statement, _parameters, _context, _many
    ):
        normalized = statement.lower()
        if (
            renewal_thread_ident
            and get_ident() == renewal_thread_ident[0]
            and "for update" in normalized
            and "workspaces" in normalized
        ):
            renewal_workspace_lock_attempted.set()

    def renewal_session_factory():
        renewal_thread_ident.append(get_ident())
        session = session_factory()
        renewal_pid.append(
            session.connection().exec_driver_sql(
                "SELECT pg_backend_pid()"
            ).scalar_one()
        )
        return session

    monkeypatch.setattr(file_read_leases, "SessionLocal", renewal_session_factory)
    event.listen(engine, "before_cursor_execute", capture_workspace_lock_attempt)

    revoke_thread = Thread(target=revoke_membership, daemon=True)
    renew_thread = Thread(
        target=lambda: _capture_renewal_result(
            file_read_leases,
            lease_id,
            reader_id,
            renewal_results,
            renewal_errors,
        ),
        daemon=True,
    )
    try:
        revoke_thread.start()
        assert membership_revocation_flushed.wait(10), (
            "revocation did not hold Workspace lock"
        )
        renew_thread.start()
        assert renewal_workspace_lock_attempted.wait(10), (
            "renewal did not attempt Workspace lock"
        )

        blocked_by_revocation = False
        deadline = monotonic() + 10
        while monotonic() < deadline:
            with engine.connect() as observer:
                blockers = observer.execute(
                    text("SELECT pg_blocking_pids(:pid)"),
                    {"pid": renewal_pid[0]},
                ).scalar_one()
            if revoker_pid[0] in blockers:
                blocked_by_revocation = True
                break
            sleep(0.05)
        assert blocked_by_revocation, (
            "PostgreSQL did not report renewal blocked by revocation"
        )

        allow_revocation_commit.set()
        revoke_thread.join(timeout=10)
        renew_thread.join(timeout=10)
        assert not revoke_thread.is_alive()
        assert not renew_thread.is_alive()
        assert revocation_errors == []
        assert renewal_errors == []
        assert renewal_results == [False]
    finally:
        allow_revocation_commit.set()
        revoke_thread.join(timeout=10)
        renew_thread.join(timeout=10)
        event.remove(engine, "before_cursor_execute", capture_workspace_lock_attempt)
        with session_factory() as cleanup_db:
            if lease_id is not None:
                cleanup_db.query(FileAttachmentReadLease).filter(
                    FileAttachmentReadLease.id == lease_id
                ).delete(synchronize_session=False)
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            if reader_id is not None:
                cleanup_db.query(User).filter(User.id == reader_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()


def _capture_renewal_result(service, lease_id, reader_id, results, errors):
    try:
        results.append(
            service.renew_file_read_lease(
                lease_id, reader_user_id=reader_id
            )
        )
    except BaseException as exc:
        errors.append(exc)


def test_project_reader_lease_renewal_fails_after_project_access_revocation(
    db_session, monkeypatch
):
    """Project-scoped lease admission and each heartbeat must honor live project ACL."""
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.project import WorkspaceProject
    from app.models.project_member import ProjectMember, ProjectMemberRole
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
    from app.services.project_file_retention import lock_workspaces_for_update

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)

    owner_id = reader_id = None
    workspace_id = project_id = file_id = None
    lease_id = None
    invalid_file_id = None
    suffix = uuid4().hex
    try:
        with session_factory() as setup_db:
            owner = User(
                email=f"project-lease-owner-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            reader = User(
                email=f"project-lease-reader-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            setup_db.add_all([owner, reader])
            setup_db.flush()
            workspace = Workspace(owner_id=owner.id, name=f"Lease ACL {suffix}")
            setup_db.add(workspace)
            setup_db.flush()
            project = WorkspaceProject(
                workspace_id=workspace.id,
                owner_id=owner.id,
                name=f"Lease project {suffix}",
                instructions="",
            )
            setup_db.add(project)
            setup_db.flush()
            setup_db.add_all([
                WorkspaceMember(
                    workspace_id=workspace.id,
                    user_id=reader.id,
                    role=WorkspaceRole.member,
                ),
                ProjectMember(
                    project_id=project.id,
                    user_id=reader.id,
                    role=ProjectMemberRole.viewer,
                ),
            ])
            attachment = FileAttachment(
                user_id=owner.id,
                workspace_id=workspace.id,
                project_id=project.id,
                original_filename="project-file.txt",
                stored_filename=f"project-file-{suffix}.txt",
                object_key=f"users/{owner.id}/project-file-{suffix}.txt",
                content_type="text/plain",
                size_bytes=12,
            )
            setup_db.add(attachment)
            setup_db.commit()
            owner_id = owner.id
            reader_id = reader.id
            workspace_id = workspace.id
            project_id = project.id
            file_id = attachment.id

        with session_factory() as lease_db:
            lease_id = file_read_leases.acquire_file_read_lease(
                file_id, lease_db, reader_user_id=reader_id
            )
            lease_db.commit()

        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is True

        with session_factory() as revoke_db:
            lock_workspaces_for_update(revoke_db, [workspace_id])
            revoke_db.query(ProjectMember).filter(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == reader_id,
            ).delete(synchronize_session=False)
            revoke_db.commit()

        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is False

    finally:
        with session_factory() as cleanup_db:
            if lease_id is not None:
                cleanup_db.query(FileAttachmentReadLease).filter(
                    FileAttachmentReadLease.id == lease_id
                ).delete(synchronize_session=False)
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if invalid_file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == invalid_file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            if reader_id is not None:
                cleanup_db.query(User).filter(User.id == reader_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()


def test_project_reader_lease_acquisition_fails_closed_without_reader_identity(
    db_session,
):
    """A project attachment cannot be leased through an identity-free call path."""
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.project import WorkspaceProject
    from app.models.user import User
    from app.models.workspace import Workspace

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(bind=engine, autoflush=False)
    owner_id = None
    workspace_id = file_id = invalid_file_id = None
    suffix = uuid4().hex
    try:
        with session_factory() as setup_db:
            owner = User(
                email=f"project-lease-no-reader-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            setup_db.add(owner)
            setup_db.flush()
            workspace = Workspace(owner_id=owner.id, name=f"No reader {suffix}")
            setup_db.add(workspace)
            setup_db.flush()
            project = WorkspaceProject(
                workspace_id=workspace.id,
                owner_id=owner.id,
                name=f"No reader project {suffix}",
                instructions="",
            )
            setup_db.add(project)
            setup_db.flush()
            attachment = FileAttachment(
                user_id=owner.id,
                workspace_id=workspace.id,
                project_id=project.id,
                original_filename="project-file.txt",
                stored_filename=f"no-reader-{suffix}.txt",
                object_key=f"users/{owner.id}/no-reader-{suffix}.txt",
                content_type="text/plain",
                size_bytes=12,
            )
            setup_db.add(attachment)
            setup_db.commit()
            owner_id = owner.id
            workspace_id, file_id = workspace.id, attachment.id

        with session_factory() as lease_db:
            with pytest.raises(file_read_leases.FileUnavailableError):
                file_read_leases.acquire_file_read_lease(file_id, lease_db)
            lease_db.rollback()

        invalid_file_id = None
        with session_factory() as invalid_db:
            invalid_attachment = FileAttachment(
                user_id=owner_id,
                workspace_id=None,
                project_id=(
                    invalid_db.query(WorkspaceProject.id)
                    .filter(WorkspaceProject.workspace_id == workspace_id)
                    .scalar()
                ),
                original_filename="invalid-project-scope.txt",
                stored_filename=f"invalid-scope-{suffix}.txt",
                object_key=f"users/{owner_id}/invalid-scope-{suffix}.txt",
                content_type="text/plain",
                size_bytes=12,
            )
            invalid_db.add(invalid_attachment)
            invalid_db.commit()
            invalid_file_id = invalid_attachment.id

        with session_factory() as invalid_lease_db:
            with pytest.raises(file_read_leases.FileUnavailableError):
                file_read_leases.acquire_file_read_lease(
                    invalid_file_id,
                    invalid_lease_db,
                    reader_user_id=owner_id,
                )
            invalid_lease_db.rollback()
    finally:
        with session_factory() as cleanup_db:
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if invalid_file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == invalid_file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()


@pytest.mark.parametrize("revocation_kind", ["project_member", "workspace_role"])
def test_project_reader_heartbeat_serializes_with_concurrent_grant_revocation(
    db_session, monkeypatch, revocation_kind
):
    """Project grant revocation and workspace-role downgrade serialize with heartbeat."""
    from uuid import uuid4

    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.project import WorkspaceProject
    from app.models.project_member import ProjectMember, ProjectMemberRole
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
    from app.services.project_file_retention import lock_workspaces_for_update

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row-lock behavior is required for this concurrency test")
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)

    suffix = uuid4().hex
    owner_id = reader_id = workspace_id = project_id = file_id = None
    lease_id = None
    with session_factory() as setup_db:
        owner = User(
            email=f"project-heartbeat-owner-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        reader = User(
            email=f"project-heartbeat-reader-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        setup_db.add_all([owner, reader])
        setup_db.flush()
        workspace = Workspace(owner_id=owner.id, name=f"Heartbeat ACL {suffix}")
        setup_db.add(workspace)
        setup_db.flush()
        project = WorkspaceProject(
            workspace_id=workspace.id,
            owner_id=owner.id,
            name=f"Heartbeat project {suffix}",
            instructions="",
        )
        setup_db.add(project)
        setup_db.flush()
        setup_db.add_all([
            WorkspaceMember(
                workspace_id=workspace.id,
                user_id=reader.id,
                role=(
                    WorkspaceRole.admin
                    if revocation_kind == "workspace_role"
                    else WorkspaceRole.member
                ),
            ),
        ])
        if revocation_kind == "project_member":
            setup_db.add(
                ProjectMember(
                    project_id=project.id,
                    user_id=reader.id,
                    role=ProjectMemberRole.viewer,
                )
            )
        attachment = FileAttachment(
            user_id=owner.id,
            workspace_id=workspace.id,
            project_id=project.id,
            original_filename="heartbeat.txt",
            stored_filename=f"heartbeat-{suffix}.txt",
            object_key=f"users/{owner.id}/heartbeat-{suffix}.txt",
            content_type="text/plain",
            size_bytes=12,
        )
        setup_db.add(attachment)
        setup_db.commit()
        owner_id, reader_id = owner.id, reader.id
        workspace_id, project_id, file_id = workspace.id, project.id, attachment.id

    try:
        with session_factory() as lease_db:
            lease_id = file_read_leases.acquire_file_read_lease(
                file_id, lease_db, reader_user_id=reader_id
            )
            lease_db.commit()

        acl_checked = Event()
        allow_heartbeat_commit = Event()
        revoke_attempted = Event()
        heartbeat_pids = []
        revoke_pids = []
        heartbeat_results = []
        heartbeat_errors = []
        revoke_errors = []
        original_can_read_project = file_read_leases.can_read_project

        def pause_after_live_acl_check(project_row, reader_row, db):
            allowed = original_can_read_project(project_row, reader_row, db)
            heartbeat_pids.append(
                db.connection().exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            )
            acl_checked.set()
            if not allow_heartbeat_commit.wait(10):
                raise TimeoutError("test did not release the heartbeat transaction")
            return allowed

        monkeypatch.setattr(
            file_read_leases, "can_read_project", pause_after_live_acl_check
        )

        def renew_heartbeat():
            try:
                heartbeat_results.append(
                    file_read_leases.renew_file_read_lease(
                        lease_id, reader_user_id=reader_id
                    )
                )
            except BaseException as exc:
                heartbeat_errors.append(exc)

        def revoke_grant():
            try:
                with session_factory() as revoke_db:
                    revoke_pids.append(
                        revoke_db.connection().exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                    )
                    revoke_attempted.set()
                    lock_workspaces_for_update(revoke_db, [workspace_id])
                    if revocation_kind == "project_member":
                        revoke_db.query(ProjectMember).filter(
                            ProjectMember.project_id == project_id,
                            ProjectMember.user_id == reader_id,
                        ).delete(synchronize_session=False)
                    else:
                        membership = revoke_db.query(WorkspaceMember).filter(
                            WorkspaceMember.workspace_id == workspace_id,
                            WorkspaceMember.user_id == reader_id,
                        ).one()
                        membership.role = WorkspaceRole.member
                    revoke_db.commit()
            except BaseException as exc:
                revoke_errors.append(exc)

        heartbeat_thread = Thread(target=renew_heartbeat, daemon=True)
        revoke_thread = Thread(target=revoke_grant, daemon=True)
        try:
            heartbeat_thread.start()
            assert acl_checked.wait(10), "heartbeat did not reach the live ACL check"
            revoke_thread.start()
            assert revoke_attempted.wait(10), "revocation did not start"

            deadline = time.monotonic() + 10
            revocation_blocked_by_heartbeat = False
            while time.monotonic() < deadline:
                with engine.connect() as observer:
                    blockers = observer.execute(
                        text("SELECT pg_blocking_pids(:pid)"),
                        {"pid": revoke_pids[0]},
                    ).scalar_one()
                if heartbeat_pids[0] in blockers:
                    revocation_blocked_by_heartbeat = True
                    break
                if revoke_thread.is_alive() is False:
                    break
                time.sleep(0.02)

            assert revocation_blocked_by_heartbeat, (
                "PostgreSQL did not show grant revocation waiting on the heartbeat's workspace lock"
            )
            allow_heartbeat_commit.set()
            heartbeat_thread.join(timeout=10)
            revoke_thread.join(timeout=10)
            assert not heartbeat_thread.is_alive()
            assert not revoke_thread.is_alive()
            assert heartbeat_errors == []
            assert revoke_errors == []
            assert heartbeat_results == [True]
        finally:
            allow_heartbeat_commit.set()
            heartbeat_thread.join(timeout=10)
            if revoke_thread.ident is not None:
                revoke_thread.join(timeout=10)

        monkeypatch.setattr(
            file_read_leases, "can_read_project", original_can_read_project
        )
        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is False

    finally:
        with session_factory() as cleanup_db:
            if lease_id is not None:
                cleanup_db.query(FileAttachmentReadLease).filter(
                    FileAttachmentReadLease.id == lease_id
                ).delete(synchronize_session=False)
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            if reader_id is not None:
                cleanup_db.query(User).filter(User.id == reader_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()


def test_storage_cleanup_cannot_race_a_new_project_reader_lease(
    db_session, monkeypatch, tmp_path
):
    """Once deletion is pending, cleanup may pass its lease check without new readers entering."""
    from pathlib import Path
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.project import WorkspaceProject
    from app.models.user import User
    from app.models.workspace import Workspace
    from app.services import file_read_leases
    from app import tasks

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)
    suffix = uuid4().hex
    owner_id = workspace_id = file_id = None
    object_key = f"users/cleanup-race-{suffix}.txt"
    fallback_path = tmp_path / f"cleanup-race-{suffix}.txt"
    cleanup_entered = Event()
    allow_cleanup = Event()
    cleanup_errors = []

    with session_factory() as setup_db:
        owner = User(
            email=f"cleanup-reader-owner-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        setup_db.add(owner)
        setup_db.flush()
        workspace = Workspace(owner_id=owner.id, name=f"Cleanup race {suffix}")
        setup_db.add(workspace)
        setup_db.flush()
        project = WorkspaceProject(
            workspace_id=workspace.id,
            owner_id=owner.id,
            name=f"Cleanup project {suffix}",
            instructions="",
        )
        setup_db.add(project)
        setup_db.flush()
        attachment = FileAttachment(
            user_id=owner.id,
            workspace_id=workspace.id,
            project_id=project.id,
            original_filename="cleanup-race.txt",
            stored_filename=f"cleanup-race-{suffix}.txt",
            object_key=object_key,
            content_type="text/plain",
            size_bytes=12,
            deletion_status="deletion_pending",
        )
        setup_db.add(attachment)
        setup_db.commit()
        owner_id, workspace_id, file_id = owner.id, workspace.id, attachment.id

    def pause_physical_delete(_object_key, _fallback_path, *, binding=None):
        cleanup_entered.set()
        if not allow_cleanup.wait(10):
            raise TimeoutError("test did not resume physical cleanup")

    monkeypatch.setattr("app.services.storage.delete_file", pause_physical_delete)
    from app.services import storage_profiles

    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (
            "test-storage-profile",
            {"provider": "local", "root_path": str(tmp_path)},
        ),
    )
    monkeypatch.setattr(
        tasks, "_storage_cleanup_fallback_path", lambda path, *, binding=None: Path(path)
    )

    def run_cleanup():
        try:
            tasks._perform_storage_cleanup(
                "delete_file",
                owner_id,
                object_key,
                str(fallback_path),
                storage_profile_id="test-storage-profile",
                file_attachment_id=file_id,
            )
        except BaseException as exc:
            cleanup_errors.append(exc)

    cleanup_thread = Thread(target=run_cleanup, daemon=True)
    try:
        cleanup_thread.start()
        assert cleanup_entered.wait(10), "cleanup did not pass the active-lease check"

        with session_factory() as reader_db:
            with pytest.raises(file_read_leases.FileUnavailableError):
                file_read_leases.acquire_file_read_lease(
                    file_id, reader_db, reader_user_id=owner_id
                )
            reader_db.rollback()

        allow_cleanup.set()
        cleanup_thread.join(timeout=10)
        assert not cleanup_thread.is_alive()
        assert cleanup_errors == []
    finally:
        allow_cleanup.set()
        cleanup_thread.join(timeout=10)
        with session_factory() as cleanup_db:
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()

def test_storage_cleanup_defers_until_active_reader_lease_is_released(
    db_session, monkeypatch, tmp_path
):
    """An active reader lease prevents storage deletion; cleanup may retry after release."""
    from datetime import datetime, timedelta, timezone
    from pathlib import Path
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app import tasks
    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import (
        FileAttachmentReadLease,
        FileReadLeaseFenceCounter,
    )
    from app.models.project import WorkspaceProject
    from app.models.storage_profile import StorageProfile
    from app.models.user import User
    from app.models.workspace import Workspace

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)
    profile_id = f"reader-test-{uuid4().hex}"
    from app.services import storage_profiles
    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (profile_id, {"provider": "local", "root_path": str(tmp_path)}),
    )

    suffix = uuid4().hex
    owner_id = workspace_id = project_id = file_id = None
    lease_id = str(uuid4())
    object_key = f"users/active-lease-cleanup-{suffix}.txt"
    fallback_path = tmp_path / f"active-lease-cleanup-{suffix}.txt"
    delete_calls = []

    with session_factory() as setup_db:
        owner = User(
            email=f"active-lease-cleanup-owner-{suffix}@example.test",
            hashed_password="test-only-hash",
        )
        setup_db.add(owner)
        setup_db.add(StorageProfile(id=profile_id, provider="local", root_path=str(tmp_path)))
        setup_db.flush()
        workspace = Workspace(
            owner_id=owner.id, name=f"Active lease cleanup {suffix}"
        )
        setup_db.add(workspace)
        setup_db.flush()
        project = WorkspaceProject(
            workspace_id=workspace.id,
            owner_id=owner.id,
            name=f"Active lease cleanup project {suffix}",
            instructions="",
        )
        setup_db.add(project)
        setup_db.flush()
        attachment = FileAttachment(
            user_id=owner.id,
            storage_profile_id=profile_id,
            workspace_id=workspace.id,
            project_id=project.id,
            original_filename="active-lease-cleanup.txt",
            stored_filename=f"active-lease-cleanup-{suffix}.txt",
            object_key=object_key,
            content_type="text/plain",
            size_bytes=12,
            deletion_status="deletion_pending",
        )
        setup_db.add(attachment)
        setup_db.flush()
        setup_db.add(
            FileReadLeaseFenceCounter(
                file_attachment_id=attachment.id,
                generation=1,
            )
        )
        setup_db.add(
            FileAttachmentReadLease(
                id=lease_id,
                file_attachment_id=attachment.id,
                user_id=owner.id,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                fencing_token=1,
            )
        )
        setup_db.commit()
        owner_id, workspace_id = owner.id, workspace.id
        project_id, file_id = project.id, attachment.id

    def record_physical_delete(key, path, *, binding=None):
        delete_calls.append((key, path))

    monkeypatch.setattr(
        "app.services.storage.delete_file", record_physical_delete
    )
    monkeypatch.setattr(
        tasks, "_storage_cleanup_fallback_path", lambda path, *, binding=None: Path(path)
    )

    try:
        with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
            tasks._perform_storage_cleanup(
                "delete_file",
                owner_id,
                object_key,
                str(fallback_path),
                file_attachment_id=file_id,
                storage_profile_id=profile_id,
            )
        assert delete_calls == [], "storage deletion ran while a reader lease was active"

        file_read_leases.release_file_read_lease(
            lease_id,
            fencing_token=1,
            close_evidence="stream_body_close_confirmed",
        )

        tasks._perform_storage_cleanup(
            "delete_file",
            owner_id,
            object_key,
            str(fallback_path),
            file_attachment_id=file_id,
            storage_profile_id=profile_id,
        )
        assert delete_calls == [(object_key, fallback_path)]
    finally:
        with session_factory() as cleanup_db:
            cleanup_db.query(FileAttachmentReadLease).filter(
                FileAttachmentReadLease.id == lease_id
            ).delete(synchronize_session=False)
            if file_id is not None:
                cleanup_db.query(FileReadLeaseFenceCounter).filter(
                    FileReadLeaseFenceCounter.file_attachment_id == file_id
                ).delete(synchronize_session=False)
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if project_id is not None:
                cleanup_db.query(WorkspaceProject).filter(
                    WorkspaceProject.id == project_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()


def test_stream_retains_lease_when_body_close_fails(monkeypatch):
    class CloseFailBody:
        def __iter__(self):
            return iter([b"chunk"])

        def close(self):
            raise OSError("source close failed")

    releases = []
    unresolved = []
    monkeypatch.setattr(
        file_read_leases,
        "release_file_read_lease",
        lambda lease_id, **_kwargs: releases.append(lease_id),
    )
    monkeypatch.setattr(
        file_read_leases,
        "mark_file_read_lease_unresolved",
        lambda lease_id, **kwargs: unresolved.append((lease_id, kwargs["reason"])),
    )

    stream = file_read_leases.stream_file_with_lease(
        CloseFailBody(), ReaderLeaseHandle("lease-close-failure", 5), heartbeat_interval=60
    )

    assert list(stream) == [b"chunk"]
    assert releases == []
    assert unresolved == [("lease-close-failure", "stream_body_close_failed")]


def test_materialize_context_failure_retains_reader_lease(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from pathlib import Path
    from types import SimpleNamespace

    from app.services import storage

    releases = []
    unresolved = []
    monkeypatch.setattr(
        file_read_leases,
        "acquire_file_read_lease",
        lambda *_args, **_kwargs: "lease-materialize-failure",
    )
    monkeypatch.setattr(
        file_read_leases, "commit_and_release_connection", lambda _db: None
    )
    monkeypatch.setattr(
        file_read_leases,
        "release_file_read_lease",
        lambda lease_id, **_kwargs: releases.append(lease_id),
    )
    monkeypatch.setattr(
        file_read_leases,
        "mark_file_read_lease_unresolved",
        lambda lease_id, **kwargs: unresolved.append((lease_id, kwargs["reason"])),
    )

    observed = {}

    @contextmanager
    def failed_materialization(object_key, fallback_path, *, binding=None):
        observed.update(
            object_key=object_key,
            fallback_path=fallback_path,
            binding=binding,
        )
        yield tmp_path / "materialized.bin"
        raise OSError("source close failed")

    monkeypatch.setattr(storage, "materialize_file", failed_materialization)
    from app.services import storage_profiles
    monkeypatch.setattr(
        storage_profiles,
        "capture_active_storage_binding",
        lambda: (
            "captured-profile",
            {
                "provider": "s3",
                "bucket": "captured",
                "root_path": str(tmp_path),
            },
        ),
    )

    attachment = SimpleNamespace(
        id=123,
        object_key="users/1/file.bin",
        storage_profile_id="captured-profile",
        user_id=7,
        stored_filename="file.bin",
    )
    with pytest.raises(OSError, match="source close failed"):
        with file_read_leases.leased_materialize_file(
            attachment, object(), Path("fallback.bin")
        ):
            pass

    assert observed["object_key"] == "users/1/file.bin"
    assert observed["fallback_path"] == tmp_path / "7" / "file.bin"
    assert observed["binding"]["bucket"] == "captured"
    assert releases == []
    assert unresolved == [
        ("lease-materialize-failure", "materialization_or_consumer_exit_unconfirmed")
    ]


def test_expired_reader_lease_is_preserved_and_blocks_destructive_cleanup(
    db_session, monkeypatch, tmp_path
):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app import tasks
    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.user import User
    from app.services import storage

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)

    suffix = uuid4().hex
    owner_id = file_id = None
    # Reader lease IDs use the canonical UUID text representation (36 chars).
    lease_id = str(uuid4())
    object_key = f"users/expired-reader-{suffix}.txt"
    try:
        with session_factory() as setup_db:
            owner = User(
                email=f"expired-reader-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            setup_db.add(owner)
            setup_db.flush()
            attachment = FileAttachment(
                user_id=owner.id,
                original_filename="expired-reader.txt",
                stored_filename=f"expired-reader-{suffix}.txt",
                object_key=object_key,
                content_type="text/plain",
                size_bytes=12,
                deletion_status="deletion_pending",
            )
            setup_db.add(attachment)
            setup_db.flush()
            setup_db.add(
                FileAttachmentReadLease(
                    id=lease_id,
                    file_attachment_id=attachment.id,
                    user_id=owner.id,
                    expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                )
            )
            setup_db.commit()
            owner_id, file_id = owner.id, attachment.id

        assert file_read_leases.has_active_file_read_leases(file_id) is True
        assert file_read_leases.has_active_user_read_leases(owner_id) is True

        with session_factory() as verify_db:
            retained = verify_db.get(FileAttachmentReadLease, lease_id)
            assert retained is not None
            assert retained.status == "unresolved"
            assert retained.unresolved_reason == (
                "heartbeat_expired_without_termination_attestation"
            )

        deleted = []
        monkeypatch.setattr(
            storage,
            "delete_file",
            lambda *args, **kwargs: deleted.append(("file", args, kwargs)),
        )
        monkeypatch.setattr(
            storage,
            "delete_user_objects",
            lambda *args, **kwargs: deleted.append(("user", args, kwargs)),
        )
        from app.services.storage_profiles import active_storage_profile_identity

        storage_profile_id, _identity = active_storage_profile_identity()

        with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
            tasks._perform_storage_cleanup(
                "delete_file",
                owner_id,
                object_key,
                str(tmp_path / "expired-reader.txt"),
                storage_profile_id,
                file_id,
            )
        with pytest.raises(file_read_leases.ActiveFileReadLeaseError):
            tasks._perform_storage_cleanup(
                "delete_user_prefix", owner_id, None, None, storage_profile_id
            )

        assert deleted == []
    finally:
        if owner_id is not None:
            with session_factory() as cleanup_db:
                cleanup_db.query(FileAttachmentReadLease).filter(
                    FileAttachmentReadLease.user_id == owner_id
                ).delete(synchronize_session=False)
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.user_id == owner_id
                ).delete(synchronize_session=False)
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
                cleanup_db.commit()

def test_materialize_file_unlinks_temp_when_source_close_fails(monkeypatch, tmp_path):
    import io
    from pathlib import Path

    from app.services import storage

    class CloseFailSource(io.BytesIO):
        def close(self):
            super().close()
            raise OSError("source close failed")

    source = CloseFailSource(b"payload")
    temp_paths = []
    real_named_temporary_file = storage.NamedTemporaryFile

    def capture_temp_file(*args, **kwargs):
        temporary = real_named_temporary_file(*args, **kwargs)
        temp_paths.append(Path(temporary.name))
        return temporary

    monkeypatch.setattr(storage, "_s3_enabled", lambda _binding=None: True)
    monkeypatch.setattr(storage, "open_file", lambda *_args, **_kwargs: source)
    monkeypatch.setattr(storage, "NamedTemporaryFile", capture_temp_file)

    with pytest.raises(OSError, match="source close failed"):
        with storage.materialize_file("object-key", tmp_path / "fallback.bin"):
            pass

    assert len(temp_paths) == 1
    assert not temp_paths[0].exists()


def test_reader_instance_identity_refreshes_after_prefork(monkeypatch):
    original_pid = file_read_leases._READER_INSTANCE_PID
    original_instance = file_read_leases._READER_INSTANCE_ID
    monkeypatch.setattr(file_read_leases.os, "getpid", lambda: original_pid + 1)

    child_instance = file_read_leases._current_reader_instance_id()

    assert child_instance != original_instance
    assert file_read_leases._current_reader_instance_id() == child_instance


def test_reader_lease_fencing_epoch_is_shared_and_delete_advances_it(db_session):
    from uuid import uuid4

    from app.models.file_attachment import FileAttachment
    from app.models.user import User

    suffix = uuid4().hex
    owner = User(
        email=f"lease-fence-{suffix}@example.test",
        hashed_password="test-only-hash",
    )
    db_session.add(owner)
    db_session.flush()
    attachment = FileAttachment(
        user_id=owner.id,
        original_filename="fence.txt",
        stored_filename=f"fence-{suffix}.txt",
        object_key=f"users/{owner.id}/fence-{suffix}.txt",
        content_type="text/plain",
        size_bytes=5,
    )
    db_session.add(attachment)
    db_session.commit()

    first = file_read_leases.acquire_file_read_lease(attachment.id, db_session)
    db_session.commit()
    second = file_read_leases.acquire_file_read_lease(attachment.id, db_session)
    db_session.commit()

    assert first.fencing_token == 1
    assert second.fencing_token == 1

    from app.models.file_attachment_read_lease import FileAttachmentReadLease

    first_row = db_session.get(FileAttachmentReadLease, str(first))
    assert first_row is not None
    assert first_row.status == "active"
    assert first_row.fencing_token == first.fencing_token
    assert first_row.reader_instance_id
    assert first_row.heartbeat_at is not None

    next_generation = file_read_leases.advance_file_read_fence(
        db_session, attachment.id
    )
    db_session.commit()
    assert next_generation == 2
    assert file_read_leases.renew_file_read_lease(first) is False
    assert file_read_leases.renew_file_read_lease(second) is False

    file_read_leases.release_file_read_lease(first)
    file_read_leases.release_file_read_lease(second)

    from app.models.file_attachment_read_lease import FileReadLeaseFenceCounter

    counter = (
        db_session.query(FileReadLeaseFenceCounter)
        .filter(FileReadLeaseFenceCounter.file_attachment_id == attachment.id)
        .one()
    )
    assert counter.generation == 2


def test_stale_fencing_token_cannot_renew_or_release(db_session, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment_read_lease import (
        FileAttachmentReadLease,
        FileReadLeaseFenceCounter,
    )

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)
    lease_id = "fenced-reader-lease"
    with session_factory() as setup_db:
        setup_db.add(
            FileReadLeaseFenceCounter(
                file_attachment_id=987654321,
                generation=12,
            )
        )
        setup_db.add(
            FileAttachmentReadLease(
                id=lease_id,
                file_attachment_id=987654321,
                user_id=987654321,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                status="active",
                fencing_token=12,
            )
        )
        setup_db.commit()

    assert file_read_leases.renew_file_read_lease(
        lease_id, fencing_token=11
    ) is False
    file_read_leases.release_file_read_lease(lease_id, fencing_token=11)

    with session_factory() as verify_db:
        retained = verify_db.get(FileAttachmentReadLease, lease_id)
        assert retained is not None
        assert retained.status == "active"
        assert retained.fencing_token == 12

    with session_factory() as cleanup_db:
        cleanup_db.query(FileAttachmentReadLease).filter(
            FileAttachmentReadLease.id == lease_id
        ).delete()
        cleanup_db.commit()


def test_unresolved_lease_requires_matching_external_termination_attestation(
    db_session, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment_read_lease import FileAttachmentReadLease

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)
    lease_id = "reader-lease-attestation"
    with session_factory() as setup_db:
        setup_db.add(
            FileAttachmentReadLease(
                id=lease_id,
                file_attachment_id=987654323,
                user_id=987654323,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                status="unresolved",
                unresolved_reason="heartbeat_expired_without_termination_attestation",
                fencing_token=9,
            )
        )
        setup_db.commit()

    assert file_read_leases.record_verified_reader_termination(
        lease_id,
        fencing_token=8,
        attestation_ref="supervisor://worker/termination/123",
        attested_by="security-operator",
    ) is False
    assert file_read_leases.record_verified_reader_termination(
        lease_id,
        fencing_token=9,
        attestation_ref="supervisor://worker/termination/123",
        attested_by="security-operator",
    ) is True

    with session_factory() as verify_db:
        retained = verify_db.get(FileAttachmentReadLease, lease_id)
        assert retained.status == "released"
        assert retained.close_evidence == "process_termination_attested"
        assert retained.termination_attestation_ref == (
            "supervisor://worker/termination/123"
        )
        assert retained.termination_attested_by == "security-operator"
        assert retained.termination_attested_at is not None

    with session_factory() as cleanup_db:
        cleanup_db.query(FileAttachmentReadLease).filter(
            FileAttachmentReadLease.id == lease_id
        ).delete()
        cleanup_db.commit()


def test_release_transitions_lease_to_terminal_state_without_deleting_evidence(
    db_session, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment_read_lease import FileAttachmentReadLease

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)
    lease_id = "reader-lease-terminal-evidence"
    with session_factory() as setup_db:
        setup_db.add(
            FileAttachmentReadLease(
                id=lease_id,
                file_attachment_id=987654322,
                user_id=987654322,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                status="active",
                fencing_token=4,
            )
        )
        setup_db.commit()

    file_read_leases.release_file_read_lease(
        lease_id, fencing_token=4, close_evidence="stream_body_close_confirmed"
    )
    assert file_read_leases.has_active_file_read_leases(987654322) is False

    with session_factory() as verify_db:
        retained = verify_db.get(FileAttachmentReadLease, lease_id)
        assert retained is not None
        assert retained.status == "released"
        assert retained.closed_at is not None
        assert retained.close_evidence == "stream_body_close_confirmed"

    with session_factory() as cleanup_db:
        cleanup_db.query(FileAttachmentReadLease).filter(
            FileAttachmentReadLease.id == lease_id
        ).delete()
        cleanup_db.commit()


def test_project_reader_lease_stops_after_project_attachment_is_privatized(
    db_session, monkeypatch
):
    """Deleting a project must not let a former member renew a now-private file."""
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from app.models.file_attachment import FileAttachment
    from app.models.file_attachment_read_lease import FileAttachmentReadLease
    from app.models.project import WorkspaceProject
    from app.models.project_member import ProjectMember, ProjectMemberRole
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
    from app.services.project_file_retention import privatize_project_attachments

    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    session_factory = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(file_read_leases, "SessionLocal", session_factory)

    owner_id = reader_id = workspace_id = project_id = file_id = None
    lease_id = None
    suffix = uuid4().hex
    try:
        with session_factory() as setup_db:
            owner = User(
                email=f"private-after-project-owner-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            reader = User(
                email=f"private-after-project-reader-{suffix}@example.test",
                hashed_password="test-only-hash",
            )
            setup_db.add_all([owner, reader])
            setup_db.flush()
            workspace = Workspace(owner_id=owner.id, name=f"Privatize {suffix}")
            setup_db.add(workspace)
            setup_db.flush()
            project = WorkspaceProject(
                workspace_id=workspace.id,
                owner_id=owner.id,
                name=f"Privatize project {suffix}",
                instructions="",
            )
            setup_db.add(project)
            setup_db.flush()
            setup_db.add_all([
                WorkspaceMember(
                    workspace_id=workspace.id,
                    user_id=reader.id,
                    role=WorkspaceRole.member,
                ),
                ProjectMember(
                    project_id=project.id,
                    user_id=reader.id,
                    role=ProjectMemberRole.viewer,
                ),
            ])
            attachment = FileAttachment(
                user_id=owner.id,
                workspace_id=workspace.id,
                project_id=project.id,
                original_filename="private-after-delete.txt",
                stored_filename=f"private-after-delete-{suffix}.txt",
                object_key=f"users/{owner.id}/private-after-delete-{suffix}.txt",
                content_type="text/plain",
                size_bytes=16,
            )
            setup_db.add(attachment)
            setup_db.commit()
            owner_id, reader_id = owner.id, reader.id
            workspace_id, project_id, file_id = workspace.id, project.id, attachment.id

        with session_factory() as lease_db:
            lease_id = file_read_leases.acquire_file_read_lease(
                file_id, lease_db, reader_user_id=reader_id
            )
            lease_db.commit()

        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is True

        with session_factory() as retention_db:
            privatize_project_attachments(retention_db, project_id)
            retention_db.commit()

        with session_factory() as verify_db:
            attachment = verify_db.get(FileAttachment, file_id)
            assert attachment.workspace_id is None
            assert attachment.project_id is None
            assert attachment.user_id == owner_id

        assert file_read_leases.renew_file_read_lease(
            lease_id, reader_user_id=reader_id
        ) is False

    finally:
        with session_factory() as cleanup_db:
            if lease_id is not None:
                cleanup_db.query(FileAttachmentReadLease).filter(
                    FileAttachmentReadLease.id == lease_id
                ).delete(synchronize_session=False)
            if file_id is not None:
                cleanup_db.query(FileAttachment).filter(
                    FileAttachment.id == file_id
                ).delete(synchronize_session=False)
            if workspace_id is not None:
                cleanup_db.query(Workspace).filter(
                    Workspace.id == workspace_id
                ).delete(synchronize_session=False)
            if owner_id is not None:
                cleanup_db.query(User).filter(User.id == owner_id).delete(
                    synchronize_session=False
                )
            if reader_id is not None:
                cleanup_db.query(User).filter(User.id == reader_id).delete(
                    synchronize_session=False
                )
            cleanup_db.commit()


def test_leased_materialization_rejects_missing_storage_provenance_before_lease(
    monkeypatch,
):
    from pathlib import Path
    from types import SimpleNamespace

    from app.services import file_read_leases, storage_profiles

    acquired = []
    monkeypatch.setattr(
        storage_profiles,
        "require_active_storage_profile",
        lambda profile_id: (_ for _ in ()).throw(
            storage_profiles.StorageBindingUnavailableError(
                "Storage resource has no verified backend provenance"
            )
        ),
    )
    monkeypatch.setattr(
        file_read_leases,
        "acquire_file_read_lease",
        lambda *args, **kwargs: acquired.append(args),
    )
    attachment = SimpleNamespace(
        id=987654321,
        object_key="users/1/legacy.bin",
        storage_profile_id=None,
    )

    with pytest.raises(file_read_leases.FileUnavailableError):
        with file_read_leases.leased_materialize_file(
            attachment, object(), Path("legacy.bin")
        ):
            pass

    assert acquired == []
