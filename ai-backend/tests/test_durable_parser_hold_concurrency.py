"""PostgreSQL multi-session race tests for durable parser-hold transitions.

These tests intentionally use independent committed Sessions and PostgreSQL row-lock
waits. They are not substitutes for target-host cgroup/guardian containment evidence.
"""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text, update
from sqlalchemy.orm import sessionmaker

from app.models import FileAttachment, UploadLease, User
from app.models.durable_parser_hold import DurableParserHold
from app.services import durable_parser_holds
from app.services.durable_parser_holds import (
    HoldTransitionRejected,
    PlacementEvidence,
    activate_durable_parser_hold,
    create_durable_parser_hold,
    finalize_durable_parser_hold,
    hold_identity,
    mark_durable_parser_hold_unresolved,
)
from app.services.upload_leases import claim_upload_lease, create_upload_lease, queue_upload_lease


def _factory(db_session):
    bind = db_session.get_bind()
    engine = bind.engine if hasattr(bind, "engine") else bind
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def race_store(db_session):
    engine, factory = _factory(db_session)
    created = []
    yield engine, factory, created
    with factory() as session:
        # Remove retained holds before either referenced parent. Delete leases
        # before attachments because leases may still point at their output.
        hold_ids = [item["hold_id"] for item in created]
        if hold_ids:
            session.execute(delete(DurableParserHold).where(DurableParserHold.id.in_(hold_ids)))
            session.flush()
        lease_ids = [item["lease_id"] for item in created]
        if lease_ids:
            session.execute(delete(UploadLease).where(UploadLease.id.in_(lease_ids)))
            session.flush()
        attachment_ids = [
            item["attachment_id"] for item in created if item.get("attachment_id") is not None
        ]
        if attachment_ids:
            session.execute(delete(FileAttachment).where(FileAttachment.id.in_(attachment_ids)))
            session.flush()
        user_ids = [item["user_id"] for item in created]
        if user_ids:
            session.execute(delete(User).where(User.id.in_(user_ids)))
            session.flush()
        session.commit()


def _seed(factory, created):
    with factory() as session:
        suffix = uuid4().hex
        user = User(email=f"hold-race-{suffix}@example.com", hashed_password="test-only")
        session.add(user)
        session.flush()
        lease, ingress_token = create_upload_lease(
            session, user_id=user.id, object_key=f"users/{user.id}/race-{suffix}.bin"
        )
        assert queue_upload_lease(
            session, lease_id=lease.id, generation=1, owner_token=ingress_token
        )
        claim = claim_upload_lease(session, lease_id=lease.id, lease_seconds=90)
        assert claim is not None
        generation, worker_token = claim
        hold = create_durable_parser_hold(
            session,
            upload_lease_id=lease.id,
            upload_lease_generation=generation,
            owner_token=worker_token,
            hold_generation=1,
            parser_invocation_id=str(uuid4()),
            host_id="race-test-host",
            boot_id="race-test-boot",
            cgroup_id="/delegated/race-test",
            nonce=uuid4().hex,
        )
        item = {
            "user_id": user.id,
            "lease_id": lease.id,
            "hold_id": hold.id,
            "token": worker_token,
            "generation": generation,
        }
        session.commit()
    created.append(item)
    return item


def _activate(factory, item, monkeypatch):
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)
    with factory() as session:
        hold = session.query(DurableParserHold).filter_by(id=item["hold_id"]).one()
        activate_durable_parser_hold(
            session,
            hold_id=item["hold_id"],
            expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "test-only-postgres-race-proof"),
        )
        session.commit()


def _attachment(factory, item, created):
    with factory() as session:
        lease = session.query(UploadLease).filter_by(id=item["lease_id"]).one()
        attachment = FileAttachment(
            user_id=item["user_id"],
            original_filename="race-source.csv",
            stored_filename=f"race-{uuid4().hex}.csv",
            object_key=lease.object_key,
            content_type="text/csv",
            size_bytes=17,
        )
        session.add(attachment)
        session.commit()
        item["attachment_id"] = attachment.id


def _matches_expected_statement(statement, query_fragment, statement_kind):
    normalized = " ".join(statement.lower().split())
    if query_fragment.lower() not in normalized:
        return False
    if statement_kind == "update":
        return normalized.startswith("update durable_parser_holds ")
    if statement_kind == "for_update":
        return (
            normalized.startswith("select ")
            and " from durable_parser_holds " in normalized
            and " for update" in normalized
        )
    return True


