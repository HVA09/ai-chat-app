"""
مسارات رفع الملفات وإدارتها: صور، PDF، Word، Excel، CSV
تُخزَّن الملفات على القرص (مجلد UPLOAD_DIR) والبيانات الوصفية بقاعدة البيانات
"""
import base64
import logging
import uuid
from pathlib import Path
import tempfile
import zipfile
from sqlalchemy import and_, case, func
from sqlalchemy.exc import IntegrityError

from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.database import commit_and_release_connection, get_db
from app.dependencies import enforce_daily_ai_limit, enforce_workspace_daily_ai_limit, get_allowed_ai_models, get_current_user
from app.audit import log_event
from app.models.conversation import Conversation
from app.models.audit_log import AuditLog
from app.models.conversation_file_link import ConversationFileLink
from app.models.file_attachment import FileAttachment, extracted_text_fingerprint
from app.models.file_chunk import FileChunk
from app.models.project import WorkspaceProject
from app.models.usage_log import UsageLog
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember, WorkspaceRole
from app.schemas.file import FileOut
from app.services.embeddings import EmbeddingServiceError
from app.services.file_text_extractor import FileTextExtractionError, extract_text
from app.services.rag import (
    persist_file_index,
    prepare_file_index,
)
from app.services.image_rag import index_image_file
from app.services.storage import StorageError, delete_file as delete_stored_file, open_file, put_file
from app.services.storage_cleanup_outbox import (
    dispatch_storage_cleanup,
    enqueue_file_storage_cleanup,
    record_file_cleanup_failure,
)
from app.services.storage_profiles import (
    capture_active_storage_binding,
    get_or_create_active_storage_profile,
    require_active_storage_profile,
)
from app.services.file_read_leases import (
    FileUnavailableError,
    acquire_file_read_lease,
    advance_file_read_fence,
    release_file_read_lease,
    stream_file_with_lease,
)
from app.services.project_access import can_edit_project, can_read_project
from app.services.project_file_retention import lock_user_for_update, lock_workspaces_for_update
from app.services.upload_cleanup_intents import (
    enqueue_upload_cleanup_intent,
    record_upload_cleanup_attempt,
)
from app.services.upload_leases import (
    create_upload_lease,
    complete_ingress_upload_lease,
    mark_upload_lease_cleanup_pending,
    mark_upload_lease_cleaned,
)
from app.services.workspace_rbac import has_workspace_permission

class LeaseAwareStreamingResponse(StreamingResponse):
    """Close the lease-owning sync iterator even when ASGI delivery disconnects."""

    def __init__(self, content, *args, **kwargs):
        self._lease_content = content
        super().__init__(content, *args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self._lease_content, "close", None)
            if callable(close):
                await run_in_threadpool(close)


router = APIRouter(prefix="/files", tags=["Files"])

logger = logging.getLogger(__name__)


def _prepare_upload_index(file: FileAttachment):
    """Prepare provider embeddings for an already committed upload without persisting."""
    return prepare_file_index(file.extracted_text)

ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
    "text/csv",
    "application/vnd.ms-excel",
}

