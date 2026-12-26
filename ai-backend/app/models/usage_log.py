"""
تتبع استخدام الـ AI لكل مستخدم — يُستخدم للحد اليومي (Authorization)
ولاستعلامات SQL/التقارير لاحقًا.
"""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base


class UsageLog(Base):
    __tablename__ = "usage_logs"
    __table_args__ = (
        CheckConstraint(
            "completion_status IN ('completed', 'partial', 'unknown')",
            name="ck_usage_logs_completion_status",
        ),
        # يخدم enforce_daily_ai_limit — يشتغل على كل طلب /chat، أهم استعلام بالنظام أداءً
        Index("ix_usage_logs_user_id_created_at", "user_id", "created_at"),
        Index("ix_usage_logs_workspace_id_created_at", "workspace_id", "created_at"),
        Index("ix_usage_logs_api_key_id_created_at", "api_key_id", "created_at"),
        Index("ix_usage_logs_model_created_at", "model", "created_at"),
        Index("ix_usage_logs_provider_created_at", "provider", "created_at"),
        Index("ix_usage_logs_provider_latency_created_at", "provider", "latency_ms", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[int | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True, index=True
    )
    api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True, index=True
    )
    endpoint: Mapped[str] = mapped_column(String(100), nullable=False)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="usage_logs")
    api_key = relationship("APIKey", back_populates="usage_logs")
