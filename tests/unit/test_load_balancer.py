from __future__ import annotations

import random
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.account_groups import account_builtin_group_names
from app.core.balancer import (
    HEALTH_TIER_HEALTHY,
    HEALTH_TIER_PROBING,
    AccountState,
    RoutingStrategy,
    handle_permanent_failure,
    handle_quota_exceeded,
    handle_rate_limit,
    select_account,
)
from app.core.balancer.logic import _fallback_secondary_capacity_credits
from app.core.config.settings import Settings
from app.core.usage import capacity_for_plan
from app.core.usage.quota import apply_usage_quota
from app.db.models import ACCOUNT_PROVIDER_OPENAI_OAUTH, Account, AccountStatus, UsageHistory
from app.modules.proxy.helpers import _plan_type_for_accounts
from app.modules.proxy.load_balancer import RuntimeState, _filter_accounts_for_allowed_groups, _state_from_account

pytestmark = pytest.mark.unit


def test_promax_preserves_kyc_and_pro_group_routing() -> None:
    promax = Account(id="promax", email="promax@example.com", plan_type="promax", kyc_enabled=True)
    free = Account(id="free", email="free@example.com", plan_type="free", kyc_enabled=False)
    assert account_builtin_group_names(promax) == {"pro", "kyc"}
    assert _filter_accounts_for_allowed_groups([promax, free], frozenset({"pro"})) == [promax]
    assert _filter_accounts_for_allowed_groups([promax, free], frozenset({"general"})) == [free]


def test_promax_balancer_and_usage_plan_do_not_fall_back_to_free() -> None:
    promax = Account(id="promax", email="promax@example.com", plan_type="promax")
    free = Account(id="free", email="free@example.com", plan_type="free")
    pro = Account(id="pro", email="pro@example.com", plan_type="pro")
    assert _fallback_secondary_capacity_credits("promax") == capacity_for_plan("pro", "secondary")
    assert _plan_type_for_accounts([promax]) == "promax"
    assert _plan_type_for_accounts([free, promax, pro]) == "promax"


def test_probe_interval_setting_is_positive_and_finite() -> None:
    assert Settings().probe_interval_seconds == 30.0
    for invalid in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            Settings(probe_interval_seconds=invalid)


