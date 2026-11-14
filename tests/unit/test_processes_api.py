from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DashboardConflictError
from app.dependencies import ProxyContext
from app.modules.codex_sessions.admin_service import CodexSessionNonKycRepairResult
from app.modules.processes import api as processes_api
from app.modules.processes.schemas import (
    CodexSessionNonKycRepairRequest,
    ProcessActivitiesResponse,
    ProcessRuntimeDiagnostics,
)
from app.modules.proxy._service.http_bridge.lifecycle import (
    CodexSessionContinuityBusyError,
    CodexSessionContinuityRetirement,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_process_activity_api_requests_bounded_recent_ended_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    response = ProcessActivitiesResponse(
        collected_at=datetime(2026, 7, 19, 10, 0, tzinfo=UTC),
        poll_interval_seconds=10,
        total_activities=0,
        total_processes=0,
        logical_sessions=0,
        exec_activities=0,
        activities=[],
        diagnostics=ProcessRuntimeDiagnostics(
            app_servers_observed=0,
            app_servers_inspectable=0,
            app_servers_uninspectable=0,
            logical_sessions_resolved=0,
        ),
    )

    class RepositoryStub:
        async def list_activities(self, **kwargs: object) -> tuple[()]:
            captured.update(kwargs)
            return ()

    class ProcessServiceStub:
        def list_codex_activities(self, *, canonical_activities: tuple[()]) -> ProcessActivitiesResponse:
            assert canonical_activities == ()
            return response

    monkeypatch.setattr(processes_api, "CodexSessionRepository", lambda _session: RepositoryStub())
    monkeypatch.setattr(processes_api, "ProcessTreeService", ProcessServiceStub)
    monkeypatch.setattr(
        processes_api,
        "get_settings",
        lambda: SimpleNamespace(codex_session_activity_recent_seconds=123.0),
    )

    result = await processes_api.get_process_activities(
        session=cast(AsyncSession, object()),
    )

    assert result is response
    assert captured == {
        "include_ended": True,
        "limit": 200,
        "recent_activity_seconds": 123.0,
    }


@pytest.mark.asyncio
async def test_repair_non_kyc_api_returns_typed_result_and_prompt_free_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_session_id = UUID("22222222-2222-4222-8222-222222222222")
    activity_id = "session_11111111-1111-4111-8111-111111111111"
    service = SimpleNamespace(
        repair_false_indeterminate_to_non_kyc=AsyncMock(
            return_value=CodexSessionNonKycRepairResult(
                activity_id=activity_id,
                policy=cast(
                    Any,
                    SimpleNamespace(
                        session=SimpleNamespace(routing_version=7),
                        repaired_decision_count=4,
                        idempotent=False,
                    ),
                ),
                continuity=CodexSessionContinuityRetirement(
                    retired_bridge_sessions=1,
                    deleted_sticky_bindings=3,
                ),
            )
        )
    )
    monkeypatch.setattr(processes_api, "CodexSessionAdminService", lambda *_args: service)
    audit_log = AsyncMock()
    monkeypatch.setattr(processes_api.AuditService, "log", audit_log)

    response = await processes_api.repair_codex_session_to_non_kyc(
        activity_id=activity_id,
        payload=CodexSessionNonKycRepairRequest(
            root_session_id=root_session_id,
            confirmation="invalidate_upstream_continuity",
        ),
        request=cast(Any, SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))),
        proxy_context=ProxyContext(service=cast(Any, object())),
        session=cast(AsyncSession, object()),
    )

    assert response.activity_id == activity_id
    assert response.routing_class == "non_kyc"
    assert response.risk_status == "ordinary"
    assert response.routing_version == 7
    assert response.repaired_decision_count == 4
    assert response.continuity_invalidated is True
    assert response.retired_bridge_sessions == 1
    assert response.deleted_sticky_bindings == 3
    service.repair_false_indeterminate_to_non_kyc.assert_awaited_once_with(
        activity_id=activity_id,
        root_session_id=root_session_id,
    )
    audit_log.assert_awaited_once()
    audit_kwargs = audit_log.await_args.kwargs
    assert audit_kwargs["actor_ip"] == "127.0.0.1"
    assert audit_kwargs["details"]["activity_id"] == activity_id
    assert str(root_session_id) not in str(audit_kwargs["details"])


@pytest.mark.asyncio
async def test_repair_non_kyc_api_maps_busy_continuity_to_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(
        repair_false_indeterminate_to_non_kyc=AsyncMock(side_effect=CodexSessionContinuityBusyError("bridge is busy"))
    )
    monkeypatch.setattr(processes_api, "CodexSessionAdminService", lambda *_args: service)

    with pytest.raises(DashboardConflictError) as exc_info:
        await processes_api.repair_codex_session_to_non_kyc(
            activity_id="session_11111111-1111-4111-8111-111111111111",
            payload=CodexSessionNonKycRepairRequest(
                root_session_id=UUID("22222222-2222-4222-8222-222222222222"),
                confirmation="invalidate_upstream_continuity",
            ),
            request=cast(Any, SimpleNamespace(client=None)),
            proxy_context=ProxyContext(service=cast(Any, object())),
            session=cast(AsyncSession, object()),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "codex_session_repair_active"


def test_repair_non_kyc_request_requires_exact_confirmation() -> None:
    with pytest.raises(ValidationError):
        CodexSessionNonKycRepairRequest.model_validate(
            {
                "rootSessionId": "22222222-2222-4222-8222-222222222222",
                "confirmation": "yes",
            }
        )