def _matches_observed_query(query, query_fragment, statement_kind):
    """Match pg_stat_activity's possibly truncated query text.

    The connection hook independently records and matches the complete SQL
    statement before this observer check is reached. PostgreSQL may truncate
    pg_stat_activity.query before the trailing FOR UPDATE clause, so the
    observer correlates the statement's stable SELECT/table prefix with the
    hook's exact-statement event, plus the live lock and blocker evidence.
    """
    normalized = " ".join(query.lower().split())
    if query_fragment.lower() not in normalized:
        return False
    if statement_kind == "update":
        return normalized.startswith("update durable_parser_holds ")
    if statement_kind == "for_update":
        return (
            normalized.startswith("select ")
            and " from durable_parser_holds " in normalized
        )
    return True


def _hold_snapshot(session, hold_id):
    return dict(
        session.execute(
            text(
                "SELECT state, version, source_retained "
                "FROM durable_parser_holds WHERE id = :hold_id"
            ),
            {"hold_id": hold_id},
        ).mappings().one()
    )


def _transaction_diagnostics(session):
    return dict(
        session.execute(
            text(
                "SELECT current_setting('transaction_isolation') AS isolation, "
                "txid_current()::text AS transaction_id, "
                "txid_current_snapshot()::text AS snapshot"
            )
        ).mappings().one()
    )


def _wait_until_postgres_lock_wait(
    observer, second_pid, first_pid, observer_pid, query_fragment, outcomes,
    statement_kind="contains", timeout=10
):
    deadline = time.monotonic() + timeout
    last_activity = None
    while time.monotonic() < deadline:
        last_activity = observer.execute(
            text(
                "SELECT state, wait_event_type, query, pg_blocking_pids(pid) AS blocking_pids, "
                "xact_start, backend_xid::text AS backend_xid, backend_xmin::text AS backend_xmin "
                "FROM pg_stat_activity WHERE pid = :pid"
            ),
            {"pid": second_pid},
        ).mappings().one_or_none()
        if (
            last_activity is not None
            and last_activity["wait_event_type"] == "Lock"
            and first_pid in (last_activity["blocking_pids"] or [])
            and _matches_observed_query(
                last_activity["query"], query_fragment, statement_kind
            )
        ):
            outcomes["lock_observation"] = {
                "observed_at_ns": time.monotonic_ns(),
                "observer_pid": observer_pid,
                "first_worker_pid": first_pid,
                "second_worker_pid": second_pid,
                "state": last_activity["state"],
                "wait_event_type": last_activity["wait_event_type"],
                "query": last_activity["query"],
                "blocking_pids": last_activity["blocking_pids"],
                "xact_start": str(last_activity["xact_start"]),
                "backend_xid": last_activity["backend_xid"],
                "backend_xmin": last_activity["backend_xmin"],
            }
            return
        time.sleep(0.01)
    raise AssertionError(
        "PostgreSQL lock wait was not observed: "
        f"first_worker_pid={first_pid}, second_worker_pid={second_pid}, "
        f"observer_pid={observer_pid}, "
        f"last_activity={dict(last_activity) if last_activity else None!r}, "
        f"second_outcome={outcomes.get('second')!r}, "
        f"second_error={outcomes.get('second_error')!r}, "
        f"second_statements={outcomes.get('second_statements')!r}, "
        f"first_uncommitted_snapshot={outcomes.get('first_uncommitted_snapshot')!r}, "
        f"second_snapshot_before_commit={outcomes.get('second_snapshot_before_commit')!r}, "
        f"second_snapshot_after_error={outcomes.get('second_snapshot_after_error')!r}, "
        f"second_worker_error={outcomes.get('second_worker_error')!r}, "
        f"first_transaction={outcomes.get('first_transaction')!r}, "
        f"second_transaction={outcomes.get('second_transaction')!r}, "
        f"first_commit_completed_ns={outcomes.get('first_commit_completed_ns')!r}, "
        f"second_action_completed_ns={outcomes.get('second_action_completed_ns')!r}, "
        f"lock_observation={outcomes.get('lock_observation')!r}"
    )


