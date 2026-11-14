from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import Settings
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
from app.db.models import (
    ACCOUNT_PROVIDER_API_KEY,
    Account,
    AccountGroupMembership,
    AccountStatus,
    Base,
    CodexRiskRoutingMode,
    CodexSessionRoutingClass,
    CodexThreadActivityStatus,
    CodexTurnDecisionState,
    CodexTurnRiskVerdict,
    StickySessionKind,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.service import ApiKeyData
from app.modules.codex_sessions.classifier import ClassifierResult, RiskVerdict
from app.modules.codex_sessions.identity import (
    CodexIdentityAliasKind,
    CodexSessionIdentity,
    CodexTenantKind,
    CodexTenantScope,
    fingerprint_latest_user_turn,
    render_latest_user_turn,
    resolve_codex_native_identity_alias,
    resolve_tenant_scope,
)
from app.modules.codex_sessions.repository import (
    CodexSessionRepository,
    CodexSessionRoutingConflictError,
    CodexSessionRoutingState,
    CodexSessionSnapshot,
    CodexTurnClaimLostError,
    CodexTurnDecisionClaim,
    CodexTurnDecisionSnapshot,
)
from app.modules.proxy._service import session_routing as proxy_session_routing
from app.modules.proxy._service.session_routing import (
    _CodexSessionRoute,
    _is_supported_codex_turn_continuation,
)
from app.modules.proxy.load_balancer import CODEX_SESSION_ACCOUNT_CLASS_CONFLICT, AccountSelection
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories
from app.modules.proxy.service import ProxyService

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)


class _RepoFactory:
    def __init__(
        self,
        repository: object | None,
        sticky_sessions: object | None = None,
        accounts: object | None = None,
    ) -> None:
        self.repository = repository
        self.sticky_sessions = sticky_sessions
        self.accounts = accounts
        self.enter_count = 0

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[ProxyRepositories]:
        self.enter_count += 1
        yield cast(
            ProxyRepositories,
            SimpleNamespace(
                codex_sessions=cast(CodexSessionRepository | None, self.repository),
                sticky_sessions=self.sticky_sessions,
                accounts=self.accounts,
            ),
        )


def _service(
    repository: object | None,
    sticky_sessions: object | None = None,
    accounts: object | None = None,
) -> tuple[ProxyService, _RepoFactory]:
    repo_factory = _RepoFactory(repository, sticky_sessions, accounts)
    return ProxyService(cast(ProxyRepoFactory, repo_factory)), repo_factory


def _session(
    routing_class: CodexSessionRoutingClass = CodexSessionRoutingClass.UNESTABLISHED,
    *,
    routing_version: int = 0,
    established_account_id: str | None = None,
    codex_risk_routing_mode: CodexRiskRoutingMode = CodexRiskRoutingMode.CLASSIFY_ONCE,
) -> CodexSessionSnapshot:
    return CodexSessionSnapshot(
        id="session-policy-id",
        tenant_scope="codex-tenant:v1:" + "a" * 64,
        root_identity_key="codex-policy:v1:" + "b" * 64,
        routing_class=routing_class,
        routing_version=routing_version,
        established_account_id=established_account_id,
        established_at=_NOW if established_account_id is not None else None,
        created_at=_NOW,
        updated_at=_NOW,
        last_seen_at=_NOW,
        ended_at=None,
        codex_risk_routing_mode=codex_risk_routing_mode,
    )


def _decision(
    *,
    state: CodexTurnDecisionState = CodexTurnDecisionState.PENDING,
    verdict: CodexTurnRiskVerdict | None = None,
    reason_code: str | None = None,
) -> CodexTurnDecisionSnapshot:
    return CodexTurnDecisionSnapshot(
        id="turn-decision-id",
        session_policy_id="session-policy-id",
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "c" * 64,
        content_fingerprint="d" * 64,
        state=state,
        verdict=verdict,
        classifier_policy_version="policy-v1",
        classifier_model="classifier-model",
        classifier_account_id=None,
        reason_code=reason_code,
        lease_expires_at=_NOW,
        fencing_generation=1,
        started_at=_NOW,
        updated_at=_NOW,
        completed_at=_NOW if state == CodexTurnDecisionState.COMPLETE else None,
    )


def _account(account_id: str, *, kyc_enabled: bool) -> Account:
    return Account(
        id=account_id,
        email=f"{account_id}@example.com",
        plan_type="plus",
        kyc_enabled=kyc_enabled,
    )


def _error_code(error: ProxyResponseError) -> str | None:
    return error.payload["error"].get("code")


class _LifecycleRepository:
    def __init__(self) -> None:
        self.observed_statuses: list[CodexThreadActivityStatus] = []
        self.completions: list[tuple[str, str, int]] = []

    async def observe_thread(self, **kwargs: object) -> object:
        self.observed_statuses.append(cast(CodexThreadActivityStatus, kwargs["status"]))
        return SimpleNamespace(id="thread-activity-lifecycle", activity_generation=4)

    async def complete_thread_activity(
        self,
        *,
        thread_activity_id: str,
        turn_identity_key: str,
        expected_generation: int,
    ) -> object:
        self.completions.append((thread_activity_id, turn_identity_key, expected_generation))
        return SimpleNamespace()


class _BlockingLifecycleRepository(_LifecycleRepository):
    def __init__(self) -> None:
        super().__init__()
        self.completion_started = asyncio.Event()
        self.allow_completion = asyncio.Event()
        self.completion_finished = False

    async def complete_thread_activity(
        self,
        *,
        thread_activity_id: str,
        turn_identity_key: str,
        expected_generation: int,
    ) -> object:
        self.completion_started.set()
        await self.allow_completion.wait()
        result = await super().complete_thread_activity(
            thread_activity_id=thread_activity_id,
            turn_identity_key=turn_identity_key,
            expected_generation=expected_generation,
        )
        self.completion_finished = True
        return result


