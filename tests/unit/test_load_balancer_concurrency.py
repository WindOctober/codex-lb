from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.balancer.logic import HEALTH_TIER_HEALTHY, HEALTH_TIER_PROBING, AccountState
from app.core.crypto import TokenEncryptor
from app.db.models import LEGACY_STICKY_TENANT_ID, Account, AccountStatus, Base, StickySessionKind, UsageHistory
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.load_balancer import LoadBalancer, RuntimeState
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories

pytestmark = pytest.mark.unit


def _make_account(account_id: str) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime.now(tz=timezone.utc),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


class _StubAccountsRepository:
    def __init__(self, accounts: list[Account]) -> None:
        self._accounts = accounts

    async def list_accounts(self) -> list[Account]:
        return list(self._accounts)

    async def get_by_id(self, account_id: str) -> Account | None:
        return next((account for account in self._accounts if account.id == account_id), None)

    async def update_status(self, *args: Any, **kwargs: Any) -> bool:
        del args, kwargs
        return True

    async def update_status_if_current(self, *args: Any, **kwargs: Any) -> bool:
        del args, kwargs
        return True


class _StubUsageRepository:
    def __init__(self, primary: dict[str, UsageHistory], secondary: dict[str, UsageHistory]) -> None:
        self._primary = primary
        self._secondary = secondary

    async def latest_by_account(self, window: str | None = None) -> dict[str, UsageHistory]:
        if window == "secondary":
            return self._secondary
        return self._primary


class _StubStickySessionsRepository:
    def __init__(self, existing_account_id: str | None = None) -> None:
        self.existing_account_id = existing_account_id
        self.lookup_error: Exception | None = None
        self.upserts: list[tuple[str, str, StickySessionKind]] = []
        self.deletes: list[tuple[str, StickySessionKind | None]] = []

    async def get_account_id(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
        max_age_seconds: int | None = None,
    ) -> str | None:
        del key, kind, tenant_id, max_age_seconds
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.existing_account_id

    async def upsert(
        self,
        key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> Any:
        del tenant_id
        self.upserts.append((key, account_id, kind))
        return None

    async def delete(
        self,
        key: str,
        *,
        kind: StickySessionKind | None = None,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> bool:
        del tenant_id
        self.deletes.append((key, kind))
        return True


@asynccontextmanager
async def _repo_factory(
    accounts_repo: _StubAccountsRepository,
    usage_repo: _StubUsageRepository,
    sticky_repo: _StubStickySessionsRepository | None = None,
) -> AsyncIterator[ProxyRepositories]:
    yield ProxyRepositories(
        accounts=cast(Any, accounts_repo),
        usage=cast(Any, usage_repo),
        request_logs=object(),  # type: ignore[arg-type]
        sticky_sessions=cast(Any, sticky_repo or _StubStickySessionsRepository()),
        api_keys=object(),  # type: ignore[arg-type]
        additional_usage=object(),  # type: ignore[arg-type]
    )


def _usage_row(entry_id: int, account_id: str, *, window: str, reset_at: int) -> UsageHistory:
    return UsageHistory(
        id=entry_id,
        account_id=account_id,
        recorded_at=datetime.now(tz=timezone.utc),
        window=window,
        used_percent=10.0,
        reset_at=reset_at,
        window_minutes=5 if window == "primary" else 60,
    )


def _probe_balancer(
    suffix: str,
    *,
    existing_sticky_account_id: str | None = None,
) -> tuple[LoadBalancer, Account, Account, _StubStickySessionsRepository, _StubAccountsRepository]:
    now_epoch = int(datetime.now(tz=timezone.utc).timestamp())
    probe = _make_account(f"probe-{suffix}")
    healthy = _make_account(f"healthy-{suffix}")
    accounts_repo = _StubAccountsRepository([probe, healthy])
    usage_repo = _StubUsageRepository(
        primary={
            probe.id: _usage_row(1, probe.id, window="primary", reset_at=now_epoch + 300),
            healthy.id: _usage_row(2, healthy.id, window="primary", reset_at=now_epoch + 300),
        },
        secondary={
            probe.id: _usage_row(3, probe.id, window="secondary", reset_at=now_epoch + 3600),
            healthy.id: _usage_row(4, healthy.id, window="secondary", reset_at=now_epoch + 3600),
        },
    )
    sticky_repo = _StubStickySessionsRepository(existing_sticky_account_id)
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    balancer._runtime[probe.id] = RuntimeState(health_tier=HEALTH_TIER_PROBING)
    return balancer, probe, healthy, sticky_repo, accounts_repo


@pytest.mark.asyncio
async def test_select_account_100_concurrent_calls_avoid_serial_persist_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_epoch = int(datetime.now(tz=timezone.utc).timestamp())
    account_a = _make_account("acc-concurrency-a")
    account_b = _make_account("acc-concurrency-b")

    accounts_repo = _StubAccountsRepository([account_a, account_b])
    usage_repo = _StubUsageRepository(
        primary={
            account_a.id: _usage_row(1, account_a.id, window="primary", reset_at=now_epoch + 300),
            account_b.id: _usage_row(2, account_b.id, window="primary", reset_at=now_epoch + 300),
        },
        secondary={
            account_a.id: _usage_row(3, account_a.id, window="secondary", reset_at=now_epoch + 3600),
            account_b.id: _usage_row(4, account_b.id, window="secondary", reset_at=now_epoch + 3600),
        },
    )

    original_persist = LoadBalancer._persist_selection_state

    async def slow_persist(self: LoadBalancer, *args: Any, **kwargs: Any) -> set[str]:
        await asyncio.sleep(0.01)
        return await original_persist(self, *args, **kwargs)

    monkeypatch.setattr(LoadBalancer, "_persist_selection_state", slow_persist)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo))

    start = time.perf_counter()
    results = await asyncio.gather(*(balancer.select_account() for _ in range(100)))
    elapsed = time.perf_counter() - start

    # The injected persist delay is 10ms per state, and each selection persists
    # two states. A fully serialized implementation would therefore take about
    # 2.0s for 100 selections. Allow extra scheduler slack for shared CI
    # runners, but still require a comfortably sub-serialized runtime.
    assert elapsed < 1.25, f"Expected <1.25s for 100 concurrent selections, got {elapsed:.3f}s"
    assert all(result.account is not None for result in results)


