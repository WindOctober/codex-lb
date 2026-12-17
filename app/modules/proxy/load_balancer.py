from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Iterable, Literal

from app.core import usage as usage_core
from app.core.account_groups import account_group_names
from app.core.account_priorities import account_configured_priority, account_routing_priority
from app.core.balancer import (
    DEFAULT_ROUTING_STRATEGY,
    HEALTH_TIER_DRAINING,
    HEALTH_TIER_HEALTHY,
    HEALTH_TIER_PROBING,
    QUOTA_EXCEEDED_COOLDOWN_SECONDS,
    AccountState,
    RoutingStrategy,
    SelectionResult,
    evaluate_health_tier,
    handle_permanent_failure,
    handle_quota_exceeded,
    handle_rate_limit,
    select_account,
)
from app.core.balancer.types import UpstreamError
from app.core.config.settings import get_settings
from app.core.openai.model_registry import get_model_registry
from app.core.plan_types import account_supports_service_tier, canonicalize_service_tier
from app.core.resilience.circuit_breaker import are_all_account_circuit_breakers_open
from app.core.resilience.degradation import get_status as get_degradation_status
from app.core.resilience.degradation import set_degraded, set_normal
from app.core.usage.quota import apply_usage_quota
from app.core.utils.time import utcnow
from app.db.models import (
    ACCOUNT_PROVIDER_API_KEY,
    LEGACY_STICKY_TENANT_ID,
    Account,
    AccountStatus,
    AdditionalUsageHistory,
    StickySessionKind,
    UsageHistory,
)
from app.modules.proxy._service.upstream_account import (
    _account_supports_required_upstream_wire_api,
    _clone_account_snapshot,
    _supported_models_for_account,
)
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories
from app.modules.usage.additional_quota_keys import (
    canonicalize_additional_quota_key,
    get_additional_quota_key_for_model,
)

if TYPE_CHECKING:
    from app.modules.accounts.repository import AccountsRepository
    from app.modules.proxy.sticky_repository import StickySessionsRepository

logger = logging.getLogger(__name__)

_MAX_SELECTION_ATTEMPTS = 4
_STICKY_GRACE_PERIOD_SECONDS = 10.0
_PRIMARY_DRAIN_BUCKET_SECONDS = 5 * 3600
_PRIMARY_DRAIN_LOOKBACK_DAYS = 7
_PRIMARY_DRAIN_FULL_BUCKET_THRESHOLD_PCT = 95.0
_RECOVERABLE_STATUSES = frozenset(
    {
        AccountStatus.ACTIVE,
        AccountStatus.RATE_LIMITED,
        AccountStatus.QUOTA_EXCEEDED,
    }
)

NO_PLAN_SUPPORT_FOR_MODEL = "no_plan_support_for_model"
NO_PLAN_SUPPORT_FOR_SERVICE_TIER = "no_plan_support_for_service_tier"
UPSTREAM_CAPABILITY_UNAVAILABLE = "upstream_capability_unavailable"
ADDITIONAL_QUOTA_DATA_UNAVAILABLE = "additional_quota_data_unavailable"
NO_ADDITIONAL_QUOTA_ELIGIBLE_ACCOUNTS = "no_additional_quota_eligible_accounts"
KYC_ROUTE_UNAVAILABLE = "kyc_route_unavailable"
CODEX_SESSION_ACCOUNT_CLASS_CONFLICT = "codex_session_account_class_conflict"
_CODEX_SESSION_ACCOUNT_CLASS_CONFLICT_MESSAGE = (
    "Codex session sticky affinity conflicts with its established KYC routing class."
)
type KycRequirement = Literal["any", "required", "forbidden"]


@dataclass
class RuntimeState:
    reset_at: float | None = None
    cooldown_until: float | None = None
    last_error_at: float | None = None
    last_selected_at: float | None = None
    error_count: int = 0
    version: int = 0
    blocked_at: float | None = None
    health_tier: int = 0
    drain_entered_at: float | None = None
    probe_success_streak: int = 0


@dataclass
class AccountSelection:
    account: Account | None
    error_message: str | None
    error_code: str | None = None
    retry_after_seconds: float | None = None
    recovery_probe: bool = False


@dataclass(frozen=True, slots=True)
class _SelectionInputs:
    accounts: list[Account]
    latest_primary: dict[str, UsageHistory]
    latest_secondary: dict[str, UsageHistory]
    primary_drain_scores: dict[str, float] | None = None
    runtime_accounts: list[Account] | None = None
    error_message: str | None = None
    error_code: str | None = None


SelectionInputs = _SelectionInputs