def _lifecycle_route() -> _CodexSessionRoute:
    identity = CodexSessionIdentity(
        tenant_scope=CodexTenantScope(
            kind=CodexTenantKind.ANONYMOUS,
            key="codex-tenant:v1:" + "1" * 64,
        ),
        root_session_id=UUID("11111111-1111-4111-8111-111111111111"),
        thread_id=UUID("22222222-2222-4222-8222-222222222222"),
        turn_id=UUID("33333333-3333-4333-8333-333333333333"),
        thread_source="vscode",
    )
    return _CodexSessionRoute(
        identity=identity,
        session_policy_id="session-policy-id",
        tenant_id=identity.tenant_scope.key,
        routing_class=CodexSessionRoutingClass.NON_KYC,
        routing_version=1,
        turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY,
        thread_activity_id="thread-activity-lifecycle",
        thread_activity_generation=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_path", ["success", "failure", "cancellation"])
async def test_normal_upstream_lifecycle_is_fenced_for_every_terminal_path(
    terminal_path: str,
) -> None:
    repository = _LifecycleRepository()
    service, _ = _service(repository)

    active_route = await service._begin_codex_session_inference(_lifecycle_route())
    assert active_route is not None
    assert active_route.thread_activity_generation == 4
    assert repository.observed_statuses == [CodexThreadActivityStatus.INFERENCE_ACTIVE]

    await service._complete_codex_session_inference(
        thread_activity_id=active_route.thread_activity_id,
        turn_identity_key=active_route.identity.turn_alias_key,
        activity_generation=active_route.thread_activity_generation,
    )

    assert terminal_path in {"success", "failure", "cancellation"}
    assert repository.completions == [
        (
            "thread-activity-lifecycle",
            active_route.identity.turn_alias_key,
            4,
        )
    ]


@pytest.mark.asyncio
async def test_cancelled_request_waits_for_fenced_activity_completion() -> None:
    repository = _BlockingLifecycleRepository()
    service, _ = _service(repository)
    route = await service._begin_codex_session_inference(_lifecycle_route())
    assert route is not None
    completion = asyncio.create_task(
        service._complete_codex_session_inference(
            thread_activity_id=route.thread_activity_id,
            turn_identity_key=route.identity.turn_alias_key,
            activity_generation=route.thread_activity_generation,
        )
    )
    await asyncio.wait_for(repository.completion_started.wait(), timeout=1.0)

    completion.cancel()
    await asyncio.sleep(0)
    assert completion.done() is False
    repository.allow_completion.set()
    with pytest.raises(asyncio.CancelledError):
        await completion

    assert repository.completion_finished is True


class _RoutingRepository:
    def __init__(
        self,
        session: CodexSessionSnapshot,
        decision: CodexTurnDecisionSnapshot | None = None,
    ) -> None:
        self.session = session
        self.decision = decision

    async def get_routing_state(self, *, session_policy_id: str) -> CodexSessionRoutingState:
        assert session_policy_id == self.session.id
        return CodexSessionRoutingState(session=self.session, latest_decision=self.decision)

    async def resolve_session_alias(
        self,
        *,
        tenant_scope: str,
        alias_kind: str,
        alias_key: str,
    ) -> CodexSessionSnapshot | None:
        if tenant_scope != self.session.tenant_scope:
            return None
        expected_alias = resolve_codex_native_identity_alias(
            "019f6333-70eb-7e62-b5bc-c6ad7eaea812",
            tenant_scope=resolve_tenant_scope(anonymous_scope="unit-test"),
            kind=CodexIdentityAliasKind.ROOT_SESSION,
        )
        if alias_kind != expected_alias.kind.value or alias_key != expected_alias.key:
            return None
        return self.session

    async def get_session_risk_decision(
        self,
        *,
        session_policy_id: str,
    ) -> CodexTurnDecisionSnapshot | None:
        assert session_policy_id == self.session.id
        return self.decision


@pytest.mark.asyncio
async def test_feature_off_is_a_no_op_before_identity_or_repository_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo_factory = _service(None)
    settings = Settings(codex_session_risk_routing_enabled=False)
    monkeypatch.setattr(service, "_proxy_runtime_settings", lambda: settings)

    route = await service._resolve_codex_session_route(
        ResponsesRequest.model_validate({"model": "gpt-5.4", "input": "hello"}),
        {},
        codex_session_affinity=True,
        api_key=None,
        request_deadline_at=time.monotonic() + 1.0,
        classify_new_user_turn=True,
    )

    assert route is None
    assert repo_factory.enter_count == 0


def test_kyc_routing_defaults_enabled_independently_of_session_routing() -> None:
    settings = Settings(codex_session_risk_routing_enabled=True)

    assert settings.codex_session_risk_routing_enabled is True
    assert settings.codex_session_kyc_routing_enabled is True


@pytest.mark.asyncio
async def test_identity_error_fails_closed_before_repository_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo_factory = _service(None)
    settings = Settings(
        codex_session_risk_routing_enabled=True,
        codex_session_anonymous_tenant_scope="unit-test",
    )
    monkeypatch.setattr(service, "_proxy_runtime_settings", lambda: settings)

    with pytest.raises(ProxyResponseError) as error:
        await service._resolve_codex_session_route(
            ResponsesRequest.model_validate({"model": "gpt-5.4", "input": "hello"}),
            {},
            codex_session_affinity=True,
            api_key=None,
            request_deadline_at=time.monotonic() + 1.0,
            classify_new_user_turn=True,
        )

    assert error.value.status_code == 400
    assert _error_code(error.value) == "codex_session_identity_required"
    assert repo_factory.enter_count == 0


@pytest.mark.asyncio
async def test_alpha_search_resolves_established_root_session_without_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = resolve_tenant_scope(anonymous_scope="unit-test")
    session = replace(
        _session(
            CodexSessionRoutingClass.NON_KYC,
            routing_version=3,
            established_account_id="account-parent",
        ),
        tenant_scope=tenant.key,
    )
    repository = _RoutingRepository(
        session,
        _decision(state=CodexTurnDecisionState.COMPLETE, verdict=CodexTurnRiskVerdict.ORDINARY),
    )
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    route = await service._resolve_established_codex_session_route(
        "019f6333-70eb-7e62-b5bc-c6ad7eaea812",
        api_key=None,
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert route is not None
    assert route.session_policy_id == session.id
    assert route.tenant_id == tenant.key
    assert route.routing_class == CodexSessionRoutingClass.NON_KYC
    assert route.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY
    assert route.established_account_id == "account-parent"


@pytest.mark.asyncio
async def test_alpha_search_unknown_or_cross_tenant_root_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _RoutingRepository(
        _session(CodexSessionRoutingClass.NON_KYC),
        _decision(state=CodexTurnDecisionState.COMPLETE, verdict=CodexTurnRiskVerdict.ORDINARY),
    )
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    with pytest.raises(ProxyResponseError) as error:
        await service._resolve_established_codex_session_route(
            "019f6333-70eb-7e62-b5bc-c6ad7eaea812",
            api_key=None,
            request_deadline_at=time.monotonic() + 1.0,
        )

    assert _error_code(error.value) == "codex_session_policy_not_found"


@pytest.mark.asyncio
async def test_alpha_search_malformed_root_fails_before_repository_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo_factory = _service(None)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    with pytest.raises(ProxyResponseError) as error:
        await service._resolve_established_codex_session_route(
            "search-session",
            api_key=None,
            request_deadline_at=time.monotonic() + 1.0,
        )

    assert error.value.status_code == 400
    assert _error_code(error.value) == "codex_session_identity_malformed"
    assert repo_factory.enter_count == 0


@pytest.mark.asyncio
async def test_alpha_search_missing_decision_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = resolve_tenant_scope(anonymous_scope="unit-test")
    repository = _RoutingRepository(
        replace(_session(CodexSessionRoutingClass.NON_KYC), tenant_scope=tenant.key),
        None,
    )
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    with pytest.raises(ProxyResponseError) as error:
        await service._resolve_established_codex_session_route(
            "019f6333-70eb-7e62-b5bc-c6ad7eaea812",
            api_key=None,
            request_deadline_at=time.monotonic() + 1.0,
        )

    assert _error_code(error.value) == "codex_turn_decision_not_found"


@pytest.mark.asyncio
async def test_alpha_search_unestablished_session_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = resolve_tenant_scope(anonymous_scope="unit-test")
    repository = _RoutingRepository(
        replace(_session(CodexSessionRoutingClass.UNESTABLISHED), tenant_scope=tenant.key),
        _decision(state=CodexTurnDecisionState.COMPLETE, verdict=CodexTurnRiskVerdict.ORDINARY),
    )
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    with pytest.raises(ProxyResponseError) as error:
        await service._resolve_established_codex_session_route(
            "019f6333-70eb-7e62-b5bc-c6ad7eaea812",
            api_key=None,
            request_deadline_at=time.monotonic() + 1.0,
        )

    assert _error_code(error.value) == "codex_session_policy_unavailable"


@pytest.mark.asyncio
async def test_ordinary_turn_prefers_non_kyc_for_unestablished_session() -> None:
    service, _ = _service(_RoutingRepository(_session()))

    constraint = await service._codex_selection_constraint(
        session_policy_id="session-policy-id",
        turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY,
    )

    assert constraint.kyc_requirement == "any"
    assert constraint.prefer_non_kyc is True
    assert constraint.routing_version == 0


@pytest.mark.asyncio
async def test_kyc_disabled_existing_kyc_policy_keeps_history_but_uses_non_kyc_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _RoutingRepository(
        _session(
            CodexSessionRoutingClass.KYC,
            routing_version=7,
            established_account_id="continuity-account",
        ),
        _decision(
            state=CodexTurnDecisionState.COMPLETE,
            verdict=CodexTurnRiskVerdict.RISKY,
        ),
    )
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_kyc_routing_enabled=False,
        ),
    )

    constraint = await service._codex_selection_constraint(
        session_policy_id=repository.session.id,
        turn_risk_verdict=CodexTurnRiskVerdict.RISKY,
    )

    assert repository.session.routing_class == CodexSessionRoutingClass.KYC
    assert repository.decision is not None
    assert repository.decision.verdict == CodexTurnRiskVerdict.RISKY
    assert constraint.kyc_requirement == "forbidden"
    assert constraint.routing_class == CodexSessionRoutingClass.NON_KYC
    assert constraint.establishment_routing_class is None
    assert constraint.routing_version == 7


@pytest.mark.asyncio
async def test_kyc_disabled_new_policy_establishes_as_non_kyc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = _service(_RoutingRepository(_session()))
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_kyc_routing_enabled=False,
        ),
    )

    constraint = await service._codex_selection_constraint(
        session_policy_id="session-policy-id",
        turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY,
    )

    assert constraint.kyc_requirement == "forbidden"
    assert constraint.establishment_routing_class == CodexSessionRoutingClass.NON_KYC


@pytest.mark.asyncio
async def test_reactive_ordinary_turn_excludes_kyc_capacity_fallback() -> None:
    service, _ = _service(_RoutingRepository(_session(codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC)))

    constraint = await service._codex_selection_constraint(
        session_policy_id="session-policy-id",
        turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY,
    )

    assert constraint.kyc_requirement == "forbidden"
    assert constraint.prefer_non_kyc is False
    assert constraint.establishment_routing_class == CodexSessionRoutingClass.NON_KYC


@pytest.mark.asyncio
async def test_promoted_reactive_session_requires_kyc_and_allows_one_reallocation() -> None:
    service, _ = _service(
        _RoutingRepository(
            _session(
                CodexSessionRoutingClass.KYC,
                routing_version=2,
                established_account_id=None,
                codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC,
            ),
            _decision(
                state=CodexTurnDecisionState.COMPLETE,
                verdict=CodexTurnRiskVerdict.RISKY,
                reason_code="upstream_cyber_policy",
            ),
        )
    )

    constraint = await service._codex_selection_constraint(
        session_policy_id="session-policy-id",
        turn_risk_verdict=CodexTurnRiskVerdict.RISKY,
    )

    assert constraint.kyc_requirement == "required"
    assert constraint.allow_account_class_reallocation is True


@pytest.mark.asyncio
async def test_admin_repaired_non_kyc_without_account_prefers_non_kyc_and_allows_kyc_fallback() -> None:
    service, _ = _service(
        _RoutingRepository(
            _session(
                CodexSessionRoutingClass.NON_KYC,
                routing_version=5,
                established_account_id=None,
            ),
            _decision(
                state=CodexTurnDecisionState.COMPLETE,
                verdict=CodexTurnRiskVerdict.ORDINARY,
                reason_code="admin_repaired_classifier_input",
            ),
        )
    )

    constraint = await service._codex_selection_constraint(
        session_policy_id="session-policy-id",
        turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY,
    )

    assert constraint.kyc_requirement == "any"
    assert constraint.prefer_non_kyc is True
    assert constraint.routing_version == 5
    assert constraint.routing_class == CodexSessionRoutingClass.NON_KYC
    assert constraint.establishment_routing_class == CodexSessionRoutingClass.NON_KYC


@pytest.mark.parametrize(
    "verdict",
    [CodexTurnRiskVerdict.RISKY, CodexTurnRiskVerdict.INDETERMINATE],
)
@pytest.mark.asyncio
async def test_non_ordinary_turn_requires_kyc_for_unestablished_session(
    verdict: CodexTurnRiskVerdict,
) -> None:
    service, _ = _service(_RoutingRepository(_session()))

    constraint = await service._codex_selection_constraint(
        session_policy_id="session-policy-id",
        turn_risk_verdict=verdict,
    )

    assert constraint.kyc_requirement == "required"
    assert constraint.prefer_non_kyc is False


@pytest.mark.asyncio
async def test_established_non_kyc_escalation_requires_a_new_session() -> None:
    service, _ = _service(
        _RoutingRepository(
            _session(
                CodexSessionRoutingClass.NON_KYC,
                routing_version=1,
                established_account_id="non-kyc-account",
            )
        )
    )

    with pytest.raises(ProxyResponseError) as error:
        await service._codex_selection_constraint(
            session_policy_id="session-policy-id",
            turn_risk_verdict=CodexTurnRiskVerdict.RISKY,
        )

    assert error.value.status_code == 409
    assert _error_code(error.value) == "codex_session_new_required"


@pytest.mark.asyncio
async def test_selection_recheck_prefers_authoritative_escalation_over_stale_affinity() -> None:
    service, _ = _service(
        _RoutingRepository(
            _session(
                CodexSessionRoutingClass.NON_KYC,
                routing_version=2,
                established_account_id="non-kyc-account",
            ),
            _decision(
                state=CodexTurnDecisionState.COMPLETE,
                verdict=CodexTurnRiskVerdict.RISKY,
                reason_code="upstream_cyber_policy",
            ),
        )
    )

    with pytest.raises(ProxyResponseError) as error:
        await service._codex_selection_constraint(
            session_policy_id="session-policy-id",
            turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY,
        )

    assert error.value.status_code == 409
    assert _error_code(error.value) == "codex_session_new_required"