def test_select_account_picks_lowest_used_percent():
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=50.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
    ]
    result = select_account(states, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_least_loaded_stays_in_starred_pool_below_pressure_threshold() -> None:
    states = [
        AccountState(
            "busy-starred",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            primary_drain_priority_enabled=True,
            active_load_ratio=0.5,
        ),
        AccountState(
            "idle",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            secondary_used_percent=40.0,
            active_load_ratio=0.0,
        ),
    ]

    result = select_account(states, routing_strategy="least_loaded")

    assert result.account is not None
    assert result.account.account_id == "busy-starred"


def test_select_account_least_loaded_expands_pool_when_starred_pressure_is_high() -> None:
    states = [
        AccountState(
            "busy-starred",
            AccountStatus.ACTIVE,
            primary_drain_priority_enabled=True,
            active_load_ratio=0.9,
        ),
        AccountState("idle", AccountStatus.ACTIVE, active_load_ratio=0.0),
    ]

    result = select_account(states, routing_strategy="least_loaded")

    assert result.account is not None
    assert result.account.account_id == "idle"


def test_select_account_least_loaded_rotates_equal_load_by_last_selection() -> None:
    states = [
        AccountState(
            "recent",
            AccountStatus.ACTIVE,
            secondary_used_percent=0.0,
            last_selected_at=200.0,
            active_load_ratio=0.0,
        ),
        AccountState(
            "older",
            AccountStatus.ACTIVE,
            secondary_used_percent=80.0,
            last_selected_at=100.0,
            active_load_ratio=0.0,
        ),
    ]

    result = select_account(states, routing_strategy="least_loaded")

    assert result.account is not None
    assert result.account.account_id == "older"


def test_select_account_least_loaded_preserves_claimed_recovery_probe() -> None:
    states = [
        AccountState("idle", AccountStatus.ACTIVE, active_load_ratio=0.0),
        AccountState(
            "probe",
            AccountStatus.ACTIVE,
            health_tier=HEALTH_TIER_PROBING,
            active_load_ratio=1.0,
        ),
    ]

    result = select_account(
        states,
        routing_strategy="least_loaded",
        claimed_probe_account_id="probe",
    )

    assert result.account is not None
    assert result.account.account_id == "probe"
    assert result.recovery_probe is True


def test_select_account_prefers_earlier_secondary_reset_bucket():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 3 * 24 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=50.0,
            secondary_reset_at=int(now + 2 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_secondary_reset_is_bucketed_by_day():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            secondary_used_percent=20.0,
            secondary_reset_at=int(now + 23 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_prefers_lower_secondary_used_with_same_reset_bucket():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=5.0,
            secondary_used_percent=80.0,
            secondary_reset_at=int(now + 6 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_deprioritizes_missing_secondary_reset_at():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            secondary_reset_at=None,
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_ignores_reset_when_disabled():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 5 * 24 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=50.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=False, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "a"


def test_select_account_skips_rate_limited_until_reset():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.RATE_LIMITED, used_percent=5.0, reset_at=int(now + 60)),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
    ]
    result = select_account(states, now=now)
    assert result.account is not None
    assert result.account.account_id == "b"


@pytest.mark.parametrize(
    "routing_strategy",
    ["usage_weighted", "capacity_weighted", "high_waterline", "primary_drain"],
)
def test_select_account_starred_priority_runs_before_strategy(routing_strategy):
    states = [
        AccountState(
            "strategy-winner",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            capacity_credits=1000.0,
            primary_drain_score=500.0,
        ),
        AccountState(
            "starred",
            AccountStatus.ACTIVE,
            used_percent=80.0,
            secondary_used_percent=80.0,
            capacity_credits=10.0,
            primary_drain_priority_enabled=True,
        ),
    ]

    result = select_account(states, routing_strategy=routing_strategy, deterministic_probe=True)

    assert result.account is not None
    assert result.account.account_id == "starred"


@pytest.mark.parametrize(
    "routing_strategy",
    ["usage_weighted", "capacity_weighted", "high_waterline", "primary_drain"],
)
def test_select_account_non_kyc_preference_within_healthy_tier_precedes_kyc_strategy_winners(
    routing_strategy: RoutingStrategy,
) -> None:
    states = [
        AccountState(
            "kyc-starred",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            primary_drain_priority_enabled=True,
            kyc_enabled=True,
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "non-kyc",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            kyc_enabled=False,
            health_tier=HEALTH_TIER_HEALTHY,
        ),
    ]

    result = select_account(
        states,
        routing_strategy=routing_strategy,
        deterministic_probe=True,
        prefer_non_kyc=True,
    )

    assert result.account is not None
    assert result.account.account_id == "non-kyc"


def test_select_account_non_kyc_preference_does_not_cross_health_tiers() -> None:
    states = [
        AccountState(
            "healthy-kyc",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            kyc_enabled=True,
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "probing-non-kyc",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            kyc_enabled=False,
            health_tier=HEALTH_TIER_PROBING,
        ),
    ]

    result = select_account(states, prefer_non_kyc=True)

    assert result.account is not None
    assert result.account.account_id == "healthy-kyc"
    assert result.recovery_probe is False


def test_select_account_claimed_probe_precedes_non_kyc_health_tier_preference() -> None:
    states = [
        AccountState(
            "healthy-non-kyc",
            AccountStatus.ACTIVE,
            kyc_enabled=False,
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "probing-kyc",
            AccountStatus.ACTIVE,
            kyc_enabled=True,
            health_tier=HEALTH_TIER_PROBING,
        ),
    ]

    result = select_account(
        states,
        prefer_non_kyc=True,
        claimed_probe_account_id="probing-kyc",
    )

    assert result.account is not None
    assert result.account.account_id == "probing-kyc"
    assert result.recovery_probe is True


def test_select_account_non_kyc_preference_falls_back_to_available_kyc() -> None:
    now = 1_700_000_000.0
    states = [
        AccountState(
            "non-kyc-limited",
            AccountStatus.RATE_LIMITED,
            used_percent=100.0,
            reset_at=int(now + 300),
            kyc_enabled=False,
        ),
        AccountState(
            "kyc-available",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            kyc_enabled=True,
        ),
    ]

    result = select_account(states, now=now, prefer_non_kyc=True)

    assert result.account is not None
    assert result.account.account_id == "kyc-available"


def test_select_account_starred_priority_runs_before_reset_primer():
    now = 1_700_000_000.0
    primer = AccountState(
        "primer",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 6 * 24 * 3600 + 23 * 3600),
        capacity_credits=10.0,
    )
    starred = AccountState(
        "starred",
        AccountStatus.ACTIVE,
        used_percent=80.0,
        secondary_used_percent=80.0,
        secondary_reset_at=int(now + 2 * 3600),
        capacity_credits=10.0,
        primary_drain_priority_enabled=True,
    )

    result = select_account([primer, starred], now=now, routing_strategy="capacity_weighted", deterministic_probe=True)

    assert result.account is not None
    assert result.account.account_id == "starred"


def test_select_account_unavailable_starred_priority_falls_back():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "starred",
            AccountStatus.RATE_LIMITED,
            used_percent=99.0,
            reset_at=now + 300,
            primary_drain_priority_enabled=True,
        ),
        AccountState("available", AccountStatus.ACTIVE, used_percent=10.0),
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "available"


@pytest.mark.parametrize(
    "routing_strategy",
    ["usage_weighted", "capacity_weighted", "high_waterline", "primary_drain"],
)
def test_select_account_primes_full_secondary_reset_window_before_strategy(routing_strategy):
    now = 1_700_000_000.0
    primer = AccountState(
        "primer",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 6 * 24 * 3600 + 23 * 3600),
        capacity_credits=10.0,
    )
    normal_winner = AccountState(
        "normal",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 2 * 3600),
        capacity_credits=1000.0,
        primary_drain_score=500.0,
    )

    result = select_account(
        [normal_winner, primer],
        now=now,
        routing_strategy=routing_strategy,
        deterministic_probe=True,
        prefer_earlier_reset=True,
    )

    assert result.account is not None
    assert result.account.account_id == "primer"


