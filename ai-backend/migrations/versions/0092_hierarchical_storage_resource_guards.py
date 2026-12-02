"""Add durable storage resource guards and parser holds.

Revision ID: 0092_resource_guards
Revises: 0091_posthog_analytics_consent
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0092_resource_guards"
down_revision: Union[str, None] = "0091_posthog_analytics_consent"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "storage_resource_guards",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "storage_profile_id",
            sa.String(length=64),
            sa.ForeignKey("storage_profiles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("identity_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("namespace_key", sa.String(length=512), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("transition_token", sa.String(length=36), nullable=True),
        sa.Column("cleanup_outbox_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("scope IN ('namespace', 'object')", name="ck_storage_resource_guards_scope"),
        sa.CheckConstraint("state IN ('active', 'deleting', 'deleted')", name="ck_storage_resource_guards_state"),
        sa.CheckConstraint("generation >= 0", name="ck_storage_resource_guards_generation"),
        sa.CheckConstraint(
            "(state = 'deleting' AND transition_token IS NOT NULL) OR "
            "(state <> 'deleting' AND transition_token IS NULL)",
            name="ck_storage_resource_guards_transition_token",
        ),
        sa.CheckConstraint(
            "(scope = 'namespace' AND object_key IS NULL) OR "
            "(scope = 'object' AND object_key IS NOT NULL)",
            name="ck_storage_resource_guards_scope_key",
        ),
    )
    op.create_index(
        "uq_storage_resource_guards_namespace_identity",
        "storage_resource_guards",
        ["storage_profile_id", "identity_version", "namespace_key"],
        unique=True,
        postgresql_where=sa.text("scope = 'namespace'"),
    )
    op.create_index(
        "uq_storage_resource_guards_object_identity",
        "storage_resource_guards",
        ["storage_profile_id", "identity_version", "namespace_key", "object_key"],
        unique=True,
        postgresql_where=sa.text("scope = 'object'"),
    )
    op.create_index(
        "ix_storage_resource_guards_namespace_state",
        "storage_resource_guards",
        ["storage_profile_id", "namespace_key", "scope", "state"],
    )

    op.create_table(
        "durable_parser_holds",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "storage_resource_guard_id",
            sa.String(length=36),
            sa.ForeignKey("storage_resource_guards.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("token", sa.String(length=36), nullable=False, unique=True),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("processing_job_id", sa.String(length=128), nullable=True),
        sa.Column("state", sa.String(length=24), nullable=False, server_default="preparing"),
        sa.Column("host_instance_id", sa.String(length=128), nullable=True),
        sa.Column("host_boot_id", sa.String(length=128), nullable=True),
        sa.Column("containment_kind", sa.String(length=64), nullable=True),
        sa.Column("containment_id", sa.String(length=256), nullable=True),
        sa.Column("release_evidence_code", sa.String(length=128), nullable=True),
        sa.Column("release_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "state IN ('preparing', 'active', 'unresolved', 'released_verified')",
            name="ck_durable_parser_holds_state",
        ),
        sa.CheckConstraint(
            "(state = 'released_verified' AND release_evidence_code IS NOT NULL "
            "AND release_verified_at IS NOT NULL) OR "
            "(state <> 'released_verified' AND release_evidence_code IS NULL "
            "AND release_verified_at IS NULL)",
            name="ck_durable_parser_holds_release_evidence",
        ),
        sa.CheckConstraint("generation > 0", name="ck_durable_parser_holds_generation"),
    )
    op.create_index(
        "ix_durable_parser_holds_guard_state",
        "durable_parser_holds",
        ["storage_resource_guard_id", "state"],
    )
    op.create_index(
        "ix_durable_parser_holds_state_created",
        "durable_parser_holds",
        ["state", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_durable_parser_holds_state_created", table_name="durable_parser_holds")
    op.drop_index("ix_durable_parser_holds_guard_state", table_name="durable_parser_holds")
    op.drop_table("durable_parser_holds")
    op.drop_index("ix_storage_resource_guards_namespace_state", table_name="storage_resource_guards")
    op.drop_index("uq_storage_resource_guards_object_identity", table_name="storage_resource_guards")
    op.drop_index("uq_storage_resource_guards_namespace_identity", table_name="storage_resource_guards")
    op.drop_table("storage_resource_guards")