def _race(
    engine, factory, first_action, second_action, *, second_sql_fragment,
    second_statement_kind="contains", diagnostic_hold_id=None,
):
    first_locked = threading.Event()
    release_first = threading.Event()
    second_pid_ready = threading.Event()
    second_transition_started = threading.Event()
    outcomes = {"second_statements": []}
    first_pid = {}
    second_pid = {}

    # Keep one observer connection checked out for the entire race. This prevents
    # pool reuse of either worker connection while pg_stat_activity is inspected.
    with engine.connect() as observer:
        observer_pid = observer.execute(text("SELECT pg_backend_pid()")).scalar_one()

        def first_worker():
            try:
                with factory() as session:
                    first_transaction = session.execute(
                        text(
                            "SELECT pg_backend_pid() AS pid, "
                            "current_setting('transaction_isolation') AS isolation, "
                            "txid_current()::text AS transaction_id, "
                            "txid_current_snapshot()::text AS snapshot"
                        )
                    ).mappings().one()
                    first_pid["pid"] = first_transaction["pid"]
                    outcomes["first_transaction"] = dict(first_transaction)
                    outcomes["first_action_started_ns"] = time.monotonic_ns()
                    outcomes["first_action_result"] = first_action(session)
                    outcomes["first_action_completed_ns"] = time.monotonic_ns()
                    if diagnostic_hold_id is not None:
                        outcomes["first_uncommitted_snapshot"] = _hold_snapshot(
                            session, diagnostic_hold_id
                        )
                    first_locked.set()
                    if not release_first.wait(15):
                        raise AssertionError("timed out waiting to release first transaction")
                    session.commit()
                    outcomes["first_commit_completed_ns"] = time.monotonic_ns()
                    outcomes["first"] = "committed"
                    if diagnostic_hold_id is not None:
                        # A post-commit read in a new transaction proves what the
                        # database made visible after the first worker committed.
                        outcomes["first_committed_snapshot"] = _hold_snapshot(
                            session, diagnostic_hold_id
                        )
                outcomes["first_transaction_status"] = "closed"
            except BaseException as exc:  # preserve worker failures for the test thread
                outcomes["first_error"] = exc
                first_locked.set()

        def second_worker():
            try:
                with factory() as session:
                    connection = session.connection()
                    second_transaction = session.execute(
                        text(
                            "SELECT pg_backend_pid() AS pid, "
                            "current_setting('transaction_isolation') AS isolation, "
                            "txid_current()::text AS transaction_id, "
                            "txid_current_snapshot()::text AS snapshot"
                        )
                    ).mappings().one()
                    second_pid["pid"] = second_transaction["pid"]
                    outcomes["second_transaction"] = dict(second_transaction)

                    current_statement = {"record": None}

                    def observe_statement(_connection, _cursor, statement, *_args):
                        record = {
                            "sql": " ".join(statement.split()),
                            "rowcount": None,
                            "started_ns": time.monotonic_ns(),
                            "finished_ns": None,
                        }
                        outcomes["second_statements"].append(record)
                        current_statement["record"] = record
                        if _matches_expected_statement(
                            statement, second_sql_fragment, second_statement_kind
                        ):
                            second_transition_started.set()

                    def observe_statement_result(_connection, cursor, *_args):
                        record = current_statement["record"]
                        if record is not None:
                            record["rowcount"] = cursor.rowcount
                            record["finished_ns"] = time.monotonic_ns()

                    # Record SQL in order and signal only on the exact operation
                    # under test, not an earlier candidate SELECT.
                    event.listen(connection, "before_cursor_execute", observe_statement)
                    event.listen(connection, "after_cursor_execute", observe_statement_result)
                    second_pid_ready.set()
                    try:
                        outcomes["second_action_result"] = second_action(session)
                        outcomes["second_action_completed_ns"] = time.monotonic_ns()
                        if diagnostic_hold_id is not None:
                            outcomes["second_snapshot_before_commit"] = _hold_snapshot(
                                session, diagnostic_hold_id
                            )
                        session.commit()
                        outcomes["second"] = "committed"
                    except BaseException as exc:
                        # Preserve the exception object for isinstance assertions;
                        # repr is rendered only in diagnostics.
                        outcomes["second_error"] = exc
                        if diagnostic_hold_id is not None:
                            try:
                                outcomes["second_snapshot_after_error"] = _hold_snapshot(
                                    session, diagnostic_hold_id
                                )
                            except BaseException as snapshot_error:
                                outcomes["second_snapshot_error"] = repr(snapshot_error)
                        session.rollback()
                    finally:
                        outcomes["second_transaction_status"] = str(
                            session.get_transaction()
                        )
                        event.remove(connection, "before_cursor_execute", observe_statement)
                        event.remove(connection, "after_cursor_execute", observe_statement_result)
            except BaseException as exc:
                outcomes["second_worker_error"] = exc
                second_pid_ready.set()

        with ThreadPoolExecutor(max_workers=1) as first, ThreadPoolExecutor(max_workers=1) as second:
            f1 = first.submit(first_worker)
            assert first_locked.wait(10), "first transaction did not acquire its lock"
            assert "first_error" not in outcomes, repr(outcomes.get("first_error"))
            f2 = second.submit(second_worker)
            try:
                assert second_pid_ready.wait(10), "second transaction did not start"
                assert "second_worker_error" not in outcomes, repr(outcomes.get("second_worker_error"))
                assert first_pid["pid"] != second_pid["pid"], (
                    f"worker sessions share PostgreSQL backend PID {first_pid['pid']}"
                )
                assert observer_pid not in (first_pid["pid"], second_pid["pid"]), (
                    "observer connection must have its own backend: "
                    f"first={first_pid['pid']}, second={second_pid['pid']}, observer={observer_pid}"
                )
                assert second_transition_started.wait(10), (
                    f"second transaction did not reach SQL for {second_sql_fragment!r}"
                )
                # Do not release the first transaction until the fixed observer proves
                # that the second worker's SQL is blocked by the first worker's PID.
                _wait_until_postgres_lock_wait(
                    observer, second_pid["pid"], first_pid["pid"], observer_pid,
                    second_sql_fragment, outcomes, second_statement_kind,
                )
            finally:
                release_first.set()
                f1.result(timeout=20)
                f2.result(timeout=20)

    assert "first_error" not in outcomes, repr(outcomes.get("first_error"))
    assert "second_worker_error" not in outcomes, repr(outcomes.get("second_worker_error"))
    assert outcomes.get("first") == "committed", outcomes
    if diagnostic_hold_id is not None:
        target_statements = [
            statement for statement in outcomes["second_statements"]
            if _matches_expected_statement(
                statement["sql"], second_sql_fragment, second_statement_kind
            )
        ]
        assert target_statements, outcomes
        target = target_statements[0]
        assert outcomes.get("lock_observation") is not None, outcomes
        assert target["started_ns"] < outcomes["lock_observation"]["observed_at_ns"], outcomes
        assert outcomes["lock_observation"]["observed_at_ns"] < outcomes["first_commit_completed_ns"], outcomes
        assert outcomes["first_commit_completed_ns"] < target["finished_ns"], outcomes
    return outcomes

