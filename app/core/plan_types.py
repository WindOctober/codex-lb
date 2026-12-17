from __future__ import annotations

from typing import Final

ACCOUNT_PLAN_TYPES: Final[set[str]] = {
    "free",
    "plus",
    "pro",
    "promax",
    "team",
    "business",
    "enterprise",
    "edu",
}

RATE_LIMIT_PLAN_TYPES: Final[set[str]] = {
    *ACCOUNT_PLAN_TYPES,
    "guest",
    "go",
    "free_workspace",
    "education",
    "quorum",
    "k12",
}

FREE_ACCOUNT_PLAN_TYPES: Final[frozenset[str]] = frozenset({"free", "free_workspace"})
PAID_TARGETABLE_PLAN_TYPES: Final[frozenset[str]] = frozenset(
    plan for plan in ACCOUNT_PLAN_TYPES if plan not in FREE_ACCOUNT_PLAN_TYPES
)


def _clean_plan_type(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def normalize_account_plan_type(value: str | None) -> str | None:
    cleaned = _clean_plan_type(value)
    if not cleaned:
        return None
    normalized = cleaned.lower()
    return normalized if normalized in ACCOUNT_PLAN_TYPES else None


def canonicalize_account_plan_type(value: str | None) -> str | None:
    cleaned = _clean_plan_type(value)
    if not cleaned:
        return None
    normalized = cleaned.lower()
    if normalized in ACCOUNT_PLAN_TYPES:
        return normalized
    return cleaned


def account_plan_family(value: str | None) -> str | None:
    """Classify known subtypes without discarding their stored plan identity."""
    normalized = normalize_account_plan_type(value)
    return "pro" if normalized == "promax" else normalized


def coerce_account_plan_type(value: str | None, default: str) -> str:
    cleaned = _clean_plan_type(value)
    if cleaned is None:
        return default
    canonical = canonicalize_account_plan_type(cleaned)
    return canonical if canonical is not None else default


def normalize_rate_limit_plan_type(value: str | None) -> str | None:
    cleaned = _clean_plan_type(value)
    if not cleaned:
        return None
    normalized = cleaned.lower()
    return normalized if normalized in RATE_LIMIT_PLAN_TYPES else None


def is_free_account_plan(value: str | None) -> bool:
    cleaned = _clean_plan_type(value)
    if cleaned is None:
        return False
    return cleaned.lower() in FREE_ACCOUNT_PLAN_TYPES


def canonicalize_service_tier(value: str | None) -> str:
    if value is None:
        return "default"
    cleaned = value.strip().lower()
    if not cleaned or cleaned == "auto":
        return "default"
    if cleaned == "fast":
        return "priority"
    return cleaned


def supported_service_tiers_for_plan(
    plan_type: str | None,
    *,
    provider_kind: str = "openai_oauth",
) -> tuple[str, ...]:
    if provider_kind == "api_key":
        return ("default", "flex", "priority", "ultrafast")
    if is_free_account_plan(plan_type):
        return ("default",)
    if normalize_account_plan_type(plan_type) == "promax":
        return ("default", "flex", "priority", "ultrafast")
    return ("default", "flex", "priority")


def account_supports_service_tier(
    plan_type: str | None,
    service_tier: str | None,
    *,
    provider_kind: str = "openai_oauth",
) -> bool:
    canonical_tier = canonicalize_service_tier(service_tier)
    if canonical_tier in {"default", "flex"}:
        return True
    if provider_kind == "api_key":
        return True
    if canonical_tier == "ultrafast":
        return normalize_account_plan_type(plan_type) == "promax"
    if canonical_tier == "priority":
        return not is_free_account_plan(plan_type)
    return True