@pytest.mark.asyncio
async def test_record_error_updates_are_atomic_with_per_account_lock() -> None:
    account = _make_account("acc-error-atomic")
    accounts_repo = _StubAccountsRepository([account])
    usage_repo = _StubUsageRepository(primary={}, secondary={})
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo))

    await asyncio.gather(*(balancer.record_error(account) for _ in range(50)))

    runtime = balancer._runtime[account.id]
    assert runtime.error_count == 50
    assert runtime.last_error_at is not None


@pytest.mark.asyncio
async def test_claim_due_probe_is_atomic_for_one_account_under_concurrency() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("claim-atomic")
    states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]

    claims = await asyncio.gather(*(balancer._claim_due_probe(states, now=1000.0) for _ in range(100)))

    assert claims.count(probe.id) == 1
    assert claims.count(None) == 99
    assert balancer._runtime[probe.id].last_selected_at == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_claim_due_probe_enforces_interval_boundary() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("claim-boundary")
    states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]

    assert await balancer._claim_due_probe(states, now=1000.0) == probe.id
    assert await balancer._claim_due_probe(states, now=1029.999) is None
    assert await balancer._claim_due_probe(states, now=1030.0) == probe.id


@pytest.mark.asyncio
async def test_claim_due_probe_freezes_current_account_before_repository_rollback() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    probe = _make_account("probe-repository-rollback")
    healthy = _make_account("healthy-repository-rollback")
    async with session_maker() as session:
        session.add_all((probe, healthy))
        await session.commit()

    @asynccontextmanager
    async def repository_factory() -> AsyncIterator[ProxyRepositories]:
        session = session_maker()
        try:
            yield cast(
                ProxyRepositories,
                SimpleNamespace(accounts=AccountsRepository(session)),
            )
        finally:
            if session.in_transaction():
                await session.rollback()
            await session.close()

    balancer = LoadBalancer(cast(ProxyRepoFactory, repository_factory))
    balancer._runtime[probe.id] = RuntimeState(health_tier=HEALTH_TIER_PROBING)
    states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]
    try:
        claimed_account_id = await balancer._claim_due_probe(states, now=1000.0)
    finally:
        await engine.dispose()

    assert claimed_account_id == probe.id
    assert balancer._runtime[probe.id].last_selected_at == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_claim_due_probe_rechecks_live_runtime_eligibility() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("claim-live-eligibility")
    balancer._runtime[probe.id] = RuntimeState(
        health_tier=HEALTH_TIER_PROBING,
        cooldown_until=1100.0,
        last_error_at=999.0,
        error_count=3,
    )
    stale_states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]

    assert await balancer._claim_due_probe(stale_states, now=1000.0) is None
    assert balancer._runtime[probe.id].last_selected_at is None


