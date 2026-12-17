from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase

import anyio

from app.core.types import JsonValue

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReasoningLevel:
    effort: str
    description: str


@dataclass(frozen=True)
class UpstreamModel:
    slug: str
    display_name: str
    description: str
    context_window: int
    input_modalities: tuple[str, ...]
    supported_reasoning_levels: tuple[ReasoningLevel, ...]
    default_reasoning_level: str | None
    supports_reasoning_summaries: bool
    support_verbosity: bool
    default_verbosity: str | None
    prefer_websockets: bool
    supports_parallel_tool_calls: bool
    supported_in_api: bool
    minimal_client_version: str | None
    priority: int
    available_in_plans: frozenset[str]
    base_instructions: str = ""
    raw: dict[str, JsonValue] = field(default_factory=dict, hash=False, compare=False)


@dataclass
class ModelRegistrySnapshot:
    models: dict[str, UpstreamModel]
    model_plans: dict[str, frozenset[str]]
    plan_models: dict[str, frozenset[str]]
    account_models: dict[str, dict[str, UpstreamModel]] = field(default_factory=dict)
    account_refreshed_at: dict[str, datetime] = field(default_factory=dict)
    refreshed_at: datetime | None = None
    client_version: str | None = None


def extract_model_speed_tiers(model: UpstreamModel) -> tuple[str, ...]:
    tiers: list[str] = []
    seen: set[str] = set()

    def _add(raw_value: object) -> None:
        if not isinstance(raw_value, str):
            return
        normalized = raw_value.strip().lower()
        if normalized == "priority":
            normalized = "fast"
        if normalized in {"fast", "ultrafast"} and normalized not in seen:
            seen.add(normalized)
            tiers.append(normalized)

    raw_additional = model.raw.get("additional_speed_tiers")
    if isinstance(raw_additional, list):
        for item in raw_additional:
            _add(item)
    raw_service_tiers = model.raw.get("service_tiers")
    if isinstance(raw_service_tiers, list):
        for item in raw_service_tiers:
            if isinstance(item, dict):
                _add(item.get("id"))
    return tuple(tiers)


def model_visibility(model: UpstreamModel) -> str:
    vis = model.raw.get("visibility")
    if isinstance(vis, str) and vis.strip():
        return vis.strip()
    return "list"


def _merge_upstream_models(existing: UpstreamModel, incoming: UpstreamModel) -> UpstreamModel:
    existing_vis = model_visibility(existing)
    incoming_vis = model_visibility(incoming)
    base = incoming if (incoming_vis == "list" and existing_vis != "list") else existing
    other = existing if base is incoming else incoming

    merged_raw: dict[str, JsonValue] = dict(other.raw)
    merged_raw.update(base.raw)

    # Union additional_speed_tiers preserving canonical order
    speed_tiers: list[str] = []
    for source in (base, other):
        for tier in extract_model_speed_tiers(source):
            if tier not in speed_tiers:
                speed_tiers.append(tier)
    if speed_tiers:
        merged_raw["additional_speed_tiers"] = list(speed_tiers)

    # Union service_tiers dicts by id so pro never strips promax ultrafast
    merged_service_tiers: list[JsonValue] = []
    seen_tier_ids: set[str] = set()
    for source in (base, other):
        raw_tiers = source.raw.get("service_tiers")
        if isinstance(raw_tiers, list):
            for entry in raw_tiers:
                if isinstance(entry, dict):
                    tid = entry.get("id")
                    if isinstance(tid, str) and tid not in seen_tier_ids:
                        seen_tier_ids.add(tid)
                        merged_service_tiers.append(entry)
    if merged_service_tiers:
        merged_raw["service_tiers"] = merged_service_tiers

    return UpstreamModel(
        slug=base.slug,
        display_name=base.display_name or other.display_name,
        description=base.description or other.description,
        context_window=max(base.context_window, other.context_window),
        input_modalities=base.input_modalities or other.input_modalities,
        supported_reasoning_levels=(
            base.supported_reasoning_levels
            if len(base.supported_reasoning_levels) >= len(other.supported_reasoning_levels)
            else other.supported_reasoning_levels
        ),
        default_reasoning_level=base.default_reasoning_level or other.default_reasoning_level,
        supports_reasoning_summaries=base.supports_reasoning_summaries or other.supports_reasoning_summaries,
        support_verbosity=base.support_verbosity or other.support_verbosity,
        default_verbosity=base.default_verbosity or other.default_verbosity,
        prefer_websockets=base.prefer_websockets or other.prefer_websockets,
        supports_parallel_tool_calls=base.supports_parallel_tool_calls or other.supports_parallel_tool_calls,
        supported_in_api=base.supported_in_api or other.supported_in_api,
        minimal_client_version=base.minimal_client_version or other.minimal_client_version,
        priority=min(base.priority, other.priority),
        available_in_plans=base.available_in_plans | other.available_in_plans,
        base_instructions=base.base_instructions or other.base_instructions,
        raw=merged_raw,
    )


