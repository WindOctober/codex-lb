from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.core.clients.proxy import IGNORE_INBOUND_HEADERS
from app.core.exceptions import ProxyInvalidRequest
from app.core.plan_types import (
    account_supports_service_tier,
    is_free_account_plan,
    supported_service_tiers_for_plan,
)
from app.db.models import ACCOUNT_PROVIDER_API_KEY, Account, AccountStatus, CodexRiskRoutingMode
from app.modules.api_keys.schemas import ApiKeyCreateRequest
from app.modules.api_keys.service import ApiKeyData, _normalize_service_tier
from app.modules.proxy._service.upstream_account import _api_key_allows_account
from app.modules.proxy.account_targeting import (
    HEADER_TARGET_ACCOUNT,
    HEADER_TARGET_PLAN,
    bind_request_account_scope,
    resolve_request_routing,
    selector_alias_for_account,
)


def _make_account(
    account_id: str,
    email: str,
    plan_type: str,
    *,
    provider_kind: str = "openai_oauth",
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    now = datetime(2026, 12, 1, tzinfo=timezone.utc).replace(tzinfo=None)
    return Account(
        id=account_id,
        email=email,
        plan_type=plan_type,
        provider_kind=provider_kind,
        access_token_encrypted=b"enc",
        refresh_token_encrypted=b"enc",
        id_token_encrypted=b"enc",
        last_refresh=now,
        status=status,
    )


def _make_api_key(
    *,
    allowed_groups: list[str] | None = None,
    assigned_account_ids: list[str] | None = None,
) -> ApiKeyData:
    now = datetime(2026, 12, 1, tzinfo=timezone.utc).replace(tzinfo=None)
    return ApiKeyData(
        id="key-1",
        name="pool",
        key_prefix="sk-clb-test",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=None,
        expires_at=None,
        is_active=True,
        created_at=now,
        last_used_at=None,
        allowed_groups=allowed_groups or [],
        account_assignment_scope_enabled=bool(assigned_account_ids),
        assigned_account_ids=assigned_account_ids or [],
        codex_risk_routing_mode=CodexRiskRoutingMode.CLASSIFY_ONCE,
    )


def test_plan_service_tier_capabilities() -> None:
    assert is_free_account_plan("free") is True
    assert is_free_account_plan("free_workspace") is True
    assert is_free_account_plan("pro") is False
    assert is_free_account_plan("promax") is False

    assert supported_service_tiers_for_plan("free") == ("default",)
    assert supported_service_tiers_for_plan("pro") == ("default", "flex", "priority")
    assert supported_service_tiers_for_plan("plus") == ("default", "flex", "priority")
    assert supported_service_tiers_for_plan("promax") == ("default", "flex", "priority", "ultrafast")
    assert supported_service_tiers_for_plan("custom", provider_kind=ACCOUNT_PROVIDER_API_KEY) == (
        "default",
        "flex",
        "priority",
        "ultrafast",
    )

    assert account_supports_service_tier("promax", "ultrafast") is True
    assert account_supports_service_tier("promax", "fast") is True
    assert account_supports_service_tier("pro", "ultrafast") is False
    assert account_supports_service_tier("pro", "fast") is True
    assert account_supports_service_tier("plus", "priority") is True
    assert account_supports_service_tier("free", "fast") is False
    assert account_supports_service_tier("free", "ultrafast") is False
    assert account_supports_service_tier("free", "default") is True


def test_inbound_routing_headers_are_ignored_upstream() -> None:
    assert HEADER_TARGET_ACCOUNT in IGNORE_INBOUND_HEADERS
    assert HEADER_TARGET_PLAN in IGNORE_INBOUND_HEADERS


def test_api_key_enforced_service_tier_accepts_ultrafast() -> None:
    req = ApiKeyCreateRequest(name="promax-ultra", enforced_service_tier="ultrafast")
    assert req.enforced_service_tier == "ultrafast"
    assert _normalize_service_tier("ultrafast") == "ultrafast"


def test_resolve_request_routing_targets_account_and_rejects_free() -> None:
    acc_free = _make_account("acc-free", "example.user@example.com", "free")
    acc_pro = _make_account("acc-pro", "example.pro@example.net", "pro")
    acc_promax = _make_account("acc-promax", "example.user2@example.com", "promax")
    accounts = [acc_free, acc_pro, acc_promax]
    api_key = _make_api_key(allowed_groups=["general", "pro"])

    # Unique local-part matches promax cleanly without matching example.user (free)
    res = resolve_request_routing(
        {HEADER_TARGET_ACCOUNT: "example.user2"},
        accounts=accounts,
        api_key=api_key,
        service_tier="ultrafast",
    )
    assert res.scoped_account_ids == frozenset({"acc-promax"})
    assert res.api_key is not None
    assert res.api_key.account_assignment_scope_enabled is True
    assert res.api_key.assigned_account_ids == ["acc-promax"]

    # Targeting free account by local-part or email is forbidden
    with pytest.raises(ProxyInvalidRequest) as exc_free_acc:
        resolve_request_routing(
            {HEADER_TARGET_ACCOUNT: "example.user"},
            accounts=accounts,
            api_key=api_key,
        )
    assert exc_free_acc.value.code == "free_account_forbidden"

    # Targeting free plan is forbidden
    with pytest.raises(ProxyInvalidRequest) as exc_free_plan:
        resolve_request_routing(
            {HEADER_TARGET_PLAN: "free"},
            accounts=accounts,
            api_key=api_key,
        )
    assert exc_free_plan.value.code == "free_account_forbidden"

    # Targeting pro account with ultrafast is rejected
    with pytest.raises(ProxyInvalidRequest) as exc_tier:
        resolve_request_routing(
            {HEADER_TARGET_ACCOUNT: "example.pro"},
            accounts=accounts,
            api_key=api_key,
            service_tier="ultrafast",
        )
    assert exc_tier.value.code == "service_tier_not_supported_for_plan"

    # Targeting pro account with fast (priority) succeeds
    res_pro_fast = resolve_request_routing(
        {HEADER_TARGET_ACCOUNT: "example.pro"},
        accounts=accounts,
        api_key=api_key,
        service_tier="fast",
    )
    assert res_pro_fast.scoped_account_ids == frozenset({"acc-pro"})


def test_resolve_request_routing_enforces_api_key_scope_and_ambiguity() -> None:
    acc_pro1 = _make_account("acc-1", "worker@a.com", "pro")
    acc_pro2 = _make_account("acc-2", "worker@b.com", "promax")
    accounts = [acc_pro1, acc_pro2]

    # Ambiguous local-part
    with pytest.raises(ProxyInvalidRequest) as exc_amb:
        resolve_request_routing(
            {HEADER_TARGET_ACCOUNT: "worker"},
            accounts=accounts,
            api_key=None,
        )
    assert exc_amb.value.code == "ambiguous_target_account"
    assert selector_alias_for_account(acc_pro1, non_free_accounts=accounts) == "worker@a.com"

    # API key assigned only to acc-1 cannot widen scope to acc-2 via header
    scoped_key = _make_api_key(assigned_account_ids=["acc-1"])
    with pytest.raises(ProxyInvalidRequest) as exc_unauth:
        resolve_request_routing(
            {HEADER_TARGET_ACCOUNT: "worker@b.com"},
            accounts=accounts,
            api_key=scoped_key,
        )
    assert exc_unauth.value.code == "target_account_not_found"

    # ContextVar binding enforces scope even when api_key is None
    with bind_request_account_scope(frozenset({"acc-2"})):
        assert _api_key_allows_account(None, acc_pro1) is False
        assert _api_key_allows_account(None, acc_pro2) is True