def test_select_account_reset_primer_ignores_near_reset_full_account():
    now = 1_700_000_000.0
    near_reset = AccountState(
        "near-reset",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 2 * 3600),
        capacity_credits=10.0,
    )
    normal = AccountState(
        "normal",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 3 * 3600),
        capacity_credits=1000.0,
    )

    result = select_account(
        [near_reset, normal],
        now=now,
        routing_strategy="capacity_weighted",
        deterministic_probe=True,
    )

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_select_account_reset_primer_respects_recent_selection_cooldown():
    now = 1_700_000_000.0
    recently_selected = AccountState(
        "recent",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 6 * 24 * 3600 + 23 * 3600),
        last_selected_at=now - 60,
        capacity_credits=10.0,
    )
    normal = AccountState(
        "normal",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 3 * 3600),
        capacity_credits=1000.0,
    )

    result = select_account(
        [recently_selected, normal],
        now=now,
        routing_strategy="capacity_weighted",
        deterministic_probe=True,
    )

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_select_account_high_waterline_prefers_account_above_average_remaining():
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=50.0, secondary_used_percent=50.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0),
        AccountState("c", AccountStatus.ACTIVE, used_percent=50.0, secondary_used_percent=50.0),
    ]
    result = select_account(states, routing_strategy="high_waterline")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_high_waterline_falls_back_to_capacity_when_near_average():
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=10.0, secondary_used_percent=10.0, capacity_credits=10.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.5, secondary_used_percent=10.5, capacity_credits=100.0),
    ]
    result = select_account(states, routing_strategy="high_waterline", deterministic_probe=True)
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_primary_drain_prefers_stronger_drain_score():
    states = [
        AccountState(
            "low",
            AccountStatus.ACTIVE,
            used_percent=30.0,
            secondary_used_percent=30.0,
            primary_drain_score=30.0,
        ),
        AccountState(
            "high",
            AccountStatus.ACTIVE,
            used_percent=12.0,
            secondary_used_percent=12.0,
            primary_drain_score=220.0,
        ),
    ]
    result = select_account(states, routing_strategy="primary_drain")
    assert result.account is not None
    assert result.account.account_id == "high"


def test_select_account_primary_drain_hard_prefers_priority_flag():
    states = [
        AccountState(
            "ordinary",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=99.0,
            primary_drain_score=300.0,
        ),
        AccountState(
            "priority",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            secondary_used_percent=40.0,
            primary_drain_score=5.0,
            primary_drain_priority_enabled=True,
        ),
    ]
    result = select_account(states, routing_strategy="primary_drain")
    assert result.account is not None
    assert result.account.account_id == "priority"


def test_select_account_primary_drain_prefers_priority_full_primary_window():
    states = [
        AccountState(
            "priority_with_stronger_score",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=20.0,
            primary_drain_score=300.0,
            primary_drain_priority_enabled=True,
        ),
        AccountState(
            "priority_full_primary",
            AccountStatus.ACTIVE,
            used_percent=100.0,
            secondary_used_percent=20.0,
            primary_drain_score=5.0,
            primary_drain_priority_enabled=True,
        ),
        AccountState(
            "ordinary_full_primary",
            AccountStatus.ACTIVE,
            used_percent=100.0,
            secondary_used_percent=20.0,
            primary_drain_score=500.0,
        ),
    ]

    result = select_account(states, routing_strategy="primary_drain")

    assert result.account is not None
    assert result.account.account_id == "priority_full_primary"