_MAGIC_PREFIXES: list[tuple[bytes, str]] = [
    (b"\xFF\xD8\xFF", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
    (b"%PDF", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
]


def _sniff_content_type(data: bytes, claimed: str | None) -> str | None:
    """يرجع نوعًا مسموحًا بعد فحص التوقيع، أو None لو مشبوه."""
    if not data:
        return None
    for prefix, mime in _MAGIC_PREFIXES:
        if data.startswith(prefix):
            if mime == "application/zip":
                if claimed in {
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                }:
                    return claimed
                return None
            if mime == "image/webp":
                if b"WEBP" in data[:16]:
                    return "image/webp"
                continue
            return mime
    if claimed in {"text/plain", "text/csv", "application/vnd.ms-excel"}:
        sample = data[:2048]
        if b"\x00" in sample:
            return None
        try:
            sample.decode("utf-8")
            return claimed
        except UnicodeDecodeError:
            try:
                sample.decode("latin-1")
                return claimed
            except UnicodeDecodeError:
                return None
    return None


def _validate_office_archive(path: Path, max_uncompressed: int) -> None:
    """Basic ZIP-bomb defense for DOCX/XLSX containers without extracting them."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > 1000:
                raise HTTPException(status_code=415, detail="ملف Office يحتوي عددًا غير طبيعي من العناصر")

            total_uncompressed = 0
            for info in infos:
                if info.filename.startswith("/") or ".." in Path(info.filename).parts:
                    raise HTTPException(status_code=415, detail="مسار داخل ملف Office غير صالح")
                if info.file_size > max_uncompressed:
                    raise HTTPException(status_code=415, detail="عنصر داخل ملف Office أكبر من الحد المسموح")
                total_uncompressed += info.file_size
                if total_uncompressed > max_uncompressed:
                    raise HTTPException(status_code=415, detail="الحجم غير المضغوط لملف Office كبير جدًا")
                if info.compress_size and info.file_size / info.compress_size > 100:
                    raise HTTPException(status_code=415, detail="نسبة ضغط غير طبيعية في ملف Office")
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=415, detail="ملف Office تالف أو ليس ZIP صالحًا") from exc


def _user_upload_dir(user_id: int) -> Path:
    path = Path(settings.UPLOAD_DIR) / str(user_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_owned_conversation(conversation_id: int, current_user: User, db: Session) -> Conversation:
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == current_user.id,
        )
        .first()
    )
    if not conversation:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="المحادثة غير موجودة")
    return conversation


def _get_accessible_project(
    project_id: int, current_user: User, db: Session
) -> WorkspaceProject:
    # This helper is also called after external I/O boundaries. Do not trust
    # a WorkspaceProject instance cached before a concurrent ownership/scope
    # change; re-read the row from the current database snapshot.
    project = (
        db.query(WorkspaceProject)
        .populate_existing()
        .filter(WorkspaceProject.id == project_id)
        .first()
    )
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="المشروع غير موجود")
    _get_workspace_membership(project.workspace_id, current_user, db)
    return project


def _get_workspace_membership(
    workspace_id: int, current_user: User, db: Session
) -> WorkspaceMember:
    membership = (
        db.query(WorkspaceMember)
        # Authorization is rechecked after storage/provider waits. Refresh an
        # identity already present in this Session so a concurrent removal or
        # role change cannot survive through the ORM identity map.
        .populate_existing()
        .filter(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == current_user.id,
        )
        .first()
    )
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="مساحة العمل غير موجودة",
        )
    return membership


def _get_accessible_file(
    file_id: int,
    current_user: User,
    db: Session,
    *,
    include_deletion_pending: bool = False,
) -> FileAttachment:
    file = db.query(FileAttachment).filter(FileAttachment.id == file_id).first()
    if not file:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")
    if file.deletion_status == "deletion_pending" and not include_deletion_pending:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")

    if file.project_id is not None:
        if file.workspace_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")
        project = (
            db.query(WorkspaceProject)
            .filter(
                WorkspaceProject.id == file.project_id,
                WorkspaceProject.workspace_id == file.workspace_id,
            )
            .populate_existing()
            .first()
        )
        if project is None or not can_read_project(project, current_user, db):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")
        return file

    if file.workspace_id is None:
        if file.user_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")
        return file

    _get_workspace_membership(file.workspace_id, current_user, db)
    return file



def _require_file_reindex_permission(
    file: FileAttachment,
    current_user: User,
    db: Session,
) -> None:
    """Require write-level permission for reindexing a shared knowledge file."""
    if file.workspace_id is None:
        if file.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="الملف غير موجود",
            )
        return

    if file.project_id is not None:
        project = (
            db.query(WorkspaceProject)
            .populate_existing()
            .filter(
                WorkspaceProject.id == file.project_id,
                WorkspaceProject.workspace_id == file.workspace_id,
            )
            .first()
        )
        if project is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="المشروع غير موجود",
            )
        if not can_edit_project(project, current_user, db):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="إعادة فهرسة ملفات المشروع تتطلب ملكية المشروع أو صلاحية محرر/مدير",
            )
        return

    # A workspace file's uploader may maintain their own file. Other members
    # need the explicit files.manage capability; basic membership is read-only.
    if file.user_id == current_user.id:
        return

    membership = _get_workspace_membership(file.workspace_id, current_user, db)
    if not has_workspace_permission(db, membership, "files.manage"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="إعادة فهرسة ملفات مساحة العمل تتطلب صلاحية files.manage",
        )


def _file_response(
    file: FileAttachment,
    current_user: User,
    db: Session,
    *,
    is_attached: bool = False,
) -> FileOut:
    response = FileOut.model_validate(file)
    response.is_attached = is_attached
    response.workspace_id = file.workspace_id
    response.is_owner = file.user_id == current_user.id

    can_delete = response.is_owner
    if file.workspace_id is not None and not can_delete:
        membership = _get_workspace_membership(file.workspace_id, current_user, db)
        can_delete = membership.role in {WorkspaceRole.owner, WorkspaceRole.admin}
    response.can_delete = can_delete
    has_embedding = bool(
        db.query(FileChunk.id)
        .filter(
            FileChunk.file_id == file.id,
            FileChunk.embedding.is_not(None),
        )
        .first()
    )
    response.is_ai_indexed = has_embedding or (
        file.content_type.startswith("image/") and file.extracted_text is not None
    )
    return response


@router.post("/upload", response_model=FileOut, status_code=status.HTTP_201_CREATED)
async def upload_file(
    file: UploadFile,
    conversation_id: int | None = None,
    workspace_id: int | None = None,
    project_id: int | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Keep the scalar identity: the ORM User instance can be expired/deleted
    # by a concurrent account deletion while indexing is awaiting external I/O.
    upload_user_id = current_user.id
    upload_user_email = current_user.email
    project = None
    if project_id is not None:
        project = _get_accessible_project(project_id, current_user, db)
        if not can_edit_project(project, current_user, db):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="لا تملك صلاحية تعديل ملفات هذا المشروع.",
            )
        if workspace_id is not None and workspace_id != project.workspace_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="مساحة العمل لا تطابق مساحة عمل المشروع",
            )
        workspace_id = project.workspace_id

    if conversation_id is not None:
        conversation = _get_owned_conversation(conversation_id, current_user, db)
        if workspace_id is not None and workspace_id != conversation.workspace_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="مساحة العمل لا تطابق مساحة عمل المحادثة",
            )
        if project_id is not None and conversation.project_id != project_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="المشروع لا يطابق مشروع المحادثة",
            )
    if workspace_id is not None:
        _get_workspace_membership(workspace_id, current_user, db)

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    max_storage = settings.MAX_STORAGE_PER_USER_MB * 1024 * 1024
    current_files = db.query(func.count(FileAttachment.id)).filter(FileAttachment.user_id == current_user.id).scalar() or 0
    if current_files >= settings.MAX_FILES_PER_USER:
        raise HTTPException(status_code=413, detail="وصلت للحد الأقصى لعدد الملفات")
    current_storage = db.query(func.coalesce(func.sum(FileAttachment.size_bytes), 0)).filter(FileAttachment.user_id == current_user.id).scalar() or 0

    # Persist and capture the operation-scoped backend before creating any
    # staging path or accepting upload bytes. The same immutable binding owns
    # local staging, provider I/O, and every compensation path.
    storage_profile = get_or_create_active_storage_profile(db)
    try:
        active_profile_id, upload_binding = capture_active_storage_binding()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="تعذر التحقق من هوية التخزين قبل استقبال الملف",
        ) from exc
    if active_profile_id != storage_profile.id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="تغير إعداد التخزين قبل استقبال الملف؛ أوقفنا العملية",
        )

    extension = Path(file.filename or "").suffix.lower()
    stored_filename = f"{uuid.uuid4().hex}{extension}"
    object_key = f"users/{current_user.id}/{stored_filename}"
    upload_root = Path(upload_binding.get("root_path") or settings.UPLOAD_DIR)
    destination_dir = upload_root / str(current_user.id)
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / stored_filename

    upload_lease_id = None
    upload_lease_generation = 1
    upload_lease_token = None

    # Quotas, ownership and workspace access have been checked. Do not hold a
    # DB checkout while awaiting upload bytes or writing the object to storage.
    commit_and_release_connection(db)
    temp_path = None
    # Retain the exact operation-scoped binding for every compensation path.
    total = 0
    header = bytearray()
    sniffed = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".upload-", delete=False) as tmp:
            temp_path = Path(tmp.name)
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(status_code=413, detail=f"الملف أكبر من الحد المسموح ({settings.MAX_UPLOAD_SIZE_MB} ميجابايت)")
                if current_storage + total > max_storage:
                    raise HTTPException(status_code=413, detail=f"تجاوزت سعة التخزين للحساب ({settings.MAX_STORAGE_PER_USER_MB} ميجابايت)")
                if len(header) < 4096:
                    header.extend(chunk[: 4096 - len(header)])
                tmp.write(chunk)

        sniffed = _sniff_content_type(bytes(header), file.content_type)
        if sniffed is None or sniffed not in ALLOWED_CONTENT_TYPES:
            raise HTTPException(status_code=415, detail="نوع الملف غير مدعوم أو لا يطابق محتواه (مسموح: صور، PDF، Word، Excel، CSV)")

        if sniffed in {
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        }:
            _validate_office_archive(temp_path, max_uncompressed=max_bytes)

        temp_path.replace(destination)
        temp_path = None

        # Admission and account deletion serialize on the same User row.
        # Persist the lease before provider I/O, then release the DB connection.
        try:
            if not lock_user_for_update(db, upload_user_id):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="الحساب غير موجود",
                )
            locked_user = db.get(User, upload_user_id)
            if locked_user is None or not locked_user.is_active:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="الحساب غير متاح",
                )
            upload_lease, upload_lease_token = create_upload_lease(
                db,
                user_id=upload_user_id,
                object_key=object_key,
                storage_profile_id=storage_profile.id,
            )
            upload_lease_id = upload_lease.id
            upload_lease_generation = upload_lease.generation
            commit_and_release_connection(db)
        except Exception:
            db.rollback()
            destination.unlink(missing_ok=True)
            raise

        try:
            put_file(destination, object_key, sniffed, binding=upload_binding)
        except StorageError as exc:
            # The provider may have accepted an object before returning an
            # error. Keep the account-prefix barrier until exact compensation ends.
            try:
                if upload_lease_id and upload_lease_token:
                    if not mark_upload_lease_cleanup_pending(
                        db,
                        lease_id=upload_lease_id,
                        generation=upload_lease_generation,
                        owner_token=upload_lease_token,
                    ):
                        raise RuntimeError("Upload lease lost before provider compensation")
                intent = enqueue_upload_cleanup_intent(
                    db,
                    user_id=upload_user_id,
                    object_key=object_key,
                    lease_id=upload_lease_id,
                    generation=upload_lease_generation,
                    storage_profile_id=storage_profile.id,
                )
                if intent is None:
                    db.commit()
                elif intent.status == "completed":
                    if upload_lease_id:
                        mark_upload_lease_cleaned(
                            db,
                            lease_id=upload_lease_id,
                            generation=upload_lease_generation,
                        )
                    db.commit()
                elif (
                    intent.status == "blocked"
                    or intent.storage_profile_id != storage_profile.id
                    or upload_binding is None
                ):
                    if intent.status != "blocked":
                        intent.status = "blocked"
                        intent.last_error_code = (
                            "storage_binding_unavailable"
                            if upload_binding is None
                            else "storage_binding_mismatch"
                        )
                    db.commit()
                else:
                    db.commit()
                    try:
                        delete_stored_file(
                            object_key, destination, binding=upload_binding
                        )
                    except StorageError:
                        record_upload_cleanup_attempt(
                            db,
                            intent_id=intent.id,
                            succeeded=False,
                            error_code="storage_delete_failed",
                        )
                        enqueue_file_storage_cleanup(
                            db,
                            object_key,
                            destination,
                            storage_profile_id=storage_profile.id,
                            binding=upload_binding,
                        )
                        db.commit()
                        dispatch_storage_cleanup()
                    else:
                        record_upload_cleanup_attempt(
                            db,
                            intent_id=intent.id,
                            succeeded=True,
                        )
                        if upload_lease_id:
                            mark_upload_lease_cleaned(
                                db,
                                lease_id=upload_lease_id,
                                generation=upload_lease_generation,
                            )
                        db.commit()
                        try:
                            dispatch_storage_cleanup()
                        except Exception:
                            logger.exception("Could not dispatch follow-up account cleanup")
            except Exception:
                db.rollback()
                logger.exception("Could not persist upload compensation")
            raise HTTPException(status_code=503, detail="تعذر تخزين الملف بشكل دائم") from exc
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)

    attachment_committed = False

    def cleanup_unfinalized_upload(*, preserve_original_error: bool = False) -> None:
        # Once the attachment transaction committed, this object is no longer
        # an unfinalized upload. Account deletion owns any later retention work.
        if attachment_committed:
            return

        # Persist the delete intent before touching storage. If this DB write
        # fails, propagate it and leave the object untouched for diagnosis.
        db.rollback()
        if upload_lease_id and upload_lease_token:
            transitioned = mark_upload_lease_cleanup_pending(
                db,
                lease_id=upload_lease_id,
                generation=upload_lease_generation,
                owner_token=upload_lease_token,
            )
            if not transitioned:
                from app.models.upload_lease import UploadLease

                db.expire_all()
                current_lease = (
                    db.query(UploadLease)
                    .populate_existing()
                    .filter(UploadLease.id == upload_lease_id)
                    .first()
                )
                if (
                    current_lease is None
                    or current_lease.generation != upload_lease_generation
                    or current_lease.status != "cleanup_pending"
                ):
                    # A stale or already-finalized lease is not delete authority.
                    db.rollback()
                    return
        intent = enqueue_upload_cleanup_intent(
            db,
            user_id=upload_user_id,
            object_key=object_key,
            lease_id=upload_lease_id,
            generation=upload_lease_generation,
            storage_profile_id=storage_profile.id,
        )
        if intent is None:
            # A committed attachment may already own this key. Retain the
            # cleanup barrier rather than deleting an object by inference.
            db.commit()
            return
        if intent.status == "completed":
            if upload_lease_id:
                mark_upload_lease_cleaned(
                    db,
                    lease_id=upload_lease_id,
                    generation=upload_lease_generation,
                )
            db.commit()
            return
        if (
            intent.status == "blocked"
            or intent.storage_profile_id != storage_profile.id
            or upload_binding is None
        ):
            intent.status = "blocked"
            intent.last_error_code = (
                "storage_binding_unavailable"
                if upload_binding is None
                else "storage_binding_mismatch"
            )
            db.commit()
            return
        db.commit()

        try:
            delete_stored_file(object_key, destination, binding=upload_binding)
        except StorageError as exc:
            record_upload_cleanup_attempt(
                db,
                intent_id=intent.id,
                succeeded=False,
                error_code="storage_delete_failed",
            )
            enqueue_file_storage_cleanup(
                db,
                object_key,
                destination,
                storage_profile_id=storage_profile.id,
                binding=upload_binding,
            )
            db.commit()
            dispatch_storage_cleanup()
            if not preserve_original_error:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="تعذر تنظيف الملف؛ حُفظ طلب التنظيف لإعادة المحاولة.",
                ) from exc
            return

        record_upload_cleanup_attempt(
            db,
            intent_id=intent.id,
            succeeded=True,
        )
        if upload_lease_id:
            mark_upload_lease_cleaned(
                db,
                lease_id=upload_lease_id,
                generation=upload_lease_generation,
            )
        db.commit()
        try:
            dispatch_storage_cleanup()
        except Exception:
            logger.exception("Could not dispatch follow-up account cleanup")

    # Match account deletion's user -> workspace lock order immediately after
    # external storage I/O. Hold the user lock through extraction and finalization
    # so deletion cannot remove the local path or miss a late S3 object.
    try:
        user_locked = lock_user_for_update(db, upload_user_id)
    except Exception:
        # The lock query itself may fail after the object has been written.
        # Persist cleanup intent and attempt best-effort deletion, but never mask
        # the original database/lock failure with a secondary storage failure.
        db.rollback()
        cleanup_unfinalized_upload(preserve_original_error=True)
        raise
    if not user_locked:
        db.rollback()
        cleanup_unfinalized_upload()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الحساب غير موجود",
        )
    # The request-scoped ORM instance may have been expired or deleted while
    # storage I/O was in flight. Rebind only after the scalar-ID lock succeeds.
    current_user = db.get(User, upload_user_id)
    if current_user is None:
        db.rollback()
        cleanup_unfinalized_upload()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الحساب غير موجود",
        )

    # Recheck account-wide quotas while holding the user row lock. The first
    # check happens before storage I/O to reject obvious excess early, but
    # concurrent uploads may have committed while this request was uploading.
    locked_file_count = (
        db.query(func.count(FileAttachment.id))
        .filter(FileAttachment.user_id == current_user.id)
        .scalar()
        or 0
    )
    if locked_file_count >= settings.MAX_FILES_PER_USER:
        db.rollback()
        cleanup_unfinalized_upload()
        raise HTTPException(status_code=413, detail="وصلت للحد الأقصى لعدد الملفات")

    locked_storage_bytes = (
        db.query(func.coalesce(func.sum(FileAttachment.size_bytes), 0))
        .filter(FileAttachment.user_id == current_user.id)
        .scalar()
        or 0
    )
    if locked_storage_bytes + total > max_storage:
        db.rollback()
        cleanup_unfinalized_upload()
        raise HTTPException(
            status_code=413,
            detail=f"تجاوزت سعة التخزين للحساب ({settings.MAX_STORAGE_PER_USER_MB} ميجابايت)",
        )

    extracted_text = None
    if sniffed is not None:
        try:
            extracted_text = extract_text(destination, sniffed)
        except FileTextExtractionError as exc:
            log_event(
                db,
                "file_text_extraction_failed",
                f"فشل استخراج نص الملف: {file.filename or stored_filename} ({exc})",
                upload_user_id,
                commit=False,
            )
        except Exception:
            db.rollback()
            cleanup_unfinalized_upload()
            raise

    if workspace_id is not None:
        # Finalization locks user first, then workspace, matching account-retention order.
        try:
            locked_workspace = (
                db.query(Workspace.id)
                .filter(Workspace.id == workspace_id)
                .with_for_update()
                .first()
            )
        except Exception:
            db.rollback()
            cleanup_unfinalized_upload()
            raise
        if locked_workspace is None:
            db.rollback()
            cleanup_unfinalized_upload()
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="مساحة العمل غير موجودة",
            )
        try:
            _get_workspace_membership(workspace_id, current_user, db)
        except Exception:
            db.rollback()
            cleanup_unfinalized_upload()
            raise
        if project_id is not None:
            try:
                current_project = (
                    db.query(WorkspaceProject)
                    .populate_existing()
                    .filter(
                        WorkspaceProject.id == project_id,
                        WorkspaceProject.workspace_id == workspace_id,
                    )
                    .first()
                )
            except Exception:
                db.rollback()
                cleanup_unfinalized_upload()
                raise
            if current_project is None:
                db.rollback()
                cleanup_unfinalized_upload()
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="المشروع غير موجود",
                )
            # Project ACL may have changed while the request was writing to
            # external storage. The workspace lock serializes this final check
            # with ProjectMember and workspace-RBAC mutations.
            if not can_edit_project(current_project, current_user, db):
                db.rollback()
                cleanup_unfinalized_upload()
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="لم تعد تملك صلاحية تعديل ملفات هذا المشروع.",
                )

    attachment = FileAttachment(
        user_id=upload_user_id,
        workspace_id=workspace_id,
        project_id=project_id,
        original_filename=(file.filename or stored_filename)[:255],
        stored_filename=stored_filename,
        object_key=object_key,
        storage_profile_id=storage_profile.id,
        content_type=sniffed,
        size_bytes=total,
        extracted_text=extracted_text,
    )
    db.add(attachment)
    try:
        db.flush()
    except Exception:
        db.rollback()
        cleanup_unfinalized_upload()
        raise

    if extracted_text:
        # The file row needs an ID before chunk persistence, but the embedding
        # request is external I/O. Commit the attachment before that wait.
        try:
            if upload_lease_id and not complete_ingress_upload_lease(
                db,
                lease_id=upload_lease_id,
                generation=upload_lease_generation,
                owner_token=upload_lease_token,
                attachment_id=attachment.id,
            ):
                raise RuntimeError("Upload admission lease lost before attachment commit")
            commit_and_release_connection(db)
        except Exception:
            db.rollback()
            cleanup_unfinalized_upload()
            raise
        attachment_committed = True
        try:
            # Embeddings are provider I/O: prepare them without a DB checkout,
            # then serialize the final authorization check with ACL mutations.
            prepared = _prepare_upload_index(attachment)
            if not lock_user_for_update(db, upload_user_id):
                db.rollback()
                cleanup_unfinalized_upload()
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="الحساب غير موجود",
                )

            # Match the global lifecycle order: User -> Workspace -> FileAttachment.
            # Never retain the pre-provider ORM snapshot across this boundary.
            expected_scope = (workspace_id, project_id, upload_user_id)
            if workspace_id is not None:
                lock_workspaces_for_update(db, [workspace_id])
            db.expire_all()
            latest_attachment = (
                db.query(FileAttachment)
                .populate_existing()
                .with_for_update()
                .filter(FileAttachment.id == attachment.id)
                .first()
            )
            if (
                latest_attachment is None
                or (
                    latest_attachment.workspace_id,
                    latest_attachment.project_id,
                    latest_attachment.user_id,
                ) != expected_scope
                or latest_attachment.deletion_status != "available"
            ):
                db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="تغير نطاق الملف أو لم يعد متاحًا أثناء الفهرسة",
                )

            # Project ACL is checked again after provider I/O and while the
            # workspace lock is held, so role downgrade/removal cannot race
            # with chunk persistence.
            user_now = db.get(User, upload_user_id)
            if user_now is None:
                db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="الحساب غير موجود",
                )
            if project_id is not None:
                project_now = (
                    db.query(WorkspaceProject)
                    .populate_existing()
                    .filter(
                        WorkspaceProject.id == project_id,
                        WorkspaceProject.workspace_id == workspace_id,
                    )
                    .first()
                )
                if project_now is None or not can_edit_project(project_now, user_now, db):
                    db.rollback()
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="تم سحب صلاحية تعديل المشروع أثناء فهرسة الملف",
                    )
            elif workspace_id is not None:
                # Workspace-only attachments retain their membership policy:
                # a removed member must not persist provider output.
                try:
                    _get_workspace_membership(workspace_id, user_now, db)
                except HTTPException:
                    db.rollback()
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="تم سحب عضويتك في مساحة العمل أثناء فهرسة الملف",
                    )

            if extracted_text_fingerprint(latest_attachment.extracted_text) != prepared.text_fingerprint:
                db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="تغير نص الملف أثناء تجهيز الفهرس؛ أعد المحاولة",
                )

            indexed_chunks = persist_file_index(db, latest_attachment, prepared)
            attachment = latest_attachment
            if indexed_chunks:
                log_event(
                    db,
                    "file_rag_indexed",
                    f"تم فهرسة {indexed_chunks} مقطعًا للملف {attachment.original_filename}",
                    upload_user_id,
                    commit=False,
                )
        except EmbeddingServiceError as exc:
            # The attachment was committed before external embedding I/O. The
            # account may have been deleted while that request was in flight;
            # never write an audit row or continue linking a deleted attachment.
            db.rollback()
            if not lock_user_for_update(db, upload_user_id):
                cleanup_unfinalized_upload()
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="الحساب غير موجود",
                ) from exc
            log_event(
                db,
                "file_rag_index_failed",
                f"تعذر فهرسة الملف {attachment.original_filename}: {exc}",
                upload_user_id,
                commit=False,
            )
        except (IntegrityError, ObjectDeletedError, StaleDataError) as exc:
            # Account deletion may commit while the external embedding request
            # is in flight. The attachment may be cascade-deleted before chunk
            # insertion (IntegrityError), while ORM metadata is being updated
            # (StaleDataError), or when a previously loaded User instance is
            # expired after its row is cascade-deleted (ObjectDeletedError).
            # Use the captured scalar ID: reading current_user.id after deletion
            # can itself raise ObjectDeletedError. Preserve unrelated failures.
            db.rollback()
            if not lock_user_for_update(db, upload_user_id):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="الحساب غير موجود",
                ) from exc
            raise

    if conversation_id is not None:
        db.add(
            ConversationFileLink(
                conversation_id=conversation_id,
                file_id=attachment.id,
            )
        )
    log_event(
        db,
        "file_uploaded",
        f"رفع ملف: {attachment.original_filename} بواسطة {upload_user_email}",
        upload_user_id,
        commit=False,
    )
    response = _file_response(
        attachment,
        current_user,
        db,
        is_attached=conversation_id is not None,
    )
    try:
        if not attachment_committed and upload_lease_id and not complete_ingress_upload_lease(
            db,
            lease_id=upload_lease_id,
            generation=upload_lease_generation,
            owner_token=upload_lease_token,
            attachment_id=attachment.id,
        ):
            raise RuntimeError("Upload admission lease lost before attachment commit")
        db.commit()
    except Exception:
        db.rollback()
        if not attachment_committed:
            cleanup_unfinalized_upload()
        raise
    attachment_committed = True
    return response


@router.get("", response_model=list[FileOut])
def list_files(
    conversation_id: int | None = None,
    include_unattached: bool = False,
    workspace_id: int | None = None,
    project_id: int | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if project_id is not None:
        project = _get_accessible_project(project_id, current_user, db)
        files = (
            db.query(FileAttachment)
            .filter(FileAttachment.project_id == project.id)
            .order_by(FileAttachment.created_at.desc(), FileAttachment.id.desc())
            .all()
        )
        return [
            _file_response(file, current_user, db)
            for file in files
        ]

    if workspace_id is not None:
        _get_workspace_membership(workspace_id, current_user, db)
        files = (
            db.query(FileAttachment)
            .filter(FileAttachment.workspace_id == workspace_id)
            .order_by(FileAttachment.created_at.desc(), FileAttachment.id.desc())
            .all()
        )
        return [_file_response(file, current_user, db) for file in files]

    if conversation_id is None:
        files = (
            db.query(FileAttachment)
            .filter(
                FileAttachment.user_id == current_user.id,
                FileAttachment.workspace_id.is_(None),
            )
            .order_by(FileAttachment.created_at.desc(), FileAttachment.id.desc())
            .all()
        )
        return [_file_response(file, current_user, db) for file in files]

    conversation = _get_owned_conversation(conversation_id, current_user, db)

    if not include_unattached:
        files = (
            db.query(FileAttachment)
            .join(
                ConversationFileLink,
                and_(
                    ConversationFileLink.file_id == FileAttachment.id,
                    ConversationFileLink.conversation_id == conversation_id,
                ),
            )
            .filter(FileAttachment.user_id == current_user.id)
            .order_by(FileAttachment.created_at.desc())
            .all()
        )
        results = []
        for file in files:
            results.append(_file_response(file, current_user, db, is_attached=True))
        return results

    rows = (
        db.query(
            FileAttachment,
            case(
                (ConversationFileLink.file_id.isnot(None), True),
                else_=False,
            ).label("is_attached"),
        )
        .outerjoin(
            ConversationFileLink,
            and_(
                ConversationFileLink.file_id == FileAttachment.id,
                ConversationFileLink.conversation_id == conversation_id,
            ),
        )
        .filter(
            FileAttachment.user_id == current_user.id,
            FileAttachment.workspace_id.is_(None),
        )
        .order_by(FileAttachment.created_at.desc(), FileAttachment.id.desc())
        .all()
    )
    results = []
    for file, is_attached in rows:
        results.append(
            _file_response(file, current_user, db, is_attached=bool(is_attached))
        )
    return results


@router.post("/{file_id}/attach/{conversation_id}", response_model=FileOut)
def attach_file_to_conversation(
    file_id: int,
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    file = _get_accessible_file(file_id, current_user, db)
    conversation = _get_owned_conversation(conversation_id, current_user, db)
    if file.project_id is not None and file.project_id != conversation.project_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ملف المشروع لا ينتمي إلى مشروع المحادثة",
        )
    if file.workspace_id is not None and file.workspace_id != conversation.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ملف مساحة العمل لا ينتمي إلى مساحة عمل المحادثة",
        )
    if file.project_id is not None and file.project_id != conversation.project_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ملف المشروع لا ينتمي إلى مشروع المحادثة",
        )

    link = (
        db.query(ConversationFileLink)
        .filter(
            ConversationFileLink.file_id == file.id,
            ConversationFileLink.conversation_id == conversation_id,
        )
        .first()
    )
    if not link:
        db.add(
            ConversationFileLink(
                file_id=file.id,
                conversation_id=conversation_id,
            )
        )
        db.commit()
    return _file_response(file, current_user, db, is_attached=True)


@router.delete("/{file_id}/attach/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def detach_file_from_conversation(
    file_id: int,
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    file = _get_accessible_file(file_id, current_user, db)
    conversation = _get_owned_conversation(conversation_id, current_user, db)
    if file.workspace_id is not None and file.workspace_id != conversation.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ملف مساحة العمل لا ينتمي إلى مساحة عمل المحادثة",
        )
    link = (
        db.query(ConversationFileLink)
        .filter(
            ConversationFileLink.file_id == file.id,
            ConversationFileLink.conversation_id == conversation_id,
        )
        .first()
    )
    if not link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير مرفق بهذه المحادثة",
        )
    db.delete(link)
    db.commit()


@router.get("/{file_id}")
def download_file(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    attachment = _get_accessible_file(file_id, current_user, db)
    path = _user_upload_dir(attachment.user_id) / attachment.stored_filename
    try:
        require_active_storage_profile(attachment.storage_profile_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير متاح؛ مصدر التخزين يحتاج إلى تسوية.",
        ) from exc
    # The lease is acquired under the attachment row lock. Deletion marks the
    # row pending under the same lock, so exactly one operation wins this race.
    try:
        read_lease_id = acquire_file_read_lease(
            file_id, db, reader_user_id=current_user.id
        )
    except FileUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود") from exc

    commit_and_release_connection(db)
    try:
        body = open_file(attachment.object_key or f"users/{attachment.user_id}/{attachment.stored_filename}", path)
    except (FileNotFoundError, StorageError) as exc:
        release_file_read_lease(
            read_lease_id,
            close_evidence="storage_open_failed_before_stream",
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود") from exc

    leased_body = stream_file_with_lease(
        body, read_lease_id, reader_user_id=current_user.id
    )

    return LeaseAwareStreamingResponse(
        leased_body,
        media_type=attachment.content_type,
        headers={"Content-Disposition": "attachment; filename=\"" + attachment.original_filename + "\""},
    )


@router.post("/{file_id}/reindex", response_model=FileOut)
def reindex_file_for_rag(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Safely rebuild the embeddings for one file with live ACL/source checks."""
    attachment = _get_accessible_file(file_id, current_user, db)
    _require_file_reindex_permission(attachment, current_user, db)
    if attachment.deletion_status != "available":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير متاح للقراءة.",
        )

    source_text = (attachment.extracted_text or "").strip()
    if not source_text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "لا يوجد نص مستخرج قابل للفهرسة. للصور التي لا تملك وصفًا، "
                "استخدم فهرسة الصورة أولًا."
            ),
        )

    enforce_daily_ai_limit(current_user, db)
    if attachment.workspace_id is not None:
        enforce_workspace_daily_ai_limit(attachment.workspace_id, current_user, db)

    expected_source_fingerprint = extracted_text_fingerprint(source_text)

    # No database checkout is held while the external embeddings provider runs.
    commit_and_release_connection(db)
    try:
        prepared = prepare_file_index(source_text)
    except EmbeddingServiceError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="تعذر إنشاء embeddings للملف؛ احتفظنا بالفهرس السابق دون تغيير.",
        ) from exc

    # Read the lock target without locking the attachment first. Project and
    # workspace membership mutations serialize on Workspace, so acquire that
    # lock before FileAttachment to keep one global lock order.
    workspace_id = (
        db.query(FileAttachment.workspace_id)
        .filter(FileAttachment.id == file_id)
        .scalar()
    )
    if workspace_id is None and db.query(FileAttachment.id).filter(
        FileAttachment.id == file_id
    ).first() is None:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير موجود",
        )
    if workspace_id is not None:
        lock_workspaces_for_update(db, [workspace_id])

    # Discard pre-provider and pre-lock identity-map snapshots. Re-read and
    # lock the attachment only after Workspace, then recheck ACL and source.
    db.expire_all()
    latest = (
        db.query(FileAttachment)
        .populate_existing()
        .with_for_update()
        .filter(FileAttachment.id == file_id)
        .first()
    )
    if latest is None or latest.workspace_id != workspace_id:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير موجود أو تغير نطاقه أثناء إعادة الفهرسة",
        )

    try:
        latest = _get_accessible_file(file_id, current_user, db)
        _require_file_reindex_permission(latest, current_user, db)
        if latest.deletion_status != "available":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="الملف غير متاح للقراءة.",
            )
    except HTTPException:
        db.rollback()
        raise

    if extracted_text_fingerprint(latest.extracted_text) != expected_source_fingerprint:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="تغيّر نص الملف أثناء إعادة الفهرسة؛ أعد المحاولة.",
        )

    try:
        indexed_chunks = persist_file_index(db, latest, prepared)
        db.commit()
    except EmbeddingServiceError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="تغيّر مصدر الملف قبل حفظ الفهرس؛ لم نستبدل المقاطع السابقة.",
        ) from exc
    except Exception:
        db.rollback()
        raise

    db.refresh(latest)
    log_event(
        db,
        "file_rag_reindexed",
        f"إعادة فهرسة الملف {latest.original_filename}: {indexed_chunks} مقطعًا",
        current_user.id,
    )
    return _file_response(latest, current_user, db)