def _snapshot(factory, item):
    with factory() as session:
        hold = session.query(DurableParserHold).filter_by(id=item["hold_id"]).one()
        lease = session.query(UploadLease).filter_by(id=item["lease_id"]).one()
        attachment = None
        if item.get("attachment_id") is not None:
            attachment = session.query(FileAttachment).filter_by(id=item["attachment_id"]).one_or_none()
        user_exists = session.query(User.id).filter_by(id=item["user_id"]).one_or_none() is not None
        return hold, lease, attachment, user_exists


@pytest.mark.parametrize("first_wins", [True, False], ids=["activation-before-account-delete", "account-delete-before-activation"])
def test_activation_and_account_deletion_serialize_on_user_lease_lock(race_store, monkeypatch, first_wins):
    engine, factory, created = race_store
    item = _seed(factory, created)
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)

    def activate(session):
        hold = session.query(DurableParserHold).filter_by(id=item["hold_id"]).one()
        activate_durable_parser_hold(
            session, hold_id=item["hold_id"], expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "test-only-account-race"),
        )

    def delete_account(session):
        result = session.execute(delete(User).where(User.id == item["user_id"]))
        assert result.rowcount == 1

    outcomes = _race(
        engine, factory,
        activate if first_wins else delete_account,
        delete_account if first_wins else activate,
        second_sql_fragment="users",
    )
    hold, lease, _, user_exists = _snapshot(factory, item)
    if first_wins:
        assert outcomes.get("second") == "committed"
        assert hold.state == "active" and hold.source_retained is True
    else:
        assert isinstance(outcomes.get("second_error"), HoldTransitionRejected)
        assert hold.state == "preparing" and hold.source_retained is True
    assert not user_exists
    assert lease.user_id is None


