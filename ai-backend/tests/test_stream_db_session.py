"""Regression tests for releasing DB read transactions before chat streaming."""

from unittest.mock import AsyncMock

from sqlalchemy.orm import Session

from app.models.conversation import Message
from app.models.usage_log import UsageLog
from app.services.ai_providers.base import AIStreamUsage
from app.routers import chat as chat_router_module
from app.services.ai_providers.base import AIReply


def _register_and_create_conversation(client, email):
    client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPass123"},
    )
    login = client.post(
        "/auth/login",
        json={"email": email, "password": "StrongPass123"},
    )
    assert login.status_code == 200
    token = client.cookies.get("access_token")
    headers = {"Authorization": f"Bearer {token}"}

    first = client.post(
        "/chat",
        json={"message": "Original question"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    return headers, first.json()["conversation_id"]


def _track_session_rollback(monkeypatch):
    rollback = Session.rollback
    calls = []

    def tracked_rollback(session, *args, **kwargs):
        calls.append(session)
        return rollback(session, *args, **kwargs)

    monkeypatch.setattr(Session, "rollback", tracked_rollback)
    return calls


def test_regenerate_releases_read_transaction_before_ai_stream(
    client, db_session, monkeypatch
):
    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="Original answer")),
    )
    headers, conversation_id = _register_and_create_conversation(
        client, "stream-regenerate-release@example.com"
    )
    rollback_calls = _track_session_rollback(monkeypatch)

    async def fake_stream(*_args, on_provider_selected=None, on_usage=None, **_kwargs):
        assert rollback_calls, "DB transaction must be released before AI streaming starts"
        if on_provider_selected is not None:
            on_provider_selected("anthropic", "claude-test")
        if on_usage is not None:
            on_usage(AIStreamUsage(input_tokens=31, output_tokens=9))
        yield "Regenerated answer"

    monkeypatch.setattr(chat_router_module, "stream_ai_reply", fake_stream)

    response = client.post(
        f"/chat/{conversation_id}/regenerate/stream",
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert "event: done" in response.text
    messages = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.id.asc())
        .all()
    )
    assert [message.content for message in messages] == [
        "Original question",
        "Regenerated answer",
    ]
    usage = db_session.query(UsageLog).filter_by(endpoint="/chat/regenerate/stream").one()
    assert usage.provider == "anthropic"
    assert usage.model == "claude-test"
    assert usage.input_tokens == 31
    assert usage.output_tokens == 9
    assert usage.completion_status == "completed"


def test_edit_releases_read_transaction_before_ai_stream(
    client, db_session, monkeypatch
):
    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="Original answer")),
    )
    headers, conversation_id = _register_and_create_conversation(
        client, "stream-edit-release@example.com"
    )
    rollback_calls = _track_session_rollback(monkeypatch)

    async def fake_stream(*_args, on_provider_selected=None, on_usage=None, **_kwargs):
        assert rollback_calls, "DB transaction must be released before AI streaming starts"
        if on_provider_selected is not None:
            on_provider_selected("gemini", "gemini-test")
        if on_usage is not None:
            on_usage(AIStreamUsage(input_tokens=28, output_tokens=11))
        yield "Edited answer"

    monkeypatch.setattr(chat_router_module, "stream_ai_reply", fake_stream)

    response = client.post(
        f"/chat/{conversation_id}/edit/stream",
        json={"message_index": 1, "message": "Edited question"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert "event: done" in response.text
    messages = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.id.asc())
        .all()
    )
    assert [message.content for message in messages] == [
        "Edited question",
        "Edited answer",
    ]
    usage = db_session.query(UsageLog).filter_by(endpoint="/chat/edit/stream").one()
    assert usage.provider == "gemini"
    assert usage.model == "gemini-test"
    assert usage.input_tokens == 28
    assert usage.output_tokens == 11
    assert usage.completion_status == "completed"
