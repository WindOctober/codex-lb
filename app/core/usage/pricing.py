from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Mapping

from app.core.openai.models import ResponseUsage, normalize_response_usage


@dataclass(frozen=True)
class ModelPrice:
    input_per_1m: float
    output_per_1m: float
    cached_input_per_1m: float | None = None
    priority_multiplier: float | None = None
    priority_input_per_1m: float | None = None
    priority_output_per_1m: float | None = None
    priority_cached_input_per_1m: float | None = None
    flex_input_per_1m: float | None = None
    flex_output_per_1m: float | None = None
    flex_cached_input_per_1m: float | None = None
    long_context_threshold_tokens: float | None = None
    long_context_input_per_1m: float | None = None
    long_context_output_per_1m: float | None = None
    long_context_cached_input_per_1m: float | None = None
    cache_write_multiplier: float = 1.0
    priority_uses_long_context_rates: bool = False
    ultrafast_multiplier: float | None = None
    ultrafast_promotion: tuple[datetime, float] | None = None


@dataclass(frozen=True)
class UsageTokens:
    input_tokens: float
    output_tokens: float
    cached_input_tokens: float = 0.0
    cache_write_tokens: float = 0.0


def _normalize_usage(usage: UsageTokens | ResponseUsage | None) -> UsageTokens | None:
    if isinstance(usage, UsageTokens):
        input_tokens = max(0.0, usage.input_tokens)
        output_tokens = max(0.0, usage.output_tokens)
        cached_tokens = max(0.0, min(usage.cached_input_tokens, input_tokens))
        cache_write_tokens = max(0.0, min(usage.cache_write_tokens, input_tokens - cached_tokens))
        return UsageTokens(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
        )
    normalized = normalize_response_usage(usage)
    if normalized is None:
        return None
    return UsageTokens(
        input_tokens=float(normalized.input_tokens),
        output_tokens=float(normalized.output_tokens),
        cached_input_tokens=float(normalized.cached_input_tokens),
        cache_write_tokens=float(normalized.cache_write_tokens),
    )