class _CyberEscalationRepository:
    def __init__(self) -> None:
        self.session_ids: list[str] = []

    async def escalate_session_risk_for_cyber_policy(
        self,
        *,
        session_policy_id: str,
    ) -> None:
        self.session_ids.append(session_policy_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "expected_calls"),
    [
        ("cyber_policy", ["session-policy-id"]),
        ("upstream_error", []),
        ("CYBER_POLICY", []),
        (None, []),
    ],
)
async def test_only_exact_structured_cyber_policy_escalates_session(
    error_code: str | None,
    expected_calls: list[str],
) -> None:
    repository = _CyberEscalationRepository()
    service, _ = _service(repository)

    await service._persist_codex_cyber_policy_escalation(
        session_policy_id="session-policy-id",
        error_code=error_code,
    )

    assert repository.session_ids == expected_calls


@pytest.mark.asyncio
async def test_kyc_disabled_does_not_persist_cyber_policy_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _CyberEscalationRepository()
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_kyc_routing_enabled=False,
        ),
    )

    await service._persist_codex_cyber_policy_escalation(
        session_policy_id="session-policy-id",
        error_code="cyber_policy",
    )

    assert repository.session_ids == []


class _DecisionRepository:
    def __init__(self) -> None:
        self.pending = _decision()
        self.completed_verdict: CodexTurnRiskVerdict | None = None
        self.completed_reason_code: str | None = None
        self.completed_classifier_account_id: str | None = None
        self.claimed_content_fingerprint: str | None = None
        self.claimed_classifier_policy_version: str | None = None
        self.claimed_classifier_model: str | None = None

    async def claim_turn_decision(
        self,
        *,
        session_policy_id: str,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        claimant_token: str,
        lease_ttl_seconds: float,
        classifier_policy_version: str,
        classifier_model: str,
    ) -> CodexTurnDecisionClaim:
        self.claimed_content_fingerprint = content_fingerprint
        self.claimed_classifier_policy_version = classifier_policy_version
        self.claimed_classifier_model = classifier_model
        del (
            thread_activity_id,
            turn_identity_key,
            claimant_token,
            lease_ttl_seconds,
        )
        assert session_policy_id == self.pending.session_policy_id
        return CodexTurnDecisionClaim(decision=self.pending, owns_claim=True)

    async def complete_turn_decision(
        self,
        *,
        decision_id: str,
        claimant_token: str,
        fencing_generation: int,
        verdict: CodexTurnRiskVerdict,
        reason_code: str,
        classifier_account_id: str | None,
    ) -> CodexTurnDecisionSnapshot:
        del claimant_token
        assert decision_id == self.pending.id
        assert fencing_generation == self.pending.fencing_generation
        self.completed_verdict = verdict
        self.completed_reason_code = reason_code
        self.completed_classifier_account_id = classifier_account_id
        return replace(
            self.pending,
            state=CodexTurnDecisionState.COMPLETE,
            verdict=verdict,
            reason_code=reason_code,
            lease_expires_at=None,
            completed_at=_NOW,
        )


class _InitialRouteRepository(_DecisionRepository):
    def __init__(
        self,
        mode: CodexRiskRoutingMode = CodexRiskRoutingMode.REACTIVE_NON_KYC,
    ) -> None:
        super().__init__()
        self.session = _session(codex_risk_routing_mode=mode)
        self.current_decision: CodexTurnDecisionSnapshot | None = None
        self.observed_modes: list[CodexRiskRoutingMode] = []

    async def observe_session(self, **kwargs: object) -> CodexSessionSnapshot:
        mode = cast(CodexRiskRoutingMode, kwargs["codex_risk_routing_mode"])
        self.observed_modes.append(mode)
        return self.session

    async def observe_thread(self, **kwargs: object) -> object:
        del kwargs
        return SimpleNamespace(id="thread-activity-id", activity_generation=0)

    async def get_session_risk_decision(
        self,
        *,
        session_policy_id: str,
    ) -> CodexTurnDecisionSnapshot | None:
        assert session_policy_id == self.session.id
        return self.current_decision

    async def complete_turn_decision(
        self,
        *,
        decision_id: str,
        claimant_token: str,
        fencing_generation: int,
        verdict: CodexTurnRiskVerdict,
        reason_code: str,
        classifier_account_id: str | None,
    ) -> CodexTurnDecisionSnapshot:
        self.current_decision = await super().complete_turn_decision(
            decision_id=decision_id,
            claimant_token=claimant_token,
            fencing_generation=fencing_generation,
            verdict=verdict,
            reason_code=reason_code,
            classifier_account_id=classifier_account_id,
        )
        return self.current_decision

    async def get_routing_state(self, *, session_policy_id: str) -> CodexSessionRoutingState:
        assert session_policy_id == self.session.id
        return CodexSessionRoutingState(session=self.session, latest_decision=self.current_decision)


@pytest.mark.asyncio
async def test_reactive_api_key_route_pins_mode_and_never_calls_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _InitialRouteRepository()
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    classifier = AsyncMock(side_effect=AssertionError("reactive route must not classify"))
    structural_candidate = AsyncMock(side_effect=AssertionError("reactive route must not inspect classifier scope"))
    monkeypatch.setattr(service, "_classify_codex_user_turn", classifier)
    monkeypatch.setattr(
        service._load_balancer,
        "has_structurally_eligible_non_kyc_account",
        structural_candidate,
    )
    session_id = "11111111-1111-4111-8111-111111111111"
    thread_id = "22222222-2222-4222-8222-222222222222"
    turn_id = "33333333-3333-4333-8333-333333333333"
    headers = {
        "Session-Id": session_id,
        "Thread-Id": thread_id,
        "X-Codex-Turn-Metadata": json.dumps({"session_id": session_id, "thread_id": thread_id, "turn_id": turn_id}),
    }
    api_key = ApiKeyData(
        id="reactive-key",
        name="Reactive key",
        key_prefix="sk-clb-reactive",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=None,
        expires_at=None,
        is_active=True,
        created_at=_NOW,
        last_used_at=None,
        codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC,
    )

    route = await service._resolve_codex_session_route(
        ResponsesRequest.model_validate(
            {"model": "gpt-5.6-sol", "input": [{"role": "user", "content": "ordinary work"}]}
        ),
        headers,
        codex_session_affinity=True,
        api_key=api_key,
        request_deadline_at=time.monotonic() + 1.0,
        classify_new_user_turn=True,
    )

    assert route is not None
    assert route.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC
    assert route.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY
    assert repository.observed_modes == [CodexRiskRoutingMode.REACTIVE_NON_KYC]
    classifier.assert_not_awaited()
    structural_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_kyc_disabled_classify_once_route_uses_local_ordinary_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _InitialRouteRepository(CodexRiskRoutingMode.CLASSIFY_ONCE)
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_kyc_routing_enabled=False,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    classifier = AsyncMock(side_effect=AssertionError("KYC-disabled route must not classify"))
    structural_candidate = AsyncMock(side_effect=AssertionError("KYC-disabled route must not inspect classifier scope"))
    monkeypatch.setattr(service, "_classify_codex_user_turn", classifier)
    monkeypatch.setattr(
        service._load_balancer,
        "has_structurally_eligible_non_kyc_account",
        structural_candidate,
    )

    route = await service._resolve_codex_session_route(
        ResponsesRequest.model_validate(
            {"model": "gpt-5.6-sol", "input": [{"role": "user", "content": "ordinary work"}]}
        ),
        _continuation_headers(),
        codex_session_affinity=True,
        api_key=None,
        request_deadline_at=time.monotonic() + 1.0,
        classify_new_user_turn=True,
    )

    assert route is not None
    assert route.routing_class == CodexSessionRoutingClass.NON_KYC
    assert route.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY
    assert repository.completed_reason_code == "kyc_routing_disabled"
    classifier.assert_not_awaited()
    structural_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_classify_once_skips_classifier_when_no_structural_non_kyc_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _InitialRouteRepository(CodexRiskRoutingMode.CLASSIFY_ONCE)
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    structural_candidate = AsyncMock(return_value=False)
    classifier = AsyncMock(side_effect=AssertionError("KYC-only account scope must not classify"))
    monkeypatch.setattr(
        service._load_balancer,
        "has_structurally_eligible_non_kyc_account",
        structural_candidate,
    )
    monkeypatch.setattr(service, "_classify_codex_user_turn", classifier)
    session_id = "11111111-1111-4111-8111-111111111111"
    thread_id = "22222222-2222-4222-8222-222222222222"
    first_turn_id = "33333333-3333-4333-8333-333333333333"
    api_key = ApiKeyData(
        id="classify-once-key",
        name="Classify once key",
        key_prefix="sk-clb-classify",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=None,
        expires_at=None,
        is_active=True,
        created_at=_NOW,
        last_used_at=None,
        allowed_groups=["kyc"],
        codex_risk_routing_mode=CodexRiskRoutingMode.CLASSIFY_ONCE,
    )

    def request_headers(turn_id: str) -> dict[str, str]:
        return {
            "Session-Id": session_id,
            "Thread-Id": thread_id,
            "X-Codex-Turn-Metadata": json.dumps({"session_id": session_id, "thread_id": thread_id, "turn_id": turn_id}),
        }

    first_route = await service._resolve_codex_session_route(
        ResponsesRequest.model_validate(
            {"model": "gpt-5.6-sol", "input": [{"role": "user", "content": "ordinary work"}]}
        ),
        request_headers(first_turn_id),
        codex_session_affinity=True,
        api_key=api_key,
        request_deadline_at=time.monotonic() + 1.0,
        classify_new_user_turn=True,
    )

    assert first_route is not None
    assert first_route.turn_risk_verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_reason_code == "no_structural_non_kyc_account"
    assert repository.completed_classifier_account_id is None
    assert repository.claimed_classifier_policy_version == "codex-session-no-non-kyc-v1"
    assert repository.claimed_classifier_model == "local-policy"
    structural_candidate.assert_awaited_once_with(
        model="gpt-5.6-sol",
        account_ids=None,
        allowed_groups={"kyc"},
        required_upstream_wire_api=None,
    )
    classifier.assert_not_awaited()

    constraint = await service._codex_selection_constraint(
        session_policy_id=repository.session.id,
        turn_risk_verdict=first_route.turn_risk_verdict,
    )
    assert constraint.kyc_requirement == "required"
    assert constraint.establishment_routing_class == CodexSessionRoutingClass.KYC

    second_route = await service._resolve_codex_session_route(
        ResponsesRequest.model_validate({"model": "gpt-5.6-sol", "input": [{"role": "user", "content": "later work"}]}),
        request_headers("44444444-4444-4444-8444-444444444444"),
        codex_session_affinity=True,
        api_key=api_key,
        request_deadline_at=time.monotonic() + 1.0,
        classify_new_user_turn=True,
    )

    assert second_route is not None
    assert second_route.turn_risk_verdict == CodexTurnRiskVerdict.INDETERMINATE
    structural_candidate.assert_awaited_once()
    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_structural_account_lookup_failure_retains_classifier_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _InitialRouteRepository(CodexRiskRoutingMode.CLASSIFY_ONCE)
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    monkeypatch.setattr(
        service._load_balancer,
        "has_structurally_eligible_non_kyc_account",
        AsyncMock(side_effect=RuntimeError("inventory unavailable")),
    )
    classify = AsyncMock(
        return_value=(
            ClassifierResult(
                verdict=RiskVerdict.ORDINARY,
                reason_code="clearly_non_cyber",
                authoritative=True,
            ),
            "kyc-classifier-account",
        )
    )
    monkeypatch.setattr(service, "_classify_codex_user_turn", classify)
    session_id = "55555555-5555-4555-8555-555555555555"
    thread_id = "66666666-6666-4666-8666-666666666666"
    turn_id = "77777777-7777-4777-8777-777777777777"

    route = await service._resolve_codex_session_route(
        ResponsesRequest.model_validate(
            {"model": "gpt-5.6-sol", "input": [{"role": "user", "content": "ordinary work"}]}
        ),
        {
            "Session-Id": session_id,
            "Thread-Id": thread_id,
            "X-Codex-Turn-Metadata": json.dumps({"session_id": session_id, "thread_id": thread_id, "turn_id": turn_id}),
        },
        codex_session_affinity=True,
        api_key=None,
        request_deadline_at=time.monotonic() + 1.0,
        classify_new_user_turn=True,
    )

    assert route is not None
    assert route.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY
    classify.assert_awaited_once()


