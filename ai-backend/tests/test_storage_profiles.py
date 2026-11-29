"""Tests for immutable storage-profile identity capture."""
import hashlib
import os
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models.file_attachment import FileAttachment
from app.models.storage_cleanup_outbox import StorageCleanupOutbox
from app.models.storage_profile import StorageProfile
from app.models.user import User
from app.services import storage_profiles


def _require_isolated_local_test_database():
    """Skip concurrency writes unless pytest targets the disposable local CI DB."""
    value = os.getenv(
        "TEST_DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/ai_backend_test",
    )
    parsed = make_url(value)
    if (
        parsed.drivername.split("+", 1)[0] != "postgresql"
        or parsed.host not in {"localhost", "127.0.0.1"}
        or parsed.port != 5432
        or parsed.database != "ai_backend_test"
        or parsed.query
    ):
        pytest.skip(
            "Concurrent storage-profile test requires the isolated "
            "localhost:5432/ai_backend_test database"
        )


def test_safe_endpoint_preserves_path_and_port_without_credentials():
    assert storage_profiles._safe_endpoint(
        "https://objects.example.test:9443/s3/api/"
    ) == "https://objects.example.test:9443/s3/api"


@pytest.mark.parametrize(
    "value",
    [
        "file:///tmp/storage",
        "https://objects.example.test?token=secret",
        "https://objects.example.test#fragment",
        "https://objects.example.test:invalid",
        "https://user:password@objects.example.test",
    ],
)
def test_safe_endpoint_rejects_unsafe_or_ambiguous_urls(value):
    with pytest.raises(ValueError):
        storage_profiles._safe_endpoint(value)


def test_get_or_create_active_profile_uses_s3_identity_without_secret_values(monkeypatch):
    monkeypatch.setattr(settings, "S3_BUCKET", "private-bucket")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://objects.example.test/s3")
    monkeypatch.setattr(settings, "S3_REGION", "us-east-1")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "do-not-persist-access")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "do-not-persist-secret")
    monkeypatch.setattr(storage_profiles, "_s3_enabled", lambda: True)
    db = MagicMock()
    profile = MagicMock()
    db.get.return_value = profile

    assert storage_profiles.get_or_create_active_storage_profile(db) is profile
    params = db.execute.call_args.args[0].compile().params
    assert params["provider"] == "s3"
    assert params["bucket"] == "private-bucket"
    assert params["endpoint_url"] == "https://objects.example.test/s3"
    assert "do-not-persist-access" not in repr(params)
    assert "do-not-persist-secret" not in repr(params)
    db.get.assert_called_once()


