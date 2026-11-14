from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit.service import AuditService
from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.config.settings import get_settings
from app.core.exceptions import DashboardBadRequestError, DashboardConflictError, DashboardNotFoundError
from app.core.utils.request_id import get_request_id
from app.db.session import get_session
from app.dependencies import ProxyContext, get_proxy_context
from app.modules.codex_sessions.admin_service import (
    CodexSessionAdminIdentityConflictError,
    CodexSessionAdminInputError,
    CodexSessionAdminService,
)
from app.modules.codex_sessions.repository import (
    CodexSessionNotFoundError,
    CodexSessionRepairActiveError,
    CodexSessionRepairConflictError,
    CodexSessionRepository,
)
from app.modules.processes.schemas import (
    CodexSessionNonKycRepairRequest,
    CodexSessionNonKycRepairResponse,
    ProcessActivitiesResponse,
    ProcessTreesClearUnreadResponse,
    ProcessTreesResponse,
)
from app.modules.processes.service import ProcessTreeService
from app.modules.proxy._service.http_bridge.lifecycle import CodexSessionContinuityBusyError

router = APIRouter(
    prefix="/api/processes",
    tags=["processes"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


@router.get("/trees", response_model=ProcessTreesResponse)
async def get_process_trees() -> ProcessTreesResponse:
    return ProcessTreeService().list_codex_trees()


@router.get("/activities", response_model=ProcessActivitiesResponse)
async def get_process_activities(session: AsyncSession = Depends(get_session)) -> ProcessActivitiesResponse:
    activities = await CodexSessionRepository(session).list_activities(
        include_ended=True,
        limit=200,
        recent_activity_seconds=get_settings().codex_session_activity_recent_seconds,
    )
    return ProcessTreeService().list_codex_activities(canonical_activities=activities)


@router.post(
    "/activities/{activity_id}/repair-non-kyc",
    response_model=CodexSessionNonKycRepairResponse,
)
async def repair_codex_session_to_non_kyc(
    activity_id: str,
    payload: CodexSessionNonKycRepairRequest,
    request: Request,
    proxy_context: ProxyContext = Depends(get_proxy_context),
    session: AsyncSession = Depends(get_session),
) -> CodexSessionNonKycRepairResponse:
    service = CodexSessionAdminService(
        CodexSessionRepository(session),
        proxy_context.service,
    )
    try:
        result = await service.repair_false_indeterminate_to_non_kyc(
            activity_id=activity_id,
            root_session_id=payload.root_session_id,
        )
    except CodexSessionAdminInputError as exc:
        raise DashboardBadRequestError(str(exc), code="codex_session_repair_activity_invalid") from exc
    except CodexSessionNotFoundError as exc:
        raise DashboardNotFoundError(str(exc), code="codex_session_policy_not_found") from exc
    except CodexSessionAdminIdentityConflictError as exc:
        raise DashboardConflictError(str(exc), code="codex_session_repair_identity_mismatch") from exc
    except CodexSessionRepairActiveError as exc:
        raise DashboardConflictError(str(exc), code=exc.code) from exc
    except CodexSessionRepairConflictError as exc:
        raise DashboardConflictError(str(exc), code=exc.code) from exc
    except CodexSessionContinuityBusyError as exc:
        raise DashboardConflictError(str(exc), code="codex_session_repair_active") from exc

    response = CodexSessionNonKycRepairResponse(
        activity_id=result.activity_id,
        routing_class="non_kyc",
        risk_status="ordinary",
        routing_version=result.policy.session.routing_version,
        repaired_decision_count=result.policy.repaired_decision_count,
        idempotent=result.policy.idempotent,
        continuity_invalidated=True,
        retired_bridge_sessions=result.continuity.retired_bridge_sessions,
        deleted_sticky_bindings=result.continuity.deleted_sticky_bindings,
    )
    await AuditService.log(
        "codex_session_repair_non_kyc",
        actor_ip=request.client.host if request.client is not None else None,
        request_id=get_request_id(),
        details={
            "activity_id": result.activity_id,
            "routing_class": response.routing_class,
            "routing_version": response.routing_version,
            "repaired_decision_count": response.repaired_decision_count,
            "idempotent": response.idempotent,
            "retired_bridge_sessions": response.retired_bridge_sessions,
            "deleted_sticky_bindings": response.deleted_sticky_bindings,
        },
    )
    return response


@router.post("/trees/{pid}/read", status_code=204)
async def mark_process_tree_read(pid: int) -> None:
    ProcessTreeService().mark_tree_read(pid)


@router.post("/trees/read-and-clear", response_model=ProcessTreesClearUnreadResponse)
async def mark_unread_process_trees_read_and_clear() -> ProcessTreesClearUnreadResponse:
    return ProcessTreeService().mark_unread_ended_trees_read_and_clear()


@router.post("/activities/{activity_id}/read", status_code=204)
async def mark_process_activity_read(activity_id: str) -> None:
    ProcessTreeService().mark_activity_read(activity_id)


@router.post("/activities/read-and-clear", response_model=ProcessTreesClearUnreadResponse)
async def mark_unread_process_activities_read_and_clear() -> ProcessTreesClearUnreadResponse:
    return ProcessTreeService().mark_unread_ended_activities_read_and_clear()