@pytest.mark.asyncio
async def test_claim_due_probe_rechecks_persisted_status_after_stale_active_snapshot() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("claim-persisted-status")
    stale_states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]
    probe.status = AccountStatus.DEACTIVATED
    probe.deactivation_reason = "invalid_grant"
    balancer._runtime[probe.id].version += 1

    assert await balancer._claim_due_probe(stale_states, now=1000.0) is None
    assert balancer._runtime[probe.id].last_selected_at is None


@pytest.mark.asyncio
async def test_claim_due_probe_rejects_runtime_change_while_waiting_for_lock() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("claim-version-race")
    states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]
    lock = await balancer._get_account_lock(probe.id)
    await lock.acquire()
    try:
        claim = asyncio.create_task(balancer._claim_due_probe(states, now=1000.0))
        await asyncio.sleep(0)
        runtime = balancer._runtime[probe.id]
        runtime.error_count = 3
        runtime.last_error_at = 999.0
        runtime.version += 1
    finally:
        lock.release()

    assert await claim is None
    assert balancer._runtime[probe.id].last_selected_at is None


@pytest.mark.asyncio
async def test_claim_due_probe_is_disabled_with_soft_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("claim-disabled")
    states = [
        AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_settings",
        lambda: SimpleNamespace(soft_drain_enabled=False, probe_interval_seconds=30.0),
    )

    assert await balancer._claim_due_probe(states, now=1000.0) is None
    assert balancer._runtime[probe.id].last_selected_at is None


@pytest.mark.asyncio
async def test_probe_claim_is_not_needed_without_healthy_fallback() -> None:
    balancer, probe, _, _, _ = _probe_balancer("claim-no-healthy")
    states = [AccountState(probe.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_PROBING)]

    assert await balancer._claim_due_probe(states, now=1000.0) is None
    assert balancer._runtime[probe.id].last_selected_at is None


@pytest.mark.asyncio
async def test_claim_due_probe_fairly_chooses_longest_idle_account() -> None:
    balancer, first_probe, healthy, _, accounts_repo = _probe_balancer("claim-fair")
    second_probe = _make_account("probe-claim-fair-second")
    accounts_repo._accounts.append(second_probe)
    balancer._runtime[first_probe.id].last_selected_at = 900.0
    balancer._runtime[second_probe.id] = RuntimeState(
        health_tier=HEALTH_TIER_PROBING,
        last_selected_at=800.0,
    )
    states = [
        AccountState(
            first_probe.id,
            AccountStatus.ACTIVE,
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=900.0,
        ),
        AccountState(
            second_probe.id,
            AccountStatus.ACTIVE,
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=800.0,
        ),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]

    first_claim = await balancer._claim_due_probe(states, now=1000.0)
    second_claim = await balancer._claim_due_probe(states, now=1000.0)
    third_claim = await balancer._claim_due_probe(states, now=1000.0)

    assert first_claim == second_probe.id
    assert second_claim == first_probe.id
    assert third_claim is None


@pytest.mark.asyncio
async def test_claim_due_probe_fairness_uses_live_runtime_timestamps() -> None:
    balancer, first_probe, healthy, _, accounts_repo = _probe_balancer("claim-live-fair")
    second_probe = _make_account("probe-claim-live-fair-second")
    accounts_repo._accounts.append(second_probe)
    balancer._runtime[first_probe.id].last_selected_at = 860.0
    balancer._runtime[second_probe.id] = RuntimeState(
        health_tier=HEALTH_TIER_PROBING,
        last_selected_at=850.0,
    )
    stale_states = [
        AccountState(
            first_probe.id,
            AccountStatus.ACTIVE,
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=800.0,
        ),
        AccountState(
            second_probe.id,
            AccountStatus.ACTIVE,
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=850.0,
        ),
        AccountState(healthy.id, AccountStatus.ACTIVE, health_tier=HEALTH_TIER_HEALTHY),
    ]

    assert await balancer._claim_due_probe(stale_states, now=1000.0) == second_probe.id


