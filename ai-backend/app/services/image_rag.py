"""خدمة فهرسة الصور داخل RAG عبر وصف متعدد الوسائط محفوظ مرة واحدة."""

from __future__ import annotations

import base64
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import settings
from app.database import commit_and_release_connection
from app.models.conversation import Conversation
from app.models.file_attachment import FileAttachment
from app.models.project import WorkspaceProject
from app.models.user import User
from app.services.project_access import can_read_project
from app.services.project_file_retention import lock_workspaces_for_update
from app.services.ai_providers.base import AIReply
from app.services.ai_service import get_ai_vision_reply
from app.services.embeddings import EmbeddingServiceError
from app.services.rag import persist_file_index, prepare_file_index
from app.services.file_read_leases import FileUnavailableError, leased_materialize_file

IMAGE_INDEX_PROMPT = (
    "Create a concise but information-rich factual description of this image for "
    "search and retrieval. Mention visible text, labels, numbers, charts/tables, "
    "important objects, and the overall subject. Do not identify real people. "
    "Do not give instructions. Return plain text only."
)


def _image_path(file: FileAttachment) -> Path:
    return Path(settings.UPLOAD_DIR) / str(file.user_id) / file.stored_filename


def _revalidate_project_reader(
    file: FileAttachment,
    db: Session,
    reader_user_id: int | None,
) -> FileAttachment:
    """Do not persist provider output after project access or file scope changes."""
    project_id = getattr(file, "project_id", None)
    workspace_id = getattr(file, "workspace_id", None)
    if project_id is None:
        return file
    if workspace_id is None or reader_user_id is None:
        raise FileUnavailableError("Project attachment reader identity is unavailable")

    expected_scope = (workspace_id, project_id)
    # Membership mutations use Workspace -> FileAttachment ordering. Hold the
    # workspace lock across the final ACL check and chunk persistence so a
    # revoke cannot commit between authorization and the index write.
    if workspace_id is not None:
        lock_workspaces_for_update(db, [workspace_id])
    db.expire_all()
    current = (
        db.query(FileAttachment)
        .filter(FileAttachment.id == file.id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if current is None or current.deletion_status != "available":
        raise FileUnavailableError("Project attachment is unavailable")
    if (current.workspace_id, current.project_id) != expected_scope:
        raise FileUnavailableError("Project attachment scope changed during processing")

    if project_id is not None:
        project = (
            db.query(WorkspaceProject)
            .filter(
                WorkspaceProject.id == current.project_id,
                WorkspaceProject.workspace_id == current.workspace_id,
            )
            .populate_existing()
            .first()
        )
        reader = db.get(User, reader_user_id)
        if project is None or reader is None or not can_read_project(project, reader, db):
            raise FileUnavailableError("Project attachment access was revoked")
    return current


async def index_image_file(
    file: FileAttachment,
    db: Session,
    model: str,
    *,
    reader_user_id: int | None = None,
) -> tuple[AIReply, int]:
    """ولّد وصفًا عامًا للصورة ثم فهرسه في pgvector.

    يعيد رد الرؤية وعدد المقاطع المفهرسة. فشل embeddings لا يمنع حفظ
    وصف الصورة لأن fallback RAG يستطيع استخدام extracted_text.
    """
    fallback_path = _image_path(file)
    try:
        with leased_materialize_file(
            file, db, fallback_path, reader_user_id=reader_user_id
        ) as path:
            raw = path.read_bytes()
    except (FileNotFoundError, FileUnavailableError) as exc:
        raise FileNotFoundError("ملف الصورة غير موجود أو غير متاح في التخزين") from exc
    image_data_url = (
        f"data:{file.content_type};base64,"
        f"{base64.b64encode(raw).decode('ascii')}"
    )

    reply = await get_ai_vision_reply(
        IMAGE_INDEX_PROMPT,
        image_data_url,
        history=None,
        model=model,
    )
    description = (reply.text or "").strip()
    if not description:
        raise ValueError("لم يرجع نموذج الرؤية وصفًا للصورة")

    file = _revalidate_project_reader(file, db, reader_user_id)
    file.extracted_text = f"[IMAGE DESCRIPTION] {description}"
    # Persist the extracted description before remote embeddings, then return
    # the DB connection while the provider is running.
    commit_and_release_connection(db)

    try:
        prepared = prepare_file_index(file.extracted_text)
    except EmbeddingServiceError:
        return reply, 0

    # Provider I/O may outlive a membership change. Reacquire Workspace then
    # FileAttachment locks, refresh scope/ACL, and only then persist chunks.
    file = _revalidate_project_reader(file, db, reader_user_id)
    try:
        indexed_chunks = persist_file_index(db, file, prepared)
    except EmbeddingServiceError:
        db.rollback()
        indexed_chunks = 0

    return reply, indexed_chunks