DEFAULT_PRICING_MODELS: dict[str, ModelPrice] = {
    "gpt-6.2-astra": ModelPrice(
        input_per_1m=8.0,
        cached_input_per_1m=0.4,
        output_per_1m=40.0,
        priority_input_per_1m=16.0,
        priority_cached_input_per_1m=0.8,
        priority_output_per_1m=80.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=16.0,
        long_context_cached_input_per_1m=0.8,
        long_context_output_per_1m=60.0,
        cache_write_multiplier=1.25,
        priority_uses_long_context_rates=True,
        ultrafast_multiplier=6.0,
        # March 1, 2027 midnight Pacific is 08:00 UTC (before daylight saving time).
        ultrafast_promotion=(datetime(2027, 3, 1, 8, tzinfo=UTC), 3.0),
    ),
    "gpt-6.2-sol": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.1,
        output_per_1m=10.0,
        priority_input_per_1m=4.0,
        priority_cached_input_per_1m=0.2,
        priority_output_per_1m=20.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.2,
        long_context_output_per_1m=15.0,
        cache_write_multiplier=1.25,
        priority_uses_long_context_rates=True,
        ultrafast_multiplier=6.0,
        ultrafast_promotion=(datetime(2027, 3, 1, 8, tzinfo=UTC), 3.0),
    ),
    "gpt-6.1-sol": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.1,
        output_per_1m=10.0,
        priority_input_per_1m=4.0,
        priority_cached_input_per_1m=0.2,
        priority_output_per_1m=20.0,
        flex_input_per_1m=1.0,
        flex_cached_input_per_1m=0.05,
        flex_output_per_1m=5.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.2,
        long_context_output_per_1m=15.0,
        cache_write_multiplier=1.25,
        priority_uses_long_context_rates=True,
    ),
    "gpt-6-sol": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.2,
        output_per_1m=10.0,
        priority_input_per_1m=4.0,
        priority_cached_input_per_1m=0.4,
        priority_output_per_1m=20.0,
        flex_input_per_1m=1.0,
        flex_cached_input_per_1m=0.1,
        flex_output_per_1m=5.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.4,
        long_context_output_per_1m=15.0,
        cache_write_multiplier=1.25,
    ),
    "gpt-6-astra": ModelPrice(
        input_per_1m=10.0,
        cached_input_per_1m=1.0,
        output_per_1m=50.0,
        priority_input_per_1m=20.0,
        priority_cached_input_per_1m=2.0,
        priority_output_per_1m=100.0,
        flex_input_per_1m=5.0,
        flex_cached_input_per_1m=0.5,
        flex_output_per_1m=25.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=20.0,
        long_context_cached_input_per_1m=2.0,
        long_context_output_per_1m=75.0,
        cache_write_multiplier=1.25,
    ),
    "gpt-5.6-sol": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=0.5,
        output_per_1m=30.0,
        priority_input_per_1m=10.0,
        priority_cached_input_per_1m=1.0,
        priority_output_per_1m=60.0,
        flex_input_per_1m=2.5,
        flex_cached_input_per_1m=0.25,
        flex_output_per_1m=15.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=10.0,
        long_context_cached_input_per_1m=1.0,
        long_context_output_per_1m=45.0,
        cache_write_multiplier=1.25,
    ),
    "gpt-5.6-terra": ModelPrice(
        input_per_1m=2.5,
        cached_input_per_1m=0.25,
        output_per_1m=15.0,
        priority_input_per_1m=5.0,
        priority_cached_input_per_1m=0.5,
        priority_output_per_1m=30.0,
        flex_input_per_1m=1.25,
        flex_cached_input_per_1m=0.125,
        flex_output_per_1m=7.5,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=5.0,
        long_context_cached_input_per_1m=0.5,
        long_context_output_per_1m=22.5,
        cache_write_multiplier=1.25,
    ),
    "gpt-5.6-luna": ModelPrice(
        input_per_1m=1.0,
        cached_input_per_1m=0.1,
        output_per_1m=6.0,
        priority_input_per_1m=2.0,
        priority_cached_input_per_1m=0.2,
        priority_output_per_1m=12.0,
        flex_input_per_1m=0.5,
        flex_cached_input_per_1m=0.05,
        flex_output_per_1m=3.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=2.0,
        long_context_cached_input_per_1m=0.2,
        long_context_output_per_1m=9.0,
        cache_write_multiplier=1.25,
    ),
    "gpt-5.5": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=0.5,
        output_per_1m=30.0,
        priority_input_per_1m=12.5,
        priority_cached_input_per_1m=1.25,
        priority_output_per_1m=75.0,
        flex_input_per_1m=2.5,
        flex_cached_input_per_1m=0.25,
        flex_output_per_1m=15.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=10.0,
        long_context_cached_input_per_1m=1.0,
        long_context_output_per_1m=45.0,
    ),
    "gpt-5.4": ModelPrice(
        input_per_1m=2.5,
        cached_input_per_1m=0.25,
        output_per_1m=15.0,
        priority_input_per_1m=5.0,
        priority_cached_input_per_1m=0.5,
        priority_output_per_1m=30.0,
        flex_input_per_1m=1.25,
        flex_cached_input_per_1m=0.125,
        flex_output_per_1m=7.5,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=5.0,
        long_context_cached_input_per_1m=0.5,
        long_context_output_per_1m=22.5,
    ),
    "gpt-5.4-mini": ModelPrice(
        input_per_1m=0.75,
        cached_input_per_1m=0.075,
        output_per_1m=4.5,
        flex_input_per_1m=0.375,
        flex_cached_input_per_1m=0.0375,
        flex_output_per_1m=2.25,
    ),
    "gpt-5.4-nano": ModelPrice(
        input_per_1m=0.20,
        cached_input_per_1m=0.02,
        output_per_1m=1.25,
        flex_input_per_1m=0.10,
        flex_cached_input_per_1m=0.01,
        flex_output_per_1m=0.625,
    ),
    "gpt-5.4-pro": ModelPrice(
        input_per_1m=30.0,
        output_per_1m=180.0,
        flex_input_per_1m=15.0,
        flex_output_per_1m=90.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=60.0,
        long_context_output_per_1m=270.0,
    ),
    "gpt-5.3-codex": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
        priority_input_per_1m=3.5,
        priority_cached_input_per_1m=0.35,
        priority_output_per_1m=28.0,
    ),
    "gpt-5.3": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
    ),
    "gpt-5.3-chat-latest": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
    ),
    "gpt-5.2": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
        priority_multiplier=2.0,
        flex_input_per_1m=0.875,
        flex_cached_input_per_1m=0.0875,
        flex_output_per_1m=7.0,
    ),
    "gpt-5.2-chat-latest": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
    ),
    "gpt-5.1": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_multiplier=2.0,
        flex_input_per_1m=0.625,
        flex_cached_input_per_1m=0.0625,
        flex_output_per_1m=5.0,
    ),
    "gpt-5.1-chat-latest": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
    ),
    "gpt-5": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_multiplier=2.0,
        flex_input_per_1m=0.625,
        flex_cached_input_per_1m=0.0625,
        flex_output_per_1m=5.0,
    ),
    "gpt-5-chat-latest": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
    ),
    "gpt-5.2-codex": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
        priority_input_per_1m=3.5,
        priority_cached_input_per_1m=0.35,
        priority_output_per_1m=28.0,
    ),
    "gpt-5.1-codex-max": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_input_per_1m=2.5,
        priority_cached_input_per_1m=0.25,
        priority_output_per_1m=20.0,
    ),
    "gpt-5.1-codex-mini": ModelPrice(
        input_per_1m=0.25,
        cached_input_per_1m=0.025,
        output_per_1m=2.0,
    ),
    "gpt-5.1-codex": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_input_per_1m=2.5,
        priority_cached_input_per_1m=0.25,
        priority_output_per_1m=20.0,
    ),
    "gpt-5-codex": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_input_per_1m=2.5,
        priority_cached_input_per_1m=0.25,
        priority_output_per_1m=20.0,
    ),
    # OpenAI Images token-based pricing (per 1M tokens, USD).
    "gpt-image-2": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gpt-image-1.5": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gpt-image-1": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gpt-image-1-mini": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
}

