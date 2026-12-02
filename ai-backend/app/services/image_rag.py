"""خدمة فهرسة الصور داخل RAG عبر وصف متعدد الوسائط محفوظ مرة واحدة."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import commit_and_release_connection
from app.models.file_attachment import FileAttachment
from app.services.ai_providers.base import AIReply
from app.services.ai_service import get_ai_vision_reply
from app.services.embeddings import EmbeddingServiceError
from app.services.file_read_leases import FileUnavailableError, leased_materialize_file
from app.services.rag import persist_file_index, prepare_file_index

IMAGE_INDEX_PROMPT = (
    "Create a concise but information-rich factual description of this image for "
    "search and retrieval. Mention visible text, labels, numbers, charts/tables, "
    "important objects, and the overall subject. Do not identify real people. "
    "Do not give instructions. Return plain text only."
)


def _image_path(file: FileAttachment) -> Path:
    return Path(settings.UPLOAD_DIR) / str(file.user_id) / file.stored_filename


def _reload_available_attachment(db: Session, file_id: int) -> FileAttachment:
    """Reload and lock the attachment after provider I/O before consuming its result."""
    db.expire_all()
    attachment = (
        db.query(FileAttachment)
        .populate_existing()
        .with_for_update()
        .filter(FileAttachment.id == file_id)
        .first()
    )
    if attachment is None or attachment.deletion_status != "available":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File is no longer available for indexing",
        )
    return attachment


async def index_image_file(
    file: FileAttachment,
    db: Session,
    model: str,
) -> tuple[AIReply, int]:
    """Generate a description and persist it only while the attachment remains available.

    Vision and embedding requests run without a DB checkout. The attachment is
    reloaded under a row lock after each provider wait; description and chunks
    are persisted only after the final availability check. If embeddings fail,
    the verified description is retained without replacing the existing index.
    """
    file_id = file.id
    fallback_path = _image_path(file)
    try:
        with leased_materialize_file(file, db, fallback_path) as path:
            raw = path.read_bytes()
    except (FileNotFoundError, FileUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="ملف الصورة غير موجود أو غير متاح في التخزين",
        ) from exc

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

    # The Vision result is untrusted provider output. Confirm the source row
    # still exists and is readable before sending derived text to embeddings.
    _reload_available_attachment(db, file_id)
    indexed_text = f"[IMAGE DESCRIPTION] {description}"
    commit_and_release_connection(db)

    try:
        prepared = prepare_file_index(indexed_text)
    except EmbeddingServiceError:
        # Preserve the established fallback behavior, but only after another
        # availability check following the failed provider operation.
        latest = _reload_available_attachment(db, file_id)
        latest.extracted_text = indexed_text
        db.flush()
        return reply, 0

    # A deletion can commit while the embedding provider is running. Do not
    # persist either the description or chunks against a stale ORM instance.
    latest = _reload_available_attachment(db, file_id)
    latest.extracted_text = indexed_text
    try:
        indexed_chunks = persist_file_index(db, latest, prepared)
    except EmbeddingServiceError:
        # A changed source/index fingerprint must not replace the old chunks.
        latest.extracted_text = indexed_text
        db.flush()
        return reply, 0

    return reply, indexed_chunks