def test_select_account_primary_drain_falls_back_when_priority_flag_unavailable():
    now = time.time()
    states = [
        AccountState(
            "priority",
            AccountStatus.RATE_LIMITED,
            used_percent=99.0,
            secondary_used_percent=99.0,
            reset_at=now + 300,
            primary_drain_score=300.0,
            primary_drain_priority_enabled=True,
        ),
        AccountState(
            "ordinary",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            secondary_used_percent=40.0,
            primary_drain_score=5.0,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="primary_drain")
    assert result.account is not None
    assert result.account.account_id == "ordinary"


def test_select_account_primary_drain_selects_priority_without_drain_score():
    states = [
        AccountState("ordinary", AccountStatus.ACTIVE, used_percent=20.0, capacity_credits=100.0),
        AccountState(
            "priority",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            capacity_credits=10.0,
            primary_drain_priority_enabled=True,
        ),
    ]
    result = select_account(states, routing_strategy="primary_drain", deterministic_probe=True)
    assert result.account is not None
    assert result.account.account_id == "priority"


def test_select_account_primary_drain_priority_bypasses_health_tier_prefilter():
    states = [
        AccountState(
            "ordinary",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            capacity_credits=100.0,
            health_tier=0,
        ),
        AccountState(
            "priority",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            capacity_credits=10.0,
            health_tier=1,
            primary_drain_priority_enabled=True,
        ),
    ]
    result = select_account(states, routing_strategy="primary_drain", deterministic_probe=True)
    assert result.account is not None
    assert result.account.account_id == "priority"


def test_select_account_primary_drain_falls_back_to_capacity_without_signal():
    states = [
        AccountState("small", AccountStatus.ACTIVE, used_percent=0.0, capacity_credits=10.0),
        AccountState("large", AccountStatus.ACTIVE, used_percent=0.0, capacity_credits=100.0),
    ]
    result = select_account(states, routing_strategy="primary_drain", deterministic_probe=True)
    assert result.account is not None
    assert result.account.account_id == "large"


def test_handle_rate_limit_sets_reset_at_from_message(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Try again in 1.5s"})
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.cooldown_until is not None
    assert state.cooldown_until == pytest.approx(now + 1.5)


def test_select_account_reports_retry_after_for_recoverable_limit():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.RATE_LIMITED, used_percent=100.0, reset_at=now + 9.0),
        AccountState("b", AccountStatus.QUOTA_EXCEEDED, used_percent=100.0, reset_at=now + 4.0),
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_message == "Rate limit exceeded. Try again in 4s"
    assert result.retry_after_seconds == pytest.approx(4.0)


def test_handle_rate_limit_uses_backoff_when_no_delay(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Rate limit exceeded."})
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.cooldown_until is not None
    assert state.cooldown_until == pytest.approx(now + 0.2)


def test_select_account_skips_cooldown_until_expired():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=5.0, cooldown_until=now + 60),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
    ]
    result = select_account(states, now=now)
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_resets_error_count_when_cooldown_expires():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now - 1,
        last_error_at=now - 10,
        error_count=4,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert state.cooldown_until is None
    assert state.last_error_at is None
    assert state.error_count == 0


def test_select_account_reports_cooldown_wait_time():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=5.0, cooldown_until=now + 30),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0, cooldown_until=now + 60),
    ]
    result = select_account(states, now=now)
    assert result.account is None
    assert result.error_message is not None
    assert "Try again in" in result.error_message


def test_apply_usage_quota_sets_fallback_reset_for_primary_window(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=100.0,
        primary_reset=None,
        primary_window_minutes=1,
        runtime_reset=None,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 100.0
    assert reset_at is not None
    assert reset_at == pytest.approx(now + 60.0)


def test_handle_quota_exceeded_sets_used_percent_and_cooldown():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_quota_exceeded(state, {})
    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.used_percent == 100.0
    assert state.cooldown_until is not None


def test_handle_permanent_failure_sets_reason():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(state, "refresh_token_expired")
    assert state.status == AccountStatus.DEACTIVATED
    assert state.deactivation_reason is not None


def test_handle_permanent_failure_sets_reason_for_account_deactivated():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(state, "account_deactivated")
    assert state.status == AccountStatus.DEACTIVATED
    assert state.deactivation_reason == "Account has been deactivated"


def test_apply_usage_quota_respects_runtime_reset_for_quota_exceeded(monkeypatch):
    now = 1_700_000_000.0
    future = now + 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    # Normally 50% used would reset it to ACTIVE, but runtime_reset is in future
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=50.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.QUOTA_EXCEEDED
    assert used_percent == 50.0
    assert reset_at == future


def test_apply_usage_quota_respects_runtime_reset_for_rate_limited(monkeypatch):
    now = 1_700_000_000.0
    future = now + 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    # Fresh below-limit usage is now treated as authoritative even if an older
    # runtime reset marker still exists.
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=50.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 50.0
    assert reset_at is None


def test_apply_usage_quota_resets_to_active_if_runtime_reset_expired(monkeypatch):
    now = 1_700_000_000.0
    past = now - 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=50.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=past,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 50.0
    assert reset_at is None


def test_apply_usage_quota_clears_quota_exceeded_when_runtime_reset_is_none(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=30.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=None,
        secondary_used=5.0,
        secondary_reset=int(now + 3600),
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 30.0
    assert reset_at is None


def test_apply_usage_quota_clears_rate_limited_when_runtime_reset_is_none(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=10.0,
        primary_reset=int(now + 3600),
        primary_window_minutes=60,
        runtime_reset=None,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 10.0
    assert reset_at is None


def test_quota_exceeded_cooldown_blocks_selection_despite_low_usage():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now + 120.0,
    )
    result = select_account([state], now=now)
    assert result.account is None


def test_quota_exceeded_cooldown_allows_selection_after_expiry():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now - 1.0,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert result.account.account_id == "a"


def _make_test_account(
    account_id: str = "a",
    status: AccountStatus = AccountStatus.ACTIVE,
    reset_at: int | None = None,
    blocked_at: int | None = None,
) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id="chatgpt-" + account_id,
        email=f"{account_id}@test.com",
        plan_type="plus",
        access_token_encrypted=b"a",
        refresh_token_encrypted=b"r",
        id_token_encrypted=b"i",
        last_refresh=datetime(2025, 1, 1),
        status=status,
        reset_at=reset_at,
        blocked_at=blocked_at,
    )


def _make_test_usage(
    account_id: str = "a",
    window: str = "secondary",
    used_percent: float = 10.0,
    reset_at: int | None = None,
    recorded_at: datetime | None = None,
    window_minutes: int | None = None,
) -> UsageHistory:
    return UsageHistory(
        id=1,
        account_id=account_id,
        recorded_at=recorded_at or datetime(2025, 1, 1),
        window=window,
        used_percent=used_percent,
        reset_at=reset_at,
        window_minutes=window_minutes if window_minutes is not None else (300 if window == "primary" else 10080),
    )


def _epoch_to_naive_utc(epoch: float) -> datetime:
    from datetime import timezone

    return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)


