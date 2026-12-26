"""اختبارات التحويل الاحتياطي بين مزوّدي الذكاء الاصطناعي."""
import asyncio

import httpx
import pytest

from app.config import settings as app_settings
from app.services import ai_service
from app.services.ai_providers.base import AIReply, AIStreamEvent


class FakeProvider:
    def __init__(self, reply=None, error=None, chunks=None):
        self.reply = reply
        self.error = error
        self.chunks = chunks or []

    async def get_reply(self, message, history=None):
        if self.error:
            raise self.error
        return self.reply

    async def stream_reply(self, message, history=None):
        if self.error:
            raise self.error
        for chunk in self.chunks:
            yield AIStreamEvent(text=chunk)
        yield AIStreamEvent(terminal=True)


def _http_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError("provider error", request=request, response=response)


def test_get_ai_reply_uses_fallback_on_rate_limit(monkeypatch):
    calls = []

    primary = FakeProvider(error=_http_error(429))
    fallback = FakeProvider(reply=AIReply(text="fallback", input_tokens=1, output_tokens=2))

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        calls.append((model, provider_name))
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_API_KEY", "primary")
    monkeypatch.setattr(app_settings, "AI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_MODEL", "claude-test")
    monkeypatch.setattr(app_settings, "AI_ALLOWED_MODELS", ["gemini-2.5-flash"])

    result = asyncio.run(ai_service.get_ai_reply("hello"))

    assert result.text == "fallback"
    assert calls == [(None, None), ("claude-test", "anthropic")]


def test_get_ai_reply_does_not_failover_on_auth_error(monkeypatch):
    primary = FakeProvider(error=_http_error(401))
    fallback = FakeProvider(reply=AIReply(text="fallback"))

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_API_KEY", "primary")
    monkeypatch.setattr(app_settings, "AI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")

    with pytest.raises(Exception) as exc:
        asyncio.run(ai_service.get_ai_reply("hello"))

    assert getattr(exc.value, "status_code", None) == 502


def test_stream_ai_reply_fails_over_before_first_chunk(monkeypatch):
    primary = FakeProvider(error=_http_error(503))
    fallback = FakeProvider(chunks=["A", "B"])

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_API_KEY", "primary")
    monkeypatch.setattr(app_settings, "AI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_MODEL", "claude-test")
    monkeypatch.setattr(app_settings, "AI_ALLOWED_MODELS", ["gemini-2.5-flash"])

    async def collect():
        return [chunk async for chunk in ai_service.stream_ai_reply("hello")]

    chunks = asyncio.run(collect())

    assert chunks == ["A", "B"]


def test_stream_ai_reply_does_not_switch_after_partial_output(monkeypatch):
    primary = FakeProvider(chunks=["A"])
    fallback = FakeProvider(chunks=["B"])

    async def broken_stream(message, history=None):
        yield AIStreamEvent(text="A")
        raise _http_error(503)

    primary.stream_reply = broken_stream

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")

    async def collect():
        chunks = []
        try:
            async for chunk in ai_service.stream_ai_reply("hello"):
                chunks.append(chunk)
        except httpx.HTTPStatusError:
            pass
        return chunks

    chunks = asyncio.run(collect())

    assert chunks == ["A"]


def test_get_ai_reply_logs_failover_diagnostics(monkeypatch):
    primary = FakeProvider(error=_http_error(429))
    fallback = FakeProvider(reply=AIReply(text="fallback"))

    records = []

    def fake_warning(message, *args):
        records.append(("warning", message, args))

    def fake_info(message, *args):
        records.append(("info", message, args))

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(ai_service.logger, "warning", fake_warning)
    monkeypatch.setattr(ai_service.logger, "info", fake_info)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_API_KEY", "primary")
    monkeypatch.setattr(app_settings, "AI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_MODEL", "claude-test")
    monkeypatch.setattr(app_settings, "AI_ALLOWED_MODELS", ["gemini-2.5-flash"])

    result = asyncio.run(ai_service.get_ai_reply("hello"))

    assert result.text == "fallback"
    rendered = " ".join(
        [message % args if args else message for _, message, args in records]
    )
    assert "AI primary provider failed" in rendered
    assert "AI failover starting" in rendered
    assert "AI fallback provider succeeded" in rendered
    assert "provider=gemini" in rendered
    assert "fallback_provider=anthropic" in rendered
    assert "primary" in rendered


