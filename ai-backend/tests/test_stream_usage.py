"""Typed provider streaming event and usage attribution tests."""

import asyncio

import httpx
import pytest

from app.services.ai_providers.base import (
    AIStreamEvent,
    AIStreamIncompleteError,
    AIStreamUsage,
    normalize_stream_usage,
)
from app.services.ai_providers.anthropic_provider import AnthropicProvider
from app.services.ai_providers.gemini_provider import GeminiProvider
from app.services.ai_providers.openai_provider import OpenAICompatibleProvider


def _install_stream_client(monkeypatch, provider_module, lines):
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for line in lines:
                yield line

    class FakeContext:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["timeout"] = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url, *args, **kwargs):
            captured["method"] = method
            captured["url"] = url
            captured["payload"] = kwargs.get("json")
            return FakeContext()

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", FakeClient)
    return captured


def test_openai_compatible_stream_emits_usage_and_terminal_events(monkeypatch):
    from app.services.ai_providers import openai_provider

    captured = _install_stream_client(
        monkeypatch,
        openai_provider,
        [
            'data: {"choices":[{"delta":{"content":"hello"}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":13,"completion_tokens":8}}',
            "data: [DONE]",
        ],
    )
    provider = OpenAICompatibleProvider("test-key", "https://example.test/v1", "test-model")

    async def collect():
        return [event async for event in provider.stream_reply("hello")]

    events = asyncio.run(collect())
    assert [event.text for event in events if event.text] == ["hello"]
    assert AIStreamEvent(usage=AIStreamUsage(13, 8)) in events
    assert AIStreamEvent(terminal=True) in events
    assert captured["payload"]["stream_options"] == {"include_usage": True}


def test_anthropic_stream_emits_input_output_usage_and_terminal_events(monkeypatch):
    from app.services.ai_providers import anthropic_provider

    _install_stream_client(
        monkeypatch,
        anthropic_provider,
        [
            'data: {"type":"message_start","message":{"usage":{"input_tokens":21}}}',
            'data: {"type":"content_block_delta","delta":{"text":"hello"}}',
            'data: {"type":"message_delta","usage":{"output_tokens":5}}',
            'data: {"type":"message_stop"}',
        ],
    )
    provider = AnthropicProvider("test-key", "claude-test")

    async def collect():
        return [event async for event in provider.stream_reply("hello")]

    events = asyncio.run(collect())
    assert [event.text for event in events if event.text] == ["hello"]
    assert AIStreamEvent(usage=AIStreamUsage(21, None)) in events
    assert AIStreamEvent(usage=AIStreamUsage(None, 5)) in events
    assert AIStreamEvent(terminal=True) in events


def test_native_gemini_stream_emits_usage_and_terminal_events(monkeypatch):
    from app.services.ai_providers import gemini_provider

    _install_stream_client(
        monkeypatch,
        gemini_provider,
        [
            'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":17,"candidatesTokenCount":4}}'
        ],
    )
    provider = GeminiProvider("test-key", "gemini-test")

    async def collect():
        return [event async for event in provider.stream_reply("hello")]

    events = asyncio.run(collect())
    assert [event.text for event in events if event.text] == ["hello"]
    assert AIStreamEvent(usage=AIStreamUsage(17, 4)) in events
    assert AIStreamEvent(terminal=True) in events


@pytest.mark.parametrize(
    "input_tokens,output_tokens",
    [(True, 3), (-1, 3), ("12", 3), (None, None)],
)
def test_stream_usage_rejects_malformed_counts(input_tokens, output_tokens):
    assert normalize_stream_usage(input_tokens, output_tokens) is None


def test_stream_usage_preserves_valid_side_when_other_side_is_malformed():
    assert normalize_stream_usage(12, "unknown") == AIStreamUsage(
        input_tokens=12, output_tokens=None
    )


