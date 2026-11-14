from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocket
from sqlalchemy import select

from app.core.clients.proxy import ProxyResponseError
from app.core.clients.proxy_websocket import UpstreamResponsesWebSocket, UpstreamWebSocketMessage
from app.core.config.settings import Settings
from app.core.types import JsonValue
from app.db.models import (
    Account,
    AccountGroupMembership,
    AccountStatus,
    CodexSessionPolicy,
    CodexSessionRoutingClass,
    CodexTurnRiskDecision,
    CodexTurnRiskVerdict,
)
from app.db.session import SessionLocal
from app.modules.api_keys.service import ApiKeyData
from app.modules.codex_sessions.classifier import ClassifierResult, RiskVerdict
from app.modules.codex_sessions.repository import CodexSessionRepository
from app.modules.proxy._service.support import _AffinityPolicy, _PreparedWebSocketRequest, _WebSocketRequestState
from app.modules.proxy._service.websocket import orchestration as websocket_orchestration
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories
from app.modules.proxy.service import ProxyService

pytestmark = pytest.mark.unit

ROOT_ID = "019f6333-70eb-7e62-b5bc-c6ad7eaea812"
THREAD_ID = "019f6766-52e0-70b0-947f-06d08b488ec8"
FIRST_TURN_ID = "019f6766-a4c8-78a0-83d9-9418ace76f4e"
SECOND_TURN_ID = "019f6767-e18a-7292-aa16-a80716c9e2aa"
OTHER_ID = "019f6767-64e9-7fd1-8fb3-d73ea0d198a3"


@pytest.mark.asyncio
async def test_websocket_terminal_paths_complete_codex_activity_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ProxyService(cast(ProxyRepoFactory, _repository_context))
    complete = AsyncMock()
    monkeypatch.setattr(service, "_complete_codex_session_inference", complete)
    request_state = _WebSocketRequestState(
        request_id="request-lifecycle-terminal",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        codex_thread_activity_id="thread-activity-lifecycle",
        codex_turn_identity_key="codex-alias:v1:" + "a" * 64,
        codex_activity_generation=3,
    )

    await asyncio.gather(
        service._complete_websocket_codex_activity(request_state),
        service._complete_websocket_codex_activity(request_state),
        service._complete_websocket_codex_activity(request_state),
    )

    complete.assert_awaited_once_with(
        thread_activity_id="thread-activity-lifecycle",
        turn_identity_key="codex-alias:v1:" + "a" * 64,
        activity_generation=3,
    )
    assert request_state.codex_activity_terminal_scheduled is True


@asynccontextmanager
async def _repository_context() -> AsyncIterator[ProxyRepositories]:
    async with SessionLocal() as session:
        yield cast(
            ProxyRepositories,
            SimpleNamespace(codex_sessions=CodexSessionRepository(session)),
        )


def _headers() -> dict[str, str]:
    return {
        "Session-Id": ROOT_ID,
        "Thread-Id": THREAD_ID,
        "X-Codex-Turn-Metadata": _turn_metadata(FIRST_TURN_ID),
    }


def _turn_metadata(
    turn_id: str,
    *,
    session_id: str = ROOT_ID,
    thread_id: str = THREAD_ID,
    request_kind: str = "turn",
) -> str:
    return json.dumps(
        {
            "session_id": session_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "request_kind": request_kind,
        },
        separators=(",", ":"),
    )


def _response_create(
    turn_id: str,
    text: str,
    *,
    session_id: str = ROOT_ID,
    thread_id: str = THREAD_ID,
    generate: bool | None = None,
) -> dict[str, JsonValue]:
    payload: dict[str, JsonValue] = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "input": text,
        "client_metadata": {
            "session_id": session_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "x-codex-turn-metadata": _turn_metadata(
                turn_id,
                session_id=session_id,
                thread_id=thread_id,
                request_kind="prewarm" if generate is False else "turn",
            ),
        },
    }
    if generate is not None:
        payload["generate"] = generate
    return payload


def _settings() -> Settings:
    return Settings(
        codex_session_risk_routing_enabled=True,
        codex_session_risk_classifier_enabled=True,
        codex_session_risk_classifier_timeout_seconds=1.0,
        codex_session_risk_classifier_lease_seconds=6.0,
        codex_session_anonymous_tenant_scope="websocket-routing-test",
    )


