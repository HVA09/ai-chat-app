"""Unit tests for fail-closed AI pricing and cost estimation."""
import pytest

from app.config import settings
from app.services.ai_cost import _load_pricing, estimate_cost_usd, get_model_pricing


@pytest.fixture
def pricing(monkeypatch):
    monkeypatch.setattr(
        settings,
        "AI_PRICING_JSON",
        '{"test:model":{"input_per_million_usd":1,"output_per_million_usd":3}}',
    )


def test_loads_complete_finite_non_negative_rates(pricing):
    assert get_model_pricing("TEST", "MODEL") == {
        "input_per_million_usd": 1.0,
        "output_per_million_usd": 3.0,
    }


@pytest.mark.parametrize(
    "entry",
    [
        {"input_per_million_usd": 1},
        {"output_per_million_usd": 3},
        {"input_per_million_usd": None, "output_per_million_usd": 3},
        {"input_per_million_usd": -1, "output_per_million_usd": 3},
        {"input_per_million_usd": 1, "output_per_million_usd": -3},
        {"input_per_million_usd": float("nan"), "output_per_million_usd": 3},
        {"input_per_million_usd": float("inf"), "output_per_million_usd": 3},
        {"input_per_million_usd": True, "output_per_million_usd": 3},
        {"input_per_million_usd": "1", "output_per_million_usd": 3},
        {"input_per_million_usd": 10**1000, "output_per_million_usd": 3},
    ],
)
def test_rejects_incomplete_or_invalid_rate_entries(monkeypatch, entry):
    import json

    monkeypatch.setattr(settings, "AI_PRICING_JSON", json.dumps({"test:model": entry}))
    assert _load_pricing() == {}
    assert get_model_pricing("test", "model") is None


def test_unknown_model_returns_unknown_cost(monkeypatch):
    monkeypatch.setattr(settings, "AI_PRICING_JSON", "{}")
    assert estimate_cost_usd("test", "unknown", 100, 200) == (None, None, None)


@pytest.mark.parametrize("tokens", [-1, None, 1.5, True])
def test_invalid_or_unknown_token_counts_return_unknown_cost(pricing, tokens):
    assert estimate_cost_usd("test", "model", tokens, 10) == (None, None, None)


def test_calculates_cost_for_valid_rates_and_token_counts(pricing):
    assert estimate_cost_usd("test", "model", 100_000, 100_000) == pytest.approx(
        (0.1, 0.3, 0.4)
    )


def test_zero_rates_are_valid_only_when_explicit(monkeypatch):
    monkeypatch.setattr(
        settings,
        "AI_PRICING_JSON",
        '{"test:model":{"input_per_million_usd":0,"output_per_million_usd":0}}',
    )
    assert estimate_cost_usd("test", "model", 0, 0) == (0.0, 0.0, 0.0)


@pytest.mark.parametrize(
    "usage_count,input_count,output_count",
    [
        (2, 1, 2),
        (2, 2, 1),
        (2, 0, 0),
        (0, 0, 0),
    ],
)
def test_aggregated_cost_rejects_missing_token_counts(
    pricing, usage_count, input_count, output_count
):
    from app.services.ai_cost import estimate_aggregated_cost_usd

    assert estimate_aggregated_cost_usd(
        "test", "model", 100, 200,
        usage_count, input_count, output_count,
    ) == (None, None, None)


def test_aggregated_cost_accepts_complete_usage_group(pricing):
    from app.services.ai_cost import estimate_aggregated_cost_usd

    assert estimate_aggregated_cost_usd(
        "test", "model", 100_000, 100_000, 2, 2, 2
    ) == pytest.approx((0.1, 0.3, 0.4))