def test_get_ai_reply_logs_non_retryable_failure_without_fallback(monkeypatch):
    primary = FakeProvider(error=_http_error(401))
    records = []

    def fake_warning(message, *args):
        records.append((message, args))

    monkeypatch.setattr(ai_service, "get_provider", lambda model=None, **kwargs: primary)
    monkeypatch.setattr(ai_service.logger, "warning", fake_warning)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_API_KEY", "secret-not-logged")
    monkeypatch.setattr(app_settings, "AI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "another-secret")

    with pytest.raises(Exception) as exc:
        asyncio.run(ai_service.get_ai_reply("hello"))

    assert getattr(exc.value, "status_code", None) == 502
    rendered = " ".join(
        [message % args if args else message for message, args in records]
    )
    assert "status_code=401" in rendered
    assert "secret-not-logged" not in rendered
    assert "another-secret" not in rendered


def test_stream_ai_reply_logs_failover_diagnostics(monkeypatch):
    primary = FakeProvider(error=_http_error(503))
    fallback = FakeProvider(chunks=["A", "B"])
    records = []

    def fake_warning(message, *args):
        records.append(("warning", message, args))

    def fake_info(message, *args):
        records.append(("info", message, args))

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(ai_service.logger, "warning", fake_warning)
    monkeypatch.setattr(ai_service.logger, "info", fake_info)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_MODEL", "claude-test")

    async def collect():
        return [chunk async for chunk in ai_service.stream_ai_reply("hello")]

    assert asyncio.run(collect()) == ["A", "B"]
    rendered = " ".join(
        [message % args if args else message for _, message, args in records]
    )
    assert "AI streaming primary provider failed" in rendered
    assert "AI streaming failover starting" in rendered
    assert "AI streaming fallback provider succeeded" in rendered


def test_stream_ai_reply_times_out_primary_first_chunk_and_uses_fallback(monkeypatch):
    primary = FakeProvider()
    fallback = FakeProvider()

    async def delayed_primary_stream(message, history=None):
        await asyncio.sleep(0.25)
        yield AIStreamEvent(text="primary")
        yield AIStreamEvent(terminal=True)

    async def delayed_fallback_stream(message, history=None):
        await asyncio.sleep(0.05)
        yield AIStreamEvent(text="fallback")
        yield AIStreamEvent(terminal=True)

    primary.stream_reply = delayed_primary_stream
    fallback.stream_reply = delayed_fallback_stream

    def fake_get_provider(model=None, provider_name=None, api_key=None, base_url=None, **kwargs):
        return fallback if provider_name == "anthropic" else primary

    monkeypatch.setattr(ai_service, "get_provider", fake_get_provider)
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_API_KEY", "primary")
    monkeypatch.setattr(app_settings, "AI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "fallback")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_MODEL", "claude-test")
    monkeypatch.setattr(app_settings, "AI_ALLOWED_MODELS", ["gemini-2.5-flash"])
    monkeypatch.setattr(app_settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 0.4)

    async def collect():
        return [chunk async for chunk in ai_service.stream_ai_reply("hello")]

    assert asyncio.run(collect()) == ["fallback"]


def test_stream_ai_reply_bounds_primary_first_chunk_when_no_fallback(monkeypatch):
    primary = FakeProvider()

    async def delayed_primary_stream(message, history=None):
        await asyncio.sleep(0.4)
        yield AIStreamEvent(text="too late")
        yield AIStreamEvent(terminal=True)

    primary.stream_reply = delayed_primary_stream

    monkeypatch.setattr(
        ai_service,
        "get_provider",
        lambda model=None, **kwargs: primary,
    )
    monkeypatch.setattr(app_settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_PROVIDER", "")
    monkeypatch.setattr(app_settings, "AI_FALLBACK_API_KEY", "")
    monkeypatch.setattr(app_settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 0.2)

    async def collect():
        return [chunk async for chunk in ai_service.stream_ai_reply("hello")]

    with pytest.raises(TimeoutError):
        asyncio.run(collect())
