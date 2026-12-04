"""Durable parser holds; deliberately disconnected from upload/runtime workers."""
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class DurableParserHold(Base):
    __tablename__ = "durable_parser_holds"
    __table_args__ = (
        UniqueConstraint("job_id", "claim_token_hash", "job_claim_generation", name="uq_durable_parser_holds_job_claim_generation"),
        UniqueConstraint("upload_lease_id", "upload_lease_generation", "hold_generation", name="uq_durable_parser_holds_lease_hold_generation"),
        UniqueConstraint("parser_invocation_id", name="uq_durable_parser_holds_parser_invocation"),
        Index("ix_durable_parser_holds_attachment_state", "file_attachment_id", "state"),
        Index("ix_durable_parser_holds_owner_state", "owner_id", "state"),
        Index("ix_durable_parser_holds_upload_lease_state", "upload_lease_id", "state"),
        CheckConstraint("state IN ('preparing', 'active', 'unresolved')", name="ck_durable_parser_holds_state_release_disabled"),
        CheckConstraint("job_claim_generation > 0", name="ck_durable_parser_holds_job_claim_generation_positive"),
        CheckConstraint("upload_lease_generation > 0", name="ck_durable_parser_holds_upload_lease_generation_positive"),
        CheckConstraint("hold_generation > 0", name="ck_durable_parser_holds_hold_generation_positive"),
        CheckConstraint("version >= 0", name="ck_durable_parser_holds_version_nonnegative"),
        CheckConstraint("source_retained = TRUE", name="ck_durable_parser_holds_source_retained_until_verified_release"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # No cascading FKs: a hold must outlive attachment/account/lease metadata.
    file_attachment_id: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False)
    object_key_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    upload_lease_id: Mapped[str] = mapped_column(String(36), nullable=False)
    upload_lease_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    hold_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    parser_invocation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    job_id: Mapped[str] = mapped_column(String(36), nullable=False)
    claim_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    job_claim_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    host_id: Mapped[str] = mapped_column(String(128), nullable=False)
    boot_id: Mapped[str] = mapped_column(String(128), nullable=False)
    cgroup_id: Mapped[str] = mapped_column(String(512), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="preparing")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_retained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