def test_state_from_account_ignores_full_primary_when_override_is_enabled() -> None:
    account = _make_test_account()
    primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        window_minutes=300,
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=RuntimeState(),
        primary_drain_score=250.0,
        ignore_five_hour_limit=True,
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent is None
    assert state.primary_drain_score == 0.0


def test_state_from_account_override_clears_unmarked_stale_rate_limit() -> None:
    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=1_800_000_000)
    primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        window_minutes=300,
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=RuntimeState(),
        ignore_five_hour_limit=True,
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None


def test_state_from_account_override_preserves_explicit_rate_limit_block() -> None:
    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=1_800_000_000,
        blocked_at=1_700_000_000,
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        window_minutes=300,
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=RuntimeState(),
        ignore_five_hour_limit=True,
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.blocked_at == 1_700_000_000


def test_state_from_account_override_still_enforces_weekly_quota() -> None:
    account = _make_test_account()
    secondary = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        window_minutes=10080,
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
        ignore_five_hour_limit=True,
    )

    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_high_weekly_usage_remains_healthy() -> None:
    account = _make_test_account()
    secondary = _make_test_usage(
        window="secondary",
        used_percent=96.0,
        window_minutes=10080,
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.secondary_used_percent == 96.0
    assert state.health_tier == HEALTH_TIER_HEALTHY


def test_state_from_account_weekly_primary_is_not_treated_as_five_hour_limit() -> None:
    account = _make_test_account()
    weekly_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        window_minutes=10080,
    )

    state = _state_from_account(
        account=account,
        primary_entry=weekly_primary,
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.secondary_used_percent == 100.0


def test_state_from_account_recovers_quota_exceeded_on_restart_without_blocked_at_when_usage_shows_new_reset_window(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    next_reset = int(now + 7200)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=next_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_on_restart_when_fresh_usage_is_missing_and_no_blocked_at(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 600),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_without_blocked_at_when_usage_stays_on_same_reset_window(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_clears_quota_exceeded_after_restart_with_persisted_blocked_at(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE
    assert state.blocked_at is None


def test_state_from_account_keeps_quota_exceeded_after_restart_when_persisted_blocked_at_is_recent(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 60.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_after_restart_when_secondary_usage_is_older_than_block(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_clears_quota_exceeded_after_cooldown_expiry(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_during_active_cooldown(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 10.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 5),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now + 60.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_when_usage_is_stale(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 60.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_when_no_usage_data(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=None,
        runtime=runtime,
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_keeps_rate_limited_when_primary_usage_is_older_than_block(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )
    fresh_secondary = _make_test_usage(
        window="secondary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=fresh_secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.blocked_at == blocked


def test_state_from_account_rate_limited_clears_with_fresh_primary(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
        runtime=runtime,
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_uses_configured_drain_primary_threshold(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_settings",
        lambda: SimpleNamespace(
            soft_drain_enabled=True,
            drain_primary_threshold_pct=75.0,
            drain_error_window_seconds=60.0,
            drain_error_count_threshold=2,
            probe_quiet_seconds=60.0,
            probe_success_streak_required=3,
        ),
    )

    account = _make_test_account(status=AccountStatus.ACTIVE)
    primary = _make_test_usage(
        window="primary",
        used_percent=80.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.health_tier == 1


def test_state_from_account_uses_configured_probe_quiet_seconds(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.modules.proxy.load_balancer.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_settings",
        lambda: SimpleNamespace(
            soft_drain_enabled=True,
            drain_primary_threshold_pct=85.0,
            drain_error_window_seconds=60.0,
            drain_error_count_threshold=2,
            probe_quiet_seconds=10.0,
            probe_success_streak_required=3,
        ),
    )

    account = _make_test_account(status=AccountStatus.ACTIVE)
    runtime = RuntimeState(
        health_tier=1,
        drain_entered_at=now - 11.0,
        probe_success_streak=0,
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=50.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=runtime,
    )

    assert state.health_tier == 2


def test_error_backoff_resets_error_count_when_expired():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=7,
        last_error_at=now - 400,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert result.account.account_id == "a"
    assert state.error_count == 0
    assert state.last_error_at is None


def test_error_backoff_does_not_reset_when_still_active():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=5,
        last_error_at=now - 60,
    )
    result = select_account([state], now=now)
    assert result.account is None
    assert result.error_message == "Accounts are temporarily unavailable. Try again in 60s"
    assert result.retry_after_seconds == pytest.approx(60.0)
    assert state.error_count == 5


def test_error_backoff_expired_account_does_not_immediately_relock():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=7,
        last_error_at=now - 400,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert state.error_count == 0

    state.error_count = 2
    state.last_error_at = now + 1

    result2 = select_account([state], now=now + 2)
    assert result2.account is not None
    assert result2.account.account_id == "a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED],
)
async def test_structural_non_kyc_candidate_includes_recoverable_statuses(
    status: AccountStatus,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.proxy.load_balancer import LoadBalancer

    account = _make_test_account("recoverable-non-kyc", status=status)
    account.kyc_enabled = False
    repos = MagicMock()
    repos.accounts.list_accounts = AsyncMock(return_value=[account])
    repos.__aenter__ = AsyncMock(return_value=repos)
    repos.__aexit__ = AsyncMock(return_value=None)
    balancer = LoadBalancer(repo_factory=lambda: repos)

    assert await balancer.has_structurally_eligible_non_kyc_account() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [AccountStatus.PAUSED, AccountStatus.DEACTIVATED])
async def test_structural_non_kyc_candidate_excludes_administratively_disabled_statuses(
    status: AccountStatus,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.proxy.load_balancer import LoadBalancer

    disabled = _make_test_account("disabled-non-kyc", status=status)
    disabled.kyc_enabled = False
    kyc = _make_test_account("active-kyc")
    kyc.kyc_enabled = True
    repos = MagicMock()
    repos.accounts.list_accounts = AsyncMock(return_value=[disabled, kyc])
    repos.__aenter__ = AsyncMock(return_value=repos)
    repos.__aexit__ = AsyncMock(return_value=None)
    balancer = LoadBalancer(repo_factory=lambda: repos)

    assert await balancer.has_structurally_eligible_non_kyc_account() is False


@pytest.mark.asyncio
async def test_structural_non_kyc_candidate_honors_account_scope_and_wire_capability() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.proxy.load_balancer import LoadBalancer

    non_kyc = _make_test_account("scoped-non-kyc")
    non_kyc.kyc_enabled = False
    non_kyc.provider_kind = ACCOUNT_PROVIDER_OPENAI_OAUTH
    repos = MagicMock()
    repos.accounts.list_accounts = AsyncMock(return_value=[non_kyc])
    repos.__aenter__ = AsyncMock(return_value=repos)
    repos.__aexit__ = AsyncMock(return_value=None)
    balancer = LoadBalancer(repo_factory=lambda: repos)

    assert (
        await balancer.has_structurally_eligible_non_kyc_account(
            account_ids={"different-account"},
        )
        is False
    )
    assert (
        await balancer.has_structurally_eligible_non_kyc_account(
            allowed_groups={"pro"},
        )
        is False
    )
    assert (
        await balancer.has_structurally_eligible_non_kyc_account(
            allowed_groups={"plus"},
        )
        is True
    )
    assert (
        await balancer.has_structurally_eligible_non_kyc_account(
            required_upstream_wire_api="responses",
        )
        is False
    )
    assert (
        await balancer.has_structurally_eligible_non_kyc_account(
            account_ids={non_kyc.id},
            required_upstream_wire_api="codex",
        )
        is True
    )


@pytest.mark.asyncio
async def test_structural_non_kyc_candidate_is_evaluated_before_repository_context_closes() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.proxy.load_balancer import LoadBalancer

    class ContextBoundAccount(SimpleNamespace):
        def __getattribute__(self, name: str) -> object:
            if name in {"id", "provider_kind", "plan_type", "status", "kyc_enabled"} and object.__getattribute__(
                self, "closed"
            ):
                raise RuntimeError("account attributes are detached")
            return super().__getattribute__(name)

    account = ContextBoundAccount(
        closed=False,
        id="context-bound-non-kyc",
        provider_kind=ACCOUNT_PROVIDER_OPENAI_OAUTH,
        plan_type="plus",
        status=AccountStatus.ACTIVE,
        kyc_enabled=False,
        group_memberships=[],
    )
    repos = MagicMock()
    repos.accounts.list_accounts = AsyncMock(return_value=[account])
    repos.__aenter__ = AsyncMock(return_value=repos)

    async def close_context(*_args: object) -> None:
        account.closed = True

    repos.__aexit__ = AsyncMock(side_effect=close_context)
    balancer = LoadBalancer(repo_factory=lambda: repos)

    assert await balancer.has_structurally_eligible_non_kyc_account() is True
    assert account.closed is True


@pytest.mark.asyncio
async def test_load_selection_inputs_parallelizes_usage_queries():
    """Verify that independent usage queries are parallelized with asyncio.gather()."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.proxy.load_balancer import LoadBalancer

    # Create mock repositories
    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(return_value=[])

    mock_usage_repo = AsyncMock()

    async def slow_query():
        await asyncio.sleep(0.2)
        return {}

    mock_usage_repo.latest_by_account = AsyncMock(side_effect=slow_query)

    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage = mock_usage_repo
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    # Create LoadBalancer with mocked repo factory
    balancer = LoadBalancer(repo_factory=lambda: mock_repos)

    # Measure execution time
    start = time.time()
    result = await balancer._load_selection_inputs(model=None)
    elapsed = time.time() - start

    # If queries were sequential, elapsed would be ~0.4s (0.2 + 0.2)
    # If queries are parallel, elapsed should be ~0.2s
    # We use a generous threshold of 0.35s to account for test environment overhead
    assert elapsed < 0.35, f"Queries appear to be sequential (took {elapsed:.3f}s, expected <0.35s)"
    assert result.latest_primary == {}
    assert result.latest_secondary == {}


def test_select_account_capacity_weighted_pro_plus_same_usage_prefers_pro_by_capacity():
    random.seed(11)
    n = 2000
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=50.0,
        secondary_used_percent=10.0,
        plan_type="pro",
        capacity_credits=151200.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=50.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"pro": 0, "plus": 0}
    for _ in range(n):
        result = select_account([pro, plus], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    pro_ratio = counts["pro"] / n
    expected_pro_ratio = 151200.0 / (151200.0 + 7560.0)
    assert abs(pro_ratio - expected_pro_ratio) <= 0.05


def test_select_account_capacity_weighted_same_tier_lower_usage_selected_more():
    random.seed(22)
    n = 2000
    low_usage = AccountState(
        "plus-low",
        AccountStatus.ACTIVE,
        used_percent=20.0,
        secondary_used_percent=20.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    high_usage = AccountState(
        "plus-high",
        AccountStatus.ACTIVE,
        used_percent=80.0,
        secondary_used_percent=80.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"plus-low": 0, "plus-high": 0}
    for _ in range(n):
        result = select_account([low_usage, high_usage], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    low_ratio = counts["plus-low"] / n
    expected_low_ratio = 0.8
    assert abs(low_ratio - expected_low_ratio) <= 0.05


def test_select_account_capacity_weighted_biases_lower_configured_priority_without_excluding_peers():
    random.seed(44)
    n = 4000
    prioritized = AccountState(
        "priority-50",
        AccountStatus.ACTIVE,
        used_percent=50.0,
        secondary_used_percent=50.0,
        plan_type="pro",
        capacity_credits=151200.0,
        configured_priority=50,
    )
    peers = [
        AccountState(
            f"priority-100-{index}",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=50.0,
            plan_type="pro",
            capacity_credits=151200.0,
            configured_priority=100,
        )
        for index in range(3)
    ]

    counts = {state.account_id: 0 for state in [prioritized, *peers]}
    for _ in range(n):
        result = select_account([prioritized, *peers], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    prioritized_ratio = counts["priority-50"] / n
    assert 0.35 <= prioritized_ratio <= 0.45
    assert all(counts[peer.account_id] > 0 for peer in peers)


def test_select_account_capacity_weighted_priority_and_capacity_match_observed_openai_bias():
    random.seed(45)
    n = 4000
    preferred = AccountState(
        "2908709191",
        AccountStatus.ACTIVE,
        used_percent=2.0,
        secondary_used_percent=23.0,
        plan_type="pro",
        capacity_credits=151200.0,
        configured_priority=50,
    )
    peers = [
        AccountState(
            "betsun",
            AccountStatus.ACTIVE,
            used_percent=8.0,
            secondary_used_percent=80.0,
            plan_type="pro",
            capacity_credits=151200.0,
            configured_priority=100,
        ),
        AccountState(
            "340",
            AccountStatus.ACTIVE,
            used_percent=5.0,
            secondary_used_percent=83.0,
            plan_type="pro",
            capacity_credits=151200.0,
            configured_priority=100,
        ),
        AccountState(
            "silence",
            AccountStatus.ACTIVE,
            used_percent=8.0,
            secondary_used_percent=80.0,
            plan_type="pro",
            capacity_credits=151200.0,
            configured_priority=100,
        ),
    ]

    counts = {state.account_id: 0 for state in [preferred, *peers]}
    for _ in range(n):
        result = select_account([preferred, *peers], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    preferred_ratio = counts["2908709191"] / n
    assert 0.65 <= preferred_ratio <= 0.80
    assert all(counts[peer.account_id] > 0 for peer in peers)


def test_select_account_capacity_weighted_respects_source_rank_before_capacity():
    high_priority = AccountState(
        "oauth-plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=90.0,
        plan_type="plus",
        capacity_credits=7560.0,
        source_rank=0,
    )
    low_priority = AccountState(
        "provider",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="api_key_provider",
        capacity_credits=1_000_000.0,
        source_rank=100,
    )

    for _ in range(100):
        result = select_account([high_priority, low_priority], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "oauth-plus"


def test_select_account_capacity_weighted_all_exhausted_falls_back_deterministically():
    a = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=60.0,
        secondary_used_percent=100.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    b = AccountState(
        "b",
        AccountStatus.ACTIVE,
        used_percent=40.0,
        secondary_used_percent=100.0,
        plan_type="pro",
        capacity_credits=151200.0,
    )

    for _ in range(50):
        result = select_account([a, b], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "b"


def test_select_account_capacity_weighted_single_account_always_selected():
    only = AccountState(
        "only",
        AccountStatus.ACTIVE,
        used_percent=77.0,
        secondary_used_percent=55.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(100):
        result = select_account([only], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "only"


def test_select_account_capacity_weighted_zero_capacity_treated_as_zero_weight():
    random.seed(33)
    zero_capacity = AccountState(
        "zero-capacity",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=0.0,
    )
    weighted = AccountState(
        "weighted",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(200):
        result = select_account([zero_capacity, weighted], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "weighted"


def test_select_account_capacity_weighted_unknown_plan_uses_conservative_fallback_weight():
    random.seed(34)
    n = 2000
    unknown_plan = AccountState(
        "unknown-plan",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="unknown",
        capacity_credits=None,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="plus",
        capacity_credits=11340.0,
    )

    counts = {"unknown-plan": 0, "plus": 0}
    for _ in range(n):
        result = select_account([unknown_plan, plus], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    unknown_ratio = counts["unknown-plan"] / n
    assert 0.05 <= unknown_ratio <= 0.25
    assert counts["plus"] > counts["unknown-plan"]


def test_select_account_capacity_weighted_education_alias_uses_edu_capacity():
    random.seed(35)
    n = 2000
    education = AccountState(
        "education",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="education",
        capacity_credits=None,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="plus",
        capacity_credits=11340.0,
    )

    counts = {"education": 0, "plus": 0}
    for _ in range(n):
        result = select_account([education, plus], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    education_ratio = counts["education"] / n
    assert 0.45 <= education_ratio <= 0.55


def test_select_account_capacity_weighted_three_tiers_distribution_matches_capacity():
    random.seed(44)
    n = 2000
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=0.0,
        plan_type="pro",
        capacity_credits=151200.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=0.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    free = AccountState(
        "free",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=0.0,
        plan_type="free",
        capacity_credits=1134.0,
    )

    counts = {"pro": 0, "plus": 0, "free": 0}
    for _ in range(n):
        result = select_account([pro, plus, free], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    pro_ratio = counts["pro"] / n
    plus_ratio = counts["plus"] / n
    free_ratio = counts["free"] / n
    total_capacity = 151200.0 + 7560.0 + 1134.0

    assert abs(pro_ratio - (151200.0 / total_capacity)) <= 0.05
    assert abs(plus_ratio - (7560.0 / total_capacity)) <= 0.05
    assert abs(free_ratio - (1134.0 / total_capacity)) <= 0.05
    assert pro_ratio > plus_ratio > free_ratio


def test_select_account_capacity_weighted_prefers_earlier_reset_bucket():
    random.seed(55)
    now = time.time()
    early = AccountState(
        "early",
        AccountStatus.ACTIVE,
        used_percent=80.0,
        secondary_used_percent=80.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    late = AccountState(
        "late",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 4 * 24 * 3600),
        plan_type="pro",
        capacity_credits=151200.0,
    )

    for _ in range(100):
        result = select_account(
            [early, late],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        assert result.account.account_id == "early"


def test_select_account_capacity_weighted_prefers_capacity_within_same_reset_bucket():
    random.seed(66)
    n = 2000
    now = time.time()
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 3 * 3600),
        plan_type="pro",
        capacity_credits=151200.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    late = AccountState(
        "late",
        AccountStatus.ACTIVE,
        used_percent=1.0,
        secondary_used_percent=1.0,
        secondary_reset_at=int(now + 5 * 24 * 3600),
        plan_type="enterprise",
        capacity_credits=151200.0,
    )

    counts = {"pro": 0, "plus": 0, "late": 0}
    for _ in range(n):
        result = select_account(
            [pro, plus, late],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        counts[result.account.account_id] += 1

    assert counts["late"] == 0
    pro_ratio = counts["pro"] / n
    expected_pro_ratio = 151200.0 / (151200.0 + 7560.0)
    assert abs(pro_ratio - expected_pro_ratio) <= 0.05


def test_select_account_capacity_weighted_with_prefer_deprioritizes_missing_reset():
    random.seed(77)
    now = time.time()
    missing_reset = AccountState(
        "missing-reset",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=None,
        plan_type="pro",
        capacity_credits=151200.0,
    )
    known_reset = AccountState(
        "known-reset",
        AccountStatus.ACTIVE,
        used_percent=95.0,
        secondary_used_percent=95.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(100):
        result = select_account(
            [missing_reset, known_reset],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        assert result.account.account_id == "known-reset"


def test_select_account_capacity_weighted_with_prefer_falls_back_when_earliest_bucket_zero_weight():
    random.seed(88)
    now = time.time()
    earliest_high_usage = AccountState(
        "earliest-high-usage",
        AccountStatus.ACTIVE,
        used_percent=30.0,
        secondary_used_percent=100.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    earliest_lower_usage = AccountState(
        "earliest-lower-usage",
        AccountStatus.ACTIVE,
        used_percent=20.0,
        secondary_used_percent=100.0,
        secondary_reset_at=int(now + 3 * 3600),
        plan_type="pro",
        capacity_credits=151200.0,
    )
    later_healthy = AccountState(
        "later-healthy",
        AccountStatus.ACTIVE,
        used_percent=1.0,
        secondary_used_percent=1.0,
        secondary_reset_at=int(now + 3 * 24 * 3600),
        plan_type="enterprise",
        capacity_credits=151200.0,
    )

    for _ in range(100):
        result = select_account(
            [earliest_high_usage, earliest_lower_usage, later_healthy],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        assert result.account.account_id == "earliest-lower-usage"