@pytest.mark.parametrize("first_wins", [True, False], ids=["finalization-before-deletion-pending", "deletion-pending-before-finalization"])
def test_finalization_and_deletion_pending_serialize_on_attachment_lock(race_store, monkeypatch, first_wins):
    engine, factory, created = race_store
    item = _seed(factory, created)
    _activate(factory, item, monkeypatch)
    _attachment(factory, item, created)

    def finalize(session):
        finalize_durable_parser_hold(
            session, hold_id=item["hold_id"], owner_token=item["token"],
            attachment_id=item["attachment_id"],
        )

    def mark_pending(session):
        result = session.execute(
            update(FileAttachment)
            .where(FileAttachment.id == item["attachment_id"], FileAttachment.deletion_status == "available")
            .values(deletion_status="deletion_pending")
        )
        assert result.rowcount == 1

    outcomes = _race(
        engine, factory,
        finalize if first_wins else mark_pending,
        mark_pending if first_wins else finalize,
        second_sql_fragment="file_attachments",
    )
    hold, lease, attachment, _ = _snapshot(factory, item)
    assert attachment.deletion_status == "deletion_pending"
    assert hold.source_retained is True
    if first_wins:
        assert outcomes.get("second") == "committed"
        assert hold.file_attachment_id == item["attachment_id"]
        assert lease.status == "committed"
    else:
        assert isinstance(outcomes.get("second_error"), HoldTransitionRejected)
        assert hold.file_attachment_id is None
        assert lease.status == "processing"


@pytest.mark.parametrize("_repeat", range(3), ids=["repeat-1", "repeat-2", "repeat-3"])
@pytest.mark.parametrize("first_wins", [True, False], ids=["activation-before-unresolved", "unresolved-before-activation"])
def test_activation_and_unresolved_transition_serialize_on_hold_version(
    race_store, monkeypatch, first_wins, _repeat
):
    engine, factory, created = race_store
    item = _seed(factory, created)
    monkeypatch.setattr(durable_parser_holds, "_verify_placement_evidence", lambda _evidence: True)

    def activate(session):
        hold = session.query(DurableParserHold).filter_by(id=item["hold_id"]).one()
        activate_durable_parser_hold(
            session, hold_id=item["hold_id"], expected_version=0,
            evidence=PlacementEvidence(hold_identity(hold), "test-only-unresolved-race"),
        )

    def unresolved(session):
        # Activation advances preparing/version=0 to active/version=1.
        # If activation wins, unresolved must use that new version; if
        # unresolved wins first, activation expected_version=0 is rejected.
        mark_durable_parser_hold_unresolved(
            session, hold_id=item["hold_id"], expected_version=1 if first_wins else 0
        )

    outcomes = _race(
        engine, factory,
        activate if first_wins else unresolved,
        unresolved if first_wins else activate,
        second_sql_fragment="durable_parser_holds",
        second_statement_kind="update" if first_wins else "for_update",
        diagnostic_hold_id=item["hold_id"],
    )
    hold, _, _, _ = _snapshot(factory, item)
    if first_wins:
        # Activation advances version to 1; unresolved then advances it to 2.
        assert outcomes.get("second") == "committed"
        assert hold.version == 2
    else:
        # Unresolved wins at version 0; activation cannot revive it.
        assert isinstance(outcomes.get("second_error"), HoldTransitionRejected)
        assert hold.version == 1
    assert hold.source_retained is True
    assert hold.state == "unresolved"


@pytest.mark.parametrize("first_wins", [True, False], ids=["finalization-before-unresolved", "unresolved-before-finalization"])
def test_finalization_and_unresolved_transition_serialize_without_source_release(race_store, monkeypatch, first_wins):
    engine, factory, created = race_store
    item = _seed(factory, created)
    _activate(factory, item, monkeypatch)
    _attachment(factory, item, created)

    def finalize(session):
        finalize_durable_parser_hold(
            session, hold_id=item["hold_id"], owner_token=item["token"],
            attachment_id=item["attachment_id"],
        )

    def unresolved(session):
        mark_durable_parser_hold_unresolved(session, hold_id=item["hold_id"], expected_version=1)

    outcomes = _race(
        engine, factory,
        finalize if first_wins else unresolved,
        unresolved if first_wins else finalize,
        second_sql_fragment="durable_parser_holds",
        second_statement_kind="update" if first_wins else "for_update",
        diagnostic_hold_id=item["hold_id"],
    )
    hold, lease, attachment, _ = _snapshot(factory, item)
    assert hold.source_retained is True
    if first_wins:
        # Finalization commits first; the subsequent unresolved transition is valid
        # and must preserve the attachment binding and retained source.
        assert outcomes.get("second") == "committed"
        assert hold.state == "unresolved"
        assert hold.file_attachment_id == item["attachment_id"]
        assert lease.status == "committed"
    else:
        assert isinstance(outcomes.get("second_error"), HoldTransitionRejected)
        assert hold.state == "unresolved"
        assert hold.file_attachment_id is None
        assert lease.status == "processing"
    assert attachment is not None