class LoadBalancer:
    def __init__(self, repo_factory: ProxyRepoFactory) -> None:
        self._repo_factory = repo_factory
        self._runtime: dict[str, RuntimeState] = {}
        self._runtime_lock = asyncio.Lock()
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._account_locks_registry_lock = asyncio.Lock()
        self._selection_inputs_cache = get_account_selection_cache()

    async def select_account(
        self,
        sticky_key: str | None = None,
        *,
        sticky_kind: StickySessionKind | None = None,
        sticky_tenant_id: str = LEGACY_STICKY_TENANT_ID,
        reallocate_sticky: bool = False,
        sticky_max_age_seconds: int | None = None,
        prefer_earlier_reset_accounts: bool = False,
        routing_strategy: RoutingStrategy = DEFAULT_ROUTING_STRATEGY,
        model: str | None = None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
        exclude_account_ids: Collection[str] | None = None,
        kyc_only: bool | None = None,
        kyc_routing_enforcement_enabled: bool = False,
        kyc_requirement: KycRequirement = "any",
        prefer_non_kyc: bool = False,
        allowed_groups: Collection[str] | None = None,
        preferred_group_priorities: dict[str, int] | None = None,
        budget_threshold_pct: float = 95.0,
        ignore_five_hour_limit: bool = False,
        required_upstream_wire_api: str | None = None,
        allow_recovery_probe: bool = True,
        allow_sticky_mutation: bool = True,
        enforce_sticky_kyc_class: bool = False,
        rebind_to_starred_priority: bool = False,
        active_load_by_account: dict[str, float] | None = None,
    ) -> AccountSelection:
        excluded_ids = set(exclude_account_ids or ())
        scoped_account_ids = None if account_ids is None else set(account_ids)
        normalized_allowed_groups = _normalize_group_filter(allowed_groups)
        normalized_preferred_group_priorities = _normalize_group_priorities(preferred_group_priorities)
        effective_kyc_requirement = _effective_kyc_requirement(
            kyc_requirement,
            legacy_kyc_only=kyc_only,
            legacy_enforcement_enabled=kyc_routing_enforcement_enabled,
        )

        async def load_selection_inputs() -> _SelectionInputs:
            selection_inputs = await self._load_selection_inputs(
                model=model,
                service_tier=service_tier,
                additional_limit_name=additional_limit_name,
                account_ids=scoped_account_ids,
                allowed_groups=normalized_allowed_groups,
                preferred_group_priorities=normalized_preferred_group_priorities,
                routing_strategy=routing_strategy,
                ignore_five_hour_limit=ignore_five_hour_limit,
            )
            if selection_inputs.accounts and effective_kyc_requirement != "any":
                kyc_filtered_accounts = _filter_accounts_for_kyc_requirement(
                    selection_inputs.accounts,
                    effective_kyc_requirement,
                )
                selection_inputs = _SelectionInputs(
                    accounts=kyc_filtered_accounts,
                    latest_primary=selection_inputs.latest_primary,
                    latest_secondary=selection_inputs.latest_secondary,
                    primary_drain_scores=selection_inputs.primary_drain_scores,
                    runtime_accounts=selection_inputs.runtime_accounts,
                    error_message=(
                        selection_inputs.error_message
                        if kyc_filtered_accounts
                        else _kyc_requirement_error_message(effective_kyc_requirement)
                    ),
                    error_code=(
                        selection_inputs.error_code
                        if kyc_filtered_accounts
                        else KYC_ROUTE_UNAVAILABLE
                        if effective_kyc_requirement == "required"
                        else None
                    ),
                )
            if required_upstream_wire_api and selection_inputs.accounts:
                capable_accounts = [
                    account
                    for account in selection_inputs.accounts
                    if _account_supports_required_upstream_wire_api(account, required_upstream_wire_api)
                ]
                if not capable_accounts:
                    return _SelectionInputs(
                        accounts=[],
                        latest_primary=selection_inputs.latest_primary,
                        latest_secondary=selection_inputs.latest_secondary,
                        primary_drain_scores=selection_inputs.primary_drain_scores,
                        runtime_accounts=selection_inputs.runtime_accounts,
                        error_message=(
                            "No eligible upstream provider supports the required "
                            f"'{required_upstream_wire_api}' wire API"
                        ),
                        error_code=UPSTREAM_CAPABILITY_UNAVAILABLE,
                    )
                selection_inputs = _SelectionInputs(
                    accounts=capable_accounts,
                    latest_primary=selection_inputs.latest_primary,
                    latest_secondary=selection_inputs.latest_secondary,
                    primary_drain_scores=selection_inputs.primary_drain_scores,
                    runtime_accounts=selection_inputs.runtime_accounts,
                    error_message=selection_inputs.error_message,
                    error_code=selection_inputs.error_code,
                )
            if excluded_ids and selection_inputs.accounts:
                selection_inputs = _SelectionInputs(
                    accounts=[account for account in selection_inputs.accounts if account.id not in excluded_ids],
                    latest_primary=selection_inputs.latest_primary,
                    latest_secondary=selection_inputs.latest_secondary,
                    primary_drain_scores=selection_inputs.primary_drain_scores,
                    runtime_accounts=selection_inputs.runtime_accounts,
                    error_message=selection_inputs.error_message,
                    error_code=selection_inputs.error_code,
                )
            return selection_inputs

        selection_inputs = await load_selection_inputs()
        circuit_breaker_open = _is_upstream_circuit_breaker_open()
        if circuit_breaker_open:
            set_degraded("upstream circuit breaker is open")
        elif selection_inputs.accounts:
            set_normal()
        elif selection_inputs.error_code is not None:
            set_normal()

        if selection_inputs.error_code is not None and not selection_inputs.accounts:
            if (
                sticky_key is not None
                and sticky_kind is not None
                and enforce_sticky_kyc_class
                and effective_kyc_requirement != "any"
            ):
                async with self._repo_factory() as repos:
                    if await self._sticky_mapping_conflicts_with_kyc_requirement(
                        sticky_key=sticky_key,
                        sticky_kind=sticky_kind,
                        sticky_tenant_id=sticky_tenant_id,
                        sticky_max_age_seconds=sticky_max_age_seconds,
                        allow_sticky_mutation=allow_sticky_mutation,
                        states=[],
                        accounts_repo=repos.accounts,
                        sticky_repo=repos.sticky_sessions,
                        kyc_requirement=effective_kyc_requirement,
                    ):
                        return AccountSelection(
                            account=None,
                            error_message=_CODEX_SESSION_ACCOUNT_CLASS_CONFLICT_MESSAGE,
                            error_code=CODEX_SESSION_ACCOUNT_CLASS_CONFLICT,
                        )
            return AccountSelection(
                account=None,
                error_message=selection_inputs.error_message,
                error_code=selection_inputs.error_code,
            )

        selected_snapshot: Account | None = None
        selected_recovery_probe = False
        error_message: str | None = None
        error_code: str | None = None
        retry_after_seconds: float | None = None
        selected_states: list[AccountState] = []
        selected_account_map: dict[str, Account] = {}
        if sticky_key is None:
            attempt = 0
            while True:
                attempt += 1
                self._prune_runtime(selection_inputs.runtime_accounts or selection_inputs.accounts)
                states, account_map = _build_states(
                    accounts=selection_inputs.accounts,
                    latest_primary=selection_inputs.latest_primary,
                    latest_secondary=selection_inputs.latest_secondary,
                    primary_drain_scores=selection_inputs.primary_drain_scores or {},
                    runtime=self._runtime,
                    preferred_group_priorities=normalized_preferred_group_priorities,
                    ignore_five_hour_limit=ignore_five_hour_limit,
                    active_load_by_account=active_load_by_account,
                )

                claimed_probe_account_id = await self._claim_due_probe(states) if allow_recovery_probe else None

                result = _select_account_preferring_budget_safe(
                    states,
                    prefer_earlier_reset=prefer_earlier_reset_accounts,
                    routing_strategy=routing_strategy,
                    budget_threshold_pct=budget_threshold_pct,
                    claimed_probe_account_id=claimed_probe_account_id,
                    prefer_non_kyc=prefer_non_kyc,
                )

                selected_account_map = account_map
                selected_states = []
                for state in states:
                    account = account_map.get(state.account_id)
                    if account is None:
                        continue
                    if (
                        result.recovery_probe
                        and result.account is not None
                        and state.account_id == result.account.account_id
                    ):
                        selected_states.append(state)
                        continue
                    await self._sync_runtime_state_for_account(
                        account,
                        state,
                        selected=result.account is not None and state.account_id == result.account.account_id,
                    )
                    selected_states.append(state)

                if result.account is not None:
                    selected = account_map.get(result.account.account_id)
                    if selected is None:
                        error_message = result.error_message
                        retry_after_seconds = result.retry_after_seconds
                    else:
                        selected_reset_at = selected.reset_at
                        for state in states:
                            if state.account_id == result.account.account_id:
                                state.status = result.account.status
                                state.deactivation_reason = result.account.deactivation_reason
                                selected_reset_at = int(state.reset_at) if state.reset_at else None
                                break
                        selected_snapshot = _clone_account(selected)
                        selected_snapshot.status = result.account.status
                        selected_snapshot.deactivation_reason = result.account.deactivation_reason
                        selected_snapshot.reset_at = selected_reset_at
                        selected_recovery_probe = result.recovery_probe
                else:
                    error_message = result.error_message
                    retry_after_seconds = result.retry_after_seconds

                pre_persist_runtime_state = {
                    aid: (
                        runtime.reset_at,
                        runtime.cooldown_until,
                        runtime.error_count,
                        runtime.last_error_at,
                    )
                    for aid, runtime in self._runtime.items()
                }
                pre_persist_cache_generation = self._selection_inputs_cache.generation

                async with self._repo_factory() as repos:
                    stale_account_ids = await self._persist_selection_state(
                        repos.accounts,
                        selected_account_map,
                        selected_states,
                    )
                stale_account_ids = stale_account_ids or set()
                if selected_snapshot is not None and selected_snapshot.id in stale_account_ids:
                    if attempt >= _MAX_SELECTION_ATTEMPTS:
                        selected_snapshot = None
                        selected_recovery_probe = False
                        error_message = None
                        retry_after_seconds = None
                        break
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    selected_snapshot = None
                    selected_recovery_probe = False
                    error_message = None
                    retry_after_seconds = None
                    selected_states = []
                    selected_account_map = {}
                    continue

                if (
                    selected_snapshot is not None
                    and self._selection_inputs_cache.generation != pre_persist_cache_generation
                    and attempt < _MAX_SELECTION_ATTEMPTS
                ):
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    selected_snapshot = None
                    selected_recovery_probe = False
                    error_message = None
                    retry_after_seconds = None
                    selected_states = []
                    selected_account_map = {}
                    await asyncio.sleep(0)
                    continue

                if selected_snapshot is None and (
                    error_message == "No available accounts" or retry_after_seconds is not None
                ):
                    runtime_recovered = any(
                        self._runtime.get(account_id, RuntimeState()).reset_at != before[0]
                        or self._runtime.get(account_id, RuntimeState()).cooldown_until != before[1]
                        or self._runtime.get(account_id, RuntimeState()).error_count != before[2]
                        or self._runtime.get(account_id, RuntimeState()).last_error_at != before[3]
                        for account_id, before in pre_persist_runtime_state.items()
                    )
                    if runtime_recovered and attempt < _MAX_SELECTION_ATTEMPTS:
                        selection_inputs = await load_selection_inputs()
                        if selection_inputs.error_code is not None and not selection_inputs.accounts:
                            return AccountSelection(
                                account=None,
                                error_message=selection_inputs.error_message,
                                error_code=selection_inputs.error_code,
                            )
                        error_message = None
                        retry_after_seconds = None
                        selected_states = []
                        selected_account_map = {}
                        await asyncio.sleep(0)
                        continue

                break

        else:
            attempt = 0
            while True:
                attempt += 1
                self._prune_runtime(selection_inputs.runtime_accounts or selection_inputs.accounts)
                states, account_map = _build_states(
                    accounts=selection_inputs.accounts,
                    latest_primary=selection_inputs.latest_primary,
                    latest_secondary=selection_inputs.latest_secondary,
                    primary_drain_scores=selection_inputs.primary_drain_scores or {},
                    runtime=self._runtime,
                    preferred_group_priorities=normalized_preferred_group_priorities,
                    ignore_five_hour_limit=ignore_five_hour_limit,
                    active_load_by_account=active_load_by_account,
                )
                async with self._repo_factory() as repos:
                    result = await self._select_with_stickiness(
                        states=states,
                        account_map=account_map,
                        sticky_key=sticky_key,
                        sticky_kind=sticky_kind,
                        sticky_tenant_id=sticky_tenant_id,
                        reallocate_sticky=reallocate_sticky,
                        sticky_max_age_seconds=sticky_max_age_seconds,
                        budget_threshold_pct=budget_threshold_pct,
                        prefer_earlier_reset_accounts=prefer_earlier_reset_accounts,
                        routing_strategy=routing_strategy,
                        accounts_repo=repos.accounts,
                        sticky_repo=repos.sticky_sessions,
                        allow_recovery_probe=allow_recovery_probe,
                        prefer_non_kyc=prefer_non_kyc,
                        allow_sticky_mutation=allow_sticky_mutation,
                        enforce_sticky_kyc_class=enforce_sticky_kyc_class,
                        kyc_requirement=effective_kyc_requirement,
                        rebind_to_starred_priority=rebind_to_starred_priority,
                    )
                    selected_account_map = account_map
                    selected_states = []
                    for state in states:
                        account = account_map.get(state.account_id)
                        if account is None:
                            continue
                        if (
                            result.recovery_probe
                            and result.account is not None
                            and state.account_id == result.account.account_id
                        ):
                            selected_states.append(state)
                            continue
                        await self._sync_runtime_state_for_account(
                            account,
                            state,
                            selected=result.account is not None and state.account_id == result.account.account_id,
                        )
                        selected_states.append(state)
                    if result.account is not None:
                        selected = account_map.get(result.account.account_id)
                        if selected is None:
                            error_message = result.error_message
                            retry_after_seconds = result.retry_after_seconds
                        else:
                            selected_reset_at = selected.reset_at
                            for state in selected_states:
                                if state.account_id == result.account.account_id:
                                    state.status = result.account.status
                                    state.deactivation_reason = result.account.deactivation_reason
                                    selected_reset_at = int(state.reset_at) if state.reset_at else None
                                    break
                            selected_snapshot = _clone_account(selected)
                            selected_snapshot.status = result.account.status
                            selected_snapshot.deactivation_reason = result.account.deactivation_reason
                            selected_snapshot.reset_at = selected_reset_at
                            selected_recovery_probe = result.recovery_probe
                    else:
                        error_message = result.error_message
                        error_code = result.error_code
                        retry_after_seconds = result.retry_after_seconds

                    stale_account_ids = await self._persist_selection_state(
                        repos.accounts,
                        selected_account_map,
                        selected_states,
                    )
                stale_account_ids = stale_account_ids or set()
                if selected_snapshot is not None and selected_snapshot.id in stale_account_ids:
                    selected_snapshot = None
                    selected_recovery_probe = False
                    error_message = None
                    error_code = None
                    retry_after_seconds = None
                    selected_states = []
                    selected_account_map = {}
                    if attempt >= _MAX_SELECTION_ATTEMPTS:
                        break
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    await asyncio.sleep(0)
                    continue
                break

        if selected_snapshot is None:
            logger.warning(
                "No account selected strategy=%s sticky=%s model=%s error=%s",
                routing_strategy,
                bool(sticky_key),
                model,
                error_message,
            )

        if selected_snapshot is None:
            if error_message == "No available accounts":
                set_degraded("all upstream accounts are unavailable")
                error_message = _format_degraded_error_message(error_message)
            return AccountSelection(
                account=None,
                error_message=error_message,
                error_code=error_code,
                retry_after_seconds=retry_after_seconds,
            )
        logger.info(
            "Selected account_id=%s strategy=%s sticky=%s model=%s",
            selected_snapshot.id,
            routing_strategy,
            bool(sticky_key),
            model,
        )
        return AccountSelection(
            account=selected_snapshot,
            error_message=None,
            error_code=None,
            recovery_probe=selected_recovery_probe,
        )

    async def has_structurally_eligible_non_kyc_account(
        self,
        *,
        model: str | None = None,
        service_tier: str | None = None,
        account_ids: Collection[str] | None = None,
        allowed_groups: Collection[str] | None = None,
        required_upstream_wire_api: str | None = None,
    ) -> bool:
        """Return whether the hard request scope contains a recoverable non-KYC account.

        This intentionally ignores usage windows, runtime backoff, soft drain, budget
        pressure, and process-local concurrency. A one-time session risk decision must
        not become permanently KYC merely because an otherwise compatible account is
        temporarily unavailable.
        """

        scoped_account_ids = None if account_ids is None else set(account_ids)
        normalized_allowed_groups = _normalize_group_filter(allowed_groups)
        async with self._repo_factory() as repos:
            accounts = await repos.accounts.list_accounts()
            if scoped_account_ids is not None:
                accounts = [account for account in accounts if account.id in scoped_account_ids]
            accounts = _filter_accounts_for_allowed_groups(accounts, normalized_allowed_groups)
            if model and (
                _gated_limit_name_for_model(model) is None
                or _mapped_model_has_registry_entry(model)
                or _accounts_have_explicit_provider_support(accounts, model)
            ):
                accounts = _filter_accounts_for_model(accounts, model)
            accounts = _filter_accounts_for_service_tier(accounts, service_tier)
            if required_upstream_wire_api is not None:
                accounts = [
                    account
                    for account in accounts
                    if _account_supports_required_upstream_wire_api(account, required_upstream_wire_api)
                ]
            return any(
                account.status in _RECOVERABLE_STATUSES and not bool(account.kyc_enabled) for account in accounts
            )

    async def routable_budget_safe_account_ids(
        self,
        *,
        model: str | None = None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
        exclude_account_ids: Collection[str] | None = None,
        allowed_groups: Collection[str] | None = None,
        preferred_group_priorities: dict[str, int] | None = None,
        budget_threshold_pct: float = 95.0,
        routing_strategy: RoutingStrategy = DEFAULT_ROUTING_STRATEGY,
        ignore_five_hour_limit: bool = False,
    ) -> set[str]:
        excluded_ids = set(exclude_account_ids or ())
        normalized_allowed_groups = _normalize_group_filter(allowed_groups)
        normalized_preferred_group_priorities = _normalize_group_priorities(preferred_group_priorities)
        selection_inputs = await self._load_selection_inputs(
            model=model,
            service_tier=service_tier,
            additional_limit_name=additional_limit_name,
            account_ids=None if account_ids is None else set(account_ids),
            allowed_groups=normalized_allowed_groups,
            preferred_group_priorities=normalized_preferred_group_priorities,
            routing_strategy=routing_strategy,
            ignore_five_hour_limit=ignore_five_hour_limit,
        )
        accounts = [account for account in selection_inputs.accounts if account.id not in excluded_ids]
        if not accounts:
            return set()

        self._prune_runtime(selection_inputs.runtime_accounts or accounts)
        states, _ = _build_states(
            accounts=accounts,
            latest_primary=selection_inputs.latest_primary,
            latest_secondary=selection_inputs.latest_secondary,
            primary_drain_scores=selection_inputs.primary_drain_scores or {},
            runtime=self._runtime,
            preferred_group_priorities=normalized_preferred_group_priorities,
            ignore_five_hour_limit=ignore_five_hour_limit,
        )
        selectable_states: list[AccountState] = []
        for state in states:
            result = select_account(
                [replace(state)],
                routing_strategy=routing_strategy,
                allow_backoff_fallback=False,
            )
            if result.account is not None:
                selectable_states.append(state)
        if not selectable_states:
            return set()

        budget_safe_states = [
            state
            for state in selectable_states
            if not _state_above_primary_budget_threshold(state, budget_threshold_pct)
        ]
        return {state.account_id for state in budget_safe_states or selectable_states}

    async def _load_selection_inputs(
        self,
        *,
        model: str | None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
        allowed_groups: frozenset[str] | None = None,
        preferred_group_priorities: dict[str, int] | None = None,
        routing_strategy: RoutingStrategy = DEFAULT_ROUTING_STRATEGY,
        ignore_five_hour_limit: bool = False,
    ) -> _SelectionInputs:
        needs_primary_drain_scores = routing_strategy == "primary_drain" and not ignore_five_hour_limit
        canonical_tier = canonicalize_service_tier(service_tier)
        cache_key = (
            model,
            additional_limit_name,
            None if account_ids is None else tuple(sorted(set(account_ids))),
            None if not allowed_groups else tuple(sorted(allowed_groups)),
            None
            if not preferred_group_priorities
            else tuple(sorted(preferred_group_priorities.items(), key=lambda item: (item[1], item[0]))),
            needs_primary_drain_scores,
            canonical_tier,
        )
        cached = await self._selection_inputs_cache.get(cache_key)
        if cached is not None:
            return _clone_selection_inputs(cached)

        load_generation = self._selection_inputs_cache.generation

        async with self._repo_factory() as repos:
            all_accounts = await repos.accounts.list_accounts()
            effective_limit_name = additional_limit_name or _gated_limit_name_for_model(model)
            accounts = all_accounts
            if account_ids is not None:
                allowed_account_ids = set(account_ids)
                accounts = [account for account in accounts if account.id in allowed_account_ids]
            accounts = _filter_accounts_for_allowed_groups(accounts, allowed_groups)
            pre_model_filter_accounts = accounts
            if model and (
                effective_limit_name is None
                or _mapped_model_has_registry_entry(model)
                or _accounts_have_explicit_provider_support(pre_model_filter_accounts, model)
            ):
                accounts = _filter_accounts_for_model(pre_model_filter_accounts, model)
            if model and not accounts:
                if not all_accounts:
                    selection_inputs = _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        runtime_accounts=[_clone_account(account) for account in all_accounts],
                    )
                    await self._selection_inputs_cache.set(
                        _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                    )
                    return selection_inputs
                if not pre_model_filter_accounts:
                    selection_inputs = _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        runtime_accounts=[_clone_account(account) for account in all_accounts],
                    )
                    await self._selection_inputs_cache.set(
                        _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                    )
                    return selection_inputs
                selection_inputs = _SelectionInputs(
                    accounts=[],
                    latest_primary={},
                    latest_secondary={},
                    runtime_accounts=[_clone_account(account) for account in all_accounts],
                    error_message=f"No accounts with a plan supporting model '{model}'",
                    error_code=NO_PLAN_SUPPORT_FOR_MODEL,
                )
                await self._selection_inputs_cache.set(
                    _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                )
                return selection_inputs

            if effective_limit_name:
                accounts, error_code, error_message = await self._filter_accounts_for_additional_limit(
                    accounts,
                    model=model,
                    limit_name=effective_limit_name,
                    repos=repos,
                )
                if not accounts:
                    selection_inputs = _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        runtime_accounts=[_clone_account(account) for account in all_accounts],
                        error_message=error_message,
                        error_code=error_code,
                    )
                    await self._selection_inputs_cache.set(
                        _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                    )
                    return selection_inputs
            pre_tier_accounts = accounts
            accounts = _filter_accounts_for_service_tier(pre_tier_accounts, canonical_tier)
            if pre_tier_accounts and not accounts:
                selection_inputs = _SelectionInputs(
                    accounts=[],
                    latest_primary={},
                    latest_secondary={},
                    runtime_accounts=[_clone_account(account) for account in all_accounts],
                    error_message=f"No accounts with a plan supporting service tier '{canonical_tier}'",
                    error_code=NO_PLAN_SUPPORT_FOR_SERVICE_TIER,
                )
                await self._selection_inputs_cache.set(
                    _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                )
                return selection_inputs
            if not accounts:
                selection_inputs = _SelectionInputs(
                    accounts=[],
                    latest_primary={},
                    latest_secondary={},
                    runtime_accounts=[_clone_account(account) for account in all_accounts],
                )
                await self._selection_inputs_cache.set(
                    _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                )
                return selection_inputs

            latest_primary, latest_secondary = await asyncio.gather(
                repos.usage.latest_by_account(),
                repos.usage.latest_by_account(window="secondary"),
            )
            if effective_limit_name:
                quota_account_ids = [account.id for account in accounts]
                additional_primary, additional_secondary = await asyncio.gather(
                    _latest_additional_by_key(
                        repos.additional_usage,
                        effective_limit_name,
                        "primary",
                        account_ids=quota_account_ids,
                    ),
                    _latest_additional_by_key(
                        repos.additional_usage,
                        effective_limit_name,
                        "secondary",
                        account_ids=quota_account_ids,
                    ),
                )
                latest_primary = _overlay_additional_usage(latest_primary, additional_primary)
                latest_secondary = _overlay_additional_usage(latest_secondary, additional_secondary)
            primary_drain_scores: dict[str, float] | None = None
            if needs_primary_drain_scores:
                account_ids_for_scores = [account.id for account in accounts]
                primary_histories = await repos.usage.bulk_history_since(
                    account_ids_for_scores,
                    "primary",
                    utcnow() - timedelta(days=7),
                )
                primary_drain_scores = _build_primary_drain_scores(primary_histories, now=utcnow())
            selection_inputs = _SelectionInputs(
                accounts=[_clone_account(account) for account in accounts],
                latest_primary={
                    account_id: _clone_usage_history(entry) for account_id, entry in latest_primary.items()
                },
                latest_secondary={
                    account_id: _clone_usage_history(entry) for account_id, entry in latest_secondary.items()
                },
                primary_drain_scores=primary_drain_scores,
                runtime_accounts=[_clone_account(account) for account in all_accounts],
            )
            await self._selection_inputs_cache.set(
                _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
            )
            return selection_inputs

    async def _filter_accounts_for_additional_limit(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        repos: ProxyRepositories,
    ) -> tuple[list[Account], str | None, str | None]:
        if not accounts:
            return [], None, None

        fresh_since = _additional_usage_fresh_since()
        account_ids = [account.id for account in accounts]
        latest_primary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "primary",
            account_ids=account_ids,
        )
        latest_secondary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "secondary",
            account_ids=account_ids,
        )
        fresh_primary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "primary",
            account_ids=account_ids,
            since=fresh_since,
        )
        fresh_secondary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "secondary",
            account_ids=account_ids,
            since=fresh_since,
        )

        fresh_account_ids = set(fresh_primary) | set(fresh_secondary)

        eligible_accounts: list[Account] = []
        blocked_by_data = False
        for account in accounts:
            if account.provider_kind == ACCOUNT_PROVIDER_API_KEY:
                if account.status == AccountStatus.ACTIVE:
                    eligible_accounts.append(account)
                continue
            eligibility = _additional_quota_eligibility(
                account_id=account.id,
                latest_primary=latest_primary,
                latest_secondary=latest_secondary,
                fresh_primary=fresh_primary,
                fresh_secondary=fresh_secondary,
            )
            if eligibility == "eligible":
                eligible_accounts.append(account)
                continue
            if eligibility == "data_unavailable":
                blocked_by_data = True

        if not eligible_accounts:
            if blocked_by_data and not fresh_account_ids and not latest_primary and not latest_secondary:
                logger.warning(
                    (
                        "Allowing gated model routing with stale additional quota data "
                        "model=%s limit_name=%s candidate_accounts=%s"
                    ),
                    model,
                    limit_name,
                    len(accounts),
                )
                return accounts, None, None
            error_code = ADDITIONAL_QUOTA_DATA_UNAVAILABLE if blocked_by_data else NO_ADDITIONAL_QUOTA_ELIGIBLE_ACCOUNTS
            error_message = (
                f"No fresh additional quota data available for model '{model}'"
                if blocked_by_data
                else f"No accounts with available additional quota for model '{model}'"
            )
            logger.warning(
                (
                    "Blocked gated model routing model=%s limit_name=%s reason=%s "
                    "freshness_since=%s candidate_accounts=%s fresh_accounts=%s"
                ),
                model,
                limit_name,
                error_code,
                fresh_since.isoformat(),
                len(accounts),
                len(fresh_account_ids),
            )
            return ([], error_code, error_message)

        logger.info(
            (
                "Applied gated model routing model=%s limit_name=%s "
                "candidate_accounts=%s fresh_accounts=%s eligible_accounts=%s"
            ),
            model,
            limit_name,
            len(accounts),
            len(fresh_account_ids),
            len(eligible_accounts),
        )
        return eligible_accounts, None, None

    def _prune_runtime(self, accounts: Iterable[Account]) -> None:
        account_ids = {account.id for account in accounts}
        stale_ids = [account_id for account_id in self._runtime if account_id not in account_ids]
        for account_id in stale_ids:
            self._runtime.pop(account_id, None)

    async def _get_account_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._account_locks.get(account_id)
        if lock is not None:
            return lock
        async with self._account_locks_registry_lock:
            lock = self._account_locks.get(account_id)
            if lock is None:
                lock = asyncio.Lock()
                self._account_locks[account_id] = lock
            return lock

    async def _claim_due_probe(
        self,
        states: Iterable[AccountState],
        *,
        now: float | None = None,
        accounts_repo: AccountsRepository | None = None,
    ) -> str | None:
        """Atomically reserve one due PROBING account for recovery traffic."""
        settings = get_settings()
        if not getattr(settings, "soft_drain_enabled", True):
            return None

        current = time.time() if now is None else now
        interval_seconds = float(getattr(settings, "probe_interval_seconds", 30.0))
        candidate_states = list(states)
        probe_states = [state for state in candidate_states if state.health_tier == HEALTH_TIER_PROBING]
        healthy_states = [state for state in candidate_states if state.health_tier == HEALTH_TIER_HEALTHY]
        healthy_available = any(
            select_account(
                [replace(state)],
                now=current,
                allow_backoff_fallback=False,
            ).account
            is not None
            for state in healthy_states
        )
        if not probe_states or not healthy_available:
            return None
        expected_versions = {
            state.account_id: runtime.version
            for state in probe_states
            if (runtime := self._runtime.get(state.account_id)) is not None
        }
        candidates = sorted(
            probe_states,
            key=lambda state: (
                (self._runtime.get(state.account_id) or RuntimeState()).last_selected_at or 0.0,
                state.account_id,
            ),
        )
        for state in candidates:
            lock = await self._get_account_lock(state.account_id)
            async with lock:
                runtime = self._runtime.get(state.account_id)
                if runtime is None or runtime.health_tier != HEALTH_TIER_PROBING:
                    continue
                if runtime.version != expected_versions.get(state.account_id):
                    continue
                if runtime.last_selected_at is not None and current - runtime.last_selected_at < interval_seconds:
                    continue
                if runtime.reset_at is not None and current < runtime.reset_at:
                    continue

                try:
                    if accounts_repo is not None:
                        current_account = await accounts_repo.get_by_id(state.account_id)
                        if current_account is not None:
                            current_account = _clone_account_snapshot(current_account)
                    else:
                        async with self._repo_factory() as repos:
                            current_account = await repos.accounts.get_by_id(state.account_id)
                            if current_account is not None:
                                current_account = _clone_account_snapshot(current_account)
                except Exception:
                    logger.warning(
                        "Unable to verify recovery probe account status account_id=%s",
                        state.account_id,
                        exc_info=True,
                    )
                    return None
                if current_account is None:
                    continue

                persisted_reset_at = float(current_account.reset_at) if current_account.reset_at is not None else None
                persisted_blocked_at = (
                    float(current_account.blocked_at) if current_account.blocked_at is not None else None
                )

                candidate = replace(
                    state,
                    status=current_account.status,
                    deactivation_reason=current_account.deactivation_reason,
                    reset_at=runtime.reset_at if runtime.reset_at is not None else persisted_reset_at,
                    blocked_at=runtime.blocked_at if runtime.blocked_at is not None else persisted_blocked_at,
                    cooldown_until=runtime.cooldown_until,
                    health_tier=runtime.health_tier,
                    last_error_at=runtime.last_error_at,
                    last_selected_at=runtime.last_selected_at,
                    error_count=runtime.error_count,
                )
                eligibility = select_account(
                    [candidate],
                    now=current,
                    allow_backoff_fallback=False,
                    claimed_probe_account_id=state.account_id,
                )
                if eligibility.account is None:
                    continue

                runtime.last_selected_at = current
                runtime.version += 1
                logger.info(
                    "Claimed recovery probe account_id=%s interval_seconds=%.3f",
                    state.account_id,
                    interval_seconds,
                )
                return state.account_id
        return None

    async def _sync_runtime_state_for_account(
        self,
        account: Account,
        state: AccountState,
        *,
        selected: bool = False,
        expected_version: int | None = None,
    ) -> bool:
        lock = await self._get_account_lock(account.id)
        async with lock:
            return self._sync_runtime_state(
                account,
                state,
                selected=selected,
                expected_version=expected_version,
            )

    async def _select_with_stickiness(
        self,
        *,
        states: list[AccountState],
        account_map: dict[str, Account],
        sticky_key: str | None,
        sticky_kind: StickySessionKind | None,
        sticky_tenant_id: str = LEGACY_STICKY_TENANT_ID,
        reallocate_sticky: bool,
        sticky_max_age_seconds: int | None,
        budget_threshold_pct: float = 95.0,
        prefer_earlier_reset_accounts: bool,
        routing_strategy: RoutingStrategy,
        accounts_repo: AccountsRepository | None = None,
        sticky_repo: StickySessionsRepository | None,
        allow_recovery_probe: bool = True,
        prefer_non_kyc: bool = False,
        allow_sticky_mutation: bool = True,
        enforce_sticky_kyc_class: bool = False,
        kyc_requirement: KycRequirement = "any",
        rebind_to_starred_priority: bool = False,
    ) -> SelectionResult:
        if not sticky_key or not sticky_repo:
            return _select_account_preferring_budget_safe(
                states,
                prefer_earlier_reset=prefer_earlier_reset_accounts,
                routing_strategy=routing_strategy,
                budget_threshold_pct=budget_threshold_pct,
                prefer_non_kyc=prefer_non_kyc,
            )
        if sticky_kind is None:
            raise ValueError("sticky_kind is required when sticky_key is provided")

        existing, sticky_lookup_succeeded = await self._safe_get_sticky_account_id(
            sticky_repo,
            sticky_key,
            kind=sticky_kind,
            tenant_id=sticky_tenant_id,
            max_age_seconds=sticky_max_age_seconds,
            allow_mutation=allow_sticky_mutation,
        )

        if (
            existing is not None
            and enforce_sticky_kyc_class
            and kyc_requirement != "any"
            and await self._sticky_account_conflicts_with_kyc_requirement(
                account_id=existing,
                states=states,
                accounts_repo=accounts_repo,
                kyc_requirement=kyc_requirement,
            )
        ):
            if allow_sticky_mutation and reallocate_sticky:
                await self._safe_delete_sticky_session(
                    sticky_repo,
                    sticky_key,
                    kind=sticky_kind,
                    tenant_id=sticky_tenant_id,
                )
                existing = None
            else:
                return SelectionResult(
                    account=None,
                    error_message=_CODEX_SESSION_ACCOUNT_CLASS_CONFLICT_MESSAGE,
                    error_code=CODEX_SESSION_ACCOUNT_CLASS_CONFLICT,
                )

        if (
            allow_recovery_probe
            and sticky_lookup_succeeded
            and existing is None
            and sticky_kind == StickySessionKind.PROMPT_CACHE
        ):
            claimed_probe_account_id = await self._claim_due_probe(
                states,
                accounts_repo=accounts_repo,
            )
            if claimed_probe_account_id is not None:
                recovery = _select_account_preferring_budget_safe(
                    states,
                    prefer_earlier_reset=prefer_earlier_reset_accounts,
                    routing_strategy=routing_strategy,
                    budget_threshold_pct=budget_threshold_pct,
                    claimed_probe_account_id=claimed_probe_account_id,
                    prefer_non_kyc=prefer_non_kyc,
                )
                if recovery.account is not None:
                    return recovery

        # When the pinned account is temporarily unavailable (rate-limited,
        # error backoff) but still in the pool, pick a fallback WITHOUT
        # overwriting the sticky mapping so the next request returns to the
        # original account — and its warm OpenAI prompt cache — once it
        # recovers.  Only reallocate_sticky=True opts in to permanent
        # reassignment.
        persist_fallback = sticky_lookup_succeeded

        if existing:
            pinned = next((state for state in states if state.account_id == existing), None)
            if pinned is not None:
                priority_result: SelectionResult | None = None
                if (
                    routing_strategy == "primary_drain" or rebind_to_starred_priority
                ) and not pinned.primary_drain_priority_enabled:
                    priority_states = [state for state in states if state.primary_drain_priority_enabled]
                    if priority_states:
                        priority_result = select_account(
                            priority_states,
                            prefer_earlier_reset=prefer_earlier_reset_accounts,
                            routing_strategy=routing_strategy,
                            allow_backoff_fallback=False,
                            prefer_non_kyc=prefer_non_kyc,
                        )
                should_rebind_to_primary_drain_priority = (
                    priority_result is not None and priority_result.account is not None
                )
                # Proactively rebind session affinity for prompt-cache and
                # codex sessions once the pinned account is already above the
                # configured budget threshold. That preserves continuity below
                # the threshold while avoiding obvious short-window failures
                # once the session is skating on the edge of exhaustion.
                now = time.time()
                budget_pressured = (
                    sticky_kind in (StickySessionKind.PROMPT_CACHE, StickySessionKind.CODEX_SESSION)
                    and pinned.status != AccountStatus.RATE_LIMITED
                    and _state_above_primary_budget_threshold(pinned, budget_threshold_pct)
                )
                rate_limit_far_away = (
                    sticky_kind == StickySessionKind.PROMPT_CACHE
                    and pinned.status == AccountStatus.RATE_LIMITED
                    and pinned.reset_at is not None
                    and pinned.reset_at - now >= 600  # 10 minutes
                )
                if not (should_rebind_to_primary_drain_priority or budget_pressured or rate_limit_far_away):
                    pinned_result = select_account(
                        [pinned],
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        routing_strategy=routing_strategy,
                        allow_backoff_fallback=False,
                        prefer_non_kyc=prefer_non_kyc,
                    )
                    if pinned_result.account is not None:
                        if allow_sticky_mutation and sticky_max_age_seconds is not None:
                            await self._safe_upsert_sticky_session(
                                sticky_repo,
                                sticky_key,
                                pinned.account_id,
                                kind=sticky_kind,
                                tenant_id=sticky_tenant_id,
                            )
                        return pinned_result
                else:
                    if should_rebind_to_primary_drain_priority:
                        reallocate_sticky = True
                    # Before reallocating, check whether the pool has a
                    # meaningfully better candidate.  When every account
                    # is above the budget threshold, reallocating just
                    # wastes DB writes and destroys prompt-cache locality
                    # (thrashing).
                    if budget_pressured and not should_rebind_to_primary_drain_priority:
                        pool_best = _select_account_preferring_budget_safe(
                            states,
                            prefer_earlier_reset=prefer_earlier_reset_accounts,
                            routing_strategy=routing_strategy,
                            deterministic_probe=True,
                            budget_threshold_pct=budget_threshold_pct,
                            prefer_non_kyc=prefer_non_kyc,
                        )
                        pool_also_exhausted = pool_best.account is not None and (
                            pool_best.account.account_id == pinned.account_id
                            or _state_above_primary_budget_threshold(pool_best.account, budget_threshold_pct)
                        )
                        if pool_also_exhausted:
                            pinned_result = select_account(
                                [pinned],
                                prefer_earlier_reset=prefer_earlier_reset_accounts,
                                routing_strategy=routing_strategy,
                                allow_backoff_fallback=False,
                                prefer_non_kyc=prefer_non_kyc,
                            )
                            if pinned_result.account is not None:
                                if allow_sticky_mutation and sticky_max_age_seconds is not None:
                                    await self._safe_upsert_sticky_session(
                                        sticky_repo,
                                        sticky_key,
                                        pinned.account_id,
                                        kind=sticky_kind,
                                        tenant_id=sticky_tenant_id,
                                    )
                                return pinned_result
                    reallocate_sticky = True
                # Grace period: if the pinned account is rate-limited with a
                # known reset time within a short window, retry selection
                # with a small time advance to preserve prompt cache.
                # A shallow copy is used so the time-advanced selection does
                # not mutate the original state (which is later synced to DB
                # by _sync_state for all accounts).
                if not reallocate_sticky and pinned.status == AccountStatus.RATE_LIMITED:
                    grace_copy = replace(pinned)
                    grace_result = select_account(
                        [grace_copy],
                        now=time.time() + _STICKY_GRACE_PERIOD_SECONDS,
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        routing_strategy=routing_strategy,
                        allow_backoff_fallback=False,
                        prefer_non_kyc=prefer_non_kyc,
                    )
                    if grace_result.account is not None:
                        if allow_sticky_mutation and sticky_max_age_seconds is not None:
                            await self._safe_upsert_sticky_session(
                                sticky_repo,
                                sticky_key,
                                pinned.account_id,
                                kind=sticky_kind,
                                tenant_id=sticky_tenant_id,
                            )
                        return grace_result
                if allow_sticky_mutation and reallocate_sticky:
                    await self._safe_delete_sticky_session(
                        sticky_repo,
                        sticky_key,
                        kind=sticky_kind,
                        tenant_id=sticky_tenant_id,
                    )
                elif pinned.status not in _RECOVERABLE_STATUSES:
                    # Permanently down (PAUSED/DEACTIVATED) — let the
                    # fallback be persisted to rebind the mapping.
                    pass
                elif sticky_max_age_seconds is not None:
                    # TTL-based kind (PROMPT_CACHE): preserve the original
                    # mapping so the next request returns to the warm-cache
                    # account once it recovers.  The TTL will naturally
                    # expire the mapping if recovery takes too long.
                    persist_fallback = False
                # else: durable kind without TTL (CODEX_SESSION) — persist
                # fallback so the session sticks to one account during
                # the outage instead of bouncing across random fallbacks.
            else:
                if allow_sticky_mutation:
                    await self._safe_delete_sticky_session(
                        sticky_repo,
                        sticky_key,
                        kind=sticky_kind,
                        tenant_id=sticky_tenant_id,
                    )

        chosen = _select_account_preferring_budget_safe(
            states,
            prefer_earlier_reset=prefer_earlier_reset_accounts,
            routing_strategy=routing_strategy,
            budget_threshold_pct=budget_threshold_pct,
            prefer_non_kyc=prefer_non_kyc,
        )
        if (
            allow_sticky_mutation
            and persist_fallback
            and chosen.account is not None
            and chosen.account.account_id in account_map
        ):
            await self._safe_upsert_sticky_session(
                sticky_repo,
                sticky_key,
                chosen.account.account_id,
                kind=sticky_kind,
                tenant_id=sticky_tenant_id,
            )
        return chosen

    async def persist_sticky_account(
        self,
        *,
        sticky_key: str,
        account_id: str,
        sticky_kind: StickySessionKind,
        sticky_tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> None:
        """Persist a finalized sticky choice after any outer policy fence commits."""

        async with self._repo_factory() as repos:
            await self._safe_upsert_sticky_session(
                repos.sticky_sessions,
                sticky_key,
                account_id,
                kind=sticky_kind,
                tenant_id=sticky_tenant_id,
            )

    async def lookup_legacy_sticky_account_candidate(
        self,
        *,
        sticky_key: str,
        sticky_kind: StickySessionKind,
        sticky_tenant_id: str,
        legacy_sticky_key: str | None = None,
        sticky_max_age_seconds: int | None = None,
    ) -> str | None:
        """Read a migration-only candidate without trusting it as eligible."""

        if sticky_tenant_id == LEGACY_STICKY_TENANT_ID or sticky_kind not in {
            StickySessionKind.CODEX_SESSION,
            StickySessionKind.PROMPT_CACHE,
        }:
            return None
        try:
            async with self._repo_factory() as repos:
                return await repos.sticky_sessions.get_adoptable_legacy_account_id(
                    sticky_key,
                    kind=sticky_kind,
                    tenant_id=sticky_tenant_id,
                    legacy_key=legacy_sticky_key,
                    max_age_seconds=sticky_max_age_seconds,
                )
        except Exception:
            logger.warning(
                "Legacy sticky candidate lookup failed; continuing without migration affinity key_hash=%s kind=%s",
                _hash_identifier(sticky_key),
                sticky_kind.value,
                exc_info=True,
            )
            return None

    async def adopt_validated_legacy_sticky_account(
        self,
        *,
        sticky_key: str,
        account_id: str,
        sticky_kind: StickySessionKind,
        sticky_tenant_id: str,
        legacy_sticky_key: str | None = None,
        sticky_max_age_seconds: int | None = None,
    ) -> bool:
        """CAS-copy a caller-validated legacy binding into one empty scoped slot."""

        try:
            async with self._repo_factory() as repos:
                adopted = await repos.sticky_sessions.adopt_validated_legacy_binding(
                    sticky_key,
                    account_id,
                    kind=sticky_kind,
                    tenant_id=sticky_tenant_id,
                    legacy_key=legacy_sticky_key,
                    max_age_seconds=sticky_max_age_seconds,
                )
            return adopted is not None
        except Exception:
            logger.warning(
                "Legacy sticky adoption failed; selected account will be revalidated without migration affinity "
                "key_hash=%s account_id=%s kind=%s",
                _hash_identifier(sticky_key),
                account_id,
                sticky_kind.value,
                exc_info=True,
            )
            return False

    @staticmethod
    async def _sticky_account_conflicts_with_kyc_requirement(
        *,
        account_id: str,
        states: list[AccountState],
        accounts_repo: AccountsRepository | None,
        kyc_requirement: KycRequirement,
    ) -> bool:
        expected_kyc = kyc_requirement == "required"
        current_state = next((state for state in states if state.account_id == account_id), None)
        if current_state is not None:
            return current_state.kyc_enabled is not expected_kyc
        if accounts_repo is None:
            return False
        current_account = await accounts_repo.get_by_id(account_id)
        if current_account is None:
            return False
        return current_account.kyc_enabled is not expected_kyc

    async def _sticky_mapping_conflicts_with_kyc_requirement(
        self,
        *,
        sticky_key: str,
        sticky_kind: StickySessionKind,
        sticky_tenant_id: str,
        sticky_max_age_seconds: int | None,
        allow_sticky_mutation: bool,
        states: list[AccountState],
        accounts_repo: AccountsRepository,
        sticky_repo: StickySessionsRepository,
        kyc_requirement: KycRequirement,
    ) -> bool:
        existing, _ = await self._safe_get_sticky_account_id(
            sticky_repo,
            sticky_key,
            kind=sticky_kind,
            tenant_id=sticky_tenant_id,
            max_age_seconds=sticky_max_age_seconds,
            allow_mutation=allow_sticky_mutation,
        )
        if existing is None:
            return False
        return await self._sticky_account_conflicts_with_kyc_requirement(
            account_id=existing,
            states=states,
            accounts_repo=accounts_repo,
            kyc_requirement=kyc_requirement,
        )

    async def _safe_get_sticky_account_id(
        self,
        sticky_repo: StickySessionsRepository,
        sticky_key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
        max_age_seconds: int | None,
        allow_mutation: bool = True,
    ) -> tuple[str | None, bool]:
        try:
            if not allow_mutation:
                return (
                    await sticky_repo.get_account_id(
                        sticky_key,
                        kind=kind,
                        tenant_id=tenant_id,
                        max_age_seconds=max_age_seconds,
                        delete_expired=False,
                    ),
                    True,
                )
            return (
                await sticky_repo.get_account_id(
                    sticky_key,
                    kind=kind,
                    tenant_id=tenant_id,
                    max_age_seconds=max_age_seconds,
                ),
                True,
            )
        except Exception:
            logger.warning(
                "Sticky session lookup failed; continuing without sticky affinity key_hash=%s kind=%s",
                _hash_identifier(sticky_key),
                kind.value,
                exc_info=True,
            )
            return None, False

    async def _safe_upsert_sticky_session(
        self,
        sticky_repo: StickySessionsRepository,
        sticky_key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
    ) -> None:
        try:
            await sticky_repo.upsert(sticky_key, account_id, kind=kind, tenant_id=tenant_id)
        except Exception:
            logger.warning(
                "Sticky session upsert failed; keeping selected account without persistence key_hash=%s "
                "account_id=%s kind=%s",
                _hash_identifier(sticky_key),
                account_id,
                kind.value,
                exc_info=True,
            )

    async def _safe_delete_sticky_session(
        self,
        sticky_repo: StickySessionsRepository,
        sticky_key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
    ) -> None:
        try:
            await sticky_repo.delete(sticky_key, kind=kind, tenant_id=tenant_id)
        except Exception:
            logger.warning(
                "Sticky session delete failed; continuing without deleting stale affinity key_hash=%s kind=%s",
                _hash_identifier(sticky_key),
                kind.value,
                exc_info=True,
            )

    async def mark_rate_limit(self, account: Account, error: UpstreamError) -> None:
        lock = await self._get_account_lock(account.id)
        async with lock:
            state = self._state_for(account)
            handle_rate_limit(state, error)
            self._sync_runtime_state(account, state)
            async with self._repo_factory() as repos:
                await self._persist_state(repos.accounts, account, state)
            self._selection_inputs_cache.invalidate()

    async def mark_quota_exceeded(self, account: Account, error: UpstreamError) -> None:
        lock = await self._get_account_lock(account.id)
        async with lock:
            state = self._state_for(account)
            handle_quota_exceeded(state, error)
            self._sync_runtime_state(account, state)
            async with self._repo_factory() as repos:
                await self._persist_state(repos.accounts, account, state)
            self._selection_inputs_cache.invalidate()

    async def mark_permanent_failure(self, account: Account, error_code: str) -> None:
        lock = await self._get_account_lock(account.id)
        async with lock:
            state = self._state_for(account)
            handle_permanent_failure(state, error_code)
            self._sync_runtime_state(account, state)
            async with self._repo_factory() as repos:
                await self._persist_state(repos.accounts, account, state)
            self._selection_inputs_cache.invalidate()

    async def record_error(self, account: Account) -> None:
        await self.record_errors(account, 1)

    async def record_errors(self, account: Account, count: int) -> None:
        """Record *count* transient errors in a single lock acquisition."""
        if count < 1:
            return
        lock = await self._get_account_lock(account.id)
        async with lock:
            account_snapshot = _clone_account(account)
            state = self._state_for(account)
            state.error_count += count
            state.last_error_at = time.time()
            self._sync_runtime_state(account, state)
            runtime = self._runtime.get(account.id)
            if runtime and runtime.health_tier == HEALTH_TIER_PROBING:
                runtime.probe_success_streak = 0
            async with self._repo_factory() as repos:
                await self._persist_state_if_current(repos.accounts, account_snapshot, state)

    async def record_success(self, account: Account) -> None:
        """Clear transient error state after a successful upstream request."""
        lock = await self._get_account_lock(account.id)
        async with lock:
            runtime = self._runtime.get(account.id)
            if runtime and runtime.error_count > 0:
                runtime.error_count = 0
                runtime.last_error_at = None
                runtime.version += 1
            if runtime and runtime.health_tier == HEALTH_TIER_PROBING:
                runtime.probe_success_streak += 1
                runtime.version += 1

    def _state_for(self, account: Account) -> AccountState:
        runtime = self._runtime.setdefault(account.id, RuntimeState())
        return AccountState(
            account_id=account.id,
            status=account.status,
            used_percent=None,
            reset_at=runtime.reset_at,
            blocked_at=float(account.blocked_at) if account.blocked_at is not None else runtime.blocked_at,
            cooldown_until=runtime.cooldown_until,
            secondary_used_percent=None,
            secondary_reset_at=None,
            last_error_at=runtime.last_error_at,
            last_selected_at=runtime.last_selected_at,
            error_count=runtime.error_count,
            deactivation_reason=account.deactivation_reason,
            plan_type=account.plan_type,
            capacity_credits=usage_core.capacity_for_plan(account.plan_type, "secondary"),
            primary_drain_priority_enabled=bool(getattr(account, "primary_drain_priority_enabled", False)),
        )

    def _sync_runtime_state(
        self,
        account: Account,
        state: AccountState,
        *,
        selected: bool = False,
        expected_version: int | None = None,
    ) -> bool:
        runtime = self._runtime.setdefault(account.id, RuntimeState())
        if expected_version is not None and runtime.version != expected_version:
            if selected:
                runtime.last_selected_at = time.time()
                runtime.version += 1
            return False

        dirty = False
        if runtime.reset_at != state.reset_at:
            runtime.reset_at = state.reset_at
            dirty = True
        if runtime.cooldown_until != state.cooldown_until:
            runtime.cooldown_until = state.cooldown_until
            dirty = True
        if runtime.blocked_at != state.blocked_at:
            runtime.blocked_at = state.blocked_at
            dirty = True
        if runtime.last_error_at != state.last_error_at:
            runtime.last_error_at = state.last_error_at
            dirty = True
        if runtime.error_count != state.error_count:
            runtime.error_count = state.error_count
            dirty = True
        if account.status != state.status:
            dirty = True
        if account.deactivation_reason != state.deactivation_reason:
            dirty = True
        if selected:
            runtime.last_selected_at = time.time()
            dirty = True
        if dirty:
            runtime.version += 1
        return True

    async def _persist_selection_state(
        self,
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[AccountState],
    ) -> set[str]:
        stale_account_ids: set[str] = set()
        for state in states:
            account = account_map.get(state.account_id)
            if account is not None:
                persisted = await self._persist_state_if_current(accounts_repo, account, state)
                if not persisted:
                    stale_account_ids.add(account.id)
        return stale_account_ids

    async def _persist_state(
        self,
        accounts_repo: AccountsRepository,
        account: Account,
        state: AccountState,
    ) -> None:
        reset_at_int = int(state.reset_at) if state.reset_at else None
        blocked_at_int = int(state.blocked_at) if state.blocked_at else None
        status_changed = account.status != state.status
        reason_changed = account.deactivation_reason != state.deactivation_reason
        reset_changed = account.reset_at != reset_at_int
        blocked_changed = account.blocked_at != blocked_at_int

        if status_changed or reason_changed or reset_changed or blocked_changed:
            await accounts_repo.update_status(
                account.id,
                state.status,
                state.deactivation_reason,
                reset_at_int,
                blocked_at=blocked_at_int,
            )
            account.status = state.status
            account.deactivation_reason = state.deactivation_reason
            account.reset_at = reset_at_int
            account.blocked_at = blocked_at_int

    async def _persist_state_if_current(
        self,
        accounts_repo: AccountsRepository,
        account: Account,
        state: AccountState,
    ) -> bool:
        reset_at_int = int(state.reset_at) if state.reset_at else None
        blocked_at_int = int(state.blocked_at) if state.blocked_at else None
        status_changed = account.status != state.status
        reason_changed = account.deactivation_reason != state.deactivation_reason
        reset_changed = account.reset_at != reset_at_int
        blocked_changed = account.blocked_at != blocked_at_int

        if status_changed or reason_changed or reset_changed or blocked_changed:
            updated = await accounts_repo.update_status_if_current(
                account.id,
                state.status,
                state.deactivation_reason,
                reset_at_int,
                blocked_at=blocked_at_int,
                expected_status=account.status,
                expected_deactivation_reason=account.deactivation_reason,
                expected_reset_at=account.reset_at,
                expected_blocked_at=account.blocked_at,
            )
            if updated:
                account.status = state.status
                account.deactivation_reason = state.deactivation_reason
                account.reset_at = reset_at_int
                account.blocked_at = blocked_at_int
            return updated
        return True

    async def _sync_state(
        self,
        accounts_repo: AccountsRepository,
        account: Account,
        state: AccountState,
    ) -> None:
        self._sync_runtime_state(account, state)
        await self._persist_state(accounts_repo, account, state)


def _build_states(
    *,
    accounts: Iterable[Account],
    latest_primary: dict[str, UsageHistory],
    latest_secondary: dict[str, UsageHistory],
    primary_drain_scores: dict[str, float],
    runtime: dict[str, RuntimeState],
    preferred_group_priorities: dict[str, int] | None = None,
    ignore_five_hour_limit: bool = False,
    active_load_by_account: dict[str, float] | None = None,
) -> tuple[list[AccountState], dict[str, Account]]:
    states: list[AccountState] = []
    account_map: dict[str, Account] = {}

    for account in accounts:
        state = _state_from_account(
            account=account,
            primary_entry=latest_primary.get(account.id),
            secondary_entry=latest_secondary.get(account.id),
            runtime=runtime.setdefault(account.id, RuntimeState()),
            group_priority_rank=_account_group_priority_rank(account, preferred_group_priorities),
            primary_drain_score=primary_drain_scores.get(account.id, 0.0),
            ignore_five_hour_limit=ignore_five_hour_limit,
            active_load_ratio=(active_load_by_account or {}).get(account.id, 0.0),
        )
        states.append(state)
        account_map[account.id] = account
    return states, account_map


def _state_from_account(
    *,
    account: Account,
    primary_entry: UsageHistory | None,
    secondary_entry: UsageHistory | None,
    runtime: RuntimeState,
    group_priority_rank: int = 1000000,
    primary_drain_score: float = 0.0,
    ignore_five_hour_limit: bool = False,
    active_load_ratio: float = 0.0,
) -> AccountState:
    primary_used = primary_entry.used_percent if primary_entry else None
    primary_reset = primary_entry.reset_at if primary_entry else None
    primary_window_minutes = primary_entry.window_minutes if primary_entry else None
    effective_secondary_entry = secondary_entry
    primary_row = usage_core.usage_window_row(primary_entry) if primary_entry is not None else None
    secondary_row = usage_core.usage_window_row(secondary_entry) if secondary_entry is not None else None
    # Weekly-only accounts may not emit a dedicated secondary row; treat the
    # weekly primary row as quota-window input for balancer decisions. When
    # both rows exist, prefer the newer weekly snapshot.
    if primary_row is not None and usage_core.should_use_weekly_primary(primary_row, secondary_row):
        effective_secondary_entry = primary_entry
        primary_used = None
        primary_reset = None
        primary_window_minutes = None

    secondary_used = effective_secondary_entry.used_percent if effective_secondary_entry else None
    secondary_reset = effective_secondary_entry.reset_at if effective_secondary_entry else None

    # Use account.reset_at from DB as the authoritative source for runtime reset
    # and to survive process restarts.
    db_reset_at = float(account.reset_at) if account.reset_at else None
    effective_runtime_reset = db_reset_at or runtime.reset_at
    effective_blocked_at = float(account.blocked_at) if account.blocked_at is not None else runtime.blocked_at

    status_for_quota = account.status
    weekly_only_snapshot = (
        primary_used is None
        and effective_secondary_entry is not None
        and usage_core.is_weekly_window_minutes(effective_secondary_entry.window_minutes)
    )
    if (
        status_for_quota == AccountStatus.RATE_LIMITED
        and effective_blocked_at is None
        and (ignore_five_hour_limit or weekly_only_snapshot)
    ):
        status_for_quota = AccountStatus.ACTIVE
        effective_runtime_reset = None

    if (
        account.status == AccountStatus.QUOTA_EXCEEDED
        and effective_runtime_reset is not None
        and effective_runtime_reset > time.time()
        and effective_blocked_at is None
        and effective_secondary_entry is not None
        and _usage_entry_is_recent_enough(effective_secondary_entry.recorded_at)
        and effective_secondary_entry.used_percent is not None
        and float(effective_secondary_entry.used_percent) < 100.0
        and effective_secondary_entry.reset_at is not None
        and float(effective_secondary_entry.reset_at) > effective_runtime_reset
    ):
        effective_runtime_reset = None

    # Clear the runtime reset guard only when a post-block refresh has been
    # observed and the debounce period is over.
    #
    # QUOTA_EXCEEDED uses a persisted blocked_at marker so recovery survives
    # process restarts. RATE_LIMITED keeps the narrower runtime-only behavior,
    # because its cooldown duration is not persisted today.
    cooldown_ready = False
    if account.status == AccountStatus.QUOTA_EXCEEDED:
        cooldown_ready = (
            effective_blocked_at is not None and time.time() >= effective_blocked_at + QUOTA_EXCEEDED_COOLDOWN_SECONDS
        )
    elif (
        runtime.cooldown_until is not None and runtime.cooldown_until <= time.time() and runtime.blocked_at is not None
    ):
        cooldown_ready = True

    if cooldown_ready and effective_blocked_at is not None:
        if account.status == AccountStatus.QUOTA_EXCEEDED:
            freshness_entry = effective_secondary_entry
        elif account.status == AccountStatus.RATE_LIMITED:
            freshness_entry = primary_entry
        else:
            freshness_entry = None
        if freshness_entry and freshness_entry.recorded_at is not None:
            recorded_epoch = freshness_entry.recorded_at.replace(tzinfo=timezone.utc).timestamp()
            if recorded_epoch > effective_blocked_at:
                effective_runtime_reset = None

    primary_entry_after_block = _usage_entry_recorded_after(primary_entry, effective_blocked_at)
    primary_used_for_quota = primary_used
    primary_reset_for_quota = primary_reset
    primary_window_minutes_for_quota = primary_window_minutes
    if ignore_five_hour_limit and not (
        account.status == AccountStatus.RATE_LIMITED and effective_blocked_at is not None
    ):
        primary_used_for_quota = None
        primary_reset_for_quota = None
        primary_window_minutes_for_quota = None
    if (
        account.status == AccountStatus.RATE_LIMITED
        and effective_blocked_at is not None
        and primary_entry is not None
        and not primary_entry_after_block
        and primary_used is not None
        and primary_used < 100.0
    ):
        # A rate-limit error is fresher than this usage row. Do not let an
        # older below-limit snapshot immediately re-enable the same account.
        primary_used_for_quota = None
        primary_reset_for_quota = None
        primary_window_minutes_for_quota = None

    status, used_percent, reset_at = apply_usage_quota(
        status=status_for_quota,
        primary_used=primary_used_for_quota,
        primary_reset=primary_reset_for_quota,
        primary_window_minutes=primary_window_minutes_for_quota,
        runtime_reset=effective_runtime_reset,
        secondary_used=secondary_used,
        secondary_reset=secondary_reset,
    )
    if ignore_five_hour_limit:
        used_percent = None

    next_blocked_at = (
        effective_blocked_at if status in (AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED) else None
    )

    settings = get_settings()
    if getattr(settings, "soft_drain_enabled", True):
        new_tier = evaluate_health_tier(
            AccountState(
                account_id=account.id,
                status=status,
                used_percent=used_percent,
                secondary_used_percent=secondary_used,
                last_error_at=runtime.last_error_at,
                error_count=runtime.error_count,
                health_tier=runtime.health_tier,
            ),
            now=time.time(),
            drain_entered_at=runtime.drain_entered_at,
            probe_success_streak=runtime.probe_success_streak,
            drain_primary_threshold_pct=getattr(settings, "drain_primary_threshold_pct", 85.0),
            drain_error_window_seconds=getattr(settings, "drain_error_window_seconds", 60.0),
            drain_error_count_threshold=getattr(settings, "drain_error_count_threshold", 2),
            probe_quiet_seconds=getattr(settings, "probe_quiet_seconds", 60.0),
            probe_success_streak_required=getattr(settings, "probe_success_streak_required", 3),
        )
        if new_tier == HEALTH_TIER_DRAINING and runtime.health_tier != HEALTH_TIER_DRAINING:
            runtime.drain_entered_at = time.time()
            runtime.probe_success_streak = 0
        if new_tier == HEALTH_TIER_HEALTHY:
            runtime.drain_entered_at = None
            runtime.probe_success_streak = 0
        runtime.health_tier = new_tier
    else:
        new_tier = HEALTH_TIER_HEALTHY
        runtime.drain_entered_at = None
        runtime.probe_success_streak = 0
        runtime.health_tier = HEALTH_TIER_HEALTHY

    return AccountState(
        account_id=account.id,
        status=status,
        used_percent=used_percent,
        reset_at=reset_at,
        blocked_at=next_blocked_at,
        cooldown_until=runtime.cooldown_until,
        secondary_used_percent=secondary_used,
        secondary_reset_at=secondary_reset,
        last_error_at=runtime.last_error_at,
        last_selected_at=runtime.last_selected_at,
        error_count=runtime.error_count,
        deactivation_reason=account.deactivation_reason,
        plan_type=account.plan_type,
        capacity_credits=usage_core.capacity_for_plan(account.plan_type, "secondary"),
        group_priority_rank=group_priority_rank,
        source_rank=account_routing_priority(account),
        configured_priority=account_configured_priority(account),
        health_tier=new_tier,
        primary_drain_score=0.0 if ignore_five_hour_limit else primary_drain_score,
        primary_drain_priority_enabled=bool(getattr(account, "primary_drain_priority_enabled", False)),
        kyc_enabled=bool(getattr(account, "kyc_enabled", False)),
        active_load_ratio=max(0.0, float(active_load_ratio)),
    )


def _build_primary_drain_scores(
    histories_by_account: dict[str, list[UsageHistory]],
    *,
    now: datetime,
) -> dict[str, float]:
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp() if now.tzinfo is None else now.timestamp())
    since_epoch = now_epoch - (_PRIMARY_DRAIN_LOOKBACK_DAYS * 24 * 3600)
    aligned_start = (since_epoch // _PRIMARY_DRAIN_BUCKET_SECONDS) * _PRIMARY_DRAIN_BUCKET_SECONDS
    bucket_count = ((now_epoch - aligned_start) // _PRIMARY_DRAIN_BUCKET_SECONDS) + 1
    scores: dict[str, float] = {}
    for account_id, rows in histories_by_account.items():
        bucket_usage = _primary_drain_bucket_usage(rows, aligned_start, bucket_count)
        if not bucket_usage:
            continue
        recent_streak = 0
        for used_percent in reversed(bucket_usage[:-1]):
            if used_percent < _PRIMARY_DRAIN_FULL_BUCKET_THRESHOLD_PCT:
                break
            recent_streak += 1
        latest_bucket_usage = bucket_usage[-1]
        score = latest_bucket_usage + (recent_streak * 100.0)
        if score > 0.0:
            scores[account_id] = score
    return scores


def _primary_drain_bucket_usage(
    rows: list[UsageHistory],
    aligned_start_epoch: int,
    bucket_count: int,
) -> list[float]:
    bucket_usage = [0.0 for _ in range(bucket_count)]
    last_used_percent = 0.0
    for row in sorted(rows, key=lambda entry: (_usage_recorded_epoch(entry), entry.id or 0)):
        if row.recorded_at is None or row.used_percent is None:
            continue
        recorded_time = (
            row.recorded_at if row.recorded_at.tzinfo is not None else row.recorded_at.replace(tzinfo=timezone.utc)
        )
        bucket_index = int((recorded_time.timestamp() - aligned_start_epoch) // _PRIMARY_DRAIN_BUCKET_SECONDS)
        if bucket_index < 0 or bucket_index >= bucket_count:
            continue
        current_used_percent = max(0.0, min(100.0, float(row.used_percent)))
        if current_used_percent >= last_used_percent:
            bucket_usage[bucket_index] += current_used_percent - last_used_percent
        else:
            bucket_usage[bucket_index] += current_used_percent
        last_used_percent = current_used_percent
    return [max(0.0, min(100.0, value)) for value in bucket_usage]


def _usage_recorded_epoch(entry: UsageHistory) -> float:
    if entry.recorded_at is None:
        return 0.0
    recorded_time = (
        entry.recorded_at if entry.recorded_at.tzinfo is not None else entry.recorded_at.replace(tzinfo=timezone.utc)
    )
    return recorded_time.timestamp()


def _usage_entry_is_recent_enough(recorded_at: datetime | None) -> bool:
    if recorded_at is None:
        return False
    current_time = utcnow()
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    interval_seconds = max(get_settings().usage_refresh_interval_seconds * 2, 180)
    recorded_time = recorded_at if recorded_at.tzinfo is not None else recorded_at.replace(tzinfo=timezone.utc)
    return recorded_time >= current_time - timedelta(seconds=interval_seconds)


def _usage_entry_recorded_after(entry: UsageHistory | None, epoch_seconds: float | None) -> bool:
    if entry is None or entry.recorded_at is None or epoch_seconds is None:
        return False
    recorded_time = (
        entry.recorded_at if entry.recorded_at.tzinfo is not None else entry.recorded_at.replace(tzinfo=timezone.utc)
    )
    return recorded_time.timestamp() > epoch_seconds


def _normalize_group_filter(groups: Collection[str] | None) -> frozenset[str] | None:
    if not groups:
        return None
    normalized = frozenset(group.strip().lower() for group in groups if group and group.strip())
    return normalized or None


def _normalize_group_priorities(group_priorities: dict[str, int] | None) -> dict[str, int]:
    if not group_priorities:
        return {}
    normalized: dict[str, int] = {}
    for group, priority in group_priorities.items():
        name = group.strip().lower()
        if not name:
            continue
        priority_value = int(priority)
        existing = normalized.get(name)
        if existing is None or priority_value < existing:
            normalized[name] = priority_value
    return normalized


def _filter_accounts_for_allowed_groups(
    accounts: list[Account],
    allowed_groups: frozenset[str] | None,
) -> list[Account]:
    if not allowed_groups:
        return accounts
    return [account for account in accounts if account_group_names(account) & allowed_groups]


def _effective_kyc_requirement(
    requirement: KycRequirement,
    *,
    legacy_kyc_only: bool | None,
    legacy_enforcement_enabled: bool,
) -> KycRequirement:
    if requirement not in {"any", "required", "forbidden"}:
        raise ValueError(f"Unsupported KYC requirement: {requirement!r}")
    if requirement != "any" or not legacy_enforcement_enabled or legacy_kyc_only is None:
        return requirement
    return "required" if legacy_kyc_only else "forbidden"


def _filter_accounts_for_kyc_requirement(
    accounts: list[Account],
    requirement: KycRequirement,
) -> list[Account]:
    if requirement == "any":
        return accounts
    expected = requirement == "required"
    return [account for account in accounts if bool(getattr(account, "kyc_enabled", False)) is expected]


def _kyc_requirement_error_message(requirement: KycRequirement) -> str:
    if requirement == "required":
        return "No eligible KYC accounts are available"
    if requirement == "forbidden":
        return "No eligible non-KYC accounts are available"
    return "No available accounts"


def _account_group_priority_rank(account: Account, preferred_group_priorities: dict[str, int] | None) -> int:
    if not preferred_group_priorities:
        return 1000000
    matches = [
        preferred_group_priorities[group]
        for group in account_group_names(account)
        if group in preferred_group_priorities
    ]
    return min(matches) if matches else 1000000


def _filter_accounts_for_service_tier(accounts: list[Account], service_tier: str | None) -> list[Account]:
    canonical_tier = canonicalize_service_tier(service_tier)
    if canonical_tier in {"default", "flex"}:
        return accounts
    return [
        account
        for account in accounts
        if account_supports_service_tier(
            account.plan_type,
            canonical_tier,
            provider_kind=account.provider_kind,
        )
    ]


def _filter_accounts_for_model(accounts: list[Account], model: str) -> list[Account]:
    registry = get_model_registry()
    allowed_plans = registry.plan_types_for_model(model)
    explicit_provider_support = _accounts_have_explicit_provider_support(accounts, model)
    filtered: list[Account] = []
    for account in accounts:
        if account.provider_kind == ACCOUNT_PROVIDER_API_KEY:
            if account.status != AccountStatus.ACTIVE:
                continue
            supports_model = _account_supports_model(account, model)
            if supports_model is False:
                continue
            filtered.append(account)
            continue
        get_acct_models = getattr(registry, "get_account_models", None)
        if callable(get_acct_models) and get_acct_models(account.id) is not None:
            account_support = registry.account_supports_model(account.id, account.plan_type, model)
            if account_support is True:
                filtered.append(account)
            continue
        if explicit_provider_support and not allowed_plans:
            if account.plan_type == "free":
                continue
            filtered.append(account)
            continue
        if allowed_plans is None or account.plan_type in allowed_plans:
            filtered.append(account)
    return filtered


def _accounts_have_explicit_provider_support(accounts: list[Account], model: str) -> bool:
    return any(
        account.provider_kind == ACCOUNT_PROVIDER_API_KEY
        and account.status == AccountStatus.ACTIVE
        and _account_supports_model(account, model) is True
        for account in accounts
    )


def _account_supports_model(account: Account, model: str) -> bool | None:
    if account.provider_kind != ACCOUNT_PROVIDER_API_KEY:
        return None
    supported_models = _supported_models_for_account(account, logger=logger)
    if supported_models is None:
        return None
    return model in supported_models


def _gated_limit_name_for_model(model: str | None) -> str | None:
    return get_additional_quota_key_for_model(model)


def _mapped_model_has_registry_entry(model: str | None) -> bool:
    if model is None:
        return False
    registry = get_model_registry()
    get_snapshot = getattr(registry, "get_snapshot", None)
    if not callable(get_snapshot):
        return False
    snapshot = get_snapshot()
    if snapshot is None:
        return False
    model_plans = getattr(snapshot, "model_plans", None)
    if not isinstance(model_plans, dict):
        return False
    return model.strip().lower() in model_plans


def _clone_account(account: Account) -> Account:
    return _clone_account_snapshot(account)


def _clone_usage_history(entry: UsageHistory) -> UsageHistory:
    data = {column.name: getattr(entry, column.name) for column in UsageHistory.__table__.columns}
    return UsageHistory(**data)


def _overlay_additional_usage(
    base: dict[str, UsageHistory],
    latest: dict[str, AdditionalUsageHistory],
) -> dict[str, UsageHistory]:
    if not latest:
        return base
    merged = dict(base)
    for account_id, entry in latest.items():
        merged[account_id] = _additional_usage_to_usage_history(entry)
    return merged


def _additional_usage_to_usage_history(entry: AdditionalUsageHistory) -> UsageHistory:
    return UsageHistory(
        account_id=entry.account_id,
        used_percent=entry.used_percent,
        reset_at=entry.reset_at,
        window=entry.window,
        window_minutes=entry.window_minutes,
        recorded_at=entry.recorded_at,
    )


def _clone_selection_inputs(selection_inputs: SelectionInputs) -> SelectionInputs:
    return _SelectionInputs(
        accounts=[_clone_account(account) for account in selection_inputs.accounts],
        latest_primary={
            account_id: _clone_usage_history(entry) for account_id, entry in selection_inputs.latest_primary.items()
        },
        latest_secondary={
            account_id: _clone_usage_history(entry) for account_id, entry in selection_inputs.latest_secondary.items()
        },
        primary_drain_scores=(
            None if selection_inputs.primary_drain_scores is None else dict(selection_inputs.primary_drain_scores)
        ),
        runtime_accounts=(
            None
            if selection_inputs.runtime_accounts is None
            else [_clone_account(account) for account in selection_inputs.runtime_accounts]
        ),
        error_message=selection_inputs.error_message,
        error_code=selection_inputs.error_code,
    )


async def _latest_additional_by_key(
    additional_usage_repo,
    quota_key: str,
    window: str,
    *,
    account_ids: list[str] | None = None,
    since: datetime | None = None,
) -> dict[str, AdditionalUsageHistory]:
    resolved_quota_key = canonicalize_additional_quota_key(
        quota_key=quota_key,
        limit_name=quota_key,
    )
    if resolved_quota_key is None:
        return {}
    if hasattr(additional_usage_repo, "latest_by_quota_key"):
        return await additional_usage_repo.latest_by_quota_key(
            resolved_quota_key,
            window,
            account_ids=account_ids,
            since=since,
        )
    return await additional_usage_repo.latest_by_account(
        resolved_quota_key,
        window,
        account_ids=account_ids,
        since=since,
    )


def _additional_usage_fresh_since(now: datetime | None = None) -> datetime:
    from app.core.config.settings import get_settings  # noqa: PLC0415

    current_time = now or utcnow()
    interval_seconds = max(get_settings().usage_refresh_interval_seconds * 2, 180)
    return current_time - timedelta(seconds=interval_seconds)


def _additional_quota_eligibility(
    *,
    account_id: str,
    latest_primary: dict[str, AdditionalUsageHistory],
    latest_secondary: dict[str, AdditionalUsageHistory],
    fresh_primary: dict[str, AdditionalUsageHistory],
    fresh_secondary: dict[str, AdditionalUsageHistory],
) -> str:
    latest_primary_entry = latest_primary.get(account_id)
    latest_secondary_entry = latest_secondary.get(account_id)
    primary_entry = fresh_primary.get(account_id)
    secondary_entry = fresh_secondary.get(account_id)

    if latest_primary_entry is None and latest_secondary_entry is None:
        return "data_unavailable"
    if latest_primary_entry is not None and primary_entry is None:
        return "data_unavailable"
    if latest_secondary_entry is not None and secondary_entry is None:
        return "data_unavailable"

    if primary_entry is not None and _additional_usage_is_exhausted(primary_entry):
        return "quota_exhausted"
    if secondary_entry is not None and _additional_usage_is_exhausted(secondary_entry):
        return "quota_exhausted"
    return "eligible"


def _additional_usage_is_exhausted(entry: AdditionalUsageHistory) -> bool:
    if entry.used_percent is None:
        return False
    if entry.reset_at is not None and int(entry.reset_at) <= int(time.time()):
        return False
    return float(entry.used_percent) >= 100.0


def _state_above_primary_budget_threshold(state: AccountState, budget_threshold_pct: float) -> bool:
    return state.used_percent is not None and state.used_percent > budget_threshold_pct


def _select_account_preferring_budget_safe(
    states: Iterable[AccountState],
    *,
    prefer_earlier_reset: bool,
    routing_strategy: RoutingStrategy,
    budget_threshold_pct: float,
    allow_backoff_fallback: bool = True,
    deterministic_probe: bool = False,
    claimed_probe_account_id: str | None = None,
    prefer_non_kyc: bool = False,
) -> SelectionResult:
    state_list = list(states)
    if claimed_probe_account_id is not None:
        return select_account(
            state_list,
            prefer_earlier_reset=prefer_earlier_reset,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=allow_backoff_fallback,
            deterministic_probe=deterministic_probe,
            claimed_probe_account_id=claimed_probe_account_id,
            prefer_non_kyc=prefer_non_kyc,
        )
    if routing_strategy != "least_loaded" and any(state.primary_drain_priority_enabled for state in state_list):
        return select_account(
            state_list,
            prefer_earlier_reset=prefer_earlier_reset,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=allow_backoff_fallback,
            deterministic_probe=deterministic_probe,
            prefer_non_kyc=prefer_non_kyc,
        )
    if routing_strategy != "primary_drain":
        preferred_states = [
            state for state in state_list if not _state_above_primary_budget_threshold(state, budget_threshold_pct)
        ]
        if preferred_states and len(preferred_states) != len(state_list):
            preferred = select_account(
                preferred_states,
                prefer_earlier_reset=prefer_earlier_reset,
                routing_strategy=routing_strategy,
                allow_backoff_fallback=allow_backoff_fallback,
                deterministic_probe=deterministic_probe,
                prefer_non_kyc=prefer_non_kyc,
            )
            if preferred.account is not None:
                return preferred
    return select_account(
        state_list,
        prefer_earlier_reset=prefer_earlier_reset,
        routing_strategy=routing_strategy,
        allow_backoff_fallback=allow_backoff_fallback,
        deterministic_probe=deterministic_probe,
        prefer_non_kyc=prefer_non_kyc,
    )


def _is_upstream_circuit_breaker_open() -> bool:
    settings = get_settings()
    if not getattr(settings, "circuit_breaker_enabled", False):
        return False
    return are_all_account_circuit_breakers_open()


def _format_degraded_error_message(message: str | None) -> str:
    degradation_status = get_degradation_status()
    reason = degradation_status.get("reason") or "upstream capacity is currently unavailable"
    base_message = message or "Upstream unavailable"
    return f"{base_message}. Service is operating in degraded mode: {reason}"


def _hash_identifier(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()[:12]}"