_BOOTSTRAP_WEBSOCKET_PREFERRED_MODEL_PATTERNS = (
    "gpt-5.6-*",
    "gpt-5.5",
    "gpt-5.5-*",
    "gpt-5.4",
    "gpt-5.4-*",
)

_REASONING_LEVELS_EXTENDED = (
    ReasoningLevel(effort="low", description="Low reasoning effort"),
    ReasoningLevel(effort="medium", description="Medium reasoning effort"),
    ReasoningLevel(effort="high", description="High reasoning effort"),
    ReasoningLevel(effort="xhigh", description="Extra high reasoning effort"),
)

_REASONING_LEVELS_MAX = (
    *_REASONING_LEVELS_EXTENDED,
    ReasoningLevel(effort="max", description="Maximum reasoning effort"),
)

_REASONING_LEVELS_ULTRA = (
    *_REASONING_LEVELS_MAX,
    ReasoningLevel(effort="ultra", description="Maximum reasoning with automatic task delegation"),
)

_BOOTSTRAP_AVAILABLE_IN_PLANS = frozenset(
    {
        "plus",
        "pro",
        "promax",
        "prolite",
        "team",
        "business",
        "enterprise",
        "edu",
        "education",
        "k12",
        "go",
        "hc",
        "finserv",
        "free",
        "free_workspace",
        "quorum",
        "self_serve_business_usage_based",
        "enterprise_cbp_usage_based",
    }
)

_BOOTSTRAP_CORE_AVAILABLE_IN_PLANS = frozenset(
    plan for plan in _BOOTSTRAP_AVAILABLE_IN_PLANS if plan not in {"free", "free_workspace", "k12"}
)


def _bootstrap_model(
    slug: str,
    display_name: str,
    *,
    priority: int,
    context_window: int,
    max_context_window: int | None = None,
    reasoning_levels: tuple[ReasoningLevel, ...] = _REASONING_LEVELS_EXTENDED,
    default_reasoning_level: str | None = "medium",
    default_verbosity: str | None = "low",
    prefer_websockets: bool = True,
    minimal_client_version: str | None = None,
    input_modalities: tuple[str, ...] = ("text", "image"),
    supported_in_api: bool = True,
    available_in_plans: frozenset[str] = _BOOTSTRAP_AVAILABLE_IN_PLANS,
    visibility: str = "list",
    shell_type: str = "shell_command",
    raw: dict[str, JsonValue] | None = None,
) -> UpstreamModel:
    raw_fields: dict[str, JsonValue] = {
        "shell_type": shell_type,
        "visibility": visibility,
        "availability_nux": None,
        "max_context_window": max_context_window if max_context_window is not None else context_window,
    }
    if raw:
        raw_fields.update(raw)
    return UpstreamModel(
        slug=slug,
        display_name=display_name,
        description=display_name,
        context_window=context_window,
        input_modalities=input_modalities,
        supported_reasoning_levels=reasoning_levels,
        default_reasoning_level=default_reasoning_level,
        supports_reasoning_summaries=True,
        support_verbosity=True,
        default_verbosity=default_verbosity,
        prefer_websockets=prefer_websockets,
        supports_parallel_tool_calls=True,
        supported_in_api=supported_in_api,
        minimal_client_version=minimal_client_version,
        priority=priority,
        available_in_plans=available_in_plans,
        raw=raw_fields,
    )


