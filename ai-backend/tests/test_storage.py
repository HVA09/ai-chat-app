from pathlib import Path

from app.services import storage


def test_local_storage_round_trip(tmp_path, monkeypatch):
    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(storage.settings, name, "")

    path = tmp_path / "example.txt"
    path.write_text("hello", encoding="utf-8")

    storage.put_file(path, "users/1/example.txt", "text/plain")
    body = storage.open_file("users/1/example.txt", path)
    assert body.read() == b"hello"
    body.close()

    storage.delete_file("users/1/example.txt", path)
    assert not path.exists()


def test_s3_requires_complete_configuration(monkeypatch):
    monkeypatch.setattr(storage.settings, "S3_BUCKET", "bucket")
    monkeypatch.setattr(storage.settings, "S3_ENDPOINT_URL", "https://s3.example.test")
    monkeypatch.setattr(storage.settings, "S3_REGION", "")
    monkeypatch.setattr(storage.settings, "S3_ACCESS_KEY_ID", "key")
    monkeypatch.setattr(storage.settings, "S3_SECRET_ACCESS_KEY", "secret")
    assert storage._s3_enabled() is False


def test_s3_client_uses_sigv4(monkeypatch):
    monkeypatch.setattr(storage.settings, "S3_BUCKET", "bucket")
    monkeypatch.setattr(storage.settings, "S3_ENDPOINT_URL", "https://s3.example.test")
    monkeypatch.setattr(storage.settings, "S3_REGION", "us-west-004")
    monkeypatch.setattr(storage.settings, "S3_ACCESS_KEY_ID", "key")
    monkeypatch.setattr(storage.settings, "S3_SECRET_ACCESS_KEY", "secret")

    seen = {}

    class FakeBoto3:
        def client(self, service, **kwargs):
            seen["service"] = service
            seen["kwargs"] = kwargs
            return object()

    monkeypatch.setattr(storage, "boto3", FakeBoto3())
    client = storage._client()

    assert client is not None
    assert seen["service"] == "s3"
    assert seen["kwargs"]["endpoint_url"] == "https://s3.example.test"
    assert seen["kwargs"]["region_name"] == "us-west-004"
    assert seen["kwargs"]["aws_access_key_id"] == "key"
    assert seen["kwargs"]["aws_secret_access_key"] == "secret"
    assert seen["kwargs"]["config"].signature_version == "s3v4"


def test_check_connection_lists_bucket_with_file_listing_permission(monkeypatch):
    for name, value in (
        ("S3_BUCKET", "bucket"),
        ("S3_ENDPOINT_URL", "https://s3.example.test"),
        ("S3_REGION", "us-west-004"),
        ("S3_ACCESS_KEY_ID", "key"),
        ("S3_SECRET_ACCESS_KEY", "secret"),
    ):
        monkeypatch.setattr(storage.settings, name, value)

    class FakeClient:
        def list_objects_v2(self, **kwargs):
            assert kwargs == {"Bucket": "bucket", "MaxKeys": 1}

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())
    storage.check_connection()

def _enable_s3(monkeypatch):
    for name, value in (
        ("S3_BUCKET", "bucket"),
        ("S3_ENDPOINT_URL", "https://s3.example.test"),
        ("S3_REGION", "us-west-004"),
        ("S3_ACCESS_KEY_ID", "key"),
        ("S3_SECRET_ACCESS_KEY", "secret"),
    ):
        monkeypatch.setattr(storage.settings, name, value)


def test_materialize_file_uses_local_fallback_without_s3(monkeypatch, tmp_path):
    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(storage.settings, name, "")

    fallback = tmp_path / "example.csv"
    fallback.write_bytes(b"local data")

    with storage.materialize_file(None, fallback) as materialized:
        assert materialized == fallback
        assert materialized.read_bytes() == b"local data"

    assert fallback.exists()


def test_materialize_file_uses_and_cleans_temporary_remote_file(monkeypatch, tmp_path):
    import io

    _enable_s3(monkeypatch)
    fallback = tmp_path / "example.csv"
    fallback.write_bytes(b"stale local data")
    body = io.BytesIO(b"remote data")
    monkeypatch.setattr(storage, "open_file", lambda key, path: body)

    with storage.materialize_file("users/1/example.csv", fallback) as materialized:
        assert materialized != fallback
        assert materialized.read_bytes() == b"remote data"
        assert materialized.exists()

    assert not materialized.exists()
    assert fallback.read_bytes() == b"stale local data"
    assert body.closed


