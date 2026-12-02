"Tests for the isolated durable upload extraction worker."""
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import User
from app.services import storage
from app.services.file_read_leases import has_active_file_read_leases
from app.models.file_attachment import FileAttachment
from app.models.upload_processing_job import UploadProcessingJob
from app.services.file_text_extractor import FileTextExtractionError
from app.services.storage import PreserveMaterializedFile
from app.services.upload_leases import (
    claim_upload_lease,
    create_upload_lease,
    finalize_upload_lease,
    queue_upload_lease,
)
from app.services.upload_processing_jobs import create_upload_processing_job
from app.services.upload_processing_worker import (
    UploadProcessingWorkerError,
    process_upload_extraction_job,
    process_upload_index_job,
)


def _committed_attachment(client, db_session, email):
    response = client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPass123"},
    )
    assert response.status_code in (200, 201), response.text
    user = db_session.query(User).filter(User.email == email).one()
    object_key = f"users/{user.id}/{email}.txt"
    lease, ingress_token = create_upload_lease(
        db_session, user_id=user.id, object_key=object_key
    )
    assert queue_upload_lease(
        db_session, lease_id=lease.id, generation=1, owner_token=ingress_token
    )
    processing_claim = claim_upload_lease(
        db_session, lease_id=lease.id, lease_seconds=300
    )
    assert processing_claim is not None
    lease_generation, lease_token = processing_claim

    attachment = FileAttachment(
        user_id=user.id,
        original_filename="worker.txt",
        stored_filename=f"{email}.txt",
        object_key=object_key,
        content_type="text/plain",
        size_bytes=12,
        extracted_text=None,
    )
    db_session.add(attachment)
    db_session.flush()
    assert finalize_upload_lease(
        db_session,
        lease_id=lease.id,
        generation=lease_generation,
        owner_token=lease_token,
        attachment_id=attachment.id,
    )
    job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="extract"
    )
    assert created
    db_session.commit()
    return user, lease, attachment, job


def _fake_materialize(*_args, **_kwargs):
    @contextmanager
    def materialized():
        yield Path("/tmp/worker-test-source.txt")
    return materialized()