_BOOTSTRAP_STATIC_MODELS: tuple[UpstreamModel, ...] = (
    _bootstrap_model(
        "gpt-6.2-astra",
        "GPT-6.2-Astra",
        priority=0,
        context_window=272_000,
        max_context_window=872_000,
        reasoning_levels=_REASONING_LEVELS_ULTRA,
        default_reasoning_level="low",
        available_in_plans=_BOOTSTRAP_CORE_AVAILABLE_IN_PLANS,
        minimal_client_version="0.166.0",
        shell_type="unified_exec",
        raw={
            "additional_speed_tiers": ["fast", "ultrafast"],
            "service_tiers": [
                {"id": "priority", "name": "Fast", "description": "2x speed, increased usage"},
                {
                    "id": "ultrafast",
                    "name": "Ultrafast",
                    "description": "The fastest available responses for latency-sensitive work.",
                },
            ],
            "supports_image_detail_original": True,
            "default_reasoning_summary": "none",
            "apply_patch_tool_type": "freeform",
            "web_search_tool_type": "text_and_image",
            "effective_context_window_percent": 95,
            "truncation_policy": {"mode": "tokens", "limit": 10_000},
        },
    ),
    _bootstrap_model(
        "gpt-6.2-sol",
        "GPT-6.2-Sol",
        priority=1,
        context_window=500_000,
        max_context_window=872_000,
        reasoning_levels=_REASONING_LEVELS_ULTRA,
        default_reasoning_level="low",
        available_in_plans=_BOOTSTRAP_CORE_AVAILABLE_IN_PLANS,
        minimal_client_version="0.166.0",
        shell_type="unified_exec",
        raw={
            "additional_speed_tiers": ["fast", "ultrafast"],
            "service_tiers": [
                {"id": "priority", "name": "Fast", "description": "2x speed, increased usage"},
                {
                    "id": "ultrafast",
                    "name": "Ultrafast",
                    "description": "The fastest available responses for latency-sensitive work.",
                },
            ],
            "supports_image_detail_original": True,
            "default_reasoning_summary": "none",
            "apply_patch_tool_type": "freeform",
            "web_search_tool_type": "text_and_image",
            "effective_context_window_percent": 95,
            "truncation_policy": {"mode": "tokens", "limit": 10_000},
        },
    ),
    _bootstrap_model(
        "gpt-6.1-sol",
        "GPT-6.1 Sol",
        priority=1,
        context_window=272_000,
        max_context_window=1_050_000,
        reasoning_levels=_REASONING_LEVELS_MAX,
        shell_type="unified_exec",
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x price"}],
            "supports_image_detail_original": True,
            "default_reasoning_summary": "none",
            "apply_patch_tool_type": "freeform",
            "web_search_tool_type": "text_and_image",
            "effective_context_window_percent": 95,
            "truncation_policy": {"mode": "tokens", "limit": 10_000},
        },
    ),
    _bootstrap_model(
        "gpt-6-sol",
        "GPT-6 Sol",
        priority=1,
        context_window=272_000,
        max_context_window=1_050_000,
        reasoning_levels=(ReasoningLevel(effort="none", description="No reasoning"), *_REASONING_LEVELS_MAX),
        shell_type="unified_exec",
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x price"}],
            "supports_image_detail_original": True,
            "default_reasoning_summary": "none",
            "apply_patch_tool_type": "freeform",
            "web_search_tool_type": "text_and_image",
            "effective_context_window_percent": 95,
            "truncation_policy": {"mode": "tokens", "limit": 10_000},
        },
    ),
    _bootstrap_model(
        "gpt-6-astra",
        "GPT-6-Astra",
        priority=0,
        context_window=272_000,
        max_context_window=872_000,
        reasoning_levels=_REASONING_LEVELS_ULTRA,
        available_in_plans=_BOOTSTRAP_CORE_AVAILABLE_IN_PLANS,
        shell_type="unified_exec",
        raw={
            "availability_nux": {
                "message": (
                    "This is GPT-6, a new generation of intelligence. Astra is state-of-the-art in coding, "
                    "computer use, science, and professional work. Give it a hard problem, a half-formed idea, "
                    "or anything you've been meaning to build. See where it takes you."
                ),
            },
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}],
            "supports_image_detail_original": True,
            "default_reasoning_summary": "none",
            "apply_patch_tool_type": "freeform",
            "web_search_tool_type": "text_and_image",
            "effective_context_window_percent": 95,
            "truncation_policy": {"mode": "tokens", "limit": 10_000},
        },
    ),
    _bootstrap_model(
        "gpt-5.6-sol",
        "GPT-5.6-Sol",
        priority=1,
        context_window=372_000,
        reasoning_levels=_REASONING_LEVELS_ULTRA,
        default_reasoning_level="low",
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}],
        },
    ),
    _bootstrap_model(
        "gpt-5.6-terra",
        "GPT-5.6-Terra",
        priority=2,
        context_window=372_000,
        reasoning_levels=_REASONING_LEVELS_ULTRA,
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}],
        },
    ),
    _bootstrap_model(
        "gpt-5.6-luna",
        "GPT-5.6-Luna",
        priority=3,
        context_window=372_000,
        reasoning_levels=_REASONING_LEVELS_MAX,
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}],
        },
    ),
    _bootstrap_model(
        "gpt-5.5",
        "GPT-5.5",
        priority=7,
        context_window=272_000,
        minimal_client_version="0.124.0",
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}],
        },
    ),
    _bootstrap_model(
        "gpt-5.4",
        "GPT-5.4",
        priority=16,
        context_window=272_000,
        max_context_window=1_000_000,
        minimal_client_version="0.98.0",
        available_in_plans=_BOOTSTRAP_CORE_AVAILABLE_IN_PLANS,
        raw={
            "additional_speed_tiers": ["fast"],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}],
        },
    ),
    _bootstrap_model(
        "gpt-5.4-mini",
        "GPT-5.4-Mini",
        priority=23,
        context_window=272_000,
        default_verbosity="medium",
        minimal_client_version="0.98.0",
        raw={"service_tiers": []},
    ),
    _bootstrap_model(
        "gpt-5.2",
        "GPT-5.2",
        priority=29,
        context_window=272_000,
        minimal_client_version="0.0.1",
        raw={"service_tiers": []},
    ),
    _bootstrap_model(
        "codex-auto-review",
        "Codex Auto Review",
        priority=43,
        context_window=272_000,
        max_context_window=1_000_000,
        minimal_client_version="0.98.0",
        available_in_plans=_BOOTSTRAP_CORE_AVAILABLE_IN_PLANS,
        visibility="hide",
        raw={"service_tiers": []},
    ),
)


