from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from app.core.openai.models import ResponseUsage, ResponseUsageDetails
from app.core.usage import pricing as pricing_module
from app.core.usage.pricing import (
    DEFAULT_MODEL_ALIASES,
    DEFAULT_PRICING_MODELS,
    ModelPrice,
    UsageTokens,
    calculate_cost_from_usage,
    get_pricing_for_model,
    resolve_model_alias,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("model", "tier", "usage", "expected"),
    [
        ("gpt-6-sol", None, UsageTokens(100_000, 1_000), 0.21),
        ("gpt-6-sol", None, UsageTokens(100_000, 1_000, cached_input_tokens=50_000), 0.12),
        ("gpt-6-sol", None, UsageTokens(100_000, 1_000, cache_write_tokens=40_000), 0.23),
        ("gpt-6-sol", None, UsageTokens(300_000, 1_000), 1.215),
        ("gpt-6-sol", "priority", UsageTokens(100_000, 1_000), 0.42),
        ("gpt-6-sol", "flex", UsageTokens(100_000, 1_000), 0.105),
        ("gpt-6.1-sol", "default", UsageTokens(100_000, 1_000), 0.21),
        ("gpt-6.1-sol", None, UsageTokens(100_000, 1_000, cached_input_tokens=50_000), 0.115),
        ("gpt-6.1-sol", None, UsageTokens(100_000, 1_000, cache_write_tokens=40_000), 0.23),
        ("gpt-6.1-sol", None, UsageTokens(272_000, 1_000, cached_input_tokens=272_000), 0.0372),
        ("gpt-6.1-sol", None, UsageTokens(272_001, 1_000, cached_input_tokens=272_001), 0.0694002),
        ("gpt-6.1-sol", "priority", UsageTokens(272_000, 1_000, cached_input_tokens=272_000), 0.0744),
        ("gpt-6.1-sol", "priority", UsageTokens(272_001, 1_000, cached_input_tokens=272_001), 0.1388004),
        ("gpt-6.1-sol", "fast", UsageTokens(272_001, 1_000, cached_input_tokens=272_001), 0.1388004),
        ("gpt-6.1-sol", "flex", UsageTokens(272_000, 1_000, cached_input_tokens=272_000), 0.0186),
        ("gpt-6.1-sol", "flex", UsageTokens(272_001, 1_000, cached_input_tokens=272_001), 0.0347001),
        (
            "gpt-6.1-sol",
            None,
            UsageTokens(300_000, 1_000, cached_input_tokens=100_000, cache_write_tokens=40_000),
            0.875,
        ),
    ],
)
def test_sol_pricing(model: str, tier: str | None, usage: UsageTokens, expected: float) -> None:
    resolved = get_pricing_for_model(model)
    assert resolved is not None
    assert calculate_cost_from_usage(usage, resolved[1], service_tier=tier) == pytest.approx(expected)


def test_sol_pricing_aliases_do_not_overlap() -> None:
    for alias, canonical, cached_rate in (
        ("gpt-6-sol-2026-09-22", "gpt-6-sol", 0.2),
        ("gpt-6.1-sol-2026-09-29", "gpt-6.1-sol", 0.1),
        ("gpt-6.2-sol-2026-11-18", "gpt-6.2-sol", 0.1),
        ("gpt-6.2-astra-2026-11-18", "gpt-6.2-astra", 0.4),
    ):
        resolved = get_pricing_for_model(alias)
        assert resolved is not None
        assert resolved[0] == canonical
        assert resolved[1].cached_input_per_1m == cached_rate
    for unknown in ("gpt-6-unknown", "gpt-6.1-unknown", "gpt-6.2-unknown", "gpt-6.3-sol"):
        assert get_pricing_for_model(unknown) is None


@pytest.mark.parametrize(("model", "factor"), [("gpt-6.2-sol", 1), ("gpt-6.2-astra", 4)])
@pytest.mark.parametrize(
    ("tier", "usage", "sol_cost"),
    [
        ("default", UsageTokens(100_000, 1_000), 0.21),
        (None, UsageTokens(100_000, 1_000, cached_input_tokens=50_000, cache_write_tokens=40_000), 0.135),
        (None, UsageTokens(272_000, 1_000, cached_input_tokens=272_000), 0.0372),
        (None, UsageTokens(272_001, 1_000, cached_input_tokens=272_001), 0.0694002),
        ("priority", UsageTokens(100_000, 1_000), 0.42),
        ("fast", UsageTokens(300_000, 1_000), 2.43),
        ("priority", UsageTokens(300_000, 1_000, cached_input_tokens=100_000, cache_write_tokens=40_000), 1.75),
        ("flex", UsageTokens(100_000, 1_000), 0.21),
    ],
)
def test_gpt62_pricing(model: str, factor: int, tier: str | None, usage: UsageTokens, sol_cost: float) -> None:
    price = DEFAULT_PRICING_MODELS[model]
    assert price.flex_input_per_1m is None
    assert calculate_cost_from_usage(usage, price, service_tier=tier) == pytest.approx(sol_cost * factor)