def test_concurrent_profile_creation_converges_to_one_postgres_row(
    db_session, monkeypatch, tmp_path
):
    """Independent PostgreSQL sessions must converge on the deterministic profile."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import select, func
    from sqlalchemy.orm import sessionmaker

    from app.models.storage_profile import StorageProfile

    _require_isolated_local_test_database()
    test_engine = db_session.get_bind().engine
    sessions = sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "concurrent-profile"))
    monkeypatch.setattr(storage_profiles, "_s3_enabled", lambda: False)

    barrier = Barrier(2)

    def create_profile():
        with sessions() as session:
            barrier.wait(timeout=5)
            profile = storage_profiles.get_or_create_active_storage_profile(session)
            profile_id = profile.id
            session.commit()
            return profile_id

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(create_profile)
            second = executor.submit(create_profile)
            first_id = first.result(timeout=15)
            second_id = second.result(timeout=15)

        assert first_id == second_id
        with sessions() as session:
            count = session.scalar(
                select(func.count())
                .select_from(StorageProfile)
                .where(StorageProfile.id == first_id)
            )
            assert count == 1
            session.query(StorageProfile).filter(
                StorageProfile.id == first_id
            ).delete(synchronize_session=False)
            session.commit()
    finally:
        with sessions() as session:
            session.query(StorageProfile).filter(
                StorageProfile.root_path == str(tmp_path / "concurrent-profile")
            ).delete(synchronize_session=False)
            session.commit()



@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", hashlib.sha256(uuid.uuid4().bytes).hexdigest()),
        ("provider", "s3"),
        ("bucket", "replacement-bucket"),
        ("endpoint_url", "https://replacement.example.test"),
        ("region", "eu-west-1"),
        ("root_path", "/replacement/storage"),
        ("credential_ref", "env:REPLACEMENT_CREDENTIALS"),
    ],
)
def test_storage_profile_identity_cannot_be_rewritten_in_postgres(
    db_session, tmp_path, field, value
):
    """A database trigger must protect every field used to route stored objects."""
    from app.models.storage_profile import StorageProfile

    profile_id = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    original_root = str(tmp_path / "immutable-storage")
    db_session.add(
        StorageProfile(
            id=profile_id,
            provider="local",
            bucket=None,
            endpoint_url=None,
            region=None,
            root_path=original_root,
            credential_ref=None,
        )
    )
    owner = User(
        email=f"storage-profile-{uuid.uuid4().hex}@example.test",
        hashed_password="test-hash",
    )
    db_session.add(owner)
    db_session.flush()
    attachment = FileAttachment(
        user_id=owner.id,
        original_filename="original.txt",
        stored_filename=f"{uuid.uuid4().hex}.txt",
        object_key="users/immutable/file.txt",
        storage_profile_id=profile_id,
        content_type="text/plain",
        size_bytes=1,
    )
    db_session.add(attachment)
    db_session.flush()
    attachment_id = attachment.id
    cleanup_intent = StorageCleanupOutbox(
        storage_profile_id=profile_id,
        operation="delete_file",
        object_key="users/immutable/file.txt",
        fallback_path=str(tmp_path / "immutable-storage" / "file.txt"),
        status="pending",
    )
    db_session.add(cleanup_intent)
    db_session.flush()
    intent_id = cleanup_intent.id

    with pytest.raises(IntegrityError, match="storage profile identity is immutable"):
        with db_session.begin_nested():
            db_session.execute(
                update(StorageProfile)
                .where(StorageProfile.id == profile_id)
                .values(**{field: value})
            )

    db_session.expire_all()
    stored = db_session.get(StorageProfile, profile_id)
    saved_intent = db_session.get(StorageCleanupOutbox, intent_id)
    saved_attachment = db_session.get(FileAttachment, attachment_id)
    assert stored is not None
    assert stored.id == profile_id
    assert stored.provider == "local"
    assert stored.root_path == original_root
    assert saved_intent is not None
    assert saved_intent.storage_profile_id == profile_id
    assert saved_attachment is not None
    assert saved_attachment.storage_profile_id == profile_id


def test_storage_profile_metadata_update_is_allowed(db_session, tmp_path):
    """Non-routing metadata may change without weakening immutable identity."""
    profile_id = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    db_session.add(
        StorageProfile(
            id=profile_id,
            provider="local",
            bucket=None,
            endpoint_url=None,
            region=None,
            root_path=str(tmp_path / "metadata-storage"),
            credential_ref=None,
        )
    )
    db_session.flush()
    replacement_time = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.execute(
        update(StorageProfile)
        .where(StorageProfile.id == profile_id)
        .values(created_at=replacement_time)
    )
    db_session.flush()
    db_session.expire_all()
    saved = db_session.get(StorageProfile, profile_id)
    assert saved is not None
    assert saved.created_at == replacement_time


def test_storage_profile_cannot_be_deleted_while_cleanup_intent_references_it(
    db_session, tmp_path
):
    """The RESTRICT FK keeps a committed cleanup target resolvable."""
    profile_id = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    profile = StorageProfile(
        id=profile_id,
        provider="local",
        bucket=None,
        endpoint_url=None,
        region=None,
        root_path=str(tmp_path / "referenced-storage"),
        credential_ref=None,
    )
    db_session.add(profile)
    db_session.flush()
    db_session.add(
        StorageCleanupOutbox(
            storage_profile_id=profile_id,
            operation="delete_file",
            object_key="users/referenced/file.txt",
            fallback_path=str(tmp_path / "referenced-storage" / "file.txt"),
            status="pending",
        )
    )
    db_session.flush()

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.delete(profile)
            db_session.flush()

    db_session.expire_all()
    assert db_session.get(StorageProfile, profile_id) is not None
