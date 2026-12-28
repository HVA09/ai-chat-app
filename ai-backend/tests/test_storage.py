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

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())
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
    monkeypatch.setattr(storage, "open_file", lambda key, path, *, binding=None: body)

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

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())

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

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())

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

    def unexpected_client(_binding=None):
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

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())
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

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())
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

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())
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



def test_storage_deletes_use_captured_binding_after_global_rotation(monkeypatch, tmp_path):
    _enable_s3(monkeypatch)
    binding = {
        "provider": "s3",
        "bucket": "captured-bucket",
        "endpoint_url": "https://captured.example.test",
        "region": "us-west-004",
        "access_key_id": "captured-key",
        "secret_access_key": "captured-secret",
    }
    seen = []

    class FakePaginator:
        def paginate(self, **kwargs):
            seen.append(("list", kwargs))
            return [{"Contents": [{"Key": "users/7/old.txt"}]}]

    class FakeClient:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator()

        def delete_objects(self, **kwargs):
            seen.append(("prefix-delete", kwargs))
            return {"Errors": []}

        def delete_object(self, **kwargs):
            seen.append(("file-delete", kwargs))

    monkeypatch.setattr(storage, "_client", lambda _binding=None: FakeClient())
    monkeypatch.setattr(storage.settings, "S3_BUCKET", "rotated-bucket")
    monkeypatch.setattr(storage.settings, "S3_ENDPOINT_URL", "https://rotated.example.test")

    storage.delete_user_objects(7, binding=binding)
    fallback = tmp_path / "old.txt"
    fallback.write_text("old", encoding="utf-8")
    storage.delete_file("users/7/old.txt", fallback, binding=binding)

    assert seen[0] == ("list", {"Bucket": "captured-bucket", "Prefix": "users/7/"})
    assert seen[1][1]["Bucket"] == "captured-bucket"
    assert seen[2] == ("file-delete", {"Bucket": "captured-bucket", "Key": "users/7/old.txt"})
    assert not fallback.exists()



def test_open_file_uses_captured_storage_binding_after_global_rotation(
    monkeypatch, tmp_path
):
    import io

    captured = {
        "provider": "s3",
        "bucket": "original-bucket",
        "endpoint_url": "https://original-storage.example.test",
        "region": "original-region",
        "access_key_id": "original-key",
        "secret_access_key": "original-secret",
        "root_path": str(tmp_path / "original-root"),
    }
    seen = {}

    class Client:
        def get_object(self, *, Bucket, Key):
            seen["bucket"] = Bucket
            seen["key"] = Key
            return {"Body": io.BytesIO(b"pinned")}

    monkeypatch.setattr(storage, "_s3_enabled", lambda binding=None: True)
    monkeypatch.setattr(
        storage.settings, "S3_BUCKET", "rotated-bucket"
    )
    monkeypatch.setattr(
        storage.settings, "S3_ENDPOINT_URL", "https://rotated-storage.example.test"
    )
    monkeypatch.setattr(storage.settings, "S3_REGION", "rotated-region")
    monkeypatch.setattr(storage.settings, "S3_ACCESS_KEY_ID", "rotated-key")
    monkeypatch.setattr(storage.settings, "S3_SECRET_ACCESS_KEY", "rotated-secret")
    monkeypatch.setattr(
        storage,
        "_client",
        lambda binding=None: (seen.update(binding=binding) or Client()),
    )

    body = storage.open_file(
        "users/1/pinned.bin",
        tmp_path / "fallback.bin",
        binding=captured,
    )

    assert body.read() == b"pinned"
    assert seen["binding"] is captured
    assert seen["bucket"] == "original-bucket"
    assert seen["key"] == "users/1/pinned.bin"
    body.close()


def test_materialize_file_propagates_captured_binding_to_open_file(
    monkeypatch, tmp_path
):
    import io

    captured = {"provider": "s3", "bucket": "original-bucket"}
    seen = {}

    monkeypatch.setattr(storage, "_s3_enabled", lambda binding=None: True)

    def open_captured(object_key, fallback_path, *, binding=None):
        seen["binding"] = binding
        seen["object_key"] = object_key
        return io.BytesIO(b"bound-content")

    monkeypatch.setattr(storage, "open_file", open_captured)
    with storage.materialize_file(
        "users/1/bound.bin",
        tmp_path / "bound.bin",
        binding=captured,
    ) as materialized:
        assert materialized.read_bytes() == b"bound-content"

    assert seen == {"binding": captured, "object_key": "users/1/bound.bin"}