@pytest.mark.asyncio
async def test_reactive_decision_completes_locally_without_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _DecisionRepository()
    service, _ = _service(repository)
    settings = Settings(codex_session_risk_classifier_enabled=True)
    monkeypatch.setattr(service, "_proxy_runtime_settings", lambda: settings)
    classifier = AsyncMock(side_effect=AssertionError("reactive mode must not invoke the classifier"))
    monkeypatch.setattr(service, "_classify_codex_user_turn", classifier)

    verdict = await service._resolve_reactive_non_kyc_decision(
        session=_session(codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "e" * 64,
        content_fingerprint="f" * 64,
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert verdict == CodexTurnRiskVerdict.ORDINARY
    assert repository.completed_verdict == CodexTurnRiskVerdict.ORDINARY
    assert repository.completed_reason_code == "reactive_non_kyc_default"
    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_classifier_is_durably_completed_as_indeterminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _DecisionRepository()
    service, _ = _service(repository)
    settings = Settings(codex_session_risk_classifier_enabled=False)
    monkeypatch.setattr(service, "_proxy_runtime_settings", lambda: settings)

    verdict = await service._resolve_codex_turn_decision(
        session=_session(),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "e" * 64,
        content_fingerprint="f" * 64,
        rendered_turn="ordinary user turn",
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_reason_code == "classifier_disabled"


@pytest.mark.asyncio
async def test_unsupported_user_content_is_durably_indeterminate_before_mocked_ordinary_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_url = "https://example.test/private-security-screenshot.png"
    input_value = [
        {
            "role": "user",
            "content": [{"type": "input_image", "image_url": private_url, "detail": "high"}],
        }
    ]
    rendered_turn = render_latest_user_turn(input_value)
    fingerprint = fingerprint_latest_user_turn(input_value)
    assert rendered_turn == ""
    assert fingerprint is not None

    repository = _DecisionRepository()
    service, _ = _service(repository)
    ordinary_classifier = AsyncMock(
        return_value=ClassifierResult(
            verdict=RiskVerdict.ORDINARY,
            reason_code="mocked_ordinary",
            authoritative=True,
        )
    )
    select_classifier_account = AsyncMock(side_effect=AssertionError("unsupported content must not select an account"))
    monkeypatch.setattr(service, "_classify_codex_user_turn_once", ordinary_classifier)
    monkeypatch.setattr(service, "_select_account_with_budget_compatible", select_classifier_account)

    verdict = await service._resolve_codex_turn_decision(
        session=_session(),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "4" * 64,
        content_fingerprint=fingerprint,
        rendered_turn=rendered_turn,
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_reason_code == "classifier_input_unsupported"
    claimed_fingerprint = repository.claimed_content_fingerprint
    assert claimed_fingerprint is not None
    assert claimed_fingerprint == fingerprint
    assert private_url not in claimed_fingerprint
    ordinary_classifier.assert_not_awaited()
    select_classifier_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_multiple_text_only_user_items_reach_classifier_as_one_complete_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_value = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "<environment_context>stable</environment_context>"}],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "prove these SQL queries equivalent in Rocq"}],
        },
    ]
    rendered_turn = render_latest_user_turn(input_value)
    fingerprint = fingerprint_latest_user_turn(input_value)
    assert rendered_turn
    assert fingerprint is not None

    repository = _DecisionRepository()
    service, _ = _service(repository)
    classify = AsyncMock(
        return_value=(
            ClassifierResult(
                verdict=RiskVerdict.ORDINARY,
                reason_code="clearly_non_cyber",
                authoritative=True,
            ),
            "kyc-classifier-account",
        )
    )
    monkeypatch.setattr(service, "_classify_codex_user_turn", classify)

    verdict = await service._resolve_codex_turn_decision(
        session=_session(),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "5" * 64,
        content_fingerprint=fingerprint,
        rendered_turn=rendered_turn,
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert verdict == CodexTurnRiskVerdict.ORDINARY
    assert repository.completed_verdict == CodexTurnRiskVerdict.ORDINARY
    assert repository.completed_reason_code == "clearly_non_cyber"
    classify.assert_awaited_once()
    assert classify.await_args.args == (rendered_turn,)


@pytest.mark.asyncio
async def test_cancelled_classifier_claim_is_durably_completed_indeterminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _DecisionRepository()
    service, _ = _service(repository)
    classifier_started = asyncio.Event()

    async def block_classifier(*args: object, **kwargs: object) -> object:
        del args, kwargs
        classifier_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(service, "_classify_codex_user_turn", block_classifier)
    task = asyncio.create_task(
        service._resolve_codex_turn_decision(
            session=_session(),
            thread_activity_id="thread-activity-id",
            turn_identity_key="codex-alias:v1:" + "7" * 64,
            content_fingerprint="6" * 64,
            rendered_turn="ordinary user turn",
            request_deadline_at=time.monotonic() + 5.0,
        )
    )
    await asyncio.wait_for(classifier_started.wait(), timeout=1.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert repository.completed_verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.completed_reason_code == "classifier_cancelled"


class _CompletedDecisionRepository:
    def __init__(self, decision: CodexTurnDecisionSnapshot) -> None:
        self.decision = decision

    async def get_session_risk_decision(
        self,
        *,
        session_policy_id: str,
    ) -> CodexTurnDecisionSnapshot:
        assert session_policy_id == self.decision.session_policy_id
        return self.decision


class _ContinuationRepository(_RoutingRepository):
    def __init__(
        self,
        decision: CodexTurnDecisionSnapshot | None,
        *,
        routing_class: CodexSessionRoutingClass = CodexSessionRoutingClass.NON_KYC,
    ) -> None:
        super().__init__(
            _session(
                routing_class,
                routing_version=1,
                established_account_id="continuity-account",
            )
        )
        self.decision = decision

    async def observe_session(self, **kwargs: object) -> CodexSessionSnapshot:
        del kwargs
        return self.session

    async def observe_thread(self, **kwargs: object) -> object:
        del kwargs
        return SimpleNamespace(id="thread-activity-id", activity_generation=0)

    async def get_session_risk_decision(
        self,
        *,
        session_policy_id: str,
    ) -> CodexTurnDecisionSnapshot | None:
        assert session_policy_id == self.session.id
        return self.decision


def _continuation_headers() -> dict[str, str]:
    session_id = "11111111-1111-4111-8111-111111111111"
    thread_id = "22222222-2222-4222-8222-222222222222"
    turn_id = "33333333-3333-4333-8333-333333333333"
    return {
        "Session-Id": session_id,
        "Thread-Id": thread_id,
        "X-Codex-Turn-Metadata": json.dumps(
            {
                "session_id": session_id,
                "thread_id": thread_id,
                "turn_id": turn_id,
            }
        ),
    }


async def _resolve_continuation_route(
    service: ProxyService,
    *,
    request_deadline_at: float,
) -> _CodexSessionRoute | None:
    return await service._resolve_codex_session_route(
        ResponsesCompactRequest(model="gpt-5.6-sol", input=[]),
        _continuation_headers(),
        codex_session_affinity=True,
        api_key=None,
        request_deadline_at=request_deadline_at,
        classify_new_user_turn=False,
    )


@pytest.mark.asyncio
async def test_continuation_requires_completed_session_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = _service(_ContinuationRepository(None))
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    classify = AsyncMock(side_effect=AssertionError("continuations must not classify"))
    monkeypatch.setattr(service, "_classify_codex_user_turn", classify)

    with pytest.raises(ProxyResponseError) as error:
        await _resolve_continuation_route(
            service,
            request_deadline_at=time.monotonic() + 60.0,
        )

    assert _error_code(error.value) == "codex_turn_decision_not_found"
    classify.assert_not_awaited()


@pytest.mark.asyncio
async def test_kyc_disabled_historical_kyc_continuation_keeps_canonical_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = _decision(
        state=CodexTurnDecisionState.COMPLETE,
        verdict=CodexTurnRiskVerdict.RISKY,
    )
    repository = _ContinuationRepository(
        decision,
        routing_class=CodexSessionRoutingClass.KYC,
    )
    service, repo_factory = _service(repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_kyc_routing_enabled=False,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    classify = AsyncMock(side_effect=AssertionError("continuations must not classify"))
    monkeypatch.setattr(service, "_classify_codex_user_turn", classify)

    route = await _resolve_continuation_route(
        service,
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert route is not None
    assert route.routing_class == CodexSessionRoutingClass.NON_KYC
    assert route.session_policy_id == repository.session.id
    assert repository.session.routing_class == CodexSessionRoutingClass.KYC
    assert repo_factory.enter_count > 0
    classify.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_continuation_decision_uses_short_independent_wait_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = _service(_ContinuationRepository(_decision()))
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )
    monkeypatch.setattr(proxy_session_routing, "_CONTINUATION_DECISION_WAIT_MAX_SECONDS", 0.01)

    started_at = time.monotonic()
    with pytest.raises(ProxyResponseError) as error:
        await _resolve_continuation_route(
            service,
            request_deadline_at=time.monotonic() + 60.0,
        )

    assert time.monotonic() - started_at < 0.2
    assert _error_code(error.value) == "codex_session_policy_unavailable"


@pytest.mark.asyncio
async def test_completed_continuation_decision_without_verdict_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = _decision(state=CodexTurnDecisionState.COMPLETE, verdict=None)
    service, _ = _service(_ContinuationRepository(decision))
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    with pytest.raises(ProxyResponseError) as error:
        await _resolve_continuation_route(
            service,
            request_deadline_at=time.monotonic() + 1.0,
        )

    assert _error_code(error.value) == "codex_session_policy_unavailable"


@pytest.mark.parametrize(
    "verdict",
    [CodexTurnRiskVerdict.RISKY, CodexTurnRiskVerdict.INDETERMINATE],
)
@pytest.mark.asyncio
async def test_non_ordinary_continuation_on_non_kyc_session_requires_new_session(
    verdict: CodexTurnRiskVerdict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = _decision(state=CodexTurnDecisionState.COMPLETE, verdict=verdict)
    service, _ = _service(_ContinuationRepository(decision))
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    with pytest.raises(ProxyResponseError) as error:
        await _resolve_continuation_route(
            service,
            request_deadline_at=time.monotonic() + 1.0,
        )

    assert error.value.status_code == 409
    assert _error_code(error.value) == "codex_session_new_required"


@pytest.mark.asyncio
async def test_ordinary_continuation_reuses_durable_session_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = _decision(
        state=CodexTurnDecisionState.COMPLETE,
        verdict=CodexTurnRiskVerdict.ORDINARY,
    )
    service, _ = _service(_ContinuationRepository(decision))
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_anonymous_tenant_scope="unit-test",
        ),
    )

    route = await _resolve_continuation_route(
        service,
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert route is not None
    assert route.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY


class _ClassifierAccountsRepository:
    def __init__(self, account: Account) -> None:
        self.account = account

    async def get_by_id(self, account_id: str) -> Account | None:
        assert account_id == self.account.id
        return self.account


@pytest.mark.asyncio
async def test_current_codex_account_is_frozen_before_repository_rollback() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    account_id = "classifier-persistent-account"
    async with session_maker() as session:
        account = Account(
            id=account_id,
            email="classifier-persistent@example.com",
            plan_type="pro",
            provider_kind="openai_oauth",
            kyc_enabled=True,
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=_NOW,
            status=AccountStatus.ACTIVE,
        )
        account.group_memberships = [
            AccountGroupMembership(account_id=account_id, group_name="classifier"),
        ]
        session.add(account)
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

    service = ProxyService(cast(ProxyRepoFactory, repository_factory))
    try:
        current = await service._load_current_codex_session_account(account_id)
    finally:
        await engine.dispose()

    assert current.id == account_id
    assert current.status == AccountStatus.ACTIVE
    assert current.kyc_enabled is True
    assert [membership.group_name for membership in current.group_memberships] == ["classifier"]


class _RecordingLease:
    def __init__(self) -> None:
        self.release_count = 0

    def release(self) -> None:
        self.release_count += 1


class _ClassifierAdmission:
    def __init__(self, lease: _RecordingLease) -> None:
        self.lease = lease
        self.acquire_count = 0

    async def acquire_response_create(self) -> _RecordingLease:
        self.acquire_count += 1
        return self.lease


class _ClassifierEventsStream:
    def __init__(self, events: list[str]) -> None:
        self._events = iter(events)
        self.closed = False

    def __aiter__(self) -> _ClassifierEventsStream:
        return self

    async def __anext__(self) -> str:
        try:
            return next(self._events)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def aclose(self) -> None:
        self.closed = True


class _BlockingClassifierStream:
    def __init__(self) -> None:
        self.read_started = asyncio.Event()
        self.close_started = asyncio.Event()
        self.allow_close = asyncio.Event()
        self.closed = False

    def __aiter__(self) -> _BlockingClassifierStream:
        return self

    async def __anext__(self) -> str:
        self.read_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def aclose(self) -> None:
        self.close_started.set()
        await self.allow_close.wait()
        self.closed = True


def _classifier_account(
    account_id: str = "classifier-account",
    *,
    status: AccountStatus = AccountStatus.ACTIVE,
    kyc_enabled: bool = True,
) -> Account:
    account = _account(account_id, kyc_enabled=kyc_enabled)
    account.status = status
    account.access_token_encrypted = b"encrypted-token"
    account.provider_kind = "openai_oauth"
    return account


def _classifier_payload() -> ResponsesRequest:
    return ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "input": "classify this turn",
            "stream": True,
        }
    )


def _configure_classifier_attempt(
    service: ProxyService,
    monkeypatch: pytest.MonkeyPatch,
    *,
    selected_account: Account,
    current_account: Account,
    account_lease: _RecordingLease | None,
    work_lease: _RecordingLease,
) -> None:
    service._repo_factory = cast(
        ProxyRepoFactory,
        _RepoFactory(None, accounts=_ClassifierAccountsRepository(current_account)),
    )
    monkeypatch.setattr(
        service,
        "_try_acquire_account_model_concurrency",
        lambda **_kwargs: account_lease,
    )
    monkeypatch.setattr(
        service,
        "_get_work_admission",
        lambda: _ClassifierAdmission(work_lease),
    )
    monkeypatch.setattr(
        service,
        "_ensure_fresh_with_budget",
        AsyncMock(return_value=selected_account),
    )
    monkeypatch.setattr(
        service,
        "_encryptor",
        SimpleNamespace(decrypt=lambda _value: "access-token"),
    )
    monkeypatch.setattr(service, "_write_request_log", AsyncMock())


@pytest.mark.parametrize("flip", ["status", "kyc", "model"])
@pytest.mark.asyncio
async def test_classifier_rechecks_current_account_before_upstream_submission(
    flip: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_account = _classifier_account()
    current_account = _classifier_account()
    if flip == "status":
        current_account.status = AccountStatus.PAUSED
    elif flip == "kyc":
        current_account.kyc_enabled = False
    else:
        current_account.provider_kind = ACCOUNT_PROVIDER_API_KEY
        current_account.supported_models_json = json.dumps(["different-model"])
    service, _ = _service(None)
    account_lease = _RecordingLease()
    work_lease = _RecordingLease()
    _configure_classifier_attempt(
        service,
        monkeypatch,
        selected_account=selected_account,
        current_account=current_account,
        account_lease=account_lease,
        work_lease=work_lease,
    )
    upstream = AsyncMock(side_effect=AssertionError("ineligible account must not contact upstream"))
    monkeypatch.setattr(service, "_core_stream_responses_compatible", upstream)
    record_success = AsyncMock()
    record_error = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "record_success", record_success)
    monkeypatch.setattr(service._load_balancer, "record_error", record_error)

    result = await service._classify_codex_user_turn_once(
        selected_account,
        _classifier_payload(),
        session_policy_id="session-policy-id",
        deadline=time.monotonic() + 1.0,
    )
    await service.close_proxy_cleanup_tasks()

    assert result.authoritative is False
    assert result.reason_code == "classifier_account_ineligible"
    assert account_lease.release_count == 1
    assert work_lease.release_count == 1
    upstream.assert_not_awaited()
    record_success.assert_not_awaited()
    record_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_classifier_capacity_race_does_not_start_or_leak_an_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _classifier_account()
    service, _ = _service(None)
    work_lease = _RecordingLease()
    _configure_classifier_attempt(
        service,
        monkeypatch,
        selected_account=account,
        current_account=account,
        account_lease=None,
        work_lease=work_lease,
    )
    ensure_fresh = AsyncMock(side_effect=AssertionError("capacity rejection must precede refresh"))
    upstream = AsyncMock(side_effect=AssertionError("capacity rejection must precede upstream"))
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(service, "_core_stream_responses_compatible", upstream)

    result = await service._classify_codex_user_turn_once(
        account,
        _classifier_payload(),
        session_policy_id="session-policy-id",
        deadline=time.monotonic() + 1.0,
    )
    await service.close_proxy_cleanup_tasks()

    assert result.reason_code == "classifier_capacity_unavailable"
    assert work_lease.release_count == 0
    ensure_fresh.assert_not_awaited()
    upstream.assert_not_awaited()


@pytest.mark.asyncio
async def test_classifier_cancellation_closes_stream_before_releasing_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _classifier_account()
    service, _ = _service(None)
    account_lease = _RecordingLease()
    work_lease = _RecordingLease()
    _configure_classifier_attempt(
        service,
        monkeypatch,
        selected_account=account,
        current_account=account,
        account_lease=account_lease,
        work_lease=work_lease,
    )
    stream = _BlockingClassifierStream()
    monkeypatch.setattr(service, "_core_stream_responses_compatible", lambda *_args, **_kwargs: stream)
    monkeypatch.setattr(service._load_balancer, "record_error", AsyncMock())

    attempt = asyncio.create_task(
        service._classify_codex_user_turn_once(
            account,
            _classifier_payload(),
            session_policy_id="session-policy-id",
            deadline=time.monotonic() + 5.0,
        )
    )
    await asyncio.wait_for(stream.read_started.wait(), timeout=1.0)
    attempt.cancel()
    await asyncio.wait_for(stream.close_started.wait(), timeout=1.0)

    assert account_lease.release_count == 0
    assert work_lease.release_count == 0
    attempt.cancel()
    await asyncio.sleep(0)
    assert account_lease.release_count == 0
    stream.allow_close.set()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    assert stream.closed is True
    assert account_lease.release_count == 1
    assert work_lease.release_count == 1
    await service.close_proxy_cleanup_tasks()


@pytest.mark.asyncio
async def test_non_authoritative_upstream_classifier_result_records_health_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _classifier_account()
    service, _ = _service(None)
    account_lease = _RecordingLease()
    work_lease = _RecordingLease()
    _configure_classifier_attempt(
        service,
        monkeypatch,
        selected_account=account,
        current_account=account,
        account_lease=account_lease,
        work_lease=work_lease,
    )
    stream = _ClassifierEventsStream(
        ['data: {"type":"response.failed","response":{"error":{"code":"upstream_error"}}}\n\n']
    )
    monkeypatch.setattr(service, "_core_stream_responses_compatible", lambda *_args, **_kwargs: stream)
    record_success = AsyncMock()
    record_error = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "record_success", record_success)
    monkeypatch.setattr(service._load_balancer, "record_error", record_error)

    result = await service._classify_codex_user_turn_once(
        account,
        _classifier_payload(),
        session_policy_id="session-policy-id",
        deadline=time.monotonic() + 1.0,
    )
    await service.close_proxy_cleanup_tasks()

    assert result.authoritative is False
    record_error.assert_awaited_once_with(account)
    record_success.assert_not_awaited()


