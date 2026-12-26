"""Provider streaming usage parsing and failover attribution tests."""

import asyncio

import httpx
import pytest

from app.services.ai_providers.base import AIStreamUsage, report_stream_usage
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


def test_openai_compatible_stream_parses_terminal_usage_and_requests_it(monkeypatch):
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
    usage = []

    async def collect():
        return [
            chunk
            async for chunk in provider.stream_reply("hello", on_usage=usage.append)
        ]

    assert asyncio.run(collect()) == ["hello"]
    assert captured["payload"]["stream_options"] == {"include_usage": True}
    assert usage == [AIStreamUsage(input_tokens=13, output_tokens=8)]


def test_anthropic_stream_combines_message_start_and_delta_usage(monkeypatch):
    from app.services.ai_providers import anthropic_provider

    _install_stream_client(
        monkeypatch,
        anthropic_provider,
        [
            'data: {"type":"message_start","message":{"usage":{"input_tokens":21}}}',
            'data: {"type":"content_block_delta","delta":{"text":"hello"}}',
            'data: {"type":"message_delta","usage":{"output_tokens":5}}',
        ],
    )
    provider = AnthropicProvider("test-key", "claude-test")
    usage = []

    async def collect():
        return [
            chunk
            async for chunk in provider.stream_reply("hello", on_usage=usage.append)
        ]

    assert asyncio.run(collect()) == ["hello"]
    assert usage == [
        AIStreamUsage(input_tokens=21, output_tokens=None),
        AIStreamUsage(input_tokens=None, output_tokens=5),
    ]


def test_native_gemini_stream_parses_usage_metadata(monkeypatch):
    from app.services.ai_providers import gemini_provider

    _install_stream_client(
        monkeypatch,
        gemini_provider,
        [
            'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]}}],"usageMetadata":{"promptTokenCount":17,"candidatesTokenCount":4}}'
        ],
    )
    provider = GeminiProvider("test-key", "gemini-test")
    usage = []

    async def collect():
        return [
            chunk
            async for chunk in provider.stream_reply("hello", on_usage=usage.append)
        ]

    assert asyncio.run(collect()) == ["hello"]
    assert usage == [AIStreamUsage(input_tokens=17, output_tokens=4)]


@pytest.mark.parametrize(
    "input_tokens,output_tokens",
    [(True, 3), (-1, 3), ("12", 3), (None, None)],
)
def test_stream_usage_rejects_malformed_counts(input_tokens, output_tokens):
    seen = []
    report_stream_usage(seen.append, input_tokens, output_tokens)
    assert seen == []


def test_stream_usage_preserves_valid_side_when_other_side_is_malformed():
    seen = []
    report_stream_usage(seen.append, 12, "unknown")
    assert seen == [AIStreamUsage(input_tokens=12, output_tokens=None)]


def test_stream_failover_attributes_usage_to_the_provider_that_emitted_output(monkeypatch):
    from app.config import settings
    from app.services import ai_service

    class FakeProvider:
        def __init__(self, fail=False):
            self.fail = fail

        def stream_reply(self, message, history=None, on_usage=None):
            async def generate():
                if self.fail:
                    raise httpx.ReadTimeout("primary timed out")
                if on_usage is not None:
                    on_usage(AIStreamUsage(input_tokens=6, output_tokens=2))
                yield "fallback"
            return generate()

    primary = FakeProvider(fail=True)
    primary.model = "primary-model"
    fallback = FakeProvider()
    fallback.model = "fallback-model"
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
    assert usage == [AIStreamUsage(input_tokens=6, output_tokens=2)]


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
        ],
    )
    provider = get_provider()
    usage_events = []

    async def collect():
        return [
            chunk
            async for chunk in provider.stream_reply(
                "hello",
                on_usage=usage_events.append,
            )
        ]

    assert provider.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert asyncio.run(collect()) == ["gemini"]
    assert captured["payload"]["stream_options"] == {"include_usage": True}
    assert usage_events == [AIStreamUsage(input_tokens=22, output_tokens=6)]
