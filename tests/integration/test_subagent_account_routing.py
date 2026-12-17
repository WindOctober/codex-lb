from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timezone

import pytest
from httpx import AsyncClient

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, CodexSessionAlias, CodexSessionPolicy, RequestLog
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.codex_sessions.identity import (
    CodexIdentityAliasKind,
    resolve_codex_native_identity_alias,
    resolve_tenant_scope,
)
from app.modules.proxy.load_balancer import NO_PLAN_SUPPORT_FOR_SERVICE_TIER, LoadBalancer
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _repo_factory() -> AsyncIterator[ProxyRepositories]:
    async with SessionLocal() as session:
        yield ProxyRepositories(
            accounts=AccountsRepository(session),
            usage=UsageRepository(session),
            request_logs=RequestLogsRepository(session),
            sticky_sessions=StickySessionsRepository(session),
            api_keys=ApiKeysRepository(session),
            additional_usage=AdditionalUsageRepository(session),
        )


def _encrypted_account(
    account_id: str,
    email: str,
    plan_type: str,
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    encryptor = TokenEncryptor()
    now = utcnow()
    return Account(
        id=account_id,
        email=email,
        plan_type=plan_type,
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=now,
        status=status,
        kyc_enabled=False,
    )


@pytest.mark.asyncio
async def test_load_balancer_filters_ultrafast_to_promax_and_fast_to_paid(db_setup) -> None:
    now = utcnow()
    reset_ts = int(now.replace(tzinfo=timezone.utc).timestamp()) + 7200
    acc_free = _encrypted_account("acc_free", "free@example.com", "free")
    acc_pro = _encrypted_account("acc_pro", "pro@example.com", "pro")
    acc_promax = _encrypted_account("acc_promax", "promax@example.com", "promax")

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        for acc, used in ((acc_free, 0.0), (acc_pro, 5.0), (acc_promax, 40.0)):
            await accounts_repo.upsert(acc)
            await usage_repo.add_entry(
                account_id=acc.id,
                used_percent=used,
                window="secondary",
                reset_at=reset_ts,
                window_minutes=10080,
            )

    lb = LoadBalancer(_repo_factory)

    # ultrafast must select promax even though pro has lower usage
    sel_ultra = await lb.select_account(
        model="gpt-5.6-sol",
        service_tier="ultrafast",
        routing_strategy="least_loaded",
    )
    assert sel_ultra.account is not None
    assert sel_ultra.account.id == "acc_promax"

    # ultrafast scoped to pro-only fails closed with no_plan_support_for_service_tier
    sel_ultra_pro_only = await lb.select_account(
        model="gpt-5.6-sol",
        service_tier="ultrafast",
        account_ids={"acc_pro"},
        routing_strategy="least_loaded",
    )
    assert sel_ultra_pro_only.account is None
    assert sel_ultra_pro_only.error_code == NO_PLAN_SUPPORT_FOR_SERVICE_TIER

    # fast/priority excludes free even on models available to free
    sel_fast_free_only = await lb.select_account(
        model="gpt-5.6-sol",
        service_tier="priority",
        account_ids={"acc_free"},
        routing_strategy="least_loaded",
    )
    assert sel_fast_free_only.account is None
    assert sel_fast_free_only.error_code == NO_PLAN_SUPPORT_FOR_SERVICE_TIER


@pytest.mark.asyncio
async def test_proxy_accounts_session_routing_and_preflight_guards(async_client: AsyncClient) -> None:
    now = utcnow()
    reset_ts = int(now.replace(tzinfo=timezone.utc).timestamp()) + 7200
    acc_free = _encrypted_account("acc_free", "free.user@example.com", "free")
    acc_pro = _encrypted_account("acc_pro", "pro.worker@example.com", "pro")
    acc_promax = _encrypted_account("acc_promax", "promax.worker@example.com", "promax")

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        for acc, used in ((acc_free, 0.0), (acc_pro, 25.0), (acc_promax, 10.0)):
            await accounts_repo.upsert(acc)
            await usage_repo.add_entry(
                account_id=acc.id,
                used_percent=used,
                window="secondary",
                reset_at=reset_ts,
                window_minutes=10080,
            )
        session.add(
            RequestLog(
                account_id="acc_promax",
                api_key_id=None,
                session_id="sess-subagent-1",
                request_id="req-1",
                model="gpt-6.2-sol",
                plan_type="promax",
                transport="http",
                service_tier="ultrafast",
                requested_service_tier="ultrafast",
                actual_service_tier="ultrafast",
                input_tokens=120,
                output_tokens=30,
                cached_input_tokens=0,
                reasoning_tokens=10,
                status="success",
            )
        )
        thread_uuid = "01a230c9-6cc3-7912-9b52-f41eedc532de"
        tenant_scope = resolve_tenant_scope(
            api_key_id=None,
            anonymous_scope=get_settings().codex_session_anonymous_tenant_scope,
        )
        thread_alias = resolve_codex_native_identity_alias(
            thread_uuid,
            tenant_scope=tenant_scope,
            kind=CodexIdentityAliasKind.THREAD,
        )
        policy_id = "11111111-2222-3333-4444-555555555555"
        session.add(
            CodexSessionPolicy(
                id=policy_id,
                tenant_scope=tenant_scope.key,
                root_identity_key="policy-key-subagent-1",
            )
        )
        session.add(
            CodexSessionAlias(
                session_policy_id=policy_id,
                tenant_scope=tenant_scope.key,
                alias_kind=thread_alias.kind.value,
                alias_key=thread_alias.key,
            )
        )
        session.add(
            RequestLog(
                account_id="acc_pro",
                api_key_id=None,
                session_id=policy_id,
                request_id="req-2",
                model="gpt-6.2-astra",
                plan_type=None,
                transport="http",
                service_tier="priority",
                requested_service_tier="priority",
                actual_service_tier="priority",
                input_tokens=200,
                output_tokens=20,
                cached_input_tokens=100,
                reasoning_tokens=5,
                status="success",
            )
        )
        await session.commit()

    # 1. GET /backend-api/codex/accounts excludes free and advertises ultrafast only on promax
    resp_accounts = await async_client.get("/backend-api/codex/accounts")
    assert resp_accounts.status_code == 200
    accounts_payload = resp_accounts.json()["accounts"]
    by_id = {item["account_id"]: item for item in accounts_payload}
    assert "acc_free" not in by_id
    assert by_id["acc_pro"]["selector_alias"] == "pro.worker"
    assert by_id["acc_pro"]["supported_service_tiers"] == ["default", "flex", "priority"]
    assert by_id["acc_promax"]["selector_alias"] == "promax.worker"
    assert by_id["acc_promax"]["supported_service_tiers"] == ["default", "flex", "priority", "ultrafast"]
    assert by_id["acc_promax"]["secondary_remaining_percent"] == 90.0

    # 2. Session routing audit summary returns recorded account + service tier
    resp_sess = await async_client.get("/backend-api/codex/routing/sessions/sess-subagent-1")
    assert resp_sess.status_code == 200
    sess_payload = resp_sess.json()
    assert sess_payload["request_count"] == 1
    assert sess_payload["models"] == ["gpt-6.2-sol"]
    assert sess_payload["requested_service_tiers"] == ["ultrafast"]
    assert sess_payload["actual_service_tiers"] == ["ultrafast"]
    assert sess_payload["routed_accounts"][0]["email"] == "promax.worker@example.com"
    assert sess_payload["routed_accounts"][0]["plan_type"] == "promax"

    # 2b. Native Codex thread_id UUID resolves via CodexSessionAlias -> session_policy_id
    resp_thread = await async_client.get(f"/backend-api/codex/routing/sessions/{thread_uuid}")
    assert resp_thread.status_code == 200
    thread_payload = resp_thread.json()
    assert thread_payload["request_count"] == 1
    assert thread_payload["models"] == ["gpt-6.2-astra"]
    assert thread_payload["requested_service_tiers"] == ["priority"]
    assert thread_payload["routed_accounts"][0]["email"] == "pro.worker@example.com"
    assert thread_payload["routed_accounts"][0]["plan_type"] == "pro"

    # 3. Targeting free account on Responses fails with 400 free_account_forbidden
    resp_free = await async_client.post(
        "/backend-api/codex/responses",
        headers={"X-Codex-Lb-Account": "free.user"},
        json={"model": "gpt-6.2-astra", "input": "ping", "stream": True},
    )
    assert resp_free.status_code == 400
    assert resp_free.json()["error"]["code"] == "free_account_forbidden"

    # 4. Targeting pro account with ultrafast fails with 400 service_tier_not_supported_for_plan
    resp_pro_ultra = await async_client.post(
        "/backend-api/codex/responses",
        headers={"X-Codex-Lb-Account": "pro.worker"},
        json={"model": "gpt-6.2-sol", "input": "ping", "service_tier": "ultrafast", "stream": True},
    )
    assert resp_pro_ultra.status_code == 400
    assert resp_pro_ultra.json()["error"]["code"] == "service_tier_not_supported_for_plan"
