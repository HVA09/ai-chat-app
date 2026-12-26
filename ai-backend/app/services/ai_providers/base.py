"""
الواجهة الأساسية لأي مزوّد ذكاء اصطناعي — كل مزوّد (OpenAI, Anthropic, Gemini...)
يطبّق نفس الواجهة عشان routers/chat.py ما يهتم بأي مزوّد يشتغل خلفها
"""
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field


@dataclass
class AIReply:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    provider: str | None = None
    latency_ms: int | None = None


@dataclass(frozen=True)
class AIStreamUsage:
    """Provider-reported token usage observed during a streaming response."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    provider: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class AIStreamEvent:
    """Typed provider stream event: text delta, usage update, or terminal marker."""

    text: str | None = None
    usage: AIStreamUsage | None = None
    terminal: bool = False


class AIStreamIncompleteError(RuntimeError):
    """Raised when a provider stream ends without an explicit terminal marker."""


def normalize_stream_usage(
    input_tokens: object = None,
    output_tokens: object = None,
) -> AIStreamUsage | None:
    """Accept only non-negative integer token counts; preserve unknown values as NULL."""

    def normalize(value: object) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("Malformed token count")
        return value

    try:
        usage = AIStreamUsage(
            input_tokens=normalize(input_tokens),
            output_tokens=normalize(output_tokens),
        )
    except ValueError:
        return None
    if usage.input_tokens is None and usage.output_tokens is None:
        return None
    return usage


@dataclass
class AIToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class AIToolReply:
    text: str | None = None
    tool_calls: list[AIToolCall] = field(default_factory=list)
    input_tokens: int | None = None
    output_tokens: int | None = None


class AIProvider(ABC):
    @abstractmethod
    async def get_reply(
        self, message: str, history: list[dict[str, str]] | None = None
    ) -> AIReply:
        """يرجّع الرد كاملًا دفعة وحدة، مع عدد التوكنز لو المزوّد يوفّره"""
        raise NotImplementedError

    @abstractmethod
    def stream_reply(
        self,
        message: str,
        history: list[dict[str, str]] | None = None,
    ) -> AsyncIterator[AIStreamEvent]:
        """Yield typed text, usage, and terminal events from the provider stream."""
        raise NotImplementedError
