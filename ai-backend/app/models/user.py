"""
نموذج المستخدم (User)
"""
import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base


class UserRole(str, enum.Enum):
    user = "user"
    admin = "admin"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole), default=UserRole.user, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_email_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    failed_login_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    totp_secret: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_2fa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    analytics_consent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    analytics_consent_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    owned_workspaces = relationship(
        "Workspace", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    workspace_memberships = relationship(
        "WorkspaceMember", back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    assistants = relationship(
        "Assistant", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    assistant_workspace_shares = relationship(
        "AssistantWorkspaceShare", back_populates="shared_by", passive_deletes=True
    )
    conversation_tags = relationship(
        "ConversationTag", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    memories = relationship(
        "UserMemory", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    project_memories = relationship(
        "ProjectMemory", back_populates="created_by", passive_deletes=True
    )
    api_keys = relationship(
        "APIKey", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    conversation_folders = relationship(
        "ConversationFolder", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    owned_projects = relationship(
        "WorkspaceProject", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    saved_prompts = relationship(
        "SavedPrompt", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    scheduled_tasks = relationship(
        "ScheduledTask", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    sessions = relationship(
        "UserSession", back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    conversations = relationship(
        "Conversation", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )
    conversation_comments = relationship(
        "ConversationComment", back_populates="author", cascade="all, delete-orphan", passive_deletes=True
    )
    usage_logs = relationship(
        "UsageLog", back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
