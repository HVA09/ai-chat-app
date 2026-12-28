"""Durable reader leases and monotonic per-file fencing counters."""
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class FileAttachmentReadLease(Base):
    __tablename__ = "file_attachment_read_leases"
    __table_args__ = (
        Index("ix_file_attachment_read_leases_file_expiry", "file_attachment_id", "expires_at"),
        Index("ix_file_attachment_read_leases_user_expiry", "user_id", "expires_at"),
        Index("ix_file_attachment_read_leases_file_status", "file_attachment_id", "status"),
        Index("ix_file_attachment_read_leases_user_status", "user_id", "status"),
        Index(
            "ix_file_attachment_read_leases_reader_instance_status",
            "reader_instance_id",
            "status",
        ),
        CheckConstraint(
            "status IN ('active', 'unresolved', 'released')",
            name="ck_file_attachment_read_leases_status",
        ),
        CheckConstraint("fencing_token >= 0", name="ck_file_attachment_read_leases_fencing_token"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # Intentionally no FK: lease evidence must survive attachment/account cascades.
    file_attachment_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="unresolved"
    )
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    unresolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unresolved_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_evidence: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reader_instance_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    termination_attestation_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    termination_attested_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    termination_attested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    fencing_token: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


class FileReadLeaseFenceCounter(Base):
    __tablename__ = "file_read_lease_fence_counters"
    __table_args__ = (
        CheckConstraint("generation > 0", name="ck_file_read_lease_fence_generation"),
    )

    # No FK by design: a counter must survive attachment metadata deletion.
    file_attachment_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
