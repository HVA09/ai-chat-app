"""اختبارات فهرسة الصور للبحث الدلالي في RAG."""
import asyncio
import base64
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.models.file_attachment import FileAttachment
from app.models.file_chunk import FileChunk
from app.services.ai_providers.base import AIReply
from app.routers import files as files_router
from app.services import image_rag
from app.services import file_read_leases


PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes"


def _register_and_login(client, email, password="StrongPass123"):
    client.post("/auth/register", json={"email": email, "password": password})
    response = client.post(
        "/auth/login",
        json={"email": email, "password": password},
    )
    assert response.status_code == 200
    return client.cookies.get("access_token")


def test_index_image_for_rag_is_explicit_and_persists_usage(client, monkeypatch, db_session, tmp_path):
    token = _register_and_login(client, "image-index@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    upload_root = tmp_path / "uploads"
    monkeypatch.setattr(files_router.settings, "UPLOAD_DIR", str(upload_root))
    from app.models.file_attachment import extracted_text_fingerprint
    monkeypatch.setattr(
        files_router,
        "_prepare_upload_index",
        lambda attachment: SimpleNamespace(
            text_fingerprint=extracted_text_fingerprint(attachment.extracted_text)
        ),
    )

    uploaded = client.post(
        "/files/upload",
        files={"file": ("chart.png", PNG_HEADER, "image/png")},
        headers=headers,
    )
    assert uploaded.status_code == 201
    file_id = uploaded.json()["id"]
    assert uploaded.json()["is_ai_indexed"] is False

    events = []

    monkeypatch.setattr(
        files_router,
        "commit_and_release_connection",
        lambda _db: events.append("file-release"),
    )
    monkeypatch.setattr(
        image_rag,
        "commit_and_release_connection",
        lambda _db: events.append("embedding-release"),
    )
    monkeypatch.setattr(
        file_read_leases,
        "commit_and_release_connection",
        lambda _db: events.append("file-release"),
    )

    async def fake_vision_reply(*_args, **_kwargs):
        events.append("vision")
        return AIReply(
            text="مخطط مبيعات يظهر ارتفاعًا في الربع الرابع.",
            input_tokens=10,
            output_tokens=20,
            provider="gemini",
            latency_ms=123,
        )

    monkeypatch.setattr(
        image_rag,
        "get_ai_vision_reply",
        AsyncMock(side_effect=fake_vision_reply),
    )

    monkeypatch.setattr(
        image_rag,
        "prepare_file_index",
        lambda source: (events.append("embeddings") or "prepared-index"),
    )
    monkeypatch.setattr(
        image_rag,
        "persist_file_index",
        lambda _db, _file, _prepared: 1,
    )

    response = client.post(
        f"/files/{file_id}/index-image",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["is_ai_indexed"] is True
    assert events == ["file-release", "file-release", "vision", "embedding-release", "embeddings"]

    attachment = db_session.get(FileAttachment, file_id)
    assert "[IMAGE DESCRIPTION]" in attachment.extracted_text

    from app.models.usage_log import UsageLog

    logs = (
        db_session.query(UsageLog)
        .filter(UsageLog.user_id == attachment.user_id, UsageLog.endpoint == "/files/index-image")
        .all()
    )
    assert len(logs) == 1
    assert logs[0].provider == "gemini"
    assert logs[0].input_tokens == 10
    assert logs[0].output_tokens == 20

def test_index_image_for_rag_rejects_non_image(client, monkeypatch):
    token = _register_and_login(client, "not-image@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    from app.models.file_attachment import extracted_text_fingerprint
    monkeypatch.setattr(
        files_router,
        "_prepare_upload_index",
        lambda attachment: SimpleNamespace(
            text_fingerprint=extracted_text_fingerprint(attachment.extracted_text),
            chunks=(),
            embeddings=(),
        ),
    )
    monkeypatch.setattr(files_router, "persist_file_index", lambda *_args: 0)

    uploaded = client.post(
        "/files/upload",
        files={"file": ("note.txt", b"hello world", "text/plain")},
        headers=headers,
    )
    assert uploaded.status_code == 201

    response = client.post(
        f"/files/{uploaded.json()['id']}/index-image",
        headers=headers,
    )
    assert response.status_code == 400


def test_index_image_for_rag_materializes_remote_object(monkeypatch, tmp_path):
    file = SimpleNamespace(
        user_id=73,
        stored_filename="chart.png",
        object_key="users/73/chart.png",
        content_type="image/png",
        extracted_text=None,
    )
    remote_path = tmp_path / "materialized-remote.png"
    remote_path.write_bytes(PNG_HEADER)
    materialize_calls = []

    @contextmanager
    def fake_materialize(object_key, fallback_path):
        materialize_calls.append((object_key, fallback_path))
        yield remote_path

    vision_reply = AIReply(text="مخطط تجريبي")
    get_vision_reply = AsyncMock(return_value=vision_reply)
    monkeypatch.setattr(
        image_rag,
        "leased_materialize_file",
        lambda attachment, db, fallback_path, **_kwargs: fake_materialize(
            attachment.object_key, fallback_path
        ),
    )
    monkeypatch.setattr(image_rag, "get_ai_vision_reply", get_vision_reply)
    monkeypatch.setattr(image_rag, "prepare_file_index", lambda _text: "prepared-index")
    monkeypatch.setattr(
        image_rag, "persist_file_index", lambda _db, _attachment, _prepared: 2
    )

    class FakeDB:
        def __init__(self):
            self.expire_on_commit = True
            self.commit_count = 0

        def commit(self):
            self.commit_count += 1

        def flush(self):
            pass

    db = FakeDB()
    reply, indexed_chunks = asyncio.run(
        image_rag.index_image_file(file, db, "test-model")
    )

    assert reply is vision_reply
    assert indexed_chunks == 2
    assert db.commit_count == 1
    assert db.expire_on_commit is True
    assert materialize_calls == [
        ("users/73/chart.png", image_rag._image_path(file))
    ]
    expected_data_url = (
        "data:image/png;base64," + base64.b64encode(PNG_HEADER).decode("ascii")
    )
    assert get_vision_reply.call_args.args[1] == expected_data_url
    assert file.extracted_text == "[IMAGE DESCRIPTION] مخطط تجريبي"


def test_image_chunks_are_not_persisted_if_project_access_is_revoked_during_embeddings(
    monkeypatch, tmp_path
):
    file = SimpleNamespace(
        id=91,
        user_id=73,
        stored_filename="chart.png",
        object_key="users/73/chart.png",
        content_type="image/png",
        extracted_text=None,
        project_id=12,
        workspace_id=34,
    )
    materialized = tmp_path / "project-image.png"
    materialized.write_bytes(PNG_HEADER)

    @contextmanager
    def fake_materialize(*_args, **_kwargs):
        yield materialized

    monkeypatch.setattr(image_rag, "leased_materialize_file", fake_materialize)
    monkeypatch.setattr(
        image_rag,
        "get_ai_vision_reply",
        AsyncMock(return_value=AIReply(text="وصف الصورة")),
    )
    monkeypatch.setattr(
        image_rag,
        "commit_and_release_connection",
        lambda _db: None,
    )
    monkeypatch.setattr(
        image_rag,
        "prepare_file_index",
        lambda _text: "prepared-index",
    )
    persisted = []
    monkeypatch.setattr(
        image_rag,
        "persist_file_index",
        lambda *_args: persisted.append(True),
    )
    validations = 0

    def revoke_after_embeddings(_file, _db, _reader_user_id):
        nonlocal validations
        validations += 1
        if validations == 1:
            return file
        raise file_read_leases.FileUnavailableError("Project attachment access was revoked")

    monkeypatch.setattr(image_rag, "_revalidate_project_reader", revoke_after_embeddings)

    class FakeDB:
        def commit(self):
            pass

        def flush(self):
            pass

        def rollback(self):
            pass

    import pytest

    with pytest.raises(file_read_leases.FileUnavailableError):
        asyncio.run(image_rag.index_image_file(file, FakeDB(), "test-model", reader_user_id=8))

    assert validations == 2
    assert persisted == []
