"""Unit tests for LoadBalancer._select_with_stickiness cache-affinity fixes.

Covers:
- Fix 1+3: sticky session preservation when pinned account is temporarily down
- Fix 2: grace period for rate-limited accounts with imminent reset
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from app.core.balancer import AccountState, RoutingStrategy
from app.db.models import LEGACY_STICKY_TENANT_ID, Account, AccountStatus, StickySessionKind
from app.modules.proxy.load_balancer import (
    CODEX_SESSION_ACCOUNT_CLASS_CONFLICT,
    KYC_ROUTE_UNAVAILABLE,
    KycRequirement,
    LoadBalancer,
    SelectionInputs,
)
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories

pytestmark = pytest.mark.unit


def _active(
    account_id: str,
    used_percent: float = 10.0,
    *,
    kyc_enabled: bool = False,
    starred: bool = False,
    active_load_ratio: float = 0.0,
) -> AccountState:
    return AccountState(
        account_id,
        AccountStatus.ACTIVE,
        used_percent=used_percent,
        kyc_enabled=kyc_enabled,
        primary_drain_priority_enabled=starred,
        active_load_ratio=active_load_ratio,
    )


def _rate_limited(
    account_id: str,
    reset_at: float | None = None,
    cooldown_until: float | None = None,
    used_percent: float | None = None,
) -> AccountState:
    return AccountState(
        account_id,
        AccountStatus.RATE_LIMITED,
        used_percent=used_percent,
        reset_at=reset_at,
        cooldown_until=cooldown_until,
        error_count=1,
        last_error_at=time.time(),
    )


def _make_sticky_repo(existing_account_id: str | None = None) -> AsyncMock:
    repo = AsyncMock()
    repo.get_account_id = AsyncMock(return_value=existing_account_id)
    repo.upsert = AsyncMock()
    repo.delete = AsyncMock()
    return repo


async def _invoke_stickiness(
    states: list[AccountState],
    sticky_key: str,
    sticky_repo: AsyncMock,
    *,
    sticky_kind: StickySessionKind = StickySessionKind.PROMPT_CACHE,
    sticky_tenant_id: str = LEGACY_STICKY_TENANT_ID,
    reallocate_sticky: bool = False,
    sticky_max_age_seconds: int | None = 600,
    budget_threshold_pct: float = 95.0,
    routing_strategy: RoutingStrategy = "usage_weighted",
    accounts_repo: AsyncMock | None = None,
    allow_sticky_mutation: bool = True,
    enforce_sticky_kyc_class: bool = False,
    kyc_requirement: KycRequirement = "any",
    rebind_to_starred_priority: bool = False,
):
    """Wrapper that calls production LoadBalancer._select_with_stickiness.

    This delegates to the real implementation in LoadBalancer to avoid
    maintaining a replica that can drift from production.
    """

    @asynccontextmanager
    async def mock_repo_factory():
        yield AsyncMock()

    lb = LoadBalancer(mock_repo_factory)
    account_map = {s.account_id: cast(Account, AsyncMock()) for s in states}

    return await lb._select_with_stickiness(
        states=states,
        account_map=account_map,
        sticky_key=sticky_key,
        sticky_kind=sticky_kind,
        sticky_tenant_id=sticky_tenant_id,
        reallocate_sticky=reallocate_sticky,
        sticky_max_age_seconds=sticky_max_age_seconds,
        budget_threshold_pct=budget_threshold_pct,
        prefer_earlier_reset_accounts=False,
        routing_strategy=routing_strategy,
        accounts_repo=accounts_repo,
        sticky_repo=sticky_repo,
        allow_sticky_mutation=allow_sticky_mutation,
        enforce_sticky_kyc_class=enforce_sticky_kyc_class,
        kyc_requirement=kyc_requirement,
        rebind_to_starred_priority=rebind_to_starred_priority,
    )


@pytest.mark.asyncio
async def test_operator_override_rebinds_existing_ordinary_affinity_to_starred_account() -> None:
    repo = _make_sticky_repo(existing_account_id="ordinary-non-kyc")

    result = await _invoke_stickiness(
        [
            _active("ordinary-non-kyc"),
            _active("starred-kyc", kyc_enabled=True, starred=True),
        ],
        "canonical-session-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:policy",
        sticky_max_age_seconds=None,
        rebind_to_starred_priority=True,
    )

    assert result.account is not None
    assert result.account.account_id == "starred-kyc"
    repo.delete.assert_awaited_once_with(
        "canonical-session-key",
        kind=StickySessionKind.CODEX_SESSION,
        tenant_id="tenant:policy",
    )


@pytest.mark.asyncio
async def test_least_loaded_preserves_eligible_sticky_affinity() -> None:
    repo = _make_sticky_repo(existing_account_id="busy-pinned")

    result = await _invoke_stickiness(
        [
            _active("busy-pinned", active_load_ratio=0.75),
            _active("idle", active_load_ratio=0.0),
        ],
        "canonical-session-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:policy",
        sticky_max_age_seconds=None,
        routing_strategy="least_loaded",
    )

    assert result.account is not None
    assert result.account.account_id == "busy-pinned"
    repo.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_fenced_sticky_selection_is_read_only_until_outer_commit() -> None:
    repo = _make_sticky_repo(existing_account_id="removed-account")

    result = await _invoke_stickiness(
        [_active("replacement")],
        "canonical-session-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:policy",
        sticky_max_age_seconds=None,
        allow_sticky_mutation=False,
    )

    assert result.account is not None
    assert result.account.account_id == "replacement"
    repo.get_account_id.assert_awaited_once_with(
        "canonical-session-key",
        kind=StickySessionKind.CODEX_SESSION,
        tenant_id="tenant:policy",
        max_age_seconds=None,
        delete_expired=False,
    )
    repo.delete.assert_not_awaited()
    repo.upsert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kyc_requirement", "sticky_kyc", "eligible_kyc"),
    [("required", False, True), ("forbidden", True, False)],
)
async def test_established_class_conflicting_sticky_fails_closed_without_mutation(
    kyc_requirement: KycRequirement,
    sticky_kyc: bool,
    eligible_kyc: bool,
) -> None:
    repo = _make_sticky_repo(existing_account_id="conflicting-account")
    accounts_repo = AsyncMock()
    accounts_repo.get_by_id.return_value = Account(
        id="conflicting-account",
        email="conflicting@example.com",
        plan_type="pro",
        kyc_enabled=sticky_kyc,
    )

    result = await _invoke_stickiness(
        [_active("eligible-account", kyc_enabled=eligible_kyc)],
        "canonical-session-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:policy",
        sticky_max_age_seconds=None,
        accounts_repo=accounts_repo,
        allow_sticky_mutation=False,
        enforce_sticky_kyc_class=True,
        kyc_requirement=kyc_requirement,
    )

    assert result.account is None
    assert result.error_code == CODEX_SESSION_ACCOUNT_CLASS_CONFLICT
    accounts_repo.get_by_id.assert_awaited_once_with("conflicting-account")
    repo.delete.assert_not_awaited()
    repo.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_warning_promoted_session_discards_conflicting_sticky_before_kyc_selection() -> None:
    repo = _make_sticky_repo(existing_account_id="former-non-kyc")
    accounts_repo = AsyncMock()
    accounts_repo.get_by_id.return_value = Account(
        id="former-non-kyc",
        email="former@example.com",
        plan_type="pro",
        kyc_enabled=False,
    )

    result = await _invoke_stickiness(
        [_active("eligible-kyc", kyc_enabled=True)],
        "canonical-session-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:policy",
        reallocate_sticky=True,
        sticky_max_age_seconds=None,
        accounts_repo=accounts_repo,
        allow_sticky_mutation=True,
        enforce_sticky_kyc_class=True,
        kyc_requirement="required",
    )

    assert result.account is not None
    assert result.account.account_id == "eligible-kyc"
    repo.delete.assert_awaited_once_with(
        "canonical-session-key",
        kind=StickySessionKind.CODEX_SESSION,
        tenant_id="tenant:policy",
    )


@pytest.mark.asyncio
async def test_conflicting_sticky_precedes_empty_required_kyc_pool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_sticky_repo(existing_account_id="conflicting-account")
    accounts_repo = AsyncMock()
    accounts_repo.get_by_id.return_value = Account(
        id="conflicting-account",
        email="conflicting@example.com",
        plan_type="pro",
        kyc_enabled=False,
    )

    @asynccontextmanager
    async def repo_factory() -> AsyncIterator[ProxyRepositories]:
        yield cast(
            ProxyRepositories,
            SimpleNamespace(accounts=accounts_repo, sticky_sessions=repo),
        )

    balancer = LoadBalancer(cast(ProxyRepoFactory, repo_factory))
    monkeypatch.setattr(
        balancer,
        "_load_selection_inputs",
        AsyncMock(
            return_value=SelectionInputs(
                accounts=[],
                latest_primary={},
                latest_secondary={},
                error_message="No eligible KYC-enabled accounts are available",
                error_code=KYC_ROUTE_UNAVAILABLE,
            )
        ),
    )

    selection = await balancer.select_account(
        sticky_key="canonical-session-key",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:policy",
        sticky_max_age_seconds=None,
        kyc_requirement="required",
        allow_sticky_mutation=False,
        enforce_sticky_kyc_class=True,
    )

    assert selection.account is None
    assert selection.error_code == CODEX_SESSION_ACCOUNT_CLASS_CONFLICT
    repo.delete.assert_not_awaited()
    repo.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_sticky_key_and_kind_are_isolated_by_tenant() -> None:
    bindings = {
        ("tenant:a", "shared-key", StickySessionKind.CODEX_SESSION): "a",
        ("tenant:b", "shared-key", StickySessionKind.CODEX_SESSION): "b",
    }
    repo = _make_sticky_repo()

    async def get_account_id(
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
        max_age_seconds: int | None = None,
    ) -> str | None:
        del max_age_seconds
        return bindings.get((tenant_id, key, kind))

    async def upsert(
        key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
    ) -> None:
        bindings[(tenant_id, key, kind)] = account_id

    repo.get_account_id.side_effect = get_account_id
    repo.upsert.side_effect = upsert
    states = [_active("a", used_percent=90.0), _active("b", used_percent=10.0)]

    tenant_a = await _invoke_stickiness(
        states,
        "shared-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:a",
        sticky_max_age_seconds=None,
    )
    tenant_b = await _invoke_stickiness(
        states,
        "shared-key",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="tenant:b",
        sticky_max_age_seconds=None,
    )

    assert tenant_a.account is not None
    assert tenant_a.account.account_id == "a"
    assert tenant_b.account is not None
    assert tenant_b.account.account_id == "b"
    assert bindings[("tenant:a", "shared-key", StickySessionKind.CODEX_SESSION)] == "a"
    assert bindings[("tenant:b", "shared-key", StickySessionKind.CODEX_SESSION)] == "b"


@pytest.mark.asyncio
async def test_sticky_helpers_forward_custom_tenant_and_default_legacy_namespace() -> None:
    custom_repo = _make_sticky_repo(existing_account_id="removed")

    result = await _invoke_stickiness(
        [_active("replacement")],
        "shared-key",
        custom_repo,
        sticky_tenant_id="tenant:custom",
    )

    assert result.account is not None
    assert result.account.account_id == "replacement"
    custom_repo.get_account_id.assert_awaited_once_with(
        "shared-key",
        kind=StickySessionKind.PROMPT_CACHE,
        tenant_id="tenant:custom",
        max_age_seconds=600,
    )
    custom_repo.delete.assert_awaited_once_with(
        "shared-key",
        kind=StickySessionKind.PROMPT_CACHE,
        tenant_id="tenant:custom",
    )
    custom_repo.upsert.assert_awaited_once_with(
        "shared-key",
        "replacement",
        kind=StickySessionKind.PROMPT_CACHE,
        tenant_id="tenant:custom",
    )

    legacy_repo = _make_sticky_repo(existing_account_id=None)
    await _invoke_stickiness([_active("legacy")], "legacy-key", legacy_repo)

    legacy_repo.get_account_id.assert_awaited_once_with(
        "legacy-key",
        kind=StickySessionKind.PROMPT_CACHE,
        tenant_id=LEGACY_STICKY_TENANT_ID,
        max_age_seconds=600,
    )
    legacy_repo.upsert.assert_awaited_once_with(
        "legacy-key",
        "legacy",
        kind=StickySessionKind.PROMPT_CACHE,
        tenant_id=LEGACY_STICKY_TENANT_ID,
    )


# ---------------------------------------------------------------------------
# Fix 1+3: sticky session is preserved when pinned account is temporarily down
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_does_not_overwrite_sticky_when_pinned_rate_limited():
    """When the pinned account is rate-limited, a fallback is returned but the
    sticky mapping must NOT be overwritten — so the next request can return to
    the original account once it recovers."""
    now = time.time()
    acc_a = _rate_limited("a", cooldown_until=now + 60)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.upsert.assert_not_called()
    repo.delete.assert_not_called()


@pytest.mark.asyncio
async def test_all_accounts_unavailable_does_not_overwrite_sticky():
    """When the pinned account is down AND no fallback is available,
    the sticky mapping must still be preserved (not deleted or overwritten)."""
    now = time.time()
    acc_a = _rate_limited("a", cooldown_until=now + 60)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is None
    repo.upsert.assert_not_called()
    repo.delete.assert_not_called()


@pytest.mark.asyncio
async def test_fallback_overwrites_sticky_when_reallocate_sticky_true():
    """With reallocate_sticky=True (STICKY_THREAD), the sticky session IS
    deleted and the fallback IS persisted."""
    now = time.time()
    acc_a = _rate_limited("a", cooldown_until=now + 60)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        sticky_kind=StickySessionKind.STICKY_THREAD,
        reallocate_sticky=True,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once()
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.STICKY_THREAD, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_sticky_upsert_failure_does_not_block_selected_account():
    acc_a = _active("a")
    repo = _make_sticky_repo(existing_account_id=None)
    repo.upsert.side_effect = RuntimeError("sticky store unavailable")

    result = await _invoke_stickiness(
        [acc_a],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_sticky_preserved_then_returns_to_original_on_recovery():
    """After a temporary fallback (without overwrite), the NEXT request
    returns to the original account once it recovers."""
    now = time.time()

    # Request 1: pinned account is rate-limited → fallback to b
    acc_a_down = _rate_limited("a", cooldown_until=now + 60)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    r1 = await _invoke_stickiness(
        [acc_a_down, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )
    assert r1.account is not None
    assert r1.account.account_id == "b"
    repo.upsert.assert_not_called()

    # Request 2: original account is back to active
    acc_a_up = _active("a", used_percent=5.0)
    acc_b2 = _active("b", used_percent=20.0)
    repo2 = _make_sticky_repo(existing_account_id="a")

    r2 = await _invoke_stickiness(
        [acc_a_up, acc_b2],
        "key1",
        repo2,
        reallocate_sticky=False,
    )
    assert r2.account is not None
    assert r2.account.account_id == "a"


@pytest.mark.asyncio
async def test_sticky_deleted_when_pinned_account_removed_from_pool():
    """When the pinned account is no longer in the account pool (deleted),
    the sticky session IS deleted and a new mapping IS persisted."""
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_primary_drain_rebinds_non_priority_sticky_to_available_priority():
    acc_a = _active("a", used_percent=5.0)
    acc_b = _active("b", used_percent=80.0)
    acc_b.primary_drain_priority_enabled = True
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        routing_strategy="primary_drain",
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_primary_drain_sticky_falls_back_when_priority_rate_limited():
    now = time.time()
    acc_a = _active("a", used_percent=5.0)
    acc_b = _rate_limited("b", reset_at=now + 300)
    acc_b.primary_drain_priority_enabled = True
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        routing_strategy="primary_drain",
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


# ---------------------------------------------------------------------------
# Pool exhaustion guard — prevent thrashing when all accounts are depleted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_accounts_exhausted_keeps_pinned_no_thrashing():
    acc_a = _active("a", used_percent=96.0)
    acc_b = _active("b", used_percent=97.0)
    acc_c = _active("c", used_percent=98.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b, acc_c],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_pool_exhausted_but_better_candidate_exists_reallocates():
    acc_a = _active("a", used_percent=96.0)
    acc_b = _active("b", used_percent=50.0)
    acc_c = _active("c", used_percent=97.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b, acc_c],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_high_waterline_pool_health_check_prefers_budget_safe_candidate():
    now = time.time()
    acc_a = AccountState("a", AccountStatus.ACTIVE, used_percent=96.0, last_selected_at=now - 10)
    acc_b = AccountState("b", AccountStatus.ACTIVE, used_percent=50.0, last_selected_at=now - 1)
    acc_c = AccountState("c", AccountStatus.ACTIVE, used_percent=97.0, last_selected_at=now - 100)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b, acc_c],
        "key-round-robin",
        repo,
        reallocate_sticky=False,
        routing_strategy="high_waterline",
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with(
        "key-round-robin", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )
    repo.upsert.assert_called_once_with(
        "key-round-robin", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_capacity_weighted_pool_health_check_prefers_budget_safe_candidate():
    acc_a = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=96.0,
        secondary_used_percent=96.0,
        plan_type="pro",
        capacity_credits=151200.0,
    )
    acc_b = AccountState(
        "b",
        AccountStatus.ACTIVE,
        used_percent=50.0,
        secondary_used_percent=50.0,
        plan_type="free",
        capacity_credits=1134.0,
    )
    acc_c = AccountState(
        "c",
        AccountStatus.ACTIVE,
        used_percent=97.0,
        secondary_used_percent=97.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b, acc_c],
        "key-capacity-weighted",
        repo,
        reallocate_sticky=False,
        routing_strategy="capacity_weighted",
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with(
        "key-capacity-weighted", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )
    repo.upsert.assert_called_once_with(
        "key-capacity-weighted", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_pool_exhausted_single_account_keeps_pinned():
    acc_a = _active("a", used_percent=96.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_pool_exhausted_with_custom_threshold():
    acc_a = _active("a", used_percent=85.0)
    acc_b = _active("b", used_percent=88.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
        budget_threshold_pct=80.0,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_weekly_usage_does_not_trigger_sticky_budget_reallocation() -> None:
    acc_a = AccountState("a", AccountStatus.ACTIVE, used_percent=None, secondary_used_percent=96.0)
    acc_b = AccountState("b", AccountStatus.ACTIVE, used_percent=None, secondary_used_percent=50.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "weekly-affinity",
        repo,
        reallocate_sticky=False,
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "weekly-affinity", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_weekly_usage_does_not_trigger_fresh_budget_safe_prefilter() -> None:
    acc_a = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=None,
        secondary_used_percent=96.0,
        active_load_ratio=0.0,
    )
    acc_b = AccountState(
        "b",
        AccountStatus.ACTIVE,
        used_percent=None,
        secondary_used_percent=50.0,
        active_load_ratio=1.0,
    )
    repo = _make_sticky_repo(existing_account_id=None)

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "weekly-fresh",
        repo,
        routing_strategy="least_loaded",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.upsert.assert_called_once_with(
        "weekly-fresh", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_pool_exhausted_candidate_with_none_usage_triggers_reallocation():
    acc_a = _active("a", used_percent=96.0)
    acc_b = AccountState("b", AccountStatus.ACTIVE, used_percent=None)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_first_request_creates_sticky_mapping():
    """When no existing sticky mapping exists, the chosen account is persisted."""
    acc_a = _active("a", used_percent=10.0)
    acc_b = _active("b", used_percent=50.0)
    repo = _make_sticky_repo(existing_account_id=None)

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


# ---------------------------------------------------------------------------
# Fix 2: grace period for rate-limited pinned accounts with known reset_at
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grace_period_returns_pinned_when_reset_imminent():
    """When the pinned account is RATE_LIMITED but resets within the grace
    window, it should be returned optimistically (not the fallback)."""
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 5)  # resets in 5s < grace 10s
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_grace_period_keeps_rate_limited_pinned_account_even_when_usage_is_100_pct():
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 5, used_percent=100.0)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_grace_period_skipped_when_reset_far_away():
    """When the reset_at is well beyond the grace window, the grace period
    should NOT trigger — a fallback should be used instead."""
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 300)  # 5 minutes away
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.upsert.assert_not_called()


@pytest.mark.asyncio
async def test_grace_period_skipped_for_active_with_cooldown():
    """Accounts that apply_usage_quota resets to ACTIVE (with cooldown still
    active) must NOT be returned via the grace period — this avoids bypassing
    error-handling cooldowns."""
    now = time.time()
    # Simulates the apply_usage_quota path: status=ACTIVE, cooldown set
    acc_a = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        cooldown_until=now + 2,
        error_count=1,
        last_error_at=now,
    )
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"


@pytest.mark.asyncio
async def test_grace_period_not_applied_for_reallocate_sticky():
    """Grace period only applies when reallocate_sticky=False."""
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 5)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        sticky_kind=StickySessionKind.STICKY_THREAD,
        reallocate_sticky=True,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once()


@pytest.mark.asyncio
async def test_grace_period_skipped_when_no_reset_at():
    """When the pinned account is RATE_LIMITED but has no reset_at (unknown
    recovery time), the grace period should not fire."""
    now = time.time()
    acc_a = _rate_limited("a", reset_at=None, cooldown_until=now + 2)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.upsert.assert_not_called()


# ---------------------------------------------------------------------------
# PR review issue 1: permanently down accounts must rebind sticky session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paused_pinned_account_persists_fallback():
    """PAUSED is permanent — the fallback MUST be persisted so the sticky
    session is rebound instead of pointing at a dead account forever."""
    acc_a = AccountState("a", AccountStatus.PAUSED)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_deactivated_pinned_account_persists_fallback():
    """DEACTIVATED is permanent — same rebind behaviour as PAUSED."""
    acc_a = AccountState("a", AccountStatus.DEACTIVATED, deactivation_reason="token expired")
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


# ---------------------------------------------------------------------------
# PR review issue 2: grace period must not mutate original state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grace_period_does_not_mutate_original_state():
    """The grace-period select_account call must operate on a copy so the
    original AccountState (synced to DB later) is not prematurely flipped
    to ACTIVE."""
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 5)  # within grace window
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    original_status = acc_a.status
    original_reset_at = acc_a.reset_at

    await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert acc_a.status == original_status
    assert acc_a.reset_at == original_reset_at


@pytest.mark.asyncio
async def test_codex_session_persists_fallback_during_outage():
    """CODEX_SESSION is durable (no TTL). When the pinned account is
    temporarily down, the fallback MUST be persisted so the session
    sticks to one account instead of bouncing across random fallbacks."""
    now = time.time()
    acc_a = _rate_limited("a", cooldown_until=now + 60)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "session_123",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.upsert.assert_called_once_with(
        "session_123", "b", kind=StickySessionKind.CODEX_SESSION, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_rate_limit_far_away_does_not_reallocate_codex_session_affinity():
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 1200)
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "session_123",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "session_123", "b", kind=StickySessionKind.CODEX_SESSION, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_rate_limit_far_away_without_fallback_preserves_codex_session_affinity():
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 1200)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a],
        "session_123",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    )

    assert result.account is None
    repo.delete.assert_not_called()
    repo.upsert.assert_not_called()


@pytest.mark.asyncio
async def test_budget_exhaustion_triggers_reallocation():
    """When the pinned account has < 5% budget remaining (used_percent >= 95%),
    it should be reallocated to a different account."""
    acc_a = _active("a", used_percent=96.0)  # 96% used = < 4% remaining
    acc_b = _active("b", used_percent=50.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_budget_threshold_80_triggers_at_85_percent():
    acc_a = _active("a", used_percent=85.0)
    acc_b = _active("b", used_percent=50.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
        budget_threshold_pct=80.0,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_budget_threshold_95_no_reallocation_at_85_percent():
    acc_a = _active("a", used_percent=85.0)
    acc_b = _active("b", used_percent=50.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "a"
    repo.delete.assert_not_called()
    repo.upsert.assert_called_once_with(
        "key1", "a", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_budget_threshold_reallocates_codex_session_affinity():
    acc_a = _active("a", used_percent=96.0)
    acc_b = _active("b", used_percent=50.0)
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "codex-session-123",
        repo,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with(
        "codex-session-123", kind=StickySessionKind.CODEX_SESSION, tenant_id=LEGACY_STICKY_TENANT_ID
    )
    repo.upsert.assert_called_once_with(
        "codex-session-123", "b", kind=StickySessionKind.CODEX_SESSION, tenant_id=LEGACY_STICKY_TENANT_ID
    )


@pytest.mark.asyncio
async def test_rate_limit_far_away_triggers_reallocation():
    """When the pinned account's rate limit reset is more than 10 minutes away,
    it should be reallocated to avoid waiting."""
    now = time.time()
    acc_a = _rate_limited("a", reset_at=now + 900)  # resets in 15 minutes > 10 min threshold
    acc_b = _active("b")
    repo = _make_sticky_repo(existing_account_id="a")

    result = await _invoke_stickiness(
        [acc_a, acc_b],
        "key1",
        repo,
        reallocate_sticky=False,
    )

    assert result.account is not None
    assert result.account.account_id == "b"
    repo.delete.assert_called_once_with("key1", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID)
    repo.upsert.assert_called_once_with(
        "key1", "b", kind=StickySessionKind.PROMPT_CACHE, tenant_id=LEGACY_STICKY_TENANT_ID
    )