def test_delete_user_objects_batches_large_prefix(monkeypatch):
    _enable_s3(monkeypatch)
    keys = [f"users/42/{index}.txt" for index in range(1001)]
    deleted_batches = []

    class FakePaginator:
        def paginate(self, **kwargs):
            assert kwargs == {"Bucket": "bucket", "Prefix": "users/42/"}
            return [{"Contents": [{"Key": key} for key in keys]}]

    class FakeClient:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator()

        def delete_objects(self, **kwargs):
            batch = kwargs["Delete"]["Objects"]
            assert len(batch) <= 1000
            assert all(item["Key"].startswith("users/42/") for item in batch)
            deleted_batches.append([item["Key"] for item in batch])
            return {"Errors": []}

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())

    storage.delete_user_objects(42)

    assert [len(batch) for batch in deleted_batches] == [1000, 1]
    assert [key for batch in deleted_batches for key in batch] == keys


def test_delete_user_objects_raises_when_remote_delete_reports_errors(monkeypatch):
    import pytest

    _enable_s3(monkeypatch)

    class FakePaginator:
        def paginate(self, **kwargs):
            return [{"Contents": [{"Key": "users/42/orphan.txt"}]}]

    class FakeClient:
        def get_paginator(self, name):
            return FakePaginator()

        def delete_objects(self, **kwargs):
            return {"Errors": [{"Key": "users/42/orphan.txt", "Code": "AccessDenied"}]}

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())

    with pytest.raises(storage.StorageError):
        storage.delete_user_objects(42)


def test_delete_user_objects_is_noop_without_s3(monkeypatch):
    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(storage.settings, name, "")

    def unexpected_client():
        raise AssertionError("S3 client should not be constructed")

    monkeypatch.setattr(storage, "_client", unexpected_client)

    storage.delete_user_objects(42)


def test_open_file_uses_local_fallback_only_when_remote_object_is_missing(
    monkeypatch, tmp_path
):
    import pytest
    from botocore.exceptions import ClientError

    _enable_s3(monkeypatch)
    fallback = tmp_path / "example.txt"
    fallback.write_bytes(b"legacy local copy")

    missing = ClientError(
        {
            "Error": {"Code": "NoSuchKey", "Message": "missing"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        },
        "GetObject",
    )

    class FakeClient:
        def get_object(self, **kwargs):
            raise missing

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())
    with storage.open_file("users/1/example.txt", fallback) as body:
        assert body.read() == b"legacy local copy"


def test_open_file_does_not_fall_back_on_remote_access_denied(
    monkeypatch, tmp_path
):
    import pytest
    from botocore.exceptions import ClientError

    _enable_s3(monkeypatch)
    fallback = tmp_path / "example.txt"
    fallback.write_bytes(b"stale local copy")
    denied = ClientError(
        {
            "Error": {"Code": "AccessDenied", "Message": "denied"},
            "ResponseMetadata": {"HTTPStatusCode": 403},
        },
        "GetObject",
    )

    class FakeClient:
        def get_object(self, **kwargs):
            raise denied

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())
    with pytest.raises(storage.StorageError):
        storage.open_file("users/1/example.txt", fallback)


def test_open_file_does_not_fall_back_on_remote_connection_error(
    monkeypatch, tmp_path
):
    import pytest
    from botocore.exceptions import EndpointConnectionError

    _enable_s3(monkeypatch)
    fallback = tmp_path / "example.txt"
    fallback.write_bytes(b"stale local copy")

    class FakeClient:
        def get_object(self, **kwargs):
            raise EndpointConnectionError(endpoint_url="https://s3.example.test")

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())
    with pytest.raises(storage.StorageError):
        storage.open_file("users/1/example.txt", fallback)

def test_get_bytes_enforces_local_size_limit(monkeypatch, tmp_path):
    import pytest

    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(storage.settings, name, "")

    monkeypatch.setattr(storage.settings, "UPLOAD_DIR", str(tmp_path))
    object_key = "previews/42/artifact/index.html"
    storage.put_bytes(b"12345", object_key, "text/html")

    generated_root = tmp_path / ".generated-objects"
    stored_files = list(generated_root.iterdir())
    assert len(stored_files) == 1
    assert stored_files[0].name.isalnum()
    assert stored_files[0].name == storage._local_bytes_path(object_key).name

    with pytest.raises(storage.StorageError):
        storage.get_bytes(object_key, max_bytes=4)
    assert storage.get_bytes(object_key, max_bytes=5) == b"12345"


def test_local_generated_object_paths_do_not_use_object_key_as_a_path(
    monkeypatch, tmp_path
):
    import pytest

    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(storage.settings, name, "")

    monkeypatch.setattr(storage.settings, "UPLOAD_DIR", str(tmp_path))
    object_key = "previews/42/artifact/nested/index.html"
    storage.put_bytes(b"safe", object_key, "text/html")

    assert not (tmp_path / object_key).exists()
    assert storage.get_bytes(object_key) == b"safe"

    with pytest.raises(storage.StorageError):
        storage.get_bytes("../../outside.txt")