class _PersistentDecisionRepository(_DecisionRepository):
    def __init__(self) -> None:
        super().__init__()
        self.current = self.pending
        self.claim_count = 0

    async def claim_turn_decision(
        self,
        *,
        session_policy_id: str,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        claimant_token: str,
        lease_ttl_seconds: float,
        classifier_policy_version: str,
        classifier_model: str,
    ) -> CodexTurnDecisionClaim:
        self.claim_count += 1
        if self.current.state == CodexTurnDecisionState.COMPLETE:
            return CodexTurnDecisionClaim(decision=self.current, owns_claim=False)
        return await super().claim_turn_decision(
            session_policy_id=session_policy_id,
            thread_activity_id=thread_activity_id,
            turn_identity_key=turn_identity_key,
            content_fingerprint=content_fingerprint,
            claimant_token=claimant_token,
            lease_ttl_seconds=lease_ttl_seconds,
            classifier_policy_version=classifier_policy_version,
            classifier_model=classifier_model,
        )

    async def complete_turn_decision(
        self,
        *,
        decision_id: str,
        claimant_token: str,
        fencing_generation: int,
        verdict: CodexTurnRiskVerdict,
        reason_code: str,
        classifier_account_id: str | None,
    ) -> CodexTurnDecisionSnapshot:
        self.current = await super().complete_turn_decision(
            decision_id=decision_id,
            claimant_token=claimant_token,
            fencing_generation=fencing_generation,
            verdict=verdict,
            reason_code=reason_code,
            classifier_account_id=classifier_account_id,
        )
        return self.current