DEFAULT_MODEL_ALIASES: dict[str, str] = {
    "gpt-6.2-astra-*": "gpt-6.2-astra",
    "gpt-6.2-sol-*": "gpt-6.2-sol",
    "gpt-6.1-sol-*": "gpt-6.1-sol",
    "gpt-6-sol-*": "gpt-6-sol",
    "gpt-6-astra-*": "gpt-6-astra",
    "gpt-5.6": "gpt-5.6-sol",
    "gpt-5.6-sol*": "gpt-5.6-sol",
    "gpt-5.6-terra*": "gpt-5.6-terra",
    "gpt-5.6-luna*": "gpt-5.6-luna",
    "gpt-5.5*": "gpt-5.5",
    "gpt-5.4-pro*": "gpt-5.4-pro",
    "gpt-5.4-mini*": "gpt-5.4-mini",
    "gpt-5.4-nano*": "gpt-5.4-nano",
    "gpt-5.4*": "gpt-5.4",
    "gpt-5.3-codex*": "gpt-5.3-codex",
    "gpt-5.3-chat-latest*": "gpt-5.3-chat-latest",
    "gpt-5.2-codex*": "gpt-5.2-codex",
    "gpt-5.2-chat-latest*": "gpt-5.2-chat-latest",
    "gpt-5.3*": "gpt-5.3",
    "gpt-5.1-chat-latest*": "gpt-5.1-chat-latest",
    "gpt-5.2*": "gpt-5.2",
    "gpt-5-chat-latest*": "gpt-5-chat-latest",
    "gpt-5.1*": "gpt-5.1",
    "gpt-5": "gpt-5",
    "gpt-5-20??-??-??*": "gpt-5",
    "gpt-5.1-codex-max*": "gpt-5.1-codex-max",
    "gpt-5.1-codex-mini*": "gpt-5.1-codex-mini",
    "gpt-5.1-codex*": "gpt-5.1-codex",
    "gpt-5-codex*": "gpt-5-codex",
    "gpt-image-2*": "gpt-image-2",
    "gpt-image-1.5*": "gpt-image-1.5",
    "gpt-image-1-mini*": "gpt-image-1-mini",
    "gpt-image-1*": "gpt-image-1",
}


def resolve_model_alias(model: str, aliases: Mapping[str, str]) -> str | None:
    if not model:
        return None
    normalized = model.lower()
    matched: list[tuple[int, str]] = []
    for pattern, target in aliases.items():
        if fnmatchcase(normalized, pattern.lower()):
            matched.append((len(pattern), target))
    if not matched:
        return None
    return max(matched, key=lambda item: item[0])[1]


