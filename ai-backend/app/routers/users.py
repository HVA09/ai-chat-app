"""
مسارات بيانات المستخدم: عرض الملف الشخصي، تعديله، تغيير كلمة المرور، حذف الحساب
"""
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth.security import hash_password, verify_password
from app.audit import log_event
from app.database import get_db
from app.dependencies import get_current_user
from app.models.api_key import APIKey
from app.models.assistant import Assistant
from app.models.conversation import Conversation, Message
from app.models.conversation_folder import ConversationFolder
from app.models.conversation_tag import ConversationTag
from app.models.file_attachment import FileAttachment
from app.models.upload_lease import UploadLease
from app.models.project import WorkspaceProject
from app.models.project_memory import ProjectMemory
from app.models.saved_prompt import SavedPrompt
from app.models.user import User
from app.models.user_session import UserSession
from app.models.user_memory import UserMemory
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.user import AnalyticsConsentUpdate, ChangePasswordRequest, DeleteAccountRequest, ProfileUpdate, UserOut
from app.services.storage_cleanup_outbox import (
    dispatch_storage_cleanup,
    enqueue_user_storage_cleanup,
)
from app.logging_config import get_logger
from app.services.project_file_retention import (
    lock_user_for_update,
    privatize_account_workspace_attachments,
)

router = APIRouter(prefix="/users", tags=["Users"])
logger = get_logger("users")

# Preflight bounds keep account exports from materializing unbounded user data.
MAX_ACCOUNT_EXPORT_RECORDS = 10_000
MAX_ACCOUNT_EXPORT_TEXT_CHARS = 2_000_000


@router.get("/me", response_model=UserOut)
def get_me(current_user: User = Depends(get_current_user)):
    return current_user