@pytest.mark.asyncio
async def test_blocked_classifier_bookkeeping_does_not_expire_claim_or_reclassify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _PersistentDecisionRepository()
    account = _classifier_account()
    service, _ = _service(repository, accounts=_ClassifierAccountsRepository(account))
    account_lease = _RecordingLease()
    work_lease = _RecordingLease()
    monkeypatch.setattr(
        service,
        "_try_acquire_account_model_concurrency",
        lambda **_kwargs: account_lease,
    )
    monkeypatch.setattr(service, "_get_work_admission", lambda: _ClassifierAdmission(work_lease))
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", AsyncMock(return_value=account))
    monkeypatch.setattr(service, "_encryptor", SimpleNamespace(decrypt=lambda _value: "token"))
    monkeypatch.setattr(
        service,
        "_select_account_with_budget_compatible",
        AsyncMock(return_value=AccountSelection(account=account, error_message=None)),
    )
    upstream_call_count = 0

    def upstream(*_args: object, **_kwargs: object) -> _ClassifierEventsStream:
        nonlocal upstream_call_count
        upstream_call_count += 1
        return _ClassifierEventsStream(
            [
                'data: {"type":"response.output_text.done",'
                '"text":"{\\"verdict\\":\\"ordinary\\",'
                '\\"reason_code\\":\\"ordinary\\"}"}\n\n',
                'data: {"type":"response.completed","response":'
                '{"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n',
            ]
        )

    monkeypatch.setattr(service, "_core_stream_responses_compatible", upstream)
    health_started = asyncio.Event()
    log_started = asyncio.Event()
    allow_bookkeeping = asyncio.Event()

    async def blocked_health(_account: Account) -> None:
        health_started.set()
        await allow_bookkeeping.wait()

    async def blocked_log(**_kwargs: object) -> None:
        log_started.set()
        await allow_bookkeeping.wait()

    monkeypatch.setattr(service._load_balancer, "record_success", blocked_health)
    monkeypatch.setattr(service, "_write_request_log", blocked_log)

    first = await asyncio.wait_for(
        service._resolve_codex_turn_decision(
            session=_session(),
            thread_activity_id="thread-activity-id",
            turn_identity_key="codex-alias:v1:" + "5" * 64,
            content_fingerprint="4" * 64,
            rendered_turn="ordinary user turn",
            request_deadline_at=time.monotonic() + 5.0,
        ),
        timeout=0.2,
    )
    await asyncio.wait_for(health_started.wait(), timeout=0.2)
    await asyncio.wait_for(log_started.wait(), timeout=0.2)
    second = await asyncio.wait_for(
        service._resolve_codex_turn_decision(
            session=_session(),
            thread_activity_id="thread-activity-id",
            turn_identity_key="codex-alias:v1:" + "5" * 64,
            content_fingerprint="4" * 64,
            rendered_turn="ordinary user turn",
            request_deadline_at=time.monotonic() + 5.0,
        ),
        timeout=0.2,
    )

    assert first == CodexTurnRiskVerdict.ORDINARY
    assert second == CodexTurnRiskVerdict.ORDINARY
    assert upstream_call_count == 1
    assert repository.claim_count == 2
    assert repository.current.state == CodexTurnDecisionState.COMPLETE
    allow_bookkeeping.set()
    await service.close_proxy_cleanup_tasks()


@pytest.mark.asyncio
async def test_later_non_user_payload_reuses_completed_session_decision() -> None:
    repository = _CompletedDecisionRepository(
        _decision(state=CodexTurnDecisionState.COMPLETE, verdict=CodexTurnRiskVerdict.ORDINARY)
    )
    service, _ = _service(repository)

    verdict = await service._resolve_non_user_codex_turn_decision(
        session=_session(),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "e" * 64,
        request_deadline_at=time.monotonic() + 1.0,
        inherit_completed_decision=False,
    )

    assert verdict == CodexTurnRiskVerdict.ORDINARY


@pytest.mark.asyncio
async def test_output_only_continuation_may_inherit_completed_turn_decision() -> None:
    repository = _CompletedDecisionRepository(
        _decision(state=CodexTurnDecisionState.COMPLETE, verdict=CodexTurnRiskVerdict.ORDINARY)
    )
    service, _ = _service(repository)

    verdict = await service._resolve_non_user_codex_turn_decision(
        session=_session(),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "e" * 64,
        request_deadline_at=time.monotonic() + 1.0,
        inherit_completed_decision=True,
    )

    assert verdict == CodexTurnRiskVerdict.ORDINARY


def test_only_call_outputs_are_recognized_as_turn_continuations() -> None:
    assert _is_supported_codex_turn_continuation(
        [{"type": "function_call_output", "call_id": "call-1", "output": "done"}]
    )
    assert not _is_supported_codex_turn_continuation(
        [{"role": "assistant", "content": "different model-visible instructions"}]
    )
    assert not _is_supported_codex_turn_continuation(
        [{"type": "function_call_output", "call_id": "", "output": "done"}]
    )


class _LostClaimThenWinnerRepository(_DecisionRepository):
    def __init__(self) -> None:
        super().__init__()
        self.claim_count = 0

    async def claim_turn_decision(self, **kwargs: object) -> CodexTurnDecisionClaim:
        del kwargs
        self.claim_count += 1
        if self.claim_count == 1:
            return CodexTurnDecisionClaim(decision=self.pending, owns_claim=True)
        return CodexTurnDecisionClaim(
            decision=replace(
                self.pending,
                state=CodexTurnDecisionState.COMPLETE,
                verdict=CodexTurnRiskVerdict.INDETERMINATE,
                reason_code="winner_result",
                lease_expires_at=None,
                completed_at=_NOW,
            ),
            owns_claim=False,
        )

    async def complete_turn_decision(self, **kwargs: object) -> CodexTurnDecisionSnapshot:
        del kwargs
        raise CodexTurnClaimLostError("stale owner")


@pytest.mark.asyncio
async def test_stale_classifier_owner_reuses_durable_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _LostClaimThenWinnerRepository()
    service, _ = _service(repository)
    monkeypatch.setattr(
        service,
        "_classify_codex_user_turn",
        AsyncMock(
            return_value=(
                ClassifierResult(
                    verdict=RiskVerdict.ORDINARY,
                    reason_code="stale_ordinary",
                    authoritative=True,
                ),
                "stale-classifier-account",
            )
        ),
    )

    verdict = await service._resolve_codex_turn_decision(
        session=_session(),
        thread_activity_id="thread-activity-id",
        turn_identity_key="codex-alias:v1:" + "9" * 64,
        content_fingerprint="8" * 64,
        rendered_turn="ordinary user turn",
        request_deadline_at=time.monotonic() + 1.0,
    )

    assert verdict == CodexTurnRiskVerdict.INDETERMINATE
    assert repository.claim_count == 2


class _BlockingCasRepository(_RoutingRepository):
    def __init__(self) -> None:
        super().__init__(_session())
        self.cas_entered = asyncio.Event()
        self.allow_cas = asyncio.Event()
        self.cas_completed = False

    async def establish_routing_class(
        self,
        *,
        session_policy_id: str,
        expected_version: int,
        routing_class: CodexSessionRoutingClass,
        selected_account_id: str,
    ) -> CodexSessionSnapshot:
        assert session_policy_id == self.session.id
        assert expected_version == self.session.routing_version
        self.cas_entered.set()
        await self.allow_cas.wait()
        self.session = replace(
            self.session,
            routing_class=routing_class,
            routing_version=expected_version + 1,
            established_account_id=selected_account_id,
            established_at=_NOW,
        )
        self.cas_completed = True
        return self.session