@router.post("/{file_id}/index-image", response_model=FileOut)
async def index_image_for_rag(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """يفهرس صورة صراحةً في RAG بدون استدعاء Vision مخفي أثناء كل رسالة."""
    attachment = _get_accessible_file(file_id, current_user, db)
    if attachment.deletion_status != "available":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير متاح للقراءة.",
        )

    if not attachment.content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="يمكن فهرسة الصور فقط",
        )

    if attachment.extracted_text:
        return _file_response(attachment, current_user, db)

    enforce_daily_ai_limit(current_user, db)

    if attachment.workspace_id is not None:
        enforce_workspace_daily_ai_limit(attachment.workspace_id, current_user, db)

    allowed_models = get_allowed_ai_models(current_user, db)
    model = allowed_models[0] if allowed_models else settings.AI_MODEL

    # Authorization, quota and file metadata are loaded; release the request
    # connection before remote object storage and the vision provider.
    commit_and_release_connection(db)
    try:
        reply, indexed_chunks = await index_image_file(
            attachment, db, model, reader_user_id=current_user.id
        )
    except FileUnavailableError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الملف غير موجود أو لم تعد لديك صلاحية الوصول إليه",
        ) from exc
    except (FileNotFoundError, ValueError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    db.add(
        UsageLog(
            user_id=current_user.id,
            workspace_id=attachment.workspace_id,
            endpoint="/files/index-image",
            model=model,
            provider=reply.provider,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            latency_ms=reply.latency_ms,
        )
    )
    db.commit()
    db.refresh(attachment)

    log_event(
        db,
        "file_rag_indexed",
        f"فهرسة صورة للـ RAG: {attachment.original_filename} ({indexed_chunks} مقطع)",
        current_user.id,
    )
    return _file_response(attachment, current_user, db)


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_file(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Read scope only as a hint, then acquire locks in the shared lifecycle order:
    # actor/uploader users (ascending IDs) -> workspace -> attachment. Account
    # deletion and project retention use the same user/workspace-first protocol.
    candidate = (
        db.query(FileAttachment.user_id, FileAttachment.workspace_id)
        .filter(FileAttachment.id == file_id)
        .first()
    )
    if candidate is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")
    owner_id, workspace_id = candidate

    for lock_user_id in sorted({int(current_user.id), int(owner_id)}):
        if not lock_user_for_update(db, lock_user_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="الملف غير موجود",
            )

    if workspace_id is not None:
        lock_workspaces_for_update(db, [workspace_id])

    # Re-read under lock. If retention changed the file scope while the hint
    # was being collected, abort instead of continuing with a stale lock set.
    attachment = (
        db.query(FileAttachment)
        .populate_existing()
        .with_for_update()
        .filter(FileAttachment.id == file_id)
        .first()
    )
    if (
        attachment is None
        or attachment.user_id != owner_id
        or attachment.workspace_id != workspace_id
    ):
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")

    # Reuse the established ownership/workspace ACL checks after taking the row lock.
    # Repeated delete requests remain idempotent while reads reject pending files.
    attachment = _get_accessible_file(
        file_id, current_user, db, include_deletion_pending=True
    )
    if not _file_response(attachment, current_user, db).can_delete:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="ليس لديك صلاحية حذف هذا الملف",
        )

    if attachment.deletion_status == "deletion_pending":
        db.rollback()
        return

    # A legacy attachment with no reliable storage identity must never be
    # destructively deleted using whichever backend happens to be configured now.
    if not attachment.storage_profile_id:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="مصدر تخزين هذا الملف القديم غير محدد؛ تم إيقاف الحذف لحمايته.",
        )

    object_key = attachment.object_key or (
        f"users/{attachment.user_id}/{attachment.stored_filename}"
    )
    fallback_path = _user_upload_dir(attachment.user_id) / attachment.stored_filename

    try:
        enqueue_file_storage_cleanup(
            db,
            object_key,
            fallback_path,
            storage_profile_id=attachment.storage_profile_id,
            file_attachment_id=attachment.id,
        )
        attachment.deletion_status = "deletion_pending"
        # Advance the resource epoch in the same transaction as the durable
        # delete intent. Existing reader heartbeats are fenced after commit.
        advance_file_read_fence(db, attachment.id)
        db.add(
            AuditLog(
                user_id=current_user.id,
                workspace_id=attachment.workspace_id,
                event_type="file_deletion_requested",
                description=(
                    f"تم تسجيل طلب حذف الملف {attachment.original_filename}"
                ),
            )
        )
        # The attachment, cleanup intent, and audit event become durable together.
        db.commit()
    except Exception:
        db.rollback()
        raise

    # Dispatch is only a wake-up signal; the committed outbox row is durable.
    dispatch_storage_cleanup()
