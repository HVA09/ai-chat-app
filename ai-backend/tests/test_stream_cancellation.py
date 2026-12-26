"""اختبارات إلغاء بث المحادثة عند انقطاع اتصال العميل."""

import asyncio

from app.config import settings
from app.models.conversation import Conversation, Message, MessageRole
from app.models.user import User
from app.models.usage_log import UsageLog
from app.services.ai_providers.base import AIStreamUsage
from app.routers import chat as chat_router_module


class DisconnectingRequest:
    def __init__(self):
        self.calls = 0

    async def is_disconnected(self):
        self.calls += 1
        return self.calls >= 2


async def fake_stream(*args, on_provider_selected=None, on_usage=None, **kwargs):
    if on_provider_selected is not None:
        on_provider_selected("anthropic", "claude-partial-model")
    if on_usage is not None:
        on_usage(AIStreamUsage(input_tokens=19, output_tokens=None))
    yield "first"
    yield "second"


def test_stream_stops_and_does_not_persist_partial_response(client, db_session, monkeypatch):
    client.post(
        "/auth/register",
        json={"email": "disconnect@example.com", "password": "StrongPass123"},
    )
    login = client.post(
        "/auth/login",
        json={"email": "disconnect@example.com", "password": "StrongPass123"},
    )
    assert login.status_code == 200

    user = db_session.query(User).filter_by(email="disconnect@example.com").one()

    monkeypatch.setattr(chat_router_module, "stream_ai_reply", fake_stream)

    async def run():
        response = await chat_router_module.chat_stream(
            payload=chat_router_module.ChatRequest(message="hello"),
            request=DisconnectingRequest(),
            current_user=user,
            db=db_session,
        )
        chunks = []
        async for item in response.body_iterator:
            chunks.append(item.decode() if isinstance(item, bytes) else item)
        return response, "".join(chunks)

    response, body = asyncio.run(run())

    assert response.media_type == "text/event-stream"
    assert "event: chunk\ndata: first" in body
    assert "event: chunk\ndata: second" not in body
    assert "event: done" not in body

    conversation = (
        db_session.query(Conversation)
        .filter(Conversation.user_id == user.id)
        .order_by(Conversation.id.desc())
        .first()
    )
    assert conversation is not None
    assistants = (
        db_session.query(Message)
        .filter(
            Message.conversation_id == conversation.id,
            Message.role == MessageRole.assistant,
        )
        .all()
    )
    assert assistants == []

    usage = (
        db_session.query(UsageLog)
        .filter(UsageLog.endpoint == "/chat/stream")
        .one()
    )
    assert usage.provider == "anthropic"
    assert usage.model == "claude-partial-model"
    assert usage.input_tokens == 19
    assert usage.output_tokens is None
    assert usage.completion_status == "partial"


class ConnectedRequest:
    headers = {}

    async def is_disconnected(self):
        return False


def _create_stream_user(client, db_session, email):
    client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPass123"},
    )
    login = client.post(
        "/auth/login",
        json={"email": email, "password": "StrongPass123"},
    )
    assert login.status_code == 200
    return db_session.query(User).filter_by(email=email).one()


def _run_stream(user, db_session, request):
    async def run():
        response = await chat_router_module.chat_stream(
            payload=chat_router_module.ChatRequest(message="hello"),
            request=request,
            current_user=user,
            db=db_session,
        )
        chunks = []
        async for item in response.body_iterator:
            chunks.append(item.decode() if isinstance(item, bytes) else item)
        return response, "".join(chunks)

    return asyncio.run(run())


def test_stream_timeout_persists_unknown_usage_without_assistant_message(
    client, db_session, monkeypatch
):
    user = _create_stream_user(client, db_session, "stream-timeout@example.com")
    monkeypatch.setattr(settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 0.01)

    async def slow_stream(*args, on_provider_selected=None, **kwargs):
        if on_provider_selected is not None:
            on_provider_selected("openai", "gpt-test")
        yield "first"
        await asyncio.sleep(0.1)
        yield "late"

    monkeypatch.setattr(chat_router_module, "stream_ai_reply", slow_stream)
    response, body = _run_stream(user, db_session, ConnectedRequest())

    assert response.media_type == "text/event-stream"
    assert "event: chunk\ndata: first" in body
    assert "event: error" in body
    usage = db_session.query(UsageLog).filter_by(endpoint="/chat/stream").one()
    assert usage.provider == "openai"
    assert usage.model == "gpt-test"
    assert usage.input_tokens is None
    assert usage.output_tokens is None
    assert usage.completion_status == "unknown"
    assistants = (
        db_session.query(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .filter(
            Conversation.user_id == user.id,
            Message.role == MessageRole.assistant,
        )
        .all()
    )
    assert assistants == []


def test_stream_provider_error_persists_actual_partial_usage_without_assistant(
    client, db_session, monkeypatch
):
    user = _create_stream_user(client, db_session, "stream-provider-error@example.com")

    async def broken_stream(*args, on_provider_selected=None, on_usage=None, **kwargs):
        if on_provider_selected is not None:
            on_provider_selected("anthropic", "claude-test")
        if on_usage is not None:
            on_usage(AIStreamUsage(input_tokens=14, output_tokens=None))
        yield "partial"
        raise RuntimeError("provider stream interrupted")

    monkeypatch.setattr(chat_router_module, "stream_ai_reply", broken_stream)
    response, body = _run_stream(user, db_session, ConnectedRequest())

    assert response.media_type == "text/event-stream"
    assert "event: error" in body
    usage = db_session.query(UsageLog).filter_by(endpoint="/chat/stream").one()
    assert usage.provider == "anthropic"
    assert usage.model == "claude-test"
    assert usage.input_tokens == 14
    assert usage.output_tokens is None
    assert usage.completion_status == "partial"
    assistants = (
        db_session.query(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .filter(
            Conversation.user_id == user.id,
            Message.role == MessageRole.assistant,
        )
        .all()
    )
    assert assistants == []


def test_pre_output_fallback_preserves_partial_primary_and_completed_fallback_usage(
    client, db_session, monkeypatch
):
    user = _create_stream_user(client, db_session, "stream-fallback-usage@example.com")

    async def fallback_stream(*args, on_provider_selected=None, on_usage=None, **kwargs):
        if on_provider_selected is not None:
            on_provider_selected("openai", "gpt-primary")
        if on_usage is not None:
            on_usage(AIStreamUsage(input_tokens=4, output_tokens=None))
        if on_provider_selected is not None:
            on_provider_selected("anthropic", "claude-fallback")
        if on_usage is not None:
            on_usage(AIStreamUsage(input_tokens=7, output_tokens=3))
        yield "fallback response"

    monkeypatch.setattr(chat_router_module, "stream_ai_reply", fallback_stream)
    response, body = _run_stream(user, db_session, ConnectedRequest())

    assert response.media_type == "text/event-stream"
    assert "event: done" in body
    usage_rows = (
        db_session.query(UsageLog)
        .filter(UsageLog.endpoint == "/chat/stream")
        .order_by(UsageLog.id.asc())
        .all()
    )
    assert len(usage_rows) == 2
    primary, fallback = usage_rows
    assert primary.provider == "openai"
    assert primary.model == "gpt-primary"
    assert primary.input_tokens == 4
    assert primary.output_tokens is None
    assert primary.completion_status == "partial"
    assert fallback.provider == "anthropic"
    assert fallback.model == "claude-fallback"
    assert fallback.input_tokens == 7
    assert fallback.output_tokens == 3
    assert fallback.completion_status == "completed"