@pytest.mark.parametrize(("model", "factor"), [("gpt-6.2-sol", 1), ("gpt-6.2-astra", 4)])
@pytest.mark.parametrize(
    ("now", "multiplier"),
    [(datetime(2027, 3, 1, 7, 59, 59, tzinfo=UTC), 3), (datetime(2027, 3, 1, 8, tzinfo=UTC), 6)],
)
def test_gpt62_ultrafast_promotion(model: str, factor: int, now: datetime, multiplier: int) -> None:
    price = DEFAULT_PRICING_MODELS[model]
    with patch.object(pricing_module, "datetime") as clock:
        clock.now.return_value = now
        for usage, standard in (
            (UsageTokens(100_000, 1_000), 0.21),
            (UsageTokens(300_000, 1_000, cached_input_tokens=100_000, cache_write_tokens=40_000), 0.875),
        ):
            assert calculate_cost_from_usage(usage, price, service_tier="ultrafast") == pytest.approx(
                standard * factor * multiplier
            )
            assert calculate_cost_from_usage(usage, price, service_tier="default") == pytest.approx(standard * factor)


def test_resolve_model_alias_longest_match():
    aliases = {
        "gpt-5*": "gpt-5",
        "gpt-5.1-codex*": "gpt-5.1-codex",
        "gpt-5.1-codex-max*": "gpt-5.1-codex-max",
    }
    assert resolve_model_alias("gpt-5.1-codex-max-2025", aliases) == "gpt-5.1-codex-max"