class ModelRegistry:
    def __init__(self) -> None:
        self._snapshot: ModelRegistrySnapshot | None = None
        self._bootstrap_models: dict[str, UpstreamModel] = {model.slug: model for model in _BOOTSTRAP_STATIC_MODELS}
        self._lock = anyio.Lock()

    def get_snapshot(self) -> ModelRegistrySnapshot | None:
        return self._snapshot

    def get_models_with_fallback(self) -> dict[str, UpstreamModel]:
        snapshot = self._snapshot
        if snapshot is not None:
            return snapshot.models
        return self._bootstrap_models

    def plan_types_for_model(self, slug: str) -> frozenset[str] | None:
        normalized_slug = slug.strip().lower()
        if self._snapshot is None:
            model = self._bootstrap_models.get(slug) or self._bootstrap_models.get(normalized_slug)
            return model.available_in_plans if model is not None else None
        return self._snapshot.model_plans.get(slug) or self._snapshot.model_plans.get(normalized_slug, frozenset())

    def prefers_websockets(self, slug: str | None) -> bool:
        if not isinstance(slug, str):
            return False
        normalized_slug = slug.strip().lower()
        if not normalized_slug:
            return False

        if self._snapshot is not None:
            model = self._snapshot.models.get(slug) or self._snapshot.models.get(normalized_slug)
            if model is not None:
                return model.prefer_websockets
            return False

        bootstrap_model = self._bootstrap_models.get(slug) or self._bootstrap_models.get(normalized_slug)
        if bootstrap_model is not None:
            return bootstrap_model.prefer_websockets

        return any(fnmatchcase(normalized_slug, pattern) for pattern in _BOOTSTRAP_WEBSOCKET_PREFERRED_MODEL_PATTERNS)

    def get_account_models(self, account_id: str) -> dict[str, UpstreamModel] | None:
        snapshot = self._snapshot
        if snapshot is None:
            return None
        return snapshot.account_models.get(account_id)

    def get_account_refreshed_at(self, account_id: str) -> datetime | None:
        snapshot = self._snapshot
        if snapshot is None:
            return None
        return snapshot.account_refreshed_at.get(account_id)

    def account_supports_model(self, account_id: str, plan_type: str, slug: str) -> bool | None:
        snapshot = self._snapshot
        normalized_slug = slug.strip().lower()
        if snapshot is not None and account_id in snapshot.account_models:
            acct_models = snapshot.account_models[account_id]
            if slug in acct_models:
                return True
            return any(key.lower() == normalized_slug for key in acct_models)
        allowed_plans = self.plan_types_for_model(slug)
        if allowed_plans is None:
            return None
        if not allowed_plans:
            return False
        return plan_type in allowed_plans

    async def update(
        self,
        per_plan_results: dict[str, list[UpstreamModel]],
        *,
        per_account_results: dict[str, list[UpstreamModel]] | None = None,
        client_version: str | None = None,
        refreshed_at: datetime | None = None,
    ) -> None:
        if not per_plan_results and not per_account_results:
            logger.warning("Model registry refresh produced no results; keeping cached snapshot")
            return

        async with self._lock:
            previous = self._snapshot
            try:
                models: dict[str, UpstreamModel] = {}
                model_plans: dict[str, set[str]] = {}
                account_models: dict[str, dict[str, UpstreamModel]] = (
                    dict(previous.account_models) if previous is not None else {}
                )
                account_refreshed_at: dict[str, datetime] = (
                    dict(previous.account_refreshed_at) if previous is not None else {}
                )

                # Carry over data from plans not present in per_plan_results
                if previous is not None:
                    previous_plans = set(previous.plan_models.keys())
                    refreshed_plans = set(per_plan_results.keys())
                    stale_plans = previous_plans - refreshed_plans

                    for plan_type in stale_plans:
                        stale_slugs = previous.plan_models.get(plan_type, frozenset())
                        for slug in stale_slugs:
                            if slug not in models and slug in previous.models:
                                models[slug] = previous.models[slug]
                            model_plans.setdefault(slug, set()).add(plan_type)

                # Merge newly fetched per-plan results preserving richest capabilities
                for plan_type, plan_models_list in per_plan_results.items():
                    for model in plan_models_list:
                        if model.slug in models:
                            models[model.slug] = _merge_upstream_models(models[model.slug], model)
                        else:
                            models[model.slug] = model
                        model_plans.setdefault(model.slug, set()).add(plan_type)

                # Record exact per-account model maps
                if per_account_results:
                    for acct_id, acct_models_list in per_account_results.items():
                        acct_map: dict[str, UpstreamModel] = {}
                        for model in acct_models_list:
                            acct_map[model.slug] = model
                            if model.slug in models:
                                models[model.slug] = _merge_upstream_models(models[model.slug], model)
                            else:
                                models[model.slug] = model
                        account_models[acct_id] = acct_map
                        if refreshed_at is not None:
                            account_refreshed_at[acct_id] = refreshed_at

                frozen_model_plans: dict[str, frozenset[str]] = {
                    slug: frozenset(plans) for slug, plans in model_plans.items()
                }

                # Build reverse index: plan_type -> set of slugs
                plan_models_index: dict[str, set[str]] = {}
                for slug, plans in frozen_model_plans.items():
                    for plan_type in plans:
                        plan_models_index.setdefault(plan_type, set()).add(slug)

                frozen_plan_models: dict[str, frozenset[str]] = {
                    plan_type: frozenset(slugs) for plan_type, slugs in plan_models_index.items()
                }

                self._snapshot = ModelRegistrySnapshot(
                    models=models,
                    model_plans=frozen_model_plans,
                    plan_models=frozen_plan_models,
                    account_models=account_models,
                    account_refreshed_at=account_refreshed_at,
                    refreshed_at=refreshed_at or (previous.refreshed_at if previous is not None else None),
                    client_version=client_version or (previous.client_version if previous is not None else None),
                )
            except Exception:
                self._snapshot = previous
                logger.warning("Model registry refresh failed; keeping cached snapshot", exc_info=True)
                raise


_model_registry = ModelRegistry()


def get_model_registry() -> ModelRegistry:
    return _model_registry


def is_public_model(model: UpstreamModel, allowed_models: set[str] | None) -> bool:
    if not model.supported_in_api:
        return False
    if allowed_models is None:
        return True
    return model.slug in allowed_models