@router.get("/me/export")
def export_account_data(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Export the user's core application data without secrets or credentials."""
    def dt(value):
        return value.astimezone(timezone.utc).isoformat() if value else None

    user_id = current_user.id
    record_count = sum((
        db.query(Conversation.id).filter(Conversation.user_id == user_id).count(),
        db.query(Message.id).join(Conversation, Message.conversation_id == Conversation.id)
        .filter(Conversation.user_id == user_id).count(),
        db.query(ConversationFolder.id).filter(ConversationFolder.user_id == user_id).count(),
        db.query(WorkspaceProject.id).filter(WorkspaceProject.owner_id == user_id).count(),
        db.query(Assistant.id).filter(Assistant.user_id == user_id).count(),
        db.query(SavedPrompt.id).filter(SavedPrompt.user_id == user_id).count(),
        db.query(UserMemory.id).filter(UserMemory.user_id == user_id).count(),
        db.query(ProjectMemory.id).filter(ProjectMemory.created_by_user_id == user_id).count(),
        db.query(ConversationTag.id).filter(ConversationTag.user_id == user_id).count(),
        db.query(APIKey.id).filter(APIKey.user_id == user_id).count(),
        db.query(FileAttachment.id).filter(FileAttachment.user_id == user_id).count(),
        db.query(WorkspaceMember.id).filter(WorkspaceMember.user_id == user_id).count(),
        db.query(Workspace.id).filter(Workspace.owner_id == user_id).count(),
    ))

    def text_size(query):
        return int(query.scalar() or 0)

    text_chars = sum((
        text_size(db.query(func.coalesce(func.sum(func.length(Message.content)), 0))
                  .join(Conversation, Message.conversation_id == Conversation.id)
                  .filter(Conversation.user_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(func.coalesce(Conversation.title, '')) + func.length(func.coalesce(Conversation.summary, ''))), 0))
                  .filter(Conversation.user_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(func.coalesce(WorkspaceProject.description, '')) + func.length(func.coalesce(WorkspaceProject.instructions, ''))), 0))
                  .filter(WorkspaceProject.owner_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(func.coalesce(Assistant.description, '')) + func.length(func.coalesce(Assistant.instructions, ''))), 0))
                  .filter(Assistant.user_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(SavedPrompt.content)), 0))
                  .filter(SavedPrompt.user_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(UserMemory.content)), 0))
                  .filter(UserMemory.user_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(ProjectMemory.content)), 0))
                  .filter(ProjectMemory.created_by_user_id == user_id)),
        text_size(db.query(func.coalesce(func.sum(func.length(FileAttachment.extracted_text)), 0))
                  .filter(FileAttachment.user_id == user_id)),
    ))

    if record_count > MAX_ACCOUNT_EXPORT_RECORDS or text_chars > MAX_ACCOUNT_EXPORT_TEXT_CHARS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="بيانات الحساب تتجاوز الحد الآمن للتصدير دفعة واحدة. يرجى تقليل البيانات أو طلب تصدير مجزأ.",
        )

    conversations = (
        db.query(Conversation)
        .order_by(Conversation.created_at.asc(), Conversation.id.asc())
        .filter(Conversation.user_id == current_user.id)
        .all()
    )
    folders = (
        db.query(ConversationFolder)
        .filter(ConversationFolder.user_id == current_user.id)
        .order_by(ConversationFolder.created_at.asc(), ConversationFolder.id.asc())
        .all()
    )
    projects = (
        db.query(WorkspaceProject)
        .filter(WorkspaceProject.owner_id == current_user.id)
        .order_by(WorkspaceProject.created_at.asc(), WorkspaceProject.id.asc())
        .all()
    )
    assistants = (
        db.query(Assistant)
        .filter(Assistant.user_id == current_user.id)
        .order_by(Assistant.created_at.asc(), Assistant.id.asc())
        .all()
    )
    saved_prompts = (
        db.query(SavedPrompt)
        .filter(SavedPrompt.user_id == current_user.id)
        .order_by(SavedPrompt.created_at.asc(), SavedPrompt.id.asc())
        .all()
    )
    memories = (
        db.query(UserMemory)
        .filter(UserMemory.user_id == current_user.id)
        .order_by(UserMemory.created_at.asc(), UserMemory.id.asc())
        .all()
    )
    project_memories = (
        db.query(ProjectMemory)
        .filter(ProjectMemory.created_by_user_id == current_user.id)
        .order_by(ProjectMemory.created_at.asc(), ProjectMemory.id.asc())
        .all()
    )
    tags = (
        db.query(ConversationTag)
        .filter(ConversationTag.user_id == current_user.id)
        .order_by(ConversationTag.created_at.asc(), ConversationTag.id.asc())
        .all()
    )
    api_keys = (
        db.query(APIKey)
        .filter(APIKey.user_id == current_user.id)
        .order_by(APIKey.created_at.asc(), APIKey.id.asc())
        .all()
    )
    files = (
        db.query(FileAttachment)
        .filter(FileAttachment.user_id == current_user.id)
        .order_by(FileAttachment.created_at.asc(), FileAttachment.id.asc())
        .all()
    )
    memberships = (
        db.query(WorkspaceMember)
        .filter(WorkspaceMember.user_id == current_user.id)
        .order_by(WorkspaceMember.created_at.asc(), WorkspaceMember.id.asc())
        .all()
    )
    owned_workspaces = (
        db.query(Workspace)
        .filter(Workspace.owner_id == current_user.id)
        .order_by(Workspace.created_at.asc(), Workspace.id.asc())
        .all()
    )

    workspace_by_id = {item.id: item for item in owned_workspaces}
    if memberships:
        member_workspace_ids = [membership.workspace_id for membership in memberships]
        for workspace in (
            db.query(Workspace)
            .filter(Workspace.id.in_(member_workspace_ids))
            .all()
        ):
            workspace_by_id[workspace.id] = workspace

    conversation_data = []
    for conversation in conversations:
        conversation_data.append(
            {
                "id": conversation.id,
                "title": conversation.title,
                "created_at": dt(conversation.created_at),
                "updated_at": dt(conversation.updated_at),
                "is_pinned": conversation.is_pinned,
                "is_archived": conversation.is_archived,
                "folder_id": conversation.folder_id,
                "project_id": conversation.project_id,
                "assistant_id": conversation.assistant_id,
                "workspace_id": conversation.workspace_id,
                "ai_model": conversation.ai_model,
                "deleted_at": dt(conversation.deleted_at),
                "summary": conversation.summary,
                "summary_updated_at": dt(conversation.summary_updated_at),
                "parent_conversation_id": conversation.parent_conversation_id,
                "branched_from_message_index": conversation.branched_from_message_index,
                "tags": [{"id": tag.id, "name": tag.name, "color": tag.color} for tag in conversation.tags],
                "messages": [
                    {
                        "id": message.id,
                        "role": message.role.value,
                        "content": message.content,
                        "created_at": dt(message.created_at),
                        "sources": message.sources or [],
                        "feedback": message.feedback,
                        "is_bookmarked": message.is_bookmarked,
                    }
                    for message in conversation.messages
                ],
            }
        )

    payload = {
        "schema_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "user": {
            "id": current_user.id,
            "email": current_user.email,
            "role": current_user.role.value,
            "is_active": current_user.is_active,
            "is_email_verified": current_user.is_email_verified,
            "is_2fa_enabled": current_user.is_2fa_enabled,
            "full_name": current_user.full_name,
            "avatar_url": current_user.avatar_url,
            "created_at": dt(current_user.created_at),
        },
        "workspaces": [
            {
                "id": workspace.id,
                "name": workspace.name,
                "owner_id": workspace.owner_id,
                "default_ai_model": workspace.default_ai_model,
                "daily_ai_request_limit": workspace.daily_ai_request_limit,
                "created_at": dt(workspace.created_at),
                "membership_role": next(
                    (
                        membership.role.value
                        for membership in memberships
                        if membership.workspace_id == workspace.id
                    ),
                    "owner" if workspace.owner_id == current_user.id else None,
                ),
            }
            for workspace in sorted(
                workspace_by_id.values(), key=lambda item: (item.created_at, item.id)
            )
        ],
        "folders": [
            {
                "id": folder.id,
                "name": folder.name,
                "workspace_id": folder.workspace_id,
                "color": folder.color,
                "sort_order": folder.sort_order,
                "created_at": dt(folder.created_at),
            }
            for folder in folders
        ],
        "projects": [
            {
                "id": project.id,
                "workspace_id": project.workspace_id,
                "assistant_id": project.assistant_id,
                "name": project.name,
                "description": project.description,
                "instructions": project.instructions,
                "created_at": dt(project.created_at),
            }
            for project in projects
        ],
        "project_memories": [
            {
                "id": item.id,
                "project_id": item.project_id,
                "content": item.content,
                "created_at": dt(item.created_at),
                "updated_at": dt(item.updated_at),
            }
            for item in project_memories
        ],
        "assistants": [
            {
                "id": assistant.id,
                "name": assistant.name,
                "description": assistant.description,
                "instructions": assistant.instructions,
                "created_at": dt(assistant.created_at),
            }
            for assistant in assistants
        ],
        "saved_prompts": [
            {
                "id": prompt.id,
                "name": prompt.name,
                "content": prompt.content,
                "created_at": dt(prompt.created_at),
                "updated_at": dt(prompt.updated_at),
            }
            for prompt in saved_prompts
        ],
        "memories": [
            {
                "id": memory.id,
                "content": memory.content,
                "created_at": dt(memory.created_at),
                "updated_at": dt(memory.updated_at),
            }
            for memory in memories
        ],
        "tags": [
            {
                "id": tag.id,
                "name": tag.name,
                "color": tag.color,
                "created_at": dt(tag.created_at),
            }
            for tag in tags
        ],
        "api_keys": [
            {
                "id": key.id,
                "name": key.name,
                "key_prefix": key.key_prefix,
                "created_at": dt(key.created_at),
                "last_used_at": dt(key.last_used_at),
                "revoked_at": dt(key.revoked_at),
                "daily_request_limit": key.daily_request_limit,
                "expires_at": key.expires_at.isoformat() if key.expires_at else None,
            }
            for key in api_keys
        ],
        "files": [
            {
                "id": file.id,
                "original_filename": file.original_filename,
                "content_type": file.content_type,
                "size_bytes": file.size_bytes,
                "workspace_id": file.workspace_id,
                "project_id": file.project_id,
                "created_at": dt(file.created_at),
                "extracted_text": file.extracted_text,
            }
            for file in files
        ],
        "conversations": conversation_data,
        "privacy_note": "Secrets, passwords, TOTP seeds, API key secrets, stored file binaries, and authentication tokens are intentionally excluded.",
    }

    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    filename = f"ai-chat-account-export-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.patch("/me/analytics-consent", response_model=UserOut)