def test_materialize_file_preserves_temp_when_supervisor_cannot_confirm_stop(
    monkeypatch, tmp_path
):
    import io
    import pytest

    _enable_s3(monkeypatch)
    fallback = tmp_path / "example.csv"
    body = io.BytesIO(b"remote source")
    monkeypatch.setattr(storage, "open_file", lambda key, path: body)

    retained = None
    with pytest.raises(storage.PreserveMaterializedFile) as raised:
        with storage.materialize_file("users/1/example.csv", fallback) as materialized:
            retained = materialized
            raise storage.PreserveMaterializedFile(materialized)

    assert raised.value.path == retained
    assert retained is not None and retained.exists()
    assert retained.read_bytes() == b"remote source"
    assert body.closed

    # The test owns this deliberately retained file; production recovery must
    # use an explicit, separately authorized cleanup path after child-stop proof.
    retained.unlink()


def test_materialize_file_does_not_preserve_a_different_path(
    monkeypatch, tmp_path
):
    import io
    import pytest

    _enable_s3(monkeypatch)
    fallback = tmp_path / "example.csv"
    body = io.BytesIO(b"remote source")
    monkeypatch.setattr(storage, "open_file", lambda key, path: body)

    with pytest.raises(storage.PreserveMaterializedFile):
        with storage.materialize_file("users/1/example.csv", fallback) as materialized:
            raise storage.PreserveMaterializedFile(tmp_path / "unrelated.csv")

    assert body.closed
    assert not list(tmp_path.glob("ai-chat-storage-*"))


def test_materialize_file_enforces_streaming_byte_limit(monkeypatch, tmp_path):
    import io
    import pytest

    _enable_s3(monkeypatch)
    fallback = tmp_path / "file.bin"
    monkeypatch.setattr(storage, "MAX_MATERIALIZED_BYTES", 3)
    body = io.BytesIO(b"xxxx")
    monkeypatch.setattr(storage, "open_file", lambda key, path: body)
    with pytest.raises(storage.StorageError):
        with storage.materialize_file("users/1/file.bin", fallback):
            pytest.fail("oversized object must not be materialized")
    assert body.closed
    assert not list(tmp_path.glob("ai-chat-storage-*"))


def test_object_key_validation_rejects_unsafe_keys(monkeypatch, tmp_path):
    import pytest

    for name in (
        "S3_BUCKET",
        "S3_ENDPOINT_URL",
        "S3_REGION",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setattr(storage.settings, name, "")
    monkeypatch.setattr(storage.settings, "UPLOAD_DIR", str(tmp_path))

    unsafe = (
        "",
        "/absolute",
        "users/1/",
        "../escape",
        "users/../escape",
        "users//file",
        "users/./file",
        r"users\1\file",
        "bad\x00key",
        "bad\nkey",
        "C:/windows/file",
        "x" * (storage.MAX_OBJECT_KEY_BYTES + 1),
    )
    for key in unsafe:
        with pytest.raises(storage.StorageError):
            storage.put_bytes(b"x", key, "text/plain")
        with pytest.raises(storage.StorageError):
            storage.get_bytes(key)
        with pytest.raises(storage.StorageError):
            storage.put_file(tmp_path / "source.txt", key, "text/plain")
        with pytest.raises(storage.StorageError):
            storage.delete_file(key, tmp_path / "source.txt")


def test_get_bytes_closes_remote_body_on_success(monkeypatch):
    _enable_s3(monkeypatch)

    class Body:
        def __init__(self):
            self.closed = False
            self.reads = 0

        def read(self, size=-1):
            self.reads += 1
            if self.reads == 1:
                return b"artifact"
            return b""

        def close(self):
            self.closed = True

    body = Body()

    class FakeClient:
        def get_object(self, **kwargs):
            return {"Body": body, "ContentLength": 8}

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())
    assert storage.get_bytes("previews/1/index.html") == b"artifact"
    assert body.closed


def test_get_bytes_closes_remote_body_when_size_limit_rejects(monkeypatch):
    import pytest

    _enable_s3(monkeypatch)

    class Body:
        def __init__(self):
            self.closed = False

        def read(self, size=-1):
            return b"too large"

        def close(self):
            self.closed = True

    body = Body()

    class FakeClient:
        def get_object(self, **kwargs):
            return {"Body": body, "ContentLength": 9}

    monkeypatch.setattr(storage, "_client", lambda: FakeClient())
    with pytest.raises(storage.StorageError):
        storage.get_bytes("previews/1/index.html", max_bytes=4)
    assert body.closed