def test_get_pricing_for_model_alias():
    result = get_pricing_for_model("gpt-5.1-codex-mini-2025", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.1-codex-mini"
    assert price.output_per_1m == 2.0


def test_get_pricing_for_model_gpt_5_3_alias():
    result = get_pricing_for_model("gpt-5.3-codex-2026", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.3-codex"


def test_get_pricing_for_model_gpt_5_3_chat_alias():
    result = get_pricing_for_model("gpt-5.3-chat-latest", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.3-chat-latest"


def test_get_pricing_for_model_gpt_5_3_plain_alias():
    result = get_pricing_for_model("gpt-5.3-2026-01-01", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.3"


def test_get_pricing_for_model_gpt_5_4_alias():
    result = get_pricing_for_model("gpt-5.4-2026", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.4"


def test_get_pricing_for_model_gpt_5_5_alias():
    result = get_pricing_for_model("gpt-5.5-2026-05-01", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.5"
    assert price.input_per_1m == 5.0
    assert price.cached_input_per_1m == 0.5
    assert price.output_per_1m == 30.0


@pytest.mark.parametrize(
    ("model", "canonical", "input_rate", "cached_rate", "output_rate"),
    [
        ("gpt-5.6", "gpt-5.6-sol", 5.0, 0.5, 30.0),
        ("gpt-5.6-sol-2026-07-01", "gpt-5.6-sol", 5.0, 0.5, 30.0),
        ("gpt-5.6-terra-2026-07-01", "gpt-5.6-terra", 2.5, 0.25, 15.0),
        ("gpt-5.6-luna-2026-07-01", "gpt-5.6-luna", 1.0, 0.1, 6.0),
    ],
)
def test_get_pricing_for_model_gpt_5_6_aliases(
    model: str,
    canonical: str,
    input_rate: float,
    cached_rate: float,
    output_rate: float,
) -> None:
    result = get_pricing_for_model(model, DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)

    assert result is not None
    resolved_model, price = result
    assert resolved_model == canonical
    assert price.input_per_1m == input_rate
    assert price.cached_input_per_1m == cached_rate
    assert price.output_per_1m == output_rate
    assert price.cache_write_multiplier == 1.25


def test_get_pricing_for_model_does_not_price_unknown_future_gpt_5_minor_as_legacy_gpt_5() -> None:
    assert get_pricing_for_model("gpt-5.7", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES) is None
    assert get_pricing_for_model("gpt-5.7-sol", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES) is None


def test_get_pricing_for_model_gpt_5_4_mini_alias():
    result = get_pricing_for_model("gpt-5.4-mini-2026-03-17", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.4-mini"
    assert price.input_per_1m == 0.75
    assert price.cached_input_per_1m == 0.075
    assert price.output_per_1m == 4.5


def test_get_pricing_for_model_gpt_5_4_nano_alias():
    result = get_pricing_for_model("gpt-5.4-nano-2026-03-17", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.4-nano"
    assert price.input_per_1m == 0.20
    assert price.cached_input_per_1m == 0.02
    assert price.output_per_1m == 1.25


def test_get_pricing_for_model_gpt_5_2_codex_alias():
    result = get_pricing_for_model("gpt-5.2-codex-2026-03-17", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.2-codex"


def test_get_pricing_for_model_gpt_5_2_chat_latest_alias():
    result = get_pricing_for_model("gpt-5.2-chat-latest", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.2-chat-latest"


def test_calculate_cost_from_usage_cached_tokens():
    usage = ResponseUsage(
        input_tokens=1000,
        output_tokens=500,
        input_tokens_details=ResponseUsageDetails(cached_tokens=200),
    )
    price = ModelPrice(input_per_1m=2.0, cached_input_per_1m=0.5, output_per_1m=4.0)
    cost = calculate_cost_from_usage(usage, price)
    expected = (800 / 1_000_000) * 2.0 + (200 / 1_000_000) * 0.5 + (500 / 1_000_000) * 4.0
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_priority_service_tier():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.4"]

    cost = calculate_cost_from_usage(usage, price, service_tier="priority")

    assert cost == pytest.approx(35.0)


def test_calculate_cost_from_usage_flex_service_tier():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.4-mini"]

    cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    assert cost == pytest.approx(2.625)


def test_calculate_cost_from_usage_service_tier_trims_whitespace():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    priority_price = DEFAULT_PRICING_MODELS["gpt-5.4"]
    flex_price = DEFAULT_PRICING_MODELS["gpt-5.4-mini"]

    priority_cost = calculate_cost_from_usage(usage, priority_price, service_tier=" priority ")
    flex_cost = calculate_cost_from_usage(usage, flex_price, service_tier=" flex ")

    assert priority_cost == pytest.approx(35.0)
    assert flex_cost == pytest.approx(2.625)


def test_calculate_cost_from_usage_gpt_5_5_service_tiers():
    usage = UsageTokens(input_tokens=100_000.0, output_tokens=100_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.5"]

    standard_cost = calculate_cost_from_usage(usage, price)
    priority_cost = calculate_cost_from_usage(usage, price, service_tier="priority")
    flex_cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    assert standard_cost == pytest.approx(3.5)
    assert priority_cost == pytest.approx(8.75)
    assert flex_cost == pytest.approx(1.75)


@pytest.mark.parametrize(
    ("model", "service_tier", "expected"),
    [
        ("gpt-5.6-sol", None, 0.625),
        ("gpt-5.6-sol", "flex", 0.3125),
        ("gpt-5.6-sol", "priority", 1.25),
        ("gpt-5.6-terra", None, 0.3125),
        ("gpt-5.6-terra", "flex", 0.15625),
        ("gpt-5.6-terra", "priority", 0.625),
        ("gpt-5.6-luna", None, 0.125),
        ("gpt-5.6-luna", "flex", 0.0625),
        ("gpt-5.6-luna", "priority", 0.25),
    ],
)
def test_calculate_cost_from_usage_gpt_5_6_cache_write_rates(
    model: str,
    service_tier: str | None,
    expected: float,
) -> None:
    usage = UsageTokens(input_tokens=100_000.0, output_tokens=0.0, cache_write_tokens=100_000.0)

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS[model], service_tier=service_tier)

    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_6_combines_cached_and_write_tokens_without_double_charge() -> None:
    usage = UsageTokens(
        input_tokens=200_000.0,
        output_tokens=20_000.0,
        cached_input_tokens=40_000.0,
        cache_write_tokens=60_000.0,
    )

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.6-sol"])

    assert cost == pytest.approx(1.495)


def test_calculate_cost_from_usage_clamps_overlapping_cached_and_write_tokens() -> None:
    usage = UsageTokens(
        input_tokens=200_000.0,
        output_tokens=0.0,
        cached_input_tokens=160_000.0,
        cache_write_tokens=160_000.0,
    )

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.6-sol"])

    assert cost == pytest.approx(0.33)


def test_calculate_cost_from_usage_ignores_cache_write_premium_for_legacy_models() -> None:
    usage = UsageTokens(input_tokens=100_000.0, output_tokens=0.0, cache_write_tokens=100_000.0)

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.5"])

    assert cost == pytest.approx(0.5)


def test_calculate_cost_from_usage_legacy_gpt_5_service_tiers() -> None:
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)

    gpt_5_priority = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5"], service_tier="priority")
    gpt_5_1_flex = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.1"], service_tier="flex")
    gpt_5_2_priority = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.2"], service_tier="priority")
    gpt_5_2_flex = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.2"], service_tier="flex")

    assert gpt_5_priority == pytest.approx(22.5)
    assert gpt_5_1_flex == pytest.approx(5.625)
    assert gpt_5_2_priority == pytest.approx(31.5)
    assert gpt_5_2_flex == pytest.approx(7.875)


def test_calculate_cost_from_usage_unsupported_tiers_fall_back_to_standard():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    codex_mini = DEFAULT_PRICING_MODELS["gpt-5.1-codex-mini"]
    gpt_5_3_chat = DEFAULT_PRICING_MODELS["gpt-5.3-chat-latest"]
    gpt_5_2_chat = DEFAULT_PRICING_MODELS["gpt-5.2-chat-latest"]

    codex_mini_priority = calculate_cost_from_usage(usage, codex_mini, service_tier="priority")
    codex_mini_flex = calculate_cost_from_usage(usage, codex_mini, service_tier="flex")
    gpt_5_3_chat_priority = calculate_cost_from_usage(usage, gpt_5_3_chat, service_tier="priority")
    gpt_5_2_chat_priority = calculate_cost_from_usage(usage, gpt_5_2_chat, service_tier="priority")
    gpt_5_2_chat_flex = calculate_cost_from_usage(usage, gpt_5_2_chat, service_tier="flex")

    assert codex_mini_priority == pytest.approx(2.25)
    assert codex_mini_flex == pytest.approx(2.25)
    assert gpt_5_3_chat_priority == pytest.approx(15.75)
    assert gpt_5_2_chat_priority == pytest.approx(15.75)
    assert gpt_5_2_chat_flex == pytest.approx(15.75)


def test_calculate_cost_from_usage_gpt_5_2_codex_priority():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.2-codex"]

    cost = calculate_cost_from_usage(usage, price, service_tier="priority")

    assert cost == pytest.approx(31.5)


def test_calculate_cost_from_usage_gpt_5_4_pro_flex():
    usage = UsageTokens(input_tokens=200_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.4-pro"]

    cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    assert cost == pytest.approx(93.0)


def test_calculate_cost_from_usage_gpt_5_4_long_context():
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (250_000 / 1_000_000) * 5.0 + (50_000 / 1_000_000) * 0.5 + (100_000 / 1_000_000) * 22.5
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_5_long_context():
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.5"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (250_000 / 1_000_000) * 10.0 + (50_000 / 1_000_000) * 1.0 + (100_000 / 1_000_000) * 45.0
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_6_long_context_cache_write_rate() -> None:
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
        cache_write_tokens=100_000.0,
    )

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.6-sol"])

    expected = 2.5 + 0.25 + 0.05 + 4.5
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_4_long_context_flex():
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4"]

    cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    expected = (250_000 / 1_000_000) * 2.5 + (50_000 / 1_000_000) * 0.25 + (100_000 / 1_000_000) * 11.25
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_4_mini():
    usage = UsageTokens(
        input_tokens=1_000_000.0,
        output_tokens=1_000_000.0,
        cached_input_tokens=100_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4-mini"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (900_000 / 1_000_000) * 0.75 + (100_000 / 1_000_000) * 0.075 + (1_000_000 / 1_000_000) * 4.5
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_4_nano():
    usage = UsageTokens(
        input_tokens=1_000_000.0,
        output_tokens=1_000_000.0,
        cached_input_tokens=100_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4-nano"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (900_000 / 1_000_000) * 0.20 + (100_000 / 1_000_000) * 0.02 + (1_000_000 / 1_000_000) * 1.25
    assert cost == pytest.approx(expected)
