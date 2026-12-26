"""حساب تكلفة استخدام الذكاء الاصطناعي من أسعار قابلة للتهيئة.

الأسعار تُحفظ في AI_PRICING_JSON بصيغة:
{
  "provider:model": {
    "input_per_million_usd": 1.0,
    "output_per_million_usd": 3.0
  }
}

لا نضع أسعارًا افتراضية لمزوّدات خارجية حتى لا نعرض تقديرات مالية غير مؤكدة.
أي سجل سعر ناقص أو غير صالح يُعامل كسعر غير متاح، وليس كسعر مجاني.
"""
import json
import math
from typing import Any

from app.config import settings


_RATE_FIELDS = ("input_per_million_usd", "output_per_million_usd")


def _valid_rate(value: Any) -> bool:
    """Accept finite, non-negative JSON numbers; reject booleans and coercions."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return math.isfinite(normalized) and normalized >= 0


def _load_pricing() -> dict[str, dict[str, float]]:
    raw = settings.AI_PRICING_JSON
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}

    pricing: dict[str, dict[str, float]] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(value, dict):
            continue
        # Both rates must be explicitly present and valid. Missing values must
        # never silently become zero, because that would understate COGS.
        if any(field not in value or not _valid_rate(value[field]) for field in _RATE_FIELDS):
            continue
        pricing[key.strip().lower()] = {
            field: float(value[field]) for field in _RATE_FIELDS
        }
    return pricing


def get_model_pricing(provider: str | None, model: str | None) -> dict[str, float] | None:
    if not provider or not model:
        return None
    pricing = _load_pricing()
    return pricing.get(f"{provider.strip().lower()}:{model.strip().lower()}")


def estimate_aggregated_cost_usd(
    provider: str | None,
    model: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    usage_count: int,
    input_token_count: int,
    output_token_count: int,
) -> tuple[float | None, float | None, float | None]:
    """Estimate a grouped total only when every usage row has both token counts."""
    if (
        not isinstance(usage_count, int)
        or isinstance(usage_count, bool)
        or usage_count <= 0
        or input_token_count != usage_count
        or output_token_count != usage_count
    ):
        return None, None, None
    return estimate_cost_usd(provider, model, input_tokens, output_tokens)

def estimate_cost_usd(
    provider: str | None,
    model: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
) -> tuple[float | None, float | None, float | None]:
    rates = get_model_pricing(provider, model)
    if rates is None:
        return None, None, None

    # Unknown or invalid token counts cannot produce a defensible cost estimate.
    token_counts = (input_tokens, output_tokens)
    if any(
        not isinstance(count, int) or isinstance(count, bool) or count < 0
        for count in token_counts
    ):
        return None, None, None
    try:
        input_cost = (input_tokens / 1_000_000) * rates["input_per_million_usd"]
        output_cost = (output_tokens / 1_000_000) * rates["output_per_million_usd"]
        total_cost = input_cost + output_cost
    except OverflowError:
        return None, None, None
    if not all(math.isfinite(cost) for cost in (input_cost, output_cost, total_cost)):
        return None, None, None
    return input_cost, output_cost, total_cost