@pytest.mark.asyncio
async def test_select_account_concurrency_routes_only_one_request_to_due_probe() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("selection-atomic")

    selections = await asyncio.gather(*(balancer.select_account(routing_strategy="usage_weighted") for _ in range(100)))
    selected_ids = [selection.account.id for selection in selections if selection.account is not None]

    assert len(selected_ids) == 100
    assert selected_ids.count(probe.id) == 1
    assert selected_ids.count(healthy.id) == 99


@pytest.mark.asyncio
async def test_non_kyc_preference_preserves_probe_cadence_and_health_priority() -> None:
    balancer, probe, healthy, _, _ = _probe_balancer("non-kyc-cadence")
    probe.kyc_enabled = False
    healthy.kyc_enabled = True

    recovery_selection = await balancer.select_account(prefer_non_kyc=True)
    ordinary_selection = await balancer.select_account(prefer_non_kyc=True)

    assert recovery_selection.account is not None
    assert recovery_selection.account.id == probe.id
    assert recovery_selection.recovery_probe is True
    assert ordinary_selection.account is not None
    assert ordinary_selection.account.id == healthy.id
    assert ordinary_selection.recovery_probe is False


@pytest.mark.asyncio
async def test_new_prompt_cache_affinity_can_supply_probe_without_persisting_it() -> None:
    balancer, probe, _, sticky_repo, _ = _probe_balancer("new-prompt-cache")

    selection = await balancer.select_account(
        sticky_key="new-prompt-cache-key",
        sticky_kind=StickySessionKind.PROMPT_CACHE,
        sticky_max_age_seconds=600,
        routing_strategy="usage_weighted",
    )

    assert selection.account is not None
    assert selection.account.id == probe.id
    assert selection.recovery_probe is True
    assert sticky_repo.upserts == []


@pytest.mark.asyncio
async def test_existing_prompt_cache_affinity_is_not_replaced_by_probe() -> None:
    suffix = "existing-prompt-cache"
    healthy_id = f"healthy-{suffix}"
    balancer, probe, healthy, _, _ = _probe_balancer(
        suffix,
        existing_sticky_account_id=healthy_id,
    )

    selection = await balancer.select_account(
        sticky_key="existing-prompt-cache-key",
        sticky_kind=StickySessionKind.PROMPT_CACHE,
        sticky_max_age_seconds=600,
        routing_strategy="usage_weighted",
    )

    assert selection.account is not None
    assert selection.account.id == healthy.id
    assert balancer._runtime[probe.id].last_selected_at is None


@pytest.mark.asyncio
async def test_failed_prompt_cache_lookup_does_not_consume_probe_slot() -> None:
    balancer, probe, healthy, sticky_repo, _ = _probe_balancer("failed-prompt-cache-lookup")
    sticky_repo.lookup_error = RuntimeError("sticky store unavailable")

    selection = await balancer.select_account(
        sticky_key="failed-prompt-cache-lookup-key",
        sticky_kind=StickySessionKind.PROMPT_CACHE,
        sticky_max_age_seconds=600,
        routing_strategy="usage_weighted",
    )

    assert selection.account is not None
    assert selection.account.id == healthy.id
    assert balancer._runtime[probe.id].last_selected_at is None
    assert sticky_repo.upserts == []


@pytest.mark.parametrize(
    ("sticky_kind", "reallocate_sticky", "sticky_max_age_seconds"),
    [
        (StickySessionKind.CODEX_SESSION, False, None),
        (StickySessionKind.STICKY_THREAD, True, None),
    ],
)
@pytest.mark.asyncio
async def test_new_hard_affinity_does_not_consume_probe_slot(
    sticky_kind: StickySessionKind,
    reallocate_sticky: bool,
    sticky_max_age_seconds: int | None,
) -> None:
    balancer, probe, healthy, sticky_repo, _ = _probe_balancer(f"new-{sticky_kind.value}")

    selection = await balancer.select_account(
        sticky_key=f"new-{sticky_kind.value}-key",
        sticky_kind=sticky_kind,
        reallocate_sticky=reallocate_sticky,
        sticky_max_age_seconds=sticky_max_age_seconds,
        routing_strategy="usage_weighted",
    )

    assert selection.account is not None
    assert selection.account.id == healthy.id
    assert balancer._runtime[probe.id].last_selected_at is None
    assert sticky_repo.upserts == [(f"new-{sticky_kind.value}-key", healthy.id, sticky_kind)]
