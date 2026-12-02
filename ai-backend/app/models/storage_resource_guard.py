"""Durable hierarchical guards and parser execution holds for storage resources."""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class StorageResourceGuard(Base):
    """Persistent admission/deletion fence for one namespace or object identity."""

    __tablename__ = "storage_resource_guards"
    __table_args__ = (
        CheckConstraint("scope IN ('namespace', 'object')", name="ck_storage_resource_guards_scope"),
        CheckConstraint("state IN ('active', 'deleting', 'deleted')", name="ck_storage_resource_guards_state"),
        CheckConstraint("generation >= 0", name="ck_storage_resource_guards_generation"),
        CheckConstraint(
            "(state = 'deleting' AND transition_token IS NOT NULL) OR "
            "(state <> 'deleting' AND transition_token IS NULL)",
            name="ck_storage_resource_guards_transition_token",
        ),
        CheckConstraint(
            "(scope = 'namespace' AND object_key IS NULL) OR "
            "(scope = 'object' AND object_key IS NOT NULL)",
            name="ck_storage_resource_guards_scope_key",
        ),
        Index(
            "uq_storage_resource_guards_namespace_identity",
            "storage_profile_id", "identity_version", "namespace_key",
            unique=True, postgresql_where=text("scope = 'namespace'"),
        ),
        Index(
            "uq_storage_resource_guards_object_identity",
            "storage_profile_id", "identity_version", "namespace_key", "object_key",
            unique=True, postgresql_where=text("scope = 'object'"),
        ),
        Index(
            "ix_storage_resource_guards_namespace_state",
            "storage_profile_id", "namespace_key", "scope", "state",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    storage_profile_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("storage_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    identity_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    namespace_key: Mapped[str] = mapped_column(String(512), nullable=False)
    object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    transition_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    cleanup_outbox_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class DurableParserHold(Base):
    """Non-expiring source-use hold; only verified containment may release it."""

    __tablename__ = "durable_parser_holds"
    __table_args__ = (
        CheckConstraint(
            "state IN ('preparing', 'active', 'unresolved', 'released_verified')",
            name="ck_durable_parser_holds_state",
        ),
        CheckConstraint("generation > 0", name="ck_durable_parser_holds_generation"),
        CheckConstraint(
            "(state = 'released_verified' AND release_evidence_code IS NOT NULL "
            "AND release_verified_at IS NOT NULL) OR "
            "(state <> 'released_verified' AND release_evidence_code IS NULL "
            "AND release_verified_at IS NULL)",
            name="ck_durable_parser_holds_release_evidence",
        ),
        # Fail closed until a trusted verifier-issued, hold-bound proof contract
        # exists. Caller-supplied labels/timestamps are not process-containment proof.
        CheckConstraint(
            "state <> 'released_verified'",
            name="ck_durable_parser_holds_release_disabled_until_verifier",
        ),
        Index("ix_durable_parser_holds_guard_state", "storage_resource_guard_id", "state"),
        Index("ix_durable_parser_holds_processing_job_id", "processing_job_id"),
        Index("ix_durable_parser_holds_state_created", "state", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    storage_resource_guard_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("storage_resource_guards.id", ondelete="RESTRICT"), nullable=False
    )
    token: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, default=lambda: str(uuid4()))
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")
    processing_job_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("upload_processing_jobs.id", ondelete="RESTRICT"), nullable=True
    )
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="preparing", server_default="preparing")
    host_instance_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    host_boot_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    containment_kind: Mapped[str | None] = mapped_column(String(64), nullable=True)
    containment_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    release_evidence_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    release_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
