"""
الواجهة الأساسية لأي مزوّد ذكاء اصطناعي — كل مزوّد (OpenAI, Anthropic, Gemini...)
يطبّق نفس الواجهة عشان routers/chat.py ما يهتم بأي مزوّد يشتغل خلفها
"""
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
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


def report_stream_usage(
    callback: Callable[[AIStreamUsage], None] | None,
    input_tokens: object = None,
    output_tokens: object = None,
) -> None:
    """Forward only non-negative integer usage values; never coerce unknown data."""
    if callback is None:
        return

    def normalize(value: object) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    usage = AIStreamUsage(
        input_tokens=normalize(input_tokens),
        output_tokens=normalize(output_tokens),
    )
    if usage.input_tokens is not None or usage.output_tokens is not None:
        callback(usage)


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
        on_usage: Callable[[AIStreamUsage], None] | None = None,
    ) -> AsyncIterator[str]:
        """Yield text chunks and forward provider-reported usage updates when available."""
        raise NotImplementedError
