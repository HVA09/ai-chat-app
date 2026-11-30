"""إدارة المساعدين المخصصين للمستخدم الحالي."""
import difflib
import json
from secrets import token_urlsafe

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.assistant import Assistant
from app.models.conversation import Conversation, Message
from app.models.assistant_file_link import AssistantFileLink
from app.models.file_attachment import FileAttachment
from app.models.assistant_version import AssistantVersion
from app.models.assistant_workspace_share import AssistantWorkspaceShare
from app.models.user import User
from app.schemas.assistant_versions import AssistantVersionCompareOut, AssistantVersionOut
from app.schemas.assistants import (
    AssistantAnalyticsOut,
    AssistantCreate,
    AssistantOut,
    AssistantPublicSettingsOut,
    AssistantPublicSettingsUpdate,
    AssistantUpdate,
)
from app.schemas.file import FileOut
from app.services.project_file_retention import lock_workspaces_for_update

router = APIRouter(prefix="/assistants", tags=["Assistants"])

def _lock_assistant_version_context(assistant: Assistant, db: Session) -> None:
    """Lock shared workspaces then the assistant before reading/writing snapshots."""
    workspace_ids = [
        workspace_id
        for (workspace_id,) in db.query(AssistantWorkspaceShare.workspace_id)
        .filter(AssistantWorkspaceShare.assistant_id == assistant.id)
        .order_by(AssistantWorkspaceShare.workspace_id.asc())
        .all()
    ]
    lock_workspaces_for_update(db, workspace_ids)
    (
        db.query(Assistant)
        .populate_existing()
        .filter(Assistant.id == assistant.id)
        .with_for_update()
        .one()
    )


def _ensure_owned_assistant_after_lock(
    assistant: Assistant, current_user: User, db: Session
) -> None:
    """Revalidate ownership after the shared lock is held."""
    db.expire(assistant)
    db.refresh(assistant)
    if assistant.user_id != current_user.id:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="المساعد غير موجود",
        )

def _create_assistant_version(assistant: Assistant, db: Session) -> AssistantVersion:
    current_version = db.query(func.max(AssistantVersion.version)).filter(
        AssistantVersion.assistant_id == assistant.id
    ).scalar() or 0
    knowledge_file_ids = [
        file_id
        for (file_id,) in db.query(AssistantFileLink.file_id)
        .filter(AssistantFileLink.assistant_id == assistant.id)
        .order_by(AssistantFileLink.file_id.asc())
        .all()
    ]
    tool_policy_snapshot = {
        "allowed_tools": sorted(json.loads(settings.AGENT_ALLOWED_TOOLS_JSON)),
    }
    version = AssistantVersion(
        assistant_id=assistant.id,
        version=current_version + 1,
        name=assistant.name,
        description=assistant.description,
        instructions=assistant.instructions,
        knowledge_file_ids=knowledge_file_ids,
        tool_policy_snapshot=tool_policy_snapshot,
    )
    db.add(version)
    return version



def _get_owned_assistant(
    assistant_id: int, current_user: User, db: Session
) -> Assistant:
    assistant = (
        db.query(Assistant)
        .filter(
            Assistant.id == assistant_id,
            Assistant.user_id == current_user.id,
        )
        .first()
    )
    if not assistant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="المساعد غير موجود",
        )
    return assistant


def _ensure_unique_name(
    name: str,
    current_user: User,
    db: Session,
    exclude_id: int | None = None,
) -> None:
    query = db.query(Assistant).filter(
        Assistant.user_id == current_user.id,
        func.lower(Assistant.name) == name.lower(),
    )
    if exclude_id is not None:
        query = query.filter(Assistant.id != exclude_id)
    if query.first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="يوجد مساعد بهذا الاسم",
        )


