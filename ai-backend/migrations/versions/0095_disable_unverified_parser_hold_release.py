"""Disable parser-hold release until trusted containment proof exists.

Revision ID: 0095_disable_unverified_parser_hold_release
Revises: 0094_durable_parser_hold_job_fk
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0095_disable_unverified_parser_hold_release"
down_revision: Union[str, None] = "0094_durable_parser_hold_job_fk"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Do not silently strand or reinterpret rows already marked released.
    # Such rows require explicit audit and repair before this guard is applied.
    released_count = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM durable_parser_holds "
            "WHERE state = 'released_verified'"
        )
    ).scalar_one()
    if released_count:
        raise RuntimeError(
            "Cannot disable unverified parser-hold release: "
            f"{released_count} row(s) already use released_verified"
        )

    op.create_check_constraint(
        "ck_durable_parser_holds_release_disabled_until_verifier",
        "durable_parser_holds",
        "state <> 'released_verified'",
    )


def downgrade() -> None:
    # Removing this guard would re-enable caller-supplied release labels as
    # sufficient database evidence. Refuse downgrade until a trusted verifier
    # contract replaces this temporary fail-closed constraint.
    raise RuntimeError(
        "Refusing downgrade: parser-hold release must remain disabled "
        "until a trusted containment verifier is implemented"
    )