def update_analytics_consent(
    payload: AnalyticsConsentUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Persist the account owner's explicit PostHog analytics choice."""
    current_user.analytics_consent = payload.analytics_consent
    current_user.analytics_consent_updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(current_user)
    return current_user


@router.patch("/me", response_model=UserOut)
def update_profile(
    payload: ProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(current_user, field, value)
    db.commit()
    db.refresh(current_user)
    return current_user


@router.post("/me/change-password")
def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="كلمة المرور الحالية غير صحيحة"
        )
    current_user.hashed_password = hash_password(payload.new_password)
    current_user.token_version += 1
    now = datetime.now(timezone.utc)
    db.query(UserSession).filter(
        UserSession.user_id == current_user.id,
        UserSession.revoked_at.is_(None),
    ).update({UserSession.revoked_at: now}, synchronize_session=False)
    db.commit()
    log_event(db, "password_changed", f"تغيير كلمة مرور: {current_user.email}", current_user.id)
    return {"detail": "تم تغيير كلمة المرور بنجاح"}


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(
    payload: DeleteAccountRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="كلمة المرور غير صحيحة"
        )
    # Serialize account deletion with uploads before remote cleanup. Upload
    # finalization takes this same user lock before any workspace lock.
    if not lock_user_for_update(db, current_user.id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="الحساب غير موجود",
        )

    # Workspace/project cascades must not leave other members' uploads in a shared scope.
    privatize_account_workspace_attachments(db, current_user.id)

    # Persist the external cleanup instruction in the same transaction as account
    # deletion. The outbox deliberately has no user FK, so it survives the cascade.
    user_id = current_user.id
    description = f"حذف حساب: {current_user.email}"
    try:
        # A user may own objects across multiple historical storage profiles.
        # Enqueue one independently fenced cleanup per known profile; unknown
        # provenance gets its own unresolved record and is never guessed.
        profile_ids = {
            profile_id
            for (profile_id,) in (
                db.query(FileAttachment.storage_profile_id)
                .filter(FileAttachment.user_id == user_id)
                .distinct()
                .all()
            )
            if profile_id
        }
        # Include admitted provider writes that have not become attachments yet.
        profile_ids.update(
            profile_id
            for (profile_id,) in (
                db.query(UploadLease.storage_profile_id)
                .filter(UploadLease.account_user_id == user_id)
                .distinct()
                .all()
            )
            if profile_id
        )
        has_unresolved_files = (
            db.query(FileAttachment.id)
            .filter(
                FileAttachment.user_id == user_id,
                FileAttachment.storage_profile_id.is_(None),
            )
            .first()
            is not None
        )
        has_unresolved_uploads = (
            db.query(UploadLease.id)
            .filter(
                UploadLease.account_user_id == user_id,
                UploadLease.storage_profile_id.is_(None),
                UploadLease.status.in_(("receiving", "queued", "processing", "cleanup_pending")),
            )
            .first()
            is not None
        )
        for profile_id in profile_ids:
            enqueue_user_storage_cleanup(
                db, user_id, storage_profile_id=profile_id
            )
        if has_unresolved_files or has_unresolved_uploads or not profile_ids:
            enqueue_user_storage_cleanup(db, user_id)
        log_event(
            db,
            "account_deleted",
            description,
            user_id,
            commit=False,
            emit_log=False,
        )
        db.delete(current_user)  # cascade يحذف بيانات الحساب الوصفية تلقائيًا
        db.commit()
    except Exception:
        db.rollback()
        raise

    # Wake the worker only after the transaction is durable; pending work remains
    # recoverable from the outbox if the best-effort dispatch cannot be delivered.
    logger.info("[account_deleted]")
    dispatch_storage_cleanup()