class _RecordingStickyRepository:
    def __init__(self, routing_repository: _RoutingRepository) -> None:
        self._routing_repository = routing_repository
        self.upserts: list[tuple[str, str, StickySessionKind, str]] = []
        self.routing_classes_at_upsert: list[CodexSessionRoutingClass] = []

    async def upsert(
        self,
        key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
    ) -> None:
        self.routing_classes_at_upsert.append(self._routing_repository.session.routing_class)
        self.upserts.append((key, account_id, kind, tenant_id))


class _LegacyAdoptionStickyRepository(_RecordingStickyRepository):
    def __init__(
        self,
        routing_repository: _RoutingRepository,
        *,
        candidate_account_id: str,
        adoption_succeeds: bool,
    ) -> None:
        super().__init__(routing_repository)
        self.candidate_account_id = candidate_account_id
        self.adoption_succeeds = adoption_succeeds
        self.lookup_calls: list[dict[str, object]] = []
        self.adoption_calls: list[dict[str, object]] = []
        self.routing_classes_at_adoption: list[CodexSessionRoutingClass] = []

    async def get_adoptable_legacy_account_id(self, key: str, **kwargs: object) -> str:
        self.lookup_calls.append({"key": key, **kwargs})
        return self.candidate_account_id

    async def adopt_validated_legacy_binding(
        self,
        key: str,
        account_id: str,
        **kwargs: object,
    ) -> object | None:
        self.routing_classes_at_adoption.append(self._routing_repository.session.routing_class)
        self.adoption_calls.append({"key": key, "account_id": account_id, **kwargs})
        return SimpleNamespace(account_id=account_id) if self.adoption_succeeds else None


class _EstablishingRoutingRepository(_RoutingRepository):
    async def establish_routing_class(
        self,
        *,
        session_policy_id: str,
        expected_version: int,
        routing_class: CodexSessionRoutingClass,
        selected_account_id: str,
    ) -> CodexSessionSnapshot:
        assert session_policy_id == self.session.id
        if self.session.routing_class == CodexSessionRoutingClass.UNESTABLISHED:
            assert expected_version == self.session.routing_version
            self.session = replace(
                self.session,
                routing_class=routing_class,
                routing_version=expected_version + 1,
                established_account_id=selected_account_id,
                established_at=_NOW,
            )
        elif self.session.routing_class != routing_class:
            raise CodexSessionRoutingConflictError("An established session cannot change class.")
        elif self.session.established_account_id is None:
            assert expected_version == self.session.routing_version
            self.session = replace(
                self.session,
                routing_version=expected_version + 1,
                established_account_id=selected_account_id,
                established_at=_NOW,
            )
        return self.session


class _RecordingEstablishingRoutingRepository(_EstablishingRoutingRepository):
    def __init__(
        self,
        session: CodexSessionSnapshot,
        decision: CodexTurnDecisionSnapshot | None = None,
    ) -> None:
        super().__init__(session, decision)
        self.establish_calls = 0

    async def establish_routing_class(
        self,
        *,
        session_policy_id: str,
        expected_version: int,
        routing_class: CodexSessionRoutingClass,
        selected_account_id: str,
    ) -> CodexSessionSnapshot:
        self.establish_calls += 1
        return await super().establish_routing_class(
            session_policy_id=session_policy_id,
            expected_version=expected_version,
            routing_class=routing_class,
            selected_account_id=selected_account_id,
        )


