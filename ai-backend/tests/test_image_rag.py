"""اختبارات فهرسة الصور للبحث الدلالي في RAG."""
import asyncio
import base64
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
    monkeypatch.setattr(files_router, "index_file_chunks", lambda _db, _file: 0)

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

    def fake_prepare_file_index(text):
        events.append("embeddings")
        return text

    def fake_persist_file_index(db, file, prepared):
        events.append("persist")
        db.query(FileChunk).filter(
            FileChunk.file_id == file.id
        ).delete(synchronize_session=False)
        db.add(
            FileChunk(
                file_id=file.id,
                chunk_index=0,
                content=file.extracted_text or "",
                embedding=[0.1] * 768,
            )
        )
        db.flush()
        return 1

    monkeypatch.setattr(image_rag, "prepare_file_index", fake_prepare_file_index)
    monkeypatch.setattr(image_rag, "persist_file_index", fake_persist_file_index)

    response = client.post(
        f"/files/{file_id}/index-image",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["is_ai_indexed"] is True
    assert events == [
        "file-release",
        "file-release",
        "vision",
        "embedding-release",
        "embeddings",
        "persist",
    ]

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




@pytest.mark.parametrize("pending_stage", ["vision", "embeddings"])
def test_image_indexing_does_not_persist_when_attachment_becomes_pending(
    client, monkeypatch, db_session, tmp_path, pending_stage
):
    token = _register_and_login(
        client, f"image-index-pending-{pending_stage}@example.com"
    )
    headers = {"Authorization": f"Bearer {token}"}
    upload_root = tmp_path / "uploads"
    monkeypatch.setattr(files_router.settings, "UPLOAD_DIR", str(upload_root))

    uploaded = client.post(
        "/files/upload",
        files={"file": ("pending.png", PNG_HEADER, "image/png")},
        headers=headers,
    )
    assert uploaded.status_code == 201
    file_id = uploaded.json()["id"]

    def mark_pending():
        db_session.query(FileAttachment).filter(
            FileAttachment.id == file_id
        ).update(
            {"deletion_status": "deletion_pending"},
            synchronize_session=False,
        )
        db_session.commit()

    async def fake_vision_reply(*_args, **_kwargs):
        if pending_stage == "vision":
            mark_pending()
        return AIReply(
            text="Description must not be persisted",
            input_tokens=5,
            output_tokens=7,
            provider="test",
            latency_ms=1,
        )

    def fake_prepare_file_index(_text):
        if pending_stage == "embeddings":
            mark_pending()
        return SimpleNamespace(text_fingerprint="prepared")

    persisted = []
    monkeypatch.setattr(
        image_rag, "get_ai_vision_reply", AsyncMock(side_effect=fake_vision_reply)
    )
    monkeypatch.setattr(
        image_rag, "prepare_file_index", fake_prepare_file_index
    )
    monkeypatch.setattr(
        image_rag,
        "persist_file_index",
        lambda *_args: persisted.append(True) or 1,
    )

    response = client.post(
        f"/files/{file_id}/index-image",
        headers=headers,
    )
    assert response.status_code == 404
    assert persisted == []

    db_session.expire_all()
    attachment = db_session.get(FileAttachment, file_id)
    assert attachment.deletion_status == "deletion_pending"
    assert attachment.extracted_text is None
    assert db_session.query(FileChunk).filter(
        FileChunk.file_id == file_id
    ).count() == 0

    from app.models.usage_log import UsageLog

    assert db_session.query(UsageLog).filter(
        UsageLog.user_id == attachment.user_id,
        UsageLog.endpoint == "/files/index-image",
    ).count() == 0

def test_index_image_for_rag_rejects_non_image(client, monkeypatch):
    token = _register_and_login(client, "not-image@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    monkeypatch.setattr(files_router, "index_file_chunks", lambda db, file: 0)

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
        id=7,
        deletion_status="available",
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
        lambda attachment, db, fallback_path: fake_materialize(
            attachment.object_key, fallback_path
        ),
    )
    monkeypatch.setattr(image_rag, "get_ai_vision_reply", get_vision_reply)
    monkeypatch.setattr(
        image_rag, "_reload_available_attachment", lambda _db, _file_id: file
    )
    monkeypatch.setattr(image_rag, "prepare_file_index", lambda text: text)
    monkeypatch.setattr(
        image_rag,
        "persist_file_index",
        lambda _db, _file, _prepared: 2,
    )

    class FakeDB:
        def __init__(self):
            self.expire_on_commit = True
            self.commit_count = 0

        def commit(self):
            self.commit_count += 1

        def flush(self):
            pass

        def expire_all(self):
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