def test_stream_failover_attributes_usage_to_the_provider_that_completed_output(monkeypatch):
    from app.config import settings
    from app.services import ai_service

    class FakeProvider:
        def __init__(self, fail=False, model="model"):
            self.fail = fail
            self.model = model

        def stream_reply(self, message, history=None):
            async def generate():
                if self.fail:
                    yield AIStreamEvent(
                        usage=AIStreamUsage(input_tokens=2, output_tokens=None)
                    )
                    raise httpx.ReadTimeout("primary timed out")
                yield AIStreamEvent(usage=AIStreamUsage(input_tokens=6, output_tokens=2))
                yield AIStreamEvent(text="fallback")
                yield AIStreamEvent(terminal=True)
            return generate()

    primary = FakeProvider(fail=True, model="primary-model")
    fallback = FakeProvider(model="fallback-model")
    monkeypatch.setattr(ai_service, "get_provider", lambda model=None: primary)
    monkeypatch.setattr(ai_service, "_get_fallback_provider", lambda model=None: fallback)
    monkeypatch.setattr(ai_service, "capture_ai_generation", lambda *args, **kwargs: None)
    monkeypatch.setattr(settings, "AI_PROVIDER", "primary")
    monkeypatch.setattr(settings, "AI_FALLBACK_PROVIDER", "fallback")
    monkeypatch.setattr(settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 10.0)

    selected = []
    usage = []

    async def collect():
        return [
            chunk
            async for chunk in ai_service.stream_ai_reply(
                "hello",
                on_provider_selected=lambda provider_name, model_name: selected.append(
                    (provider_name, model_name)
                ),
                on_usage=usage.append,
            )
        ]

    assert asyncio.run(collect()) == ["fallback"]
    assert selected == [("primary", "primary-model"), ("fallback", "fallback-model")]
    assert usage == [
        AIStreamUsage(
            input_tokens=2,
            output_tokens=None,
            provider="primary",
            model="primary-model",
        ),
        AIStreamUsage(
            input_tokens=6,
            output_tokens=2,
            provider="fallback",
            model="fallback-model",
        ),
    ]


def test_gemini_openai_compatible_endpoint_uses_terminal_usage_parser(monkeypatch):
    from app.config import settings
    from app.services.ai_providers.factory import get_provider
    from app.services.ai_providers import openai_provider

    monkeypatch.setattr(settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(
        settings,
        "AI_API_BASE_URL",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    monkeypatch.setattr(settings, "AI_MODEL", "gemini-2.5-flash")
    captured = _install_stream_client(
        monkeypatch,
        openai_provider,
        [
            'data: {"choices":[{"delta":{"content":"gemini"}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":22,"completion_tokens":6}}',
            "data: [DONE]",
        ],
    )
    provider = get_provider()

    async def collect():
        return [event async for event in provider.stream_reply("hello")]

    events = asyncio.run(collect())
    assert provider.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert [event.text for event in events if event.text] == ["gemini"]
    assert AIStreamEvent(usage=AIStreamUsage(22, 6)) in events
    assert AIStreamEvent(terminal=True) in events
    assert captured["payload"]["stream_options"] == {"include_usage": True}


def test_stream_without_terminal_marker_is_not_treated_as_completed(monkeypatch):
    from app.config import settings
    from app.services import ai_service

    class TruncatedProvider:
        model = "test-model"

        def stream_reply(self, message, history=None):
            async def generate():
                yield AIStreamEvent(text="partial")
            return generate()

    provider = TruncatedProvider()
    monkeypatch.setattr(ai_service, "get_provider", lambda model=None: provider)
    monkeypatch.setattr(ai_service, "_get_fallback_provider", lambda model=None: None)
    monkeypatch.setattr(ai_service, "capture_ai_generation_error", lambda *args, **kwargs: None)
    monkeypatch.setattr(settings, "AI_PROVIDER", "test")
    monkeypatch.setattr(settings, "AI_FALLBACK_PROVIDER", "")
    monkeypatch.setattr(settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 5.0)

    async def collect():
        return [
            chunk
            async for chunk in ai_service.stream_ai_reply("hello")
        ]

    with pytest.raises(AIStreamIncompleteError):
        asyncio.run(collect())


def test_openai_stream_without_usage_keeps_terminal_state_but_no_token_counts(monkeypatch):
    from app.services.ai_providers import openai_provider

    _install_stream_client(
        monkeypatch,
        openai_provider,
        [
            'data: {"choices":[{"delta":{"content":"hello"}}]}',
            "data: [DONE]",
        ],
    )
    provider = OpenAICompatibleProvider("test-key", "https://example.test/v1", "test-model")

    async def collect():
        return [event async for event in provider.stream_reply("hello")]

    events = asyncio.run(collect())
    assert [event.text for event in events if event.text] == ["hello"]
    assert all(event.usage is None for event in events)
    assert AIStreamEvent(terminal=True) in events