def get_pricing_for_model(
    model: str,
    pricing: Mapping[str, ModelPrice] | None = None,
    aliases: Mapping[str, str] | None = None,
) -> tuple[str, ModelPrice] | None:
    if not model:
        return None
    pricing = pricing or DEFAULT_PRICING_MODELS
    aliases = aliases or DEFAULT_MODEL_ALIASES

    normalized = model.lower()
    for key, value in pricing.items():
        if key.lower() == normalized:
            return key, value

    alias = resolve_model_alias(normalized, aliases)
    if not alias:
        return None
    for key, value in pricing.items():
        if key.lower() == alias.lower():
            return key, value
    return None


def _uses_priority_tier(service_tier: str | None) -> bool:
    normalized = _normalize_service_tier(service_tier)
    if normalized is None:
        return False
    return normalized in {"priority", "fast"}


def _uses_flex_tier(service_tier: str | None) -> bool:
    normalized = _normalize_service_tier(service_tier)
    if normalized is None:
        return False
    return normalized == "flex"


def _normalize_service_tier(service_tier: str | None) -> str | None:
    if service_tier is None:
        return None
    stripped = service_tier.strip().lower()
    return stripped or None


def _effective_rates(
    usage: UsageTokens,
    price: ModelPrice,
    *,
    service_tier: str | None,
) -> tuple[float, float, float]:
    is_long_context = (
        price.long_context_threshold_tokens is not None
        and usage.input_tokens > price.long_context_threshold_tokens
        and price.long_context_input_per_1m is not None
        and price.long_context_output_per_1m is not None
    )
    input_rate = price.input_per_1m
    cached_rate = price.cached_input_per_1m if price.cached_input_per_1m is not None else input_rate
    output_rate = price.output_per_1m

    if _uses_priority_tier(service_tier):
        if price.priority_input_per_1m is not None and price.priority_output_per_1m is not None:
            priority_cached = (
                price.priority_cached_input_per_1m
                if price.priority_cached_input_per_1m is not None
                else price.priority_input_per_1m
            )
            if is_long_context and price.priority_uses_long_context_rates:
                return price.priority_input_per_1m * 2.0, priority_cached * 2.0, price.priority_output_per_1m * 1.5
            return price.priority_input_per_1m, priority_cached, price.priority_output_per_1m
        if price.priority_multiplier is not None:
            input_rate *= price.priority_multiplier
            cached_rate *= price.priority_multiplier
            output_rate *= price.priority_multiplier
            return input_rate, cached_rate, output_rate

    if _uses_flex_tier(service_tier) and price.flex_input_per_1m is not None and price.flex_output_per_1m is not None:
        input_rate = price.flex_input_per_1m
        cached_rate = price.flex_cached_input_per_1m if price.flex_cached_input_per_1m is not None else input_rate
        output_rate = price.flex_output_per_1m
        if is_long_context:
            input_rate *= 2.0
            cached_rate *= 2.0
            output_rate *= 1.5
        return input_rate, cached_rate, output_rate

    if is_long_context:
        assert price.long_context_input_per_1m is not None
        assert price.long_context_output_per_1m is not None
        input_rate = price.long_context_input_per_1m
        cached_rate = (
            price.long_context_cached_input_per_1m if price.long_context_cached_input_per_1m is not None else input_rate
        )
        output_rate = price.long_context_output_per_1m

    if _normalize_service_tier(service_tier) == "ultrafast" and price.ultrafast_multiplier is not None:
        multiplier = price.ultrafast_multiplier
        if price.ultrafast_promotion is not None:
            ends_at, promotional_multiplier = price.ultrafast_promotion
            if datetime.now(UTC) < ends_at:
                multiplier = promotional_multiplier
        return input_rate * multiplier, cached_rate * multiplier, output_rate * multiplier

    return input_rate, cached_rate, output_rate


def calculate_cost_from_usage(
    usage: UsageTokens | ResponseUsage | None,
    price: ModelPrice,
    *,
    service_tier: str | None = None,
) -> float | None:
    normalized = _normalize_usage(usage)
    if not normalized:
        return None
    billable_input = normalized.input_tokens - normalized.cached_input_tokens

    input_rate, cached_rate, output_rate = _effective_rates(
        normalized,
        price,
        service_tier=service_tier,
    )

    return (
        (billable_input / 1_000_000) * input_rate
        + (normalized.cache_write_tokens / 1_000_000) * input_rate * max(0.0, price.cache_write_multiplier - 1.0)
        + (normalized.cached_input_tokens / 1_000_000) * cached_rate
        + (normalized.output_tokens / 1_000_000) * output_rate
    )