def _error_code(error: ProxyResponseError) -> str | None:
    return error.payload["error"].get("code")


def _service(monkeypatch: pytest.MonkeyPatch) -> tuple[ProxyService, AsyncMock, AsyncMock]:
    service = ProxyService(cast(ProxyRepoFactory, _repository_context))
    classifier = AsyncMock(
        return_value=(
            ClassifierResult(
                verdict=RiskVerdict.ORDINARY,
                reason_code="ordinary_turn",
            ),
            None,
        )
    )
    reserve = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "_proxy_runtime_settings", _settings)
    monkeypatch.setattr(service, "_refresh_websocket_api_key_policy", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_reserve_websocket_api_key_usage", reserve)
    monkeypatch.setattr(service, "_classify_codex_user_turn", classifier)
    return service, classifier, reserve


@pytest.mark.asyncio
async def test_two_websocket_turns_share_one_session_classification(
    db_setup: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert db_setup is True
    service, classifier, _reserve = _service(monkeypatch)

    first = await service._prepare_websocket_response_create_request(
        _response_create(FIRST_TURN_ID, "first user turn"),
        headers=_headers(),
        codex_session_affinity=True,
        openai_cache_affinity=False,
        sticky_threads_enabled=False,
        openai_cache_affinity_max_age_seconds=300,
        api_key=None,
    )
    second = await service._prepare_websocket_response_create_request(
        _response_create(SECOND_TURN_ID, "second user turn"),
        headers=_headers(),
        codex_session_affinity=True,
        openai_cache_affinity=False,
        sticky_threads_enabled=False,
        openai_cache_affinity_max_age_seconds=300,
        api_key=None,
    )

    assert classifier.await_count == 1
    assert first.affinity_policy.session_policy_id == second.affinity_policy.session_policy_id
    assert first.affinity_policy.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY.value
    assert second.affinity_policy.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY.value
    async with SessionLocal() as session:
        decisions = list((await session.scalars(select(CodexTurnRiskDecision))).all())
    assert len(decisions) == 1
    assert {decision.verdict for decision in decisions} == {CodexTurnRiskVerdict.ORDINARY}
    assert decisions[0].turn_identity_key == first.request_state.codex_turn_identity_key


@pytest.mark.asyncio
async def test_backend_restart_and_changed_compacted_content_reuse_session_decision(
    db_setup: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert db_setup is True
    first_service, first_classifier, _first_reserve = _service(monkeypatch)
    first = await first_service._prepare_websocket_response_create_request(
        _response_create(FIRST_TURN_ID, "large pre-compaction user and tool context"),
        headers=_headers(),
        codex_session_affinity=True,
        openai_cache_affinity=False,
        sticky_threads_enabled=False,
        openai_cache_affinity_max_age_seconds=300,
        api_key=None,
    )

    restarted_service, restarted_classifier, _restarted_reserve = _service(monkeypatch)
    restarted = await restarted_service._prepare_websocket_response_create_request(
        _response_create(FIRST_TURN_ID, "short rewritten context after remote compaction"),
        headers=_headers(),
        codex_session_affinity=True,
        openai_cache_affinity=False,
        sticky_threads_enabled=False,
        openai_cache_affinity_max_age_seconds=300,
        api_key=None,
    )

    first_classifier.assert_awaited_once()
    restarted_classifier.assert_not_awaited()
    assert first.affinity_policy.session_policy_id == restarted.affinity_policy.session_policy_id
    assert restarted.affinity_policy.turn_risk_verdict == CodexTurnRiskVerdict.ORDINARY.value
    async with SessionLocal() as session:
        decisions = list((await session.scalars(select(CodexTurnRiskDecision))).all())
    assert len(decisions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_field", ["session_id", "thread_id"])
async def test_websocket_payload_root_or_thread_conflict_fails_before_classifier_and_reservation(
    db_setup: bool,
    monkeypatch: pytest.MonkeyPatch,
    conflicting_field: str,
) -> None:
    assert db_setup is True
    service, classifier, reserve = _service(monkeypatch)
    session_id = OTHER_ID if conflicting_field == "session_id" else ROOT_ID
    thread_id = OTHER_ID if conflicting_field == "thread_id" else THREAD_ID

    with pytest.raises(ProxyResponseError) as error:
        await service._prepare_websocket_response_create_request(
            _response_create(
                FIRST_TURN_ID,
                "conflicting identity",
                session_id=session_id,
                thread_id=thread_id,
            ),
            headers=_headers(),
            codex_session_affinity=True,
            openai_cache_affinity=False,
            sticky_threads_enabled=False,
            openai_cache_affinity_max_age_seconds=300,
            api_key=None,
        )

    assert _error_code(error.value) == "codex_session_identity_conflict"
    classifier.assert_not_awaited()
    reserve.assert_not_awaited()
    async with SessionLocal() as session:
        policies = list((await session.scalars(select(CodexSessionPolicy))).all())
    assert policies == []


@pytest.mark.asyncio
async def test_websocket_generate_false_prewarm_cannot_classify_or_establish_new_session(
    db_setup: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert db_setup is True
    service, classifier, reserve = _service(monkeypatch)

    with pytest.raises(ProxyResponseError) as error:
        await service._prepare_websocket_response_create_request(
            _response_create(
                FIRST_TURN_ID,
                "startup prewarm context",
                generate=False,
            ),
            headers=_headers(),
            codex_session_affinity=True,
            openai_cache_affinity=False,
            sticky_threads_enabled=False,
            openai_cache_affinity_max_age_seconds=300,
            api_key=None,
        )

    assert _error_code(error.value) == "codex_session_policy_unavailable"
    classifier.assert_not_awaited()
    reserve.assert_not_awaited()
    async with SessionLocal() as session:
        policies = list((await session.scalars(select(CodexSessionPolicy))).all())
        decisions = list((await session.scalars(select(CodexTurnRiskDecision))).all())
    assert len(policies) == 1
    assert policies[0].routing_class == CodexSessionRoutingClass.UNESTABLISHED
    assert policies[0].established_account_id is None
    assert decisions == []


@pytest.mark.asyncio
async def test_codex_startup_prewarm_without_turn_id_fails_before_policy_or_upstream_work(
    db_setup: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert db_setup is True
    service, classifier, reserve = _service(monkeypatch)

    with pytest.raises(ProxyResponseError) as error:
        await service._prepare_websocket_response_create_request(
            _response_create("", "startup prewarm context", generate=False),
            headers=_headers(),
            codex_session_affinity=True,
            openai_cache_affinity=False,
            sticky_threads_enabled=False,
            openai_cache_affinity_max_age_seconds=300,
            api_key=None,
        )

    assert _error_code(error.value) == "codex_session_identity_malformed"
    classifier.assert_not_awaited()
    reserve.assert_not_awaited()
    async with SessionLocal() as session:
        policies = list((await session.scalars(select(CodexSessionPolicy))).all())
        decisions = list((await session.scalars(select(CodexTurnRiskDecision))).all())
    assert policies == []
    assert decisions == []


def _account(
    account_id: str,
    *,
    kyc_enabled: bool,
    groups: tuple[str, ...] = (),
) -> Account:
    account = Account(
        id=account_id,
        email=f"{account_id}@example.com",
        plan_type="pro",
        status=AccountStatus.ACTIVE,
        kyc_enabled=kyc_enabled,
    )
    account.group_memberships = [AccountGroupMembership(account_id=account_id, group_name=group) for group in groups]
    return account


def _api_key(
    *,
    name: str,
    assigned_account_ids: tuple[str, ...] = (),
    allowed_groups: tuple[str, ...] = (),
) -> ApiKeyData:
    return ApiKeyData(
        id="websocket-live-key",
        name=name,
        key_prefix="sk-websocket",
        allowed_models=["gpt-5.6-sol"],
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=None,
        expires_at=None,
        is_active=True,
        created_at=datetime(2026, 7, 19, tzinfo=UTC),
        last_used_at=None,
        allowed_groups=list(allowed_groups),
        account_assignment_scope_enabled=bool(assigned_account_ids),
        assigned_account_ids=list(assigned_account_ids),
    )


def _affinity(
    *,
    policy_id: str,
    routing_class: str,
    key_suffix: str,
) -> _AffinityPolicy:
    return _AffinityPolicy(
        key=f"codex-affinity:v1:{key_suffix * 64}",
        tenant_id="codex-tenant:v1:" + "d" * 64,
        session_policy_id=policy_id,
        turn_risk_verdict="ordinary",
        session_routing_class=routing_class,
    )


@pytest.mark.parametrize(
    ("routing_class", "account_kyc_enabled", "expected_reusable"),
    [
        (CodexSessionRoutingClass.NON_KYC.value, False, True),
        (CodexSessionRoutingClass.NON_KYC.value, True, True),
        (CodexSessionRoutingClass.KYC.value, True, True),
        (CodexSessionRoutingClass.KYC.value, False, False),
    ],
)
def test_websocket_affinity_account_compatibility_is_asymmetric(
    routing_class: str,
    account_kyc_enabled: bool,
    expected_reusable: bool,
) -> None:
    affinity = _affinity(
        policy_id="policy-asymmetric-compatibility",
        routing_class=routing_class,
        key_suffix="a",
    )
    account = _account(
        "account-asymmetric-compatibility",
        kyc_enabled=account_kyc_enabled,
    )

    assert (
        websocket_orchestration._websocket_affinity_can_reuse_account(
            affinity,
            affinity,
            account,
        )
        is expected_reusable
    )


def _prepared_request(
    *,
    request_id: str,
    text_data: str,
    affinity: _AffinityPolicy,
    api_key: ApiKeyData | None = None,
) -> _PreparedWebSocketRequest:
    request_state = _WebSocketRequestState(
        request_id=request_id,
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        request_deadline_at=time.monotonic() + 10.0,
        request_text=text_data,
        affinity_policy=affinity,
        api_key=api_key,
    )
    return _PreparedWebSocketRequest(
        text_data=text_data,
        request_state=request_state,
        affinity_policy=affinity,
    )


class _ResidentUpstream:
    def __init__(
        self,
        response_id: str | tuple[str, ...],
        *,
        suppress_cancellation: bool = False,
    ) -> None:
        self.sent_text: list[str] = []
        self.closed = False
        self.cancellation_seen = asyncio.Event()
        self.allow_cancelled_receive_finish = asyncio.Event()
        self._suppress_cancellation = suppress_cancellation
        self._messages: asyncio.Queue[UpstreamWebSocketMessage] = asyncio.Queue()
        response_ids = (response_id,) if isinstance(response_id, str) else response_id
        for current_response_id in response_ids:
            for payload in (
                {
                    "type": "response.created",
                    "response": {"id": current_response_id, "status": "in_progress"},
                },
                {
                    "type": "response.completed",
                    "response": {
                        "id": current_response_id,
                        "status": "completed",
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    },
                },
            ):
                self._messages.put_nowait(
                    UpstreamWebSocketMessage(
                        kind="text",
                        text=json.dumps(payload, separators=(",", ":")),
                    )
                )

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)

    async def send_bytes(self, _data: bytes) -> None:
        return None

    async def receive(self) -> UpstreamWebSocketMessage:
        try:
            return await self._messages.get()
        except asyncio.CancelledError:
            if not self._suppress_cancellation:
                raise
            self.cancellation_seen.set()
            await self.allow_cancelled_receive_finish.wait()
            raise

    async def close(self) -> None:
        self.closed = True

    def response_header(self, _name: str) -> str | None:
        return None


class _TwoTurnDownstream:
    def __init__(self, first_text: str, second_text: str) -> None:
        self._first_text = first_text
        self._second_text = second_text
        self._step = 0
        self._first_completed = asyncio.Event()
        self._second_terminal = asyncio.Event()
        self.sent_text: list[str] = []

    async def receive(self) -> dict[str, object]:
        if self._step == 0:
            self._step = 1
            return {"type": "websocket.receive", "text": self._first_text}
        if self._step == 1:
            await self._first_completed.wait()
            self._step = 2
            return {"type": "websocket.receive", "text": self._second_text}
        await self._second_terminal.wait()
        return {"type": "websocket.disconnect"}

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        payload = json.loads(text)
        if payload.get("type") == "response.completed":
            response = payload.get("response")
            if isinstance(response, dict) and response.get("id") == "response-first":
                self._first_completed.set()
            else:
                self._second_terminal.set()
        elif payload.get("type") in {"error", "response.failed"}:
            self._second_terminal.set()

    async def send_bytes(self, _data: bytes) -> None:
        return None

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        del code, reason
        self._second_terminal.set()


def _configure_orchestration_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    first_affinity: _AffinityPolicy,
    second_affinity: _AffinityPolicy,
    first_account: Account,
    second_account: Account,
    first_upstream: _ResidentUpstream,
    second_upstream: _ResidentUpstream,
    first_api_key: ApiKeyData | None = None,
    second_api_key: ApiKeyData | None = None,
) -> tuple[ProxyService, AsyncMock, _TwoTurnDownstream]:
    service = ProxyService(cast(ProxyRepoFactory, _repository_context))
    first_text = json.dumps(
        {"type": "response.create", "model": "gpt-5.6-sol", "input": "first"},
        separators=(",", ":"),
    )
    second_text = json.dumps(
        {"type": "response.create", "model": "gpt-5.6-sol", "input": "second"},
        separators=(",", ":"),
    )
    prepare = AsyncMock(
        side_effect=[
            _prepared_request(
                request_id="request-first",
                text_data=first_text,
                affinity=first_affinity,
                api_key=first_api_key,
            ),
            _prepared_request(
                request_id="request-second",
                text_data=second_text,
                affinity=second_affinity,
                api_key=second_api_key,
            ),
        ]
    )
    connect = AsyncMock(
        side_effect=[
            (first_account, cast(UpstreamResponsesWebSocket, first_upstream)),
            (second_account, cast(UpstreamResponsesWebSocket, second_upstream)),
        ]
    )
    dashboard_settings = SimpleNamespace(
        prefer_earlier_reset_accounts=False,
        sticky_threads_enabled=False,
        openai_cache_affinity_max_age_seconds=300,
        routing_strategy="usage_weighted",
    )
    runtime_settings = _settings()
    monkeypatch.setattr(service, "_proxy_runtime_settings", lambda: runtime_settings)
    monkeypatch.setattr(service, "_proxy_dashboard_settings", AsyncMock(return_value=dashboard_settings))
    monkeypatch.setattr(service, "_prepare_websocket_response_create_request", prepare)
    monkeypatch.setattr(service, "_connect_proxy_websocket", connect)
    monkeypatch.setattr(service, "_write_request_log", AsyncMock())
    return service, connect, _TwoTurnDownstream(first_text, second_text)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_kind", ["assigned_accounts", "allowed_groups"])
async def test_direct_websocket_retires_resident_account_disallowed_by_refreshed_key(
    monkeypatch: pytest.MonkeyPatch,
    policy_kind: str,
) -> None:
    first_account = _account(
        "account-a",
        kyc_enabled=False,
        groups=("group-a",),
    )
    second_account = _account(
        "account-b",
        kyc_enabled=False,
        groups=("group-b",),
    )
    if policy_kind == "assigned_accounts":
        first_api_key = _api_key(
            name="first-policy",
            assigned_account_ids=(first_account.id,),
        )
        second_api_key = _api_key(
            name="second-policy",
            assigned_account_ids=(second_account.id,),
        )
    else:
        first_api_key = _api_key(
            name="first-policy",
            allowed_groups=("group-a",),
        )
        second_api_key = _api_key(
            name="second-policy",
            allowed_groups=("group-b",),
        )
    first_upstream = _ResidentUpstream("response-first")
    second_upstream = _ResidentUpstream("response-second")
    service, connect, downstream = _configure_orchestration_service(
        monkeypatch,
        first_affinity=_AffinityPolicy(),
        second_affinity=_AffinityPolicy(),
        first_account=first_account,
        second_account=second_account,
        first_upstream=first_upstream,
        second_upstream=second_upstream,
        first_api_key=first_api_key,
        second_api_key=second_api_key,
    )
    current_lookup = AsyncMock(return_value=first_account)
    monkeypatch.setattr(service, "_load_current_codex_session_account", current_lookup)

    await asyncio.wait_for(
        service.proxy_responses_websocket(
            cast(WebSocket, downstream),
            {},
            codex_session_affinity=False,
            openai_cache_affinity=False,
            api_key=first_api_key,
        ),
        timeout=2.0,
    )
    await service.close_proxy_cleanup_tasks()

    current_lookup.assert_awaited_once_with(first_account.id)
    assert connect.await_count == 2
    assert connect.await_args_list[0].kwargs["api_key"] is first_api_key
    assert connect.await_args_list[1].kwargs["api_key"] is second_api_key
    assert [json.loads(text)["input"] for text in first_upstream.sent_text] == ["first"]
    assert [json.loads(text)["input"] for text in second_upstream.sent_text] == ["second"]
    assert first_upstream.closed is True

    write_request_log = cast(AsyncMock, service._write_request_log)
    logged_api_keys = {call.kwargs["request_id"]: call.kwargs["api_key"] for call in write_request_log.await_args_list}
    assert logged_api_keys["response-first"] is first_api_key
    assert logged_api_keys["response-second"] is second_api_key


@pytest.mark.asyncio
async def test_direct_websocket_resident_reuse_logs_with_each_refreshed_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account("account-shared", kyc_enabled=False)
    first_api_key = _api_key(
        name="first-policy",
        assigned_account_ids=(account.id,),
    )
    second_api_key = _api_key(
        name="second-policy",
        assigned_account_ids=(account.id,),
    )
    resident_upstream = _ResidentUpstream(("response-first", "response-second"))
    unused_upstream = _ResidentUpstream("response-unused")
    service, connect, downstream = _configure_orchestration_service(
        monkeypatch,
        first_affinity=_AffinityPolicy(),
        second_affinity=_AffinityPolicy(),
        first_account=account,
        second_account=account,
        first_upstream=resident_upstream,
        second_upstream=unused_upstream,
        first_api_key=first_api_key,
        second_api_key=second_api_key,
    )
    current_lookup = AsyncMock(return_value=account)
    monkeypatch.setattr(service, "_load_current_codex_session_account", current_lookup)

    await asyncio.wait_for(
        service.proxy_responses_websocket(
            cast(WebSocket, downstream),
            {},
            codex_session_affinity=False,
            openai_cache_affinity=False,
            api_key=first_api_key,
        ),
        timeout=2.0,
    )
    await service.close_proxy_cleanup_tasks()

    current_lookup.assert_awaited_once_with(account.id)
    assert connect.await_count == 1
    assert [json.loads(text)["input"] for text in resident_upstream.sent_text] == [
        "first",
        "second",
    ]
    assert unused_upstream.sent_text == []

    write_request_log = cast(AsyncMock, service._write_request_log)
    logged_api_keys = {call.kwargs["request_id"]: call.kwargs["api_key"] for call in write_request_log.await_args_list}
    assert logged_api_keys["response-first"] is first_api_key
    assert logged_api_keys["response-second"] is second_api_key


@pytest.mark.asyncio
async def test_direct_websocket_reloads_kyc_flag_before_reusing_resident_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    affinity = _affinity(
        policy_id="policy-established-kyc",
        routing_class=CodexSessionRoutingClass.KYC.value,
        key_suffix="e",
    )
    stale_account = _account("account-stale-kyc", kyc_enabled=True)
    current_account = _account("account-stale-kyc", kyc_enabled=False)
    replacement_account = _account("account-current-kyc", kyc_enabled=True)
    first_upstream = _ResidentUpstream("response-first")
    second_upstream = _ResidentUpstream("response-second")
    service, connect, downstream = _configure_orchestration_service(
        monkeypatch,
        first_affinity=affinity,
        second_affinity=affinity,
        first_account=stale_account,
        second_account=replacement_account,
        first_upstream=first_upstream,
        second_upstream=second_upstream,
    )
    current_lookup = AsyncMock(return_value=current_account)
    monkeypatch.setattr(service, "_load_current_codex_session_account", current_lookup)

    await asyncio.wait_for(
        service.proxy_responses_websocket(
            cast(WebSocket, downstream),
            {},
            codex_session_affinity=True,
            openai_cache_affinity=False,
            api_key=None,
        ),
        timeout=2.0,
    )
    await service.close_proxy_cleanup_tasks()

    current_lookup.assert_awaited_once_with(stale_account.id)
    assert connect.await_count == 2
    assert [json.loads(text)["input"] for text in first_upstream.sent_text] == ["first"]
    assert [json.loads(text)["input"] for text in second_upstream.sent_text] == ["second"]
    assert first_upstream.closed is True


@pytest.mark.asyncio
async def test_direct_websocket_account_refresh_failure_never_uses_stale_resident_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    affinity = _affinity(
        policy_id="policy-refresh-required",
        routing_class=CodexSessionRoutingClass.KYC.value,
        key_suffix="2",
    )
    stale_account = _account("account-refresh-fails", kyc_enabled=True)
    replacement_account = _account("account-unused", kyc_enabled=True)
    first_upstream = _ResidentUpstream("response-first")
    second_upstream = _ResidentUpstream("response-second")
    service, connect, downstream = _configure_orchestration_service(
        monkeypatch,
        first_affinity=affinity,
        second_affinity=affinity,
        first_account=stale_account,
        second_account=replacement_account,
        first_upstream=first_upstream,
        second_upstream=second_upstream,
    )
    current_lookup = AsyncMock(
        side_effect=ProxyResponseError(
            503,
            {
                "error": {
                    "code": "codex_session_account_unavailable",
                    "message": "The Codex session continuity account is no longer available.",
                    "type": "server_error",
                }
            },
        )
    )
    monkeypatch.setattr(service, "_load_current_codex_session_account", current_lookup)

    await asyncio.wait_for(
        service.proxy_responses_websocket(
            cast(WebSocket, downstream),
            {},
            codex_session_affinity=True,
            openai_cache_affinity=False,
            api_key=None,
        ),
        timeout=2.0,
    )
    await service.close_proxy_cleanup_tasks()

    current_lookup.assert_awaited_once_with(stale_account.id)
    assert connect.await_count == 1
    assert [json.loads(text)["input"] for text in first_upstream.sent_text] == ["first"]
    assert second_upstream.sent_text == []


@pytest.mark.asyncio
async def test_policy_switch_with_cancellation_suppressing_reader_retires_downstream_without_new_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_affinity = _affinity(
        policy_id="policy-first",
        routing_class=CodexSessionRoutingClass.NON_KYC.value,
        key_suffix="f",
    )
    second_affinity = _affinity(
        policy_id="policy-second",
        routing_class=CodexSessionRoutingClass.NON_KYC.value,
        key_suffix="1",
    )
    first_account = _account("account-first", kyc_enabled=False)
    second_account = _account("account-second", kyc_enabled=False)
    first_upstream = _ResidentUpstream("response-first", suppress_cancellation=True)
    second_upstream = _ResidentUpstream("response-second")
    service, connect, downstream = _configure_orchestration_service(
        monkeypatch,
        first_affinity=first_affinity,
        second_affinity=second_affinity,
        first_account=first_account,
        second_account=second_account,
        first_upstream=first_upstream,
        second_upstream=second_upstream,
    )
    monkeypatch.setattr(
        service,
        "_load_current_codex_session_account",
        AsyncMock(return_value=first_account),
    )

    async def quickly_time_out_reader_cancellation(
        task: asyncio.Task[object],
        *,
        label: str,
    ) -> bool:
        assert label == "policy-incompatible direct WebSocket reader"
        task.cancel()
        await first_upstream.cancellation_seen.wait()
        return False

    monkeypatch.setattr(
        websocket_orchestration,
        "_await_cancelled_task",
        quickly_time_out_reader_cancellation,
    )

    await asyncio.wait_for(
        service.proxy_responses_websocket(
            cast(WebSocket, downstream),
            {},
            codex_session_affinity=True,
            openai_cache_affinity=False,
            api_key=None,
        ),
        timeout=2.0,
    )

    assert first_upstream.cancellation_seen.is_set()
    assert connect.await_count == 1
    assert [json.loads(text)["input"] for text in first_upstream.sent_text] == ["first"]
    assert second_upstream.sent_text == []
    assert service._proxy_cleanup_tasks
    first_upstream.allow_cancelled_receive_finish.set()
    await service.close_proxy_cleanup_tasks()
    assert first_upstream.closed is True
