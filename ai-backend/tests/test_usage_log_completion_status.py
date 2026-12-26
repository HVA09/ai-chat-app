"""Persistence contract tests for UsageLog stream completion status."""

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.usage_log import UsageLog
from app.models.user import User


def _create_user(db_session, email: str) -> int:
    user = User(
        email=email,
        hashed_password="test-hash",
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()
    return user.id


@pytest.mark.parametrize("status", ["completed", "partial", "unknown"])
def test_usage_log_accepts_supported_completion_statuses(db_session, status):
    user_id = _create_user(db_session, f"usage-status-{status}@example.com")
    row = UsageLog(
        user_id=user_id,
        endpoint="/chat/stream",
        completion_status=status,
    )

    db_session.add(row)
    db_session.flush()

    assert row.completion_status == status


def test_usage_log_defaults_completion_status_to_unknown(db_session):
    user_id = _create_user(db_session, "usage-status-default@example.com")
    row = UsageLog(user_id=user_id, endpoint="/chat/stream")

    db_session.add(row)
    db_session.flush()

    assert row.completion_status == "unknown"


def test_usage_log_rejects_unsupported_completion_status(db_session):
    user_id = _create_user(db_session, "usage-status-invalid@example.com")
    db_session.add(
        UsageLog(
            user_id=user_id,
            endpoint="/chat/stream",
            completion_status="finished",
        )
    )

    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