def test_extraction_worker_persists_result_and_enqueues_index_job(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    user, lease, attachment, job = _committed_attachment(
        client, db_session, "worker-success@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(worker, "extract_text_isolated", lambda *_args, **_kwargs: "  extracted text  ")

    assert process_upload_extraction_job(db_session, job_id=job.id) is True
    assert has_active_file_read_leases(attachment.id) is False

    db_session.refresh(attachment)
    db_session.refresh(job)
    assert attachment.extracted_text == "  extracted text  "
    assert job.status == "succeeded"
    index_job = (
        db_session.query(UploadProcessingJob)
        .filter_by(lease_id=lease.id, stage="index", stage_revision=1)
        .one()
    )
    assert index_job.status == "pending_dispatch"
    assert index_job.attempt_count == 0
    assert user.id == attachment.user_id


def test_extraction_worker_duplicate_delivery_is_noop(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-duplicate@example.com"
    )
    attachment_id = attachment.id
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(worker, "extract_text_isolated", lambda *_args, **_kwargs: "extracted")

    assert process_upload_extraction_job(db_session, job_id=job.id) is True
    assert process_upload_extraction_job(db_session, job_id=job.id) is False
    # The worker deliberately commits and releases its connection around I/O;
    # assert against a fresh scalar read rather than refreshing the pre-worker
    # ORM instance retained by the test helper.
    extracted_text = db_session.execute(
        select(FileAttachment.extracted_text).where(FileAttachment.id == attachment_id)
    ).scalar_one()
    assert extracted_text == "extracted"


def test_extraction_worker_rejects_pending_caller_changes(
    client, db_session
):
    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-dirty-session@example.com"
    )
    attachment.extracted_text = "caller-owned pending value"

    with pytest.raises(UploadProcessingWorkerError, match="clean session"):
        process_upload_extraction_job(db_session, job_id=job.id)

    assert attachment.extracted_text == "caller-owned pending value"
    assert attachment in db_session.dirty


def test_extraction_worker_marks_invalid_document_terminal(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-invalid@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)

    def invalid_document(*_args, **_kwargs):
        raise FileTextExtractionError("sensitive parser details")

    monkeypatch.setattr(worker, "extract_text_isolated", invalid_document)
    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "failed_terminal"
    assert job.last_error_code == "document_extraction_invalid"
    assert "sensitive" not in (job.last_error_code or "")
    assert attachment.extracted_text is None


def test_extraction_worker_retries_transient_storage_failure(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-storage-retry@example.com"
    )

    def storage_unavailable(*_args, **_kwargs):
        raise worker.StorageError("sensitive storage backend details")

    monkeypatch.setattr(storage, "materialize_file", storage_unavailable)

    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "retry_wait"
    assert job.attempt_count == 1
    assert job.last_error_code == "storage_read_failed"
    assert job.owner_token_hash is None
    assert job.expires_at is None
    assert attachment.extracted_text is None
    assert "sensitive" not in (job.last_error_code or "")


def test_extraction_worker_discards_result_when_fence_is_lost(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-lost-fence@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(worker, "extract_text_isolated", lambda *_args, **_kwargs: "must not persist")
    monkeypatch.setattr(worker, "heartbeat_upload_processing_job", lambda *_args, **_kwargs: False)

    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(attachment)
    db_session.refresh(job)
    assert attachment.extracted_text is None
    assert job.status == "processing"
    assert job.owner_token_hash is not None
    assert job.completed_at is None


def test_extraction_worker_fails_closed_when_parser_cannot_confirm_stop(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, lease, attachment, job = _committed_attachment(
        client, db_session, "worker-parser-stop-unknown@example.com"
    )
    source_path = Path("/tmp/retained-parser-source.txt")
    heartbeat_calls = []

    @contextmanager
    def parser_source(*_args, **_kwargs):
        yield source_path
        raise PreserveMaterializedFile(source_path)

    def unexpected_heartbeat(*_args, **_kwargs):
        heartbeat_calls.append(True)
        return True

    monkeypatch.setattr(storage, "materialize_file", parser_source)
    monkeypatch.setattr(worker, "extract_text_isolated", lambda *_args, **_kwargs: "must not persist")
    monkeypatch.setattr(worker, "heartbeat_upload_processing_job", unexpected_heartbeat)

    with pytest.raises(PreserveMaterializedFile):
        process_upload_extraction_job(db_session, job_id=job.id)

    db_session.expire_all()
    stored_text = db_session.execute(
        select(FileAttachment.extracted_text).where(FileAttachment.id == attachment.id)
    ).scalar_one()
    stored_job = db_session.get(UploadProcessingJob, job.id)
    stored_lease = db_session.get(type(lease), lease.id)

    assert stored_text is None
    assert stored_job.status == "processing"
    assert stored_job.owner_token_hash is not None
    assert stored_job.completed_at is None
    assert stored_lease.status == "committed"
    assert heartbeat_calls == []

def test_extraction_worker_classifies_unexpected_materialization_failure(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-unexpected-materialization@example.com"
    )

    def unexpected_materialization_failure(*_args, **_kwargs):
        raise RuntimeError("private storage path and backend details")

    monkeypatch.setattr(storage, "materialize_file", unexpected_materialization_failure)

    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "failed_terminal"
    assert job.last_error_code == "extraction_internal_error"
    assert "private" not in (job.last_error_code or "")
    assert attachment.extracted_text is None


def test_extraction_worker_classifies_unexpected_parser_failure(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-unexpected-error@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)

    def unexpected_parser_failure(*_args, **_kwargs):
        raise RuntimeError("private parser path and document details")

    monkeypatch.setattr(worker, "extract_text_isolated", unexpected_parser_failure)

    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "failed_terminal"
    assert job.last_error_code == "extraction_internal_error"
    assert "private" not in (job.last_error_code or "")
    assert attachment.extracted_text is None


def test_extraction_worker_classifies_supervised_parser_timeout(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker
    from app.services.file_extraction_supervisor import ExtractionSupervisorError

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-parser-timeout@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)

    def timed_out(*_args, **_kwargs):
        raise ExtractionSupervisorError("parser_timeout")

    monkeypatch.setattr(worker, "extract_text_isolated", timed_out)

    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "failed_terminal"
    assert job.last_error_code == "extraction_timeout"
    assert attachment.extracted_text is None


def test_extraction_worker_renews_processing_fence_during_parsing(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-heartbeat@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(worker, "_renew_processing_fence", lambda **_kwargs: True)

    def parser(*_args, **kwargs):
        assert kwargs["heartbeat"]() is True
        return "renewed text"

    monkeypatch.setattr(worker, "extract_text_isolated", parser)

    assert process_upload_extraction_job(db_session, job_id=job.id) is True
    db_session.refresh(attachment)
    assert attachment.extracted_text == "renewed text"


def test_extraction_worker_leaves_job_processing_on_post_parse_db_failure(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-post-parse-db@example.com"
    )
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(
        worker, "extract_text_isolated", lambda *_args, **_kwargs: "parsed text"
    )

    def database_failure(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(worker, "heartbeat_upload_processing_job", database_failure)

    assert process_upload_extraction_job(db_session, job_id=job.id) is False

    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "processing"
    assert job.owner_token_hash is not None
    assert attachment.extracted_text is None


def test_extraction_worker_leaves_job_processing_on_result_commit_failure(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker

    _, _, attachment, job = _committed_attachment(
        client, db_session, "worker-result-commit@example.com"
    )
    job_id, attachment_id = job.id, attachment.id
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(
        worker, "extract_text_isolated", lambda *_args, **_kwargs: "parsed text"
    )

    def commit_failure(*_args, **_kwargs):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(worker, "complete_upload_processing_job", commit_failure)

    assert process_upload_extraction_job(db_session, job_id=job_id) is False

    db_session.expire_all()
    stored_job = db_session.get(UploadProcessingJob, job_id)
    stored_attachment = db_session.get(FileAttachment, attachment_id)
    assert stored_job is not None
    assert stored_attachment is not None
    assert stored_job.status == "processing"
    assert stored_attachment.extracted_text is None


def test_upload_job_can_be_durably_cancelled(client, db_session, monkeypatch):
    from app.services import upload_processing_worker as worker
    from app.services.upload_processing_jobs import cancel_upload_processing_job

    user, _lease, attachment, job = _committed_attachment(
        client, db_session, "worker-cancel@example.com"
    )
    job_id, attachment_id, user_id = job.id, attachment.id, user.id
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(
        worker,
        "extract_text_isolated",
        lambda *_args, **_kwargs: pytest.fail("cancelled job must not parse"),
    )

    assert cancel_upload_processing_job(
        db_session, job_id=job_id, user_id=user_id
    )
    db_session.commit()
    assert not cancel_upload_processing_job(
        db_session, job_id=job_id, user_id=user_id + 1_000_000
    )
    db_session.rollback()

    assert process_upload_extraction_job(db_session, job_id=job_id) is False
    db_session.expire_all()
    stored_job = db_session.get(UploadProcessingJob, job_id)
    stored_attachment = db_session.get(FileAttachment, attachment_id)
    assert stored_job is not None
    assert stored_attachment is not None
    assert stored_job.status == "cancelled"
    assert stored_job.owner_token_hash is None
    assert stored_attachment.extracted_text is None


def test_upload_job_hard_lifetime_is_terminal_not_reclaimable(
    client, db_session, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from app.services import upload_processing_worker as worker

    _, _lease, attachment, job = _committed_attachment(
        client, db_session, "worker-lifetime@example.com"
    )
    job.started_at = datetime.now(timezone.utc) - timedelta(
        seconds=worker.MAX_JOB_LIFETIME_SECONDS + 10
    )
    db_session.commit()
    monkeypatch.setattr(storage, "materialize_file", _fake_materialize)
    monkeypatch.setattr(
        worker,
        "extract_text_isolated",
        lambda *_args, **_kwargs: pytest.fail("expired job must not parse"),
    )

    assert process_upload_extraction_job(db_session, job_id=job.id) is False
    db_session.refresh(job)
    db_session.refresh(attachment)
    assert job.status == "failed_terminal"
    assert job.last_error_code == "job_lifetime_exceeded"
    assert attachment.extracted_text is None


def test_index_worker_persists_only_for_current_source(
    client, db_session, monkeypatch
):
    from datetime import datetime, timezone

    from app.services import upload_processing_worker as worker
    from app.services.upload_processing_jobs import create_upload_processing_job

    user, lease, attachment, _extract_job = _committed_attachment(
        client, db_session, "worker-index-stage@example.com"
    )
    attachment.extracted_text = "indexable source"
    db_session.commit()

    index_job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="index", stage_revision=1
    )
    assert created
    db_session.commit()

    class Prepared:
        text_fingerprint = "fingerprint"
        chunks = ("indexable source",)
        embeddings = ((0.1,),)
        provider = "test"
        model = "test"
        embedding_fingerprint = "embedding-fingerprint"

    persisted = []

    def fake_persist(db, file, prepared):
        file.indexed_at = datetime.now(timezone.utc)
        persisted.append((file.id, prepared))
        return 1

    monkeypatch.setattr(worker, "prepare_file_index", lambda _text: Prepared())
    monkeypatch.setattr(worker, "persist_file_index", fake_persist)

    assert process_upload_index_job(db_session, job_id=index_job.id) is True
    db_session.refresh(index_job)
    assert index_job.status == "succeeded"
    assert len(persisted) == 1
    assert persisted[0][0] == attachment.id
    assert user.id == attachment.user_id


def test_index_worker_discards_prepared_index_for_stale_source(
    client, db_session, monkeypatch
):
    from app.services import upload_processing_worker as worker
    from app.services.upload_processing_jobs import create_upload_processing_job

    _user, lease, attachment, _extract_job = _committed_attachment(
        client, db_session, "worker-index-stale@example.com"
    )
    attachment.extracted_text = "original source"
    db_session.commit()

    index_job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="index", stage_revision=1
    )
    assert created
    db_session.commit()

    class Prepared:
        text_fingerprint = "fingerprint"
        chunks = ("original source",)
        embeddings = ((0.1,),)
        provider = "test"
        model = "test"
        embedding_fingerprint = "embedding-fingerprint"

    persisted = []
    monkeypatch.setattr(worker, "prepare_file_index", lambda _text: Prepared())
    monkeypatch.setattr(
        worker,
        "persist_file_index",
        lambda db, file, prepared: persisted.append(file.id),
    )

    real_fingerprint = worker.extracted_text_fingerprint
    calls = []

    def changing_fingerprint(text):
        calls.append(text)
        return real_fingerprint(text) if len(calls) == 1 else "changed"

    monkeypatch.setattr(worker, "extracted_text_fingerprint", changing_fingerprint)

    assert process_upload_index_job(db_session, job_id=index_job.id) is False
    db_session.refresh(index_job)
    db_session.refresh(attachment)
    assert persisted == []
    assert index_job.status == "processing"
    assert attachment.extracted_text == "original source"


def test_index_worker_hard_lifetime_is_rechecked_after_embedding(
    client, db_session, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from app.models.upload_processing_job import UploadProcessingJob
    from app.services import upload_processing_worker as worker
    from app.services.upload_processing_jobs import create_upload_processing_job

    _user, lease, attachment, _extract_job = _committed_attachment(
        client, db_session, "worker-index-lifetime@example.com"
    )
    attachment.extracted_text = "indexable source"
    db_session.commit()

    index_job, created = create_upload_processing_job(
        db_session, lease_id=lease.id, stage="index", stage_revision=1
    )
    assert created
    db_session.commit()

    class Prepared:
        text_fingerprint = "fingerprint"
        chunks = ("indexable source",)
        embeddings = ((0.1,),)
        provider = "test"
        model = "test"
        embedding_fingerprint = "embedding-fingerprint"

    persisted = []

    def expire_during_embedding(_text):
        current_job = db_session.get(UploadProcessingJob, index_job.id)
        current_job.started_at = datetime.now(timezone.utc) - timedelta(
            seconds=worker.MAX_JOB_LIFETIME_SECONDS + 10
        )
        db_session.commit()
        return Prepared()

    monkeypatch.setattr(worker, "prepare_file_index", expire_during_embedding)
    monkeypatch.setattr(
        worker,
        "persist_file_index",
        lambda db, file, prepared: persisted.append(file.id),
    )

    assert process_upload_index_job(db_session, job_id=index_job.id) is False
    db_session.refresh(index_job)
    db_session.refresh(attachment)
    assert persisted == []
    assert index_job.status == "failed_terminal"
    assert index_job.last_error_code == "job_lifetime_exceeded"
    assert attachment.indexed_at is None