@router.get("", response_model=list[AssistantOut])
def list_assistants(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return (
        db.query(Assistant)
        .filter(Assistant.user_id == current_user.id)
        .order_by(Assistant.created_at.asc(), Assistant.id.asc())
        .all()
    )


@router.post("", response_model=AssistantOut, status_code=status.HTTP_201_CREATED)
def create_assistant(
    payload: AssistantCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_unique_name(payload.name, current_user, db)
    assistant = Assistant(
        user_id=current_user.id,
        name=payload.name,
        description=payload.description,
        instructions=payload.instructions,
    )
    db.add(assistant)
    db.flush()
    _lock_assistant_version_context(assistant, db)
    _create_assistant_version(assistant, db)
    db.commit()
    db.refresh(assistant)
    return assistant


@router.patch("/{assistant_id}", response_model=AssistantOut)
def update_assistant(
    assistant_id: int,
    payload: AssistantUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    _lock_assistant_version_context(assistant, db)

    if payload.name is not None:
        _ensure_unique_name(payload.name, current_user, db, exclude_id=assistant.id)
        assistant.name = payload.name
    if payload.description is not None:
        assistant.description = payload.description
    if payload.instructions is not None:
        assistant.instructions = payload.instructions

    db.flush()
    _create_assistant_version(assistant, db)
    db.commit()
    db.refresh(assistant)
    return assistant


def _public_assistant_url(token: str | None) -> str | None:
    if not token:
        return None
    return f"{settings.FRONTEND_URL.rstrip('/')}/public-assistant/{token}"


def _public_settings(assistant: Assistant) -> AssistantPublicSettingsOut:
    return AssistantPublicSettingsOut(
        is_public=assistant.is_public,
        public_token=assistant.public_token if assistant.is_public else None,
        public_url=_public_assistant_url(assistant.public_token if assistant.is_public else None),
    )


@router.get("/{assistant_id}/public", response_model=AssistantPublicSettingsOut)
def get_assistant_public_settings(
    assistant_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    return _public_settings(assistant)


@router.post("/{assistant_id}/public", response_model=AssistantPublicSettingsOut)
def enable_assistant_public_link(
    assistant_id: int,
    payload: AssistantPublicSettingsUpdate | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    rotate = bool(payload and payload.rotate)
    if not assistant.public_token or rotate:
        assistant.public_token = token_urlsafe(32)
    assistant.is_public = True
    db.commit()
    db.refresh(assistant)
    return _public_settings(assistant)


@router.post("/{assistant_id}/public/rotate", response_model=AssistantPublicSettingsOut)
def rotate_assistant_public_link(
    assistant_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    assistant.public_token = token_urlsafe(32)
    assistant.is_public = True
    db.commit()
    db.refresh(assistant)
    return _public_settings(assistant)


@router.delete("/{assistant_id}/public", response_model=AssistantPublicSettingsOut)
def disable_assistant_public_link(
    assistant_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    assistant.is_public = False
    assistant.public_token = None
    db.commit()
    db.refresh(assistant)
    return _public_settings(assistant)


@router.get("/{assistant_id}/analytics", response_model=AssistantAnalyticsOut)
def get_assistant_analytics(
    assistant_id: int,
    days: int = 30,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    days = min(max(days, 1), 90)
    since = func.now() - func.make_interval(0, 0, 0, days)

    conversation_count = (
        db.query(func.count(Conversation.id))
        .filter(
            Conversation.assistant_id == assistant.id,
            Conversation.updated_at >= since,
            Conversation.deleted_at.is_(None),
        )
        .scalar()
        or 0
    )
    message_count = (
        db.query(func.count(Message.id))
        .join(Conversation, Message.conversation_id == Conversation.id)
        .filter(
            Conversation.assistant_id == assistant.id,
            Message.created_at >= since,
            Conversation.deleted_at.is_(None),
        )
        .scalar()
        or 0
    )
    active_user_count = (
        db.query(func.count(func.distinct(Conversation.user_id)))
        .filter(
            Conversation.assistant_id == assistant.id,
            Conversation.updated_at >= since,
            Conversation.deleted_at.is_(None),
        )
        .scalar()
        or 0
    )
    last_used_at = (
        db.query(func.max(Conversation.updated_at))
        .filter(
            Conversation.assistant_id == assistant.id,
            Conversation.deleted_at.is_(None),
        )
        .scalar()
    )
    return AssistantAnalyticsOut(
        assistant_id=assistant.id,
        days=days,
        conversation_count=conversation_count,
        message_count=message_count,
        active_user_count=active_user_count,
        last_used_at=last_used_at,
    )


@router.get("/{assistant_id}/versions", response_model=list[AssistantVersionOut])
def list_assistant_versions(
    assistant_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    return (
        db.query(AssistantVersion)
        .filter(AssistantVersion.assistant_id == assistant.id)
        .order_by(AssistantVersion.version.desc())
        .all()
    )


@router.get("/{assistant_id}/versions/{version}/compare-current", response_model=AssistantVersionCompareOut)
def compare_assistant_version_with_current(
    assistant_id: int,
    version: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)

    snapshot = (
        db.query(AssistantVersion)
        .filter(
            AssistantVersion.assistant_id == assistant.id,
            AssistantVersion.version == version,
        )
        .first()
    )
    if not snapshot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="نسخة المساعد غير موجودة",
        )

    previous = [
        f"name: {snapshot.name}",
        f"description: {snapshot.description or ''}",
        "instructions:",
        snapshot.instructions,
    ]
    current = [
        f"name: {assistant.name}",
        f"description: {assistant.description or ''}",
        "instructions:",
        assistant.instructions,
    ]
    diff = "\n".join(
        difflib.unified_diff(
            previous,
            current,
            fromfile=f"version-{snapshot.version}",
            tofile="current",
            lineterm="",
        )
    )
    return AssistantVersionCompareOut(
        from_version=snapshot.version,
        current_version=(
            db.query(func.max(AssistantVersion.version))
            .filter(AssistantVersion.assistant_id == assistant.id)
            .scalar()
            or 0
        ),
        diff=diff[:20000],
        changed=previous != current,
    )


@router.post("/{assistant_id}/versions/{version}/restore", response_model=AssistantOut)
def restore_assistant_version(
    assistant_id: int,
    version: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)

    # Retention uses workspace -> assistant -> snapshot -> link lock order.
    _lock_assistant_version_context(assistant, db)

    snapshot = (
        db.query(AssistantVersion)
        .populate_existing()
        .with_for_update()
        .filter(
            AssistantVersion.assistant_id == assistant.id,
            AssistantVersion.version == version,
        )
        .first()
    )
    if not snapshot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="نسخة المساعد غير موجودة",
        )

    if snapshot.name != assistant.name:
        _ensure_unique_name(snapshot.name, current_user, db, exclude_id=assistant.id)
    assistant.name = snapshot.name
    assistant.description = snapshot.description
    assistant.instructions = snapshot.instructions
    if snapshot.knowledge_file_ids is not None:
        current_links = db.query(AssistantFileLink).filter(
            AssistantFileLink.assistant_id == assistant.id
        ).all()
        for link in current_links:
            db.delete(link)
        db.flush()
        allowed_ids = {
            int(file_id)
            for file_id in snapshot.knowledge_file_ids
            if str(file_id).isdigit()
        }
        if allowed_ids:
            owned_files = (
                db.query(FileAttachment.id)
                .filter(
                    FileAttachment.id.in_(allowed_ids),
                    FileAttachment.user_id == current_user.id,
                    FileAttachment.workspace_id.is_(None),
                    FileAttachment.project_id.is_(None),
                )
                .all()
            )
            for (file_id,) in owned_files:
                db.add(AssistantFileLink(assistant_id=assistant.id, file_id=file_id))
    db.flush()
    _create_assistant_version(assistant, db)
    db.commit()
    db.refresh(assistant)
    return assistant


@router.delete("/{assistant_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_assistant(
    assistant_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    _lock_assistant_version_context(assistant, db)
    db.delete(assistant)
    db.commit()


MAX_KNOWLEDGE_FILES = 20


def _get_owned_personal_file(file_id: int, current_user: User, db: Session) -> FileAttachment:
    file = (
        db.query(FileAttachment)
        .filter(
            FileAttachment.id == file_id,
            FileAttachment.user_id == current_user.id,
            FileAttachment.workspace_id.is_(None),
            FileAttachment.project_id.is_(None),
        )
        .first()
    )
    if not file:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الملف غير موجود")
    return file


@router.get("/{assistant_id}/files", response_model=list[FileOut])
def list_assistant_files(
    assistant_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    files = (
        db.query(FileAttachment)
        .join(AssistantFileLink, AssistantFileLink.file_id == FileAttachment.id)
        .filter(AssistantFileLink.assistant_id == assistant.id)
        .order_by(FileAttachment.created_at.desc(), FileAttachment.id.desc())
        .all()
    )
    result = [FileOut.model_validate(file) for file in files]
    for item in result:
        item.is_attached = True
        item.is_owner = True
        item.can_delete = True
        item.is_ai_indexed = False
    for item, file in zip(result, files):
        item.workspace_id = file.workspace_id
        item.project_id = file.project_id
        item.is_ai_indexed = file.extracted_text is not None
    return result


@router.post("/{assistant_id}/files/{file_id}", response_model=FileOut)
def attach_assistant_file(
    assistant_id: int,
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)

    # Knowledge links participate in the same workspace -> assistant ->
    # snapshot/link lock order as retention and version restore. Revalidate
    # ownership and current link state only after the lock is held.
    _lock_assistant_version_context(assistant, db)
    _ensure_owned_assistant_after_lock(assistant, current_user, db)
    file = _get_owned_personal_file(file_id, current_user, db)
    link = (
        db.query(AssistantFileLink)
        .filter(
            AssistantFileLink.assistant_id == assistant.id,
            AssistantFileLink.file_id == file.id,
        )
        .with_for_update()
        .first()
    )
    if link is not None:
        # Duplicate attach is idempotent and must not create a version row.
        db.commit()
        result = FileOut.model_validate(file)
        result.is_attached = True
        result.is_owner = True
        result.can_delete = True
        result.is_ai_indexed = file.extracted_text is not None
        return result

    current_count = (
        db.query(AssistantFileLink)
        .filter(AssistantFileLink.assistant_id == assistant.id)
        .count()
    )
    if current_count >= MAX_KNOWLEDGE_FILES:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="وصلت للحد الأقصى لملفات معرفة المساعد",
        )

    db.add(AssistantFileLink(assistant_id=assistant.id, file_id=file.id))
    db.flush()
    _create_assistant_version(assistant, db)
    db.commit()
    result = FileOut.model_validate(file)
    result.is_attached = True
    result.is_owner = True
    result.can_delete = True
    result.is_ai_indexed = file.extracted_text is not None
    return result


@router.delete("/{assistant_id}/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def detach_assistant_file(
    assistant_id: int,
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assistant = _get_owned_assistant(assistant_id, current_user, db)
    _lock_assistant_version_context(assistant, db)
    _ensure_owned_assistant_after_lock(assistant, current_user, db)
    _get_owned_personal_file(file_id, current_user, db)
    link = (
        db.query(AssistantFileLink)
        .filter(
            AssistantFileLink.assistant_id == assistant.id,
            AssistantFileLink.file_id == file_id,
        )
        .with_for_update()
        .first()
    )
    if not link:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="ملف المعرفة غير مرتبط بهذا المساعد",
        )
    db.delete(link)
    db.flush()
    _create_assistant_version(assistant, db)
    db.commit()