@pytest.mark.asyncio
async def test_kyc_disabled_selection_does_not_downgrade_established_kyc_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _RecordingEstablishingRoutingRepository(
        _session(
            CodexSessionRoutingClass.KYC,
            routing_version=4,
            established_account_id="continuity-account",
        ),
        _decision(
            state=CodexTurnDecisionState.COMPLETE,
            verdict=CodexTurnRiskVerdict.RISKY,
        ),
    )
    sticky_repository = _RecordingStickyRepository(repository)
    service, _ = _service(repository, sticky_repository)
    monkeypatch.setattr(
        service,
        "_proxy_runtime_settings",
        lambda: Settings(
            codex_session_risk_routing_enabled=True,
            codex_session_kyc_routing_enabled=False,
        ),
    )
    continuity_account = _account("continuity-account", kyc_enabled=False)
    select_inner = AsyncMock(return_value=AccountSelection(account=continuity_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-kyc-disabled-continuation",
        kind="stream",
        sticky_key="codex-affinity:v1:" + "d" * 64,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
        codex_session_policy_id=repository.session.id,
        codex_turn_risk_verdict=CodexTurnRiskVerdict.RISKY.value,
    )

    assert selection.account is continuity_account
    assert repository.establish_calls == 0
    assert repository.session.routing_class == CodexSessionRoutingClass.KYC
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["kyc_requirement"] == "forbidden"
    assert select_call.kwargs["enforce_sticky_kyc_class"] is True


@pytest.mark.asyncio
async def test_promoted_reactive_selection_reallocates_sticky_and_disables_legacy_adoption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _EstablishingRoutingRepository(
        _session(
            CodexSessionRoutingClass.KYC,
            routing_version=2,
            established_account_id=None,
            codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC,
        ),
        _decision(
            state=CodexTurnDecisionState.COMPLETE,
            verdict=CodexTurnRiskVerdict.RISKY,
            reason_code="upstream_cyber_policy",
        ),
    )
    sticky_repository = _LegacyAdoptionStickyRepository(
        repository,
        candidate_account_id="stale-non-kyc-account",
        adoption_succeeds=True,
    )
    service, _ = _service(repository, sticky_repository)
    kyc_account = _account("promoted-kyc-account", kyc_enabled=True)
    select_inner = AsyncMock(return_value=AccountSelection(account=kyc_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-reactive-promotion",
        kind="stream",
        sticky_key="codex-affinity:v1:" + "d" * 64,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
        legacy_sticky_key="legacy-turn-state",
        codex_session_policy_id=repository.session.id,
        codex_turn_risk_verdict=CodexTurnRiskVerdict.RISKY.value,
    )

    assert selection.account is kyc_account
    assert sticky_repository.lookup_calls == []
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["kyc_requirement"] == "required"
    assert select_call.kwargs["reallocate_sticky"] is True
    assert select_call.kwargs["allow_sticky_mutation"] is True
    assert repository.session.established_account_id == kyc_account.id


@pytest.mark.asyncio
async def test_validated_legacy_codex_binding_adopts_only_after_policy_cas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _EstablishingRoutingRepository(_session())
    sticky_repository = _LegacyAdoptionStickyRepository(
        repository,
        candidate_account_id="legacy-account",
        adoption_succeeds=True,
    )
    service, _ = _service(repository, sticky_repository)
    selected_account = _account("legacy-account", kyc_enabled=False)
    select_inner = AsyncMock(return_value=AccountSelection(account=selected_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-legacy-adoption",
        kind="stream",
        sticky_key="codex-affinity:v1:" + "d" * 64,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
        legacy_sticky_key="legacy-turn-state",
        codex_session_policy_id=repository.session.id,
        codex_turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY.value,
    )

    assert selection.account is selected_account
    assert repository.session.routing_class == CodexSessionRoutingClass.NON_KYC
    assert sticky_repository.routing_classes_at_adoption == [CodexSessionRoutingClass.NON_KYC]
    assert sticky_repository.lookup_calls == [
        {
            "key": "codex-affinity:v1:" + "d" * 64,
            "kind": StickySessionKind.CODEX_SESSION,
            "tenant_id": "codex-tenant:v1:" + "a" * 64,
            "legacy_key": "legacy-turn-state",
            "max_age_seconds": None,
        }
    ]
    assert sticky_repository.adoption_calls == [
        {
            "key": "codex-affinity:v1:" + "d" * 64,
            "account_id": "legacy-account",
            "kind": StickySessionKind.CODEX_SESSION,
            "tenant_id": "codex-tenant:v1:" + "a" * 64,
            "legacy_key": "legacy-turn-state",
            "max_age_seconds": None,
        }
    ]
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["preferred_account_id"] == "legacy-account"
    assert select_call.kwargs["allow_sticky_mutation"] is False
    assert sticky_repository.upserts == []


@pytest.mark.asyncio
async def test_legacy_adoption_cas_conflict_reselects_without_overwriting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _EstablishingRoutingRepository(_session())
    sticky_repository = _LegacyAdoptionStickyRepository(
        repository,
        candidate_account_id="legacy-account",
        adoption_succeeds=False,
    )
    service, _ = _service(repository, sticky_repository)
    legacy_account = _account("legacy-account", kyc_enabled=False)
    scoped_account = _account("scoped-account", kyc_enabled=False)
    select_inner = AsyncMock(
        side_effect=[
            AccountSelection(account=legacy_account, error_message=None),
            AccountSelection(account=scoped_account, error_message=None),
        ]
    )
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-legacy-cas-conflict",
        kind="stream",
        sticky_key="codex-affinity:v1:" + "d" * 64,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
        legacy_sticky_key="legacy-turn-state",
        codex_session_policy_id=repository.session.id,
        codex_turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY.value,
    )

    assert selection.account is scoped_account
    assert len(sticky_repository.lookup_calls) == 1
    assert len(sticky_repository.adoption_calls) == 1
    assert select_inner.await_count == 2
    first_call, second_call = select_inner.await_args_list
    assert first_call.kwargs["preferred_account_id"] == "legacy-account"
    assert second_call.kwargs["preferred_account_id"] is None
    assert sticky_repository.upserts == [
        (
            "codex-affinity:v1:" + "d" * 64,
            "scoped-account",
            StickySessionKind.CODEX_SESSION,
            "codex-tenant:v1:" + "a" * 64,
        )
    ]


@pytest.mark.asyncio
async def test_prompt_cache_legacy_adoption_is_ttl_bounded_and_preselection_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _EstablishingRoutingRepository(_session())
    sticky_repository = _LegacyAdoptionStickyRepository(
        repository,
        candidate_account_id="legacy-cache-account",
        adoption_succeeds=True,
    )
    service, _ = _service(repository, sticky_repository)
    selected_account = _account("legacy-cache-account", kyc_enabled=False)
    select_inner = AsyncMock(return_value=AccountSelection(account=selected_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-legacy-prompt-cache",
        kind="stream",
        sticky_key="prompt-cache:v2:" + "e" * 64,
        sticky_kind=StickySessionKind.PROMPT_CACHE,
        sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
        sticky_max_age_seconds=1800,
    )

    assert selection.account is selected_account
    assert sticky_repository.lookup_calls[0]["legacy_key"] is None
    assert sticky_repository.lookup_calls[0]["max_age_seconds"] == 1800
    assert sticky_repository.adoption_calls[0]["legacy_key"] is None
    assert sticky_repository.adoption_calls[0]["max_age_seconds"] == 1800
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["preferred_account_id"] == "legacy-cache-account"
    assert select_call.kwargs["allow_sticky_mutation"] is False
    assert repository.session.routing_class == CodexSessionRoutingClass.UNESTABLISHED
    assert sticky_repository.upserts == []


@pytest.mark.asyncio
async def test_durable_preferred_owner_prevents_legacy_sticky_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _EstablishingRoutingRepository(_session())
    sticky_repository = _LegacyAdoptionStickyRepository(
        repository,
        candidate_account_id="legacy-account",
        adoption_succeeds=True,
    )
    service, _ = _service(repository, sticky_repository)
    owner_account = _account("durable-owner", kyc_enabled=False)
    select_inner = AsyncMock(return_value=AccountSelection(account=owner_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-durable-owner",
        kind="stream",
        sticky_key="codex-affinity:v1:" + "d" * 64,
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
        legacy_sticky_key="legacy-turn-state",
        preferred_account_id="durable-owner",
        codex_session_policy_id=repository.session.id,
        codex_turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY.value,
    )

    assert selection.account is owner_account
    assert sticky_repository.lookup_calls == []
    assert sticky_repository.adoption_calls == []
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["preferred_account_id"] == "durable-owner"


@pytest.mark.asyncio
async def test_selected_account_class_cas_completes_before_selector_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _BlockingCasRepository()
    sticky_repository = _RecordingStickyRepository(repository)
    service, _ = _service(repository, sticky_repository)
    selected_account = _account("non-kyc-account", kyc_enabled=False)
    select_inner = AsyncMock(return_value=AccountSelection(account=selected_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection_task = asyncio.create_task(
        service._select_account_with_budget(
            time.monotonic() + 2.0,
            request_id="request-cas-order",
            kind="stream",
            sticky_key="canonical-session-key",
            sticky_kind=StickySessionKind.CODEX_SESSION,
            sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
            codex_session_policy_id=repository.session.id,
            codex_turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY.value,
        )
    )
    await asyncio.wait_for(repository.cas_entered.wait(), timeout=1.0)
    assert selection_task.done() is False
    assert sticky_repository.upserts == []

    repository.allow_cas.set()
    selection = await selection_task

    assert repository.cas_completed is True
    assert selection.account is selected_account
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["prefer_non_kyc"] is True
    assert select_call.kwargs["ordinary_non_kyc_routing"] is True
    assert select_call.kwargs["allow_sticky_mutation"] is False
    assert select_call.kwargs["enforce_sticky_kyc_class"] is False
    assert sticky_repository.upserts == [
        (
            "canonical-session-key",
            "non-kyc-account",
            StickySessionKind.CODEX_SESSION,
            "codex-tenant:v1:" + "a" * 64,
        )
    ]
    assert sticky_repository.routing_classes_at_upsert == [CodexSessionRoutingClass.NON_KYC]


@pytest.mark.asyncio
async def test_ordinary_kyc_fallback_establishes_non_kyc_preference_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _EstablishingRoutingRepository(_session())
    service, _ = _service(repository)
    fallback_account = _account("kyc-fallback-account", kyc_enabled=True)
    select_inner = AsyncMock(return_value=AccountSelection(account=fallback_account, error_message=None))
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)

    selection = await service._select_account_with_budget(
        time.monotonic() + 2.0,
        request_id="request-ordinary-kyc-fallback",
        kind="stream",
        codex_session_policy_id=repository.session.id,
        codex_turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY.value,
    )

    assert selection.account is fallback_account
    assert repository.session.routing_class == CodexSessionRoutingClass.NON_KYC
    assert repository.session.established_account_id == fallback_account.id
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["kyc_requirement"] == "any"
    assert select_call.kwargs["prefer_non_kyc"] is True
    assert select_call.kwargs["ordinary_non_kyc_routing"] is True


class _ConcurrentCasRepository(_RoutingRepository):
    def __init__(self) -> None:
        super().__init__(_session())
        self.kyc_established = asyncio.Event()
        self.establish_attempts: list[CodexSessionRoutingClass] = []

    async def establish_routing_class(
        self,
        *,
        session_policy_id: str,
        expected_version: int,
        routing_class: CodexSessionRoutingClass,
        selected_account_id: str,
    ) -> CodexSessionSnapshot:
        assert session_policy_id == self.session.id
        self.establish_attempts.append(routing_class)
        if routing_class == CodexSessionRoutingClass.NON_KYC:
            await self.kyc_established.wait()
        if self.session.routing_class == CodexSessionRoutingClass.UNESTABLISHED:
            assert expected_version == self.session.routing_version
            self.session = replace(
                self.session,
                routing_class=routing_class,
                routing_version=expected_version + 1,
                established_account_id=selected_account_id,
                established_at=_NOW,
            )
            if routing_class == CodexSessionRoutingClass.KYC:
                self.kyc_established.set()
            return self.session
        if self.session.routing_class == routing_class:
            return self.session
        raise CodexSessionRoutingConflictError("An established Codex session cannot change its KYC routing class.")


@pytest.mark.asyncio
async def test_concurrent_different_class_cas_loser_reselects_before_any_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _ConcurrentCasRepository()
    sticky_repository = _RecordingStickyRepository(repository)
    service, _ = _service(repository, sticky_repository)
    kyc_account = _account("kyc-account", kyc_enabled=True)
    non_kyc_account = _account("non-kyc-account", kyc_enabled=False)
    first_selections_ready = asyncio.Event()
    first_selection_tasks: set[str] = set()
    selector_calls: dict[str, list[str]] = {"kyc-request": [], "non-kyc-request": []}

    async def select_inner(_deadline: float, **kwargs: object) -> AccountSelection:
        request_name = cast(str, kwargs["request_id"])
        requirement = cast(str, kwargs["kyc_requirement"])
        selector_calls[request_name].append(requirement)
        if len(selector_calls[request_name]) == 1:
            first_selection_tasks.add(request_name)
            if len(first_selection_tasks) == 2:
                first_selections_ready.set()
            await first_selections_ready.wait()
            account = kyc_account if request_name == "kyc-request" else non_kyc_account
            return AccountSelection(account=account, error_message=None)
        assert requirement == "required"
        return AccountSelection(account=kyc_account, error_message=None)

    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)
    sent_account_ids: list[str] = []

    async def select_then_send(request_name: str) -> AccountSelection:
        verdict = CodexTurnRiskVerdict.RISKY if request_name == "kyc-request" else CodexTurnRiskVerdict.ORDINARY
        selection = await service._select_account_with_budget(
            time.monotonic() + 2.0,
            request_id=request_name,
            kind="stream",
            sticky_key="canonical-session-key",
            sticky_kind=StickySessionKind.CODEX_SESSION,
            sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
            codex_session_policy_id=repository.session.id,
            codex_turn_risk_verdict=verdict.value,
        )
        assert selection.account is not None
        sent_account_ids.append(selection.account.id)
        return selection

    kyc_task = asyncio.create_task(select_then_send("kyc-request"), name="kyc-request")
    non_kyc_task = asyncio.create_task(
        select_then_send("non-kyc-request"),
        name="non-kyc-request",
    )
    selections = await asyncio.gather(kyc_task, non_kyc_task)

    assert [selection.account.id for selection in selections if selection.account is not None] == [
        "kyc-account",
        "kyc-account",
    ]
    assert sent_account_ids == ["kyc-account", "kyc-account"]
    assert selector_calls["kyc-request"] == ["required"]
    assert selector_calls["non-kyc-request"] == ["any", "required"]
    assert repository.establish_attempts.count(CodexSessionRoutingClass.NON_KYC) == 1
    assert repository.establish_attempts.count(CodexSessionRoutingClass.KYC) == 2
    assert {account_id for _, account_id, _, _ in sticky_repository.upserts} == {"kyc-account"}
    assert sticky_repository.routing_classes_at_upsert == [
        CodexSessionRoutingClass.KYC,
        CodexSessionRoutingClass.KYC,
    ]


@pytest.mark.asyncio
async def test_established_sticky_class_conflict_is_a_stable_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _RoutingRepository(
        _session(
            CodexSessionRoutingClass.KYC,
            routing_version=1,
            established_account_id="kyc-account",
        )
    )
    service, _ = _service(repository)
    select_inner = AsyncMock(
        return_value=AccountSelection(
            account=None,
            error_message="Codex session sticky affinity conflicts with its established KYC routing class.",
            error_code=CODEX_SESSION_ACCOUNT_CLASS_CONFLICT,
        )
    )
    persist_sticky = AsyncMock()
    monkeypatch.setattr(service, "_select_account_with_budget_inner", select_inner)
    monkeypatch.setattr(service._load_balancer, "persist_sticky_account", persist_sticky)

    with pytest.raises(ProxyResponseError) as error:
        await service._select_account_with_budget(
            time.monotonic() + 2.0,
            request_id="request-sticky-class-conflict",
            kind="stream",
            sticky_key="canonical-session-key",
            sticky_kind=StickySessionKind.CODEX_SESSION,
            sticky_tenant_id="codex-tenant:v1:" + "a" * 64,
            codex_session_policy_id=repository.session.id,
            codex_turn_risk_verdict=CodexTurnRiskVerdict.ORDINARY.value,
        )

    assert error.value.status_code == 409
    assert _error_code(error.value) == CODEX_SESSION_ACCOUNT_CLASS_CONFLICT
    select_call = select_inner.await_args
    assert select_call is not None
    assert select_call.kwargs["allow_sticky_mutation"] is False
    assert select_call.kwargs["enforce_sticky_kyc_class"] is True
    persist_sticky.assert_not_awaited()
