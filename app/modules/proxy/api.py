from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timezone
from typing import Awaitable, Callable, cast

from fastapi import APIRouter, Body, Depends, File, Form, Request, Response, Security, UploadFile, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from app.core import usage as usage_core
from app.core.auth.dependencies import (
    proxy_authorization_header,
    set_openai_error_format,
    validate_codex_usage_identity,
    validate_proxy_api_key,
    validate_proxy_api_key_authorization,
    validate_usage_api_key,
)
from app.core.clients.proxy import ProxyResponseError, _is_native_codex_request
from app.core.config.settings import Settings, get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.errors import OpenAIErrorEnvelope, openai_error, response_failed_event
from app.core.exceptions import ProxyAuthError, ProxyInvalidRequest, ProxyRateLimitError
from app.core.metrics.prometheus import PROMETHEUS_AVAILABLE, bridge_public_contract_error_total
from app.core.middleware.api_firewall import _parse_trusted_proxy_networks, resolve_connection_client_ip
from app.core.openai.chat_requests import ChatCompletionsRequest
from app.core.openai.chat_responses import ChatCompletionResult, collect_chat_completion, stream_chat_chunks
from app.core.openai.codex_search import CodexSearchRequest, CodexSearchResponse
from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.images import V1ImageResponse, V1ImagesEditsForm, V1ImagesGenerationsRequest
from app.core.openai.model_registry import (
    UpstreamModel,
    _merge_upstream_models,
    extract_model_speed_tiers,
    get_model_registry,
    is_public_model,
    model_visibility,
)
from app.core.openai.models import (
    CompactResponseResult,
    OpenAIError,
    OpenAIResponsePayload,
    OpenAIResponseResult,
)
from app.core.openai.models import (
    OpenAIErrorEnvelope as OpenAIErrorEnvelopeModel,
)
from app.core.openai.parsing import parse_response_payload
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
from app.core.openai.response_create import (
    _responses_request_contains_input_image,
    _responses_request_uses_image_generation,
)
from app.core.openai.v1_requests import V1ResponsesCompactRequest, V1ResponsesRequest
from app.core.plan_types import (
    canonicalize_account_plan_type,
    is_free_account_plan,
    supported_service_tiers_for_plan,
)
from app.core.resilience.overload import is_local_overload_error_code, merge_retry_after_headers
from app.core.runtime_logging import log_error_response
from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_mapping
from app.core.utils.sse import format_sse_event, parse_sse_data_json
from app.db.models import ACCOUNT_PROVIDER_API_KEY, Account, AccountStatus, CodexSessionAlias, RequestLog
from app.db.session import get_background_session
from app.dependencies import ProxyContext, get_proxy_context, get_proxy_websocket_context
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import (
    ApiKeyData,
    ApiKeyInvalidError,
    ApiKeyRateLimitExceededError,
    ApiKeySelfLimitData,
    ApiKeySelfUsageData,
    ApiKeysService,
    ApiKeyUsageReservationData,
)
from app.modules.codex_sessions.identity import (
    CodexIdentityAliasKind,
    CodexIdentityError,
    resolve_codex_native_identity_alias,
    resolve_tenant_scope,
)
from app.modules.firewall.repository import FirewallRepository
from app.modules.firewall.service import FirewallRepositoryPort, FirewallService
from app.modules.proxy import images_service as images_service_module
from app.modules.proxy import service as proxy_service_module
from app.modules.proxy._service.support import (
    _await_operation_before_hard_timeout,
    _await_shielded_cleanup,
    _CompactReservationOwnership,
)
from app.modules.proxy._service.transport_policy import _http_upstream_transport_override
from app.modules.proxy._service.upstream_account import (
    _api_key_allows_account,
    _freeze_account_snapshot,
)
from app.modules.proxy.account_targeting import (
    RequestRoutingResolution,
    bind_request_account_scope,
    resolve_request_routing,
    selector_alias_for_account,
)
from app.modules.proxy.helpers import _rate_limit_details
from app.modules.proxy.http_bridge_forwarding import parse_forwarded_request
from app.modules.proxy.request_policy import (
    apply_api_key_enforcement,
    openai_invalid_payload_error,
    openai_validation_error,
    validate_model_access,
)
from app.modules.proxy.schemas import (
    CodexModelEntry,
    CodexModelsResponse,
    ModelListItem,
    ModelListResponse,
    ModelMetadata,
    ProxyAccountItem,
    ProxyAccountListResponse,
    ProxyAccountModelItem,
    ProxySessionRoutedAccountItem,
    ProxySessionRoutingSummaryResponse,
    RateLimitStatusPayload,
    ReasoningLevelSchema,
    V1UsageLimitResponse,
    V1UsageResponse,
)
from app.modules.proxy.types import (
    CreditStatusDetailsData,
    RateLimitStatusPayloadData,
    RateLimitWindowSnapshotData,
)
from app.modules.usage.latest_model import get_latest_model_quota_key
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

logger = logging.getLogger(__name__)


class _OwnedStreamingResponse(StreamingResponse):
    # A disconnect before the first body send skips an unstarted generator's finally block.
    opened_stream: AsyncIterator[str] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await _close_async_iterator(cast(AsyncIterator[str], self.body_iterator))
            finally:
                if self.opened_stream is not None:
                    await _close_async_iterator(self.opened_stream)


_PUBLIC_RESPONSE_OUTPUT_ITEM_TYPES = frozenset(
    {
        "message",
        "compaction",
        "function_call",
        "function_call_output",
        "reasoning",
        "web_search_call",
        "file_search_call",
        "computer_call",
        "code_interpreter_call",
        "mcp_approval_request",
        "mcp_list_tools",
        "output_image",
    }
)
_PUBLIC_RESPONSE_TEXT_PART_TYPES = frozenset({"output_text", "input_text", "text", "refusal"})
_REMOTE_COMPACTION_V2_OUTPUT_ITEM_TYPES = frozenset({"context_compaction"})

router = APIRouter(
    prefix="/backend-api/codex",
    tags=["proxy"],
    dependencies=[Depends(set_openai_error_format)],
)
ws_router = APIRouter(
    prefix="/backend-api/codex",
    tags=["proxy"],
)
v1_router = APIRouter(
    prefix="/v1",
    tags=["proxy"],
    dependencies=[Depends(set_openai_error_format)],
)
v1_ws_router = APIRouter(
    prefix="/v1",
    tags=["proxy"],
)
usage_router = APIRouter(
    tags=["proxy"],
    dependencies=[Depends(set_openai_error_format)],
)
transcribe_router = APIRouter(
    prefix="/backend-api",
    tags=["proxy"],
    dependencies=[Security(validate_proxy_api_key), Depends(set_openai_error_format)],
)
internal_router = APIRouter(
    prefix="/internal/bridge",
    tags=["proxy"],
    dependencies=[Depends(set_openai_error_format)],
)

_TRANSCRIPTION_MODEL = "gpt-4o-transcribe"
_UNAVAILABLE_SELECTION_ERROR_CODES = {
    "no_accounts",
    "no_plan_support_for_model",
    "no_plan_support_for_service_tier",
    "additional_quota_data_unavailable",
    "no_additional_quota_eligible_accounts",
    "upstream_capability_unavailable",
    "kyc_route_unavailable",
}


@router.post(
    "/responses",
    responses={
        200: {
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
async def responses(
    request: Request,
    payload: ResponsesRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    authorization: str | None = Security(proxy_authorization_header),
) -> Response:
    request_started_at, request_deadline_at = _public_responses_request_timing(
        payload,
        prefer_http_bridge=True,
    )
    api_key, auth_error = await _authenticate_responses_request_before_deadline(
        request,
        authorization,
        context,
        request_deadline_at=request_deadline_at,
        label="Codex Responses authentication preflight",
    )
    if auth_error is not None:
        return auth_error
    return await _stream_responses(
        request,
        payload,
        context,
        api_key,
        codex_session_affinity=True,
        openai_cache_affinity=True,
        prefer_http_bridge=True,
        enforce_openai_sdk_contract=False,
        request_started_at=request_started_at,
        request_deadline_at=request_deadline_at,
    )


@router.post("/alpha/search", response_model=CodexSearchResponse)
async def codex_alpha_search(
    request: Request,
    payload: CodexSearchRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    authorization: str | None = Security(proxy_authorization_header),
) -> Response:
    request_started_at = time.monotonic()
    request_deadline_at = request_started_at + get_settings().codex_search_request_budget_seconds
    api_key, auth_error = await _authenticate_responses_request_before_deadline(
        request,
        authorization,
        context,
        request_deadline_at=request_deadline_at,
        label="Codex alpha search authentication preflight",
    )
    if auth_error is not None:
        return auth_error
    effective_model = _effective_model_for_api_key(api_key, payload.model)
    model_access_error = await _validate_model_access_before_deadline(
        request,
        api_key,
        effective_model,
        context,
        request_deadline_at=request_deadline_at,
        label="Codex alpha search model-access preflight",
    )
    if model_access_error is not None:
        return model_access_error
    if effective_model != payload.model:
        payload = payload.model_copy(update={"model": effective_model})
    routing, routing_error = await _resolve_request_routing_before_deadline(
        request,
        request.headers,
        api_key=api_key,
        service_tier=None,
        context=context,
        request_deadline_at=request_deadline_at,
        label="Codex alpha search account-routing preflight",
    )
    if routing_error is not None:
        return routing_error
    try:
        with bind_request_account_scope(routing.scoped_account_ids):
            result = await context.service.search_codex(
                payload,
                request.headers,
                api_key=routing.api_key,
                request_started_at=request_started_at,
                request_deadline_at=request_deadline_at,
            )
    except ProxyResponseError as exc:
        return _logged_error_json_response(request, exc.status_code, exc.payload)
    return JSONResponse(content=result.to_payload())


@ws_router.websocket("/responses")
async def responses_websocket(
    websocket: WebSocket,
    context: ProxyContext = Depends(get_proxy_websocket_context),
) -> None:
    api_key, denial = await _validate_proxy_websocket_request(websocket)
    if denial is not None:
        await websocket.send_denial_response(denial)
        return
    try:
        routing = await _resolve_request_routing_for_headers(
            websocket.headers,
            api_key=api_key,
            service_tier=None,
        )
    except ProxyInvalidRequest as exc:
        await websocket.send_denial_response(
            JSONResponse(
                status_code=exc.status_code,
                content=openai_error(exc.code, exc.message, error_type=exc.error_type),
            )
        )
        return
    turn_state = proxy_service_module.ensure_downstream_turn_state(websocket.headers)
    await websocket.accept(headers=proxy_service_module.build_downstream_turn_state_accept_headers(turn_state))
    forwarded_headers = dict(websocket.headers)
    forwarded_headers.setdefault("x-codex-turn-state", turn_state)
    with bind_request_account_scope(routing.scoped_account_ids):
        await context.service.proxy_responses_websocket(
            websocket,
            forwarded_headers,
            codex_session_affinity=True,
            openai_cache_affinity=True,
            api_key=routing.api_key,
        )


@v1_router.post(
    "/responses",
    response_model=OpenAIResponseResult,
    responses={
        200: {
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
async def v1_responses(
    request: Request,
    payload: V1ResponsesRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    authorization: str | None = Security(proxy_authorization_header),
) -> Response:
    try:
        responses_payload = payload.to_responses_request()
    except ClientPayloadError as exc:
        error = openai_invalid_payload_error(exc.param)
        return _logged_error_json_response(request, 400, error)
    except ValidationError as exc:
        error = openai_validation_error(exc)
        return _logged_error_json_response(request, 400, error)
    request_started_at, request_deadline_at = _public_responses_request_timing(
        responses_payload,
        prefer_http_bridge=True,
    )
    api_key, auth_error = await _authenticate_responses_request_before_deadline(
        request,
        authorization,
        context,
        request_deadline_at=request_deadline_at,
        label="V1 Responses authentication preflight",
    )
    if auth_error is not None:
        return auth_error
    if responses_payload.stream:
        return await _stream_responses(
            request,
            responses_payload,
            context,
            api_key,
            codex_session_affinity=False,
            openai_cache_affinity=True,
            prefer_http_bridge=True,
            request_started_at=request_started_at,
            request_deadline_at=request_deadline_at,
        )
    return await _collect_responses(
        request,
        responses_payload,
        context,
        api_key,
        codex_session_affinity=False,
        openai_cache_affinity=True,
        prefer_http_bridge=True,
        request_started_at=request_started_at,
        request_deadline_at=request_deadline_at,
    )


@internal_router.post(
    "/responses",
    include_in_schema=False,
    responses={
        200: {
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
async def internal_bridge_responses(
    request: Request,
    payload: ResponsesRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
) -> Response:
    forwarded_request_context, internal_error = parse_forwarded_request(
        request.headers,
        payload=payload,
        current_instance=get_settings().http_responses_session_bridge_instance_id,
    )
    if internal_error is not None or forwarded_request_context is None:
        assert internal_error is not None
        return _logged_error_json_response(request, internal_error.status_code, internal_error.payload)
    request_started_at = time.monotonic()
    forwarded_remaining = (forwarded_request_context.context.request_deadline_unix_ms / 1000.0) - time.time()
    request_deadline_at = request_started_at + max(0.0, forwarded_remaining)
    auth_remaining = request_deadline_at - time.monotonic()
    if auth_remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        api_key, auth_error = await _await_operation_before_hard_timeout(
            _validate_internal_bridge_api_key(request),
            timeout_seconds=auth_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="internal bridge authentication preflight",
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    if auth_error is not None:
        return auth_error
    skip_limit_enforcement = api_key is None or forwarded_request_context.context.reservation is not None
    forwarded_headers = _strip_internal_bridge_headers(request.headers)
    return await _stream_responses(
        request,
        payload,
        context,
        api_key,
        codex_session_affinity=forwarded_request_context.context.codex_session_affinity,
        openai_cache_affinity=True,
        prefer_http_bridge=True,
        skip_limit_enforcement=skip_limit_enforcement,
        api_key_reservation_override=forwarded_request_context.context.reservation,
        include_rate_limit_headers=False,
        forwarded_request=True,
        forwarded_headers=forwarded_headers,
        forwarded_downstream_turn_state=forwarded_request_context.context.downstream_turn_state,
        forwarded_affinity_kind=forwarded_request_context.context.original_affinity_kind,
        forwarded_affinity_key=forwarded_request_context.context.original_affinity_key,
        forwarded_request_deadline_unix_ms=forwarded_request_context.context.request_deadline_unix_ms,
        enforce_openai_sdk_contract=False,
        request_started_at=request_started_at,
        request_deadline_at=request_deadline_at,
    )


@v1_ws_router.websocket("/responses")
async def v1_responses_websocket(
    websocket: WebSocket,
    context: ProxyContext = Depends(get_proxy_websocket_context),
) -> None:
    api_key, denial = await _validate_proxy_websocket_request(websocket)
    if denial is not None:
        await websocket.send_denial_response(denial)
        return
    try:
        routing = await _resolve_request_routing_for_headers(
            websocket.headers,
            api_key=api_key,
            service_tier=None,
        )
    except ProxyInvalidRequest as exc:
        await websocket.send_denial_response(
            JSONResponse(
                status_code=exc.status_code,
                content=openai_error(exc.code, exc.message, error_type=exc.error_type),
            )
        )
        return
    turn_state = proxy_service_module.ensure_downstream_turn_state(websocket.headers)
    await websocket.accept(headers=proxy_service_module.build_downstream_turn_state_accept_headers(turn_state))
    forwarded_headers = dict(websocket.headers)
    forwarded_headers.setdefault("x-codex-turn-state", turn_state)
    with bind_request_account_scope(routing.scoped_account_ids):
        await context.service.proxy_responses_websocket(
            websocket,
            forwarded_headers,
            codex_session_affinity=False,
            openai_cache_affinity=True,
            api_key=routing.api_key,
        )


@router.get("/accounts", response_model=ProxyAccountListResponse)
async def codex_accounts(
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> ProxyAccountListResponse:
    return await _build_proxy_accounts_response(api_key)


@v1_router.get("/accounts", response_model=ProxyAccountListResponse)
async def v1_accounts(
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> ProxyAccountListResponse:
    return await _build_proxy_accounts_response(api_key)


@router.get("/routing/sessions/{session_id}", response_model=ProxySessionRoutingSummaryResponse)
async def codex_session_routing_summary(
    session_id: str,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> ProxySessionRoutingSummaryResponse:
    return await _build_proxy_session_routing_summary(session_id, api_key)


@v1_router.get("/routing/sessions/{session_id}", response_model=ProxySessionRoutingSummaryResponse)
async def v1_session_routing_summary(
    session_id: str,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> ProxySessionRoutingSummaryResponse:
    return await _build_proxy_session_routing_summary(session_id, api_key)


@router.get("/models", response_model=CodexModelsResponse)
async def models(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    return await _build_codex_models_response(api_key, request=request)


@v1_router.get("/models", response_model=ModelListResponse)
async def v1_models(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    return await _build_models_response(api_key, request=request)


@v1_router.get("/usage", response_model=V1UsageResponse)
async def v1_usage(
    api_key: ApiKeyData = Security(validate_usage_api_key),
) -> V1UsageResponse:
    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        usage = await service.get_key_usage_summary_for_self(api_key.id)
        aggregate_limits = await _build_aggregate_credit_limits(session)

    if usage is None:
        raise ProxyAuthError("Invalid API key")

    return V1UsageResponse(
        request_count=usage.request_count,
        total_tokens=usage.total_tokens,
        cached_input_tokens=usage.cached_input_tokens,
        total_cost_usd=usage.total_cost_usd,
        limits=_build_v1_usage_limits(usage, aggregate_limits),
    )


def _build_v1_usage_limits(
    usage: ApiKeySelfUsageData,
    aggregate_limits: dict[str, V1UsageLimitResponse],
) -> list[V1UsageLimitResponse]:
    raw_limits = [_to_v1_usage_limit_response(limit) for limit in usage.limits]
    credit_overrides = {
        limit.limit_window: limit
        for limit in usage.limits
        if limit.limit_type == "credits" and limit.model_filter is None
    }

    if aggregate_limits:
        merged: list[V1UsageLimitResponse] = []
        for window in ("5h", "7d"):
            aggregate = aggregate_limits.get(window)
            if aggregate is None:
                continue
            merged.append(_apply_credit_override(aggregate, credit_overrides.get(window)))
        if {item.limit_window for item in merged} == {"5h", "7d"}:
            return merged

    return raw_limits


def _to_v1_usage_limit_response(limit: ApiKeySelfLimitData) -> V1UsageLimitResponse:
    current_value = max(0, min(limit.current_value, limit.max_value))
    return V1UsageLimitResponse(
        limit_type=limit.limit_type,
        limit_window=limit.limit_window,
        max_value=limit.max_value,
        current_value=current_value,
        remaining_value=max(0, limit.max_value - current_value),
        model_filter=limit.model_filter,
        reset_at=limit.reset_at.isoformat() + "Z",
        source=limit.source,
    )


def _apply_credit_override(
    aggregate_limit: V1UsageLimitResponse,
    override_limit: ApiKeySelfLimitData | None,
) -> V1UsageLimitResponse:
    if override_limit is None:
        return aggregate_limit

    override_max = max(0, override_limit.max_value)
    current_value = max(0, min(aggregate_limit.current_value, override_max))
    return V1UsageLimitResponse(
        limit_type="credits",
        limit_window=aggregate_limit.limit_window,
        max_value=override_max,
        current_value=current_value,
        remaining_value=max(0, override_max - current_value),
        model_filter=None,
        reset_at=aggregate_limit.reset_at,
        source="api_key_override",
    )


async def _build_codex_usage_payload_for_api_key(api_key: ApiKeyData) -> RateLimitStatusPayloadData:
    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        usage = await service.get_key_usage_summary_for_self(api_key.id)

    if usage is None:
        raise ProxyAuthError("Invalid API key")

    key_limits = [_to_v1_usage_limit_response(limit) for limit in usage.limits]
    primary_credit_limit = _select_codex_usage_limit(key_limits, "5h") or _select_codex_usage_limit(key_limits, "daily")
    secondary_credit_limit = (
        _select_codex_usage_limit(key_limits, "7d")
        or _select_codex_usage_limit(key_limits, "weekly")
        or _select_codex_usage_limit(key_limits, "monthly")
    )

    return RateLimitStatusPayloadData(
        plan_type="api_key",
        rate_limit=_rate_limit_details(
            _codex_usage_window_snapshot(primary_credit_limit),
            _codex_usage_window_snapshot(secondary_credit_limit),
        ),
        credits=_codex_usage_credit_snapshot(primary_credit_limit, secondary_credit_limit),
    )


def _select_codex_usage_limit(
    limits: list[V1UsageLimitResponse],
    window: str,
) -> V1UsageLimitResponse | None:
    candidates = [
        limit
        for limit in limits
        if limit.limit_window == window and limit.model_filter is None and limit.limit_type == "credits"
    ]
    return candidates[0] if candidates else None


def _codex_usage_window_snapshot(limit: V1UsageLimitResponse | None) -> RateLimitWindowSnapshotData | None:
    if limit is None or limit.max_value <= 0:
        return None
    reset_at = datetime.fromisoformat(limit.reset_at.replace("Z", "+00:00"))
    reset_epoch = int(reset_at.timestamp())
    now_epoch = int(time.time())
    used_percent = max(0, min(100, int((limit.current_value / limit.max_value) * 100)))
    window_seconds = {"5h": 18000, "daily": 86400, "7d": 604800, "weekly": 604800, "monthly": 2592000}.get(
        limit.limit_window
    )
    return RateLimitWindowSnapshotData(
        used_percent=used_percent,
        limit_window_seconds=window_seconds,
        reset_after_seconds=max(0, reset_epoch - now_epoch),
        reset_at=reset_epoch,
    )


def _codex_usage_credit_snapshot(
    primary_limit: V1UsageLimitResponse | None,
    secondary_limit: V1UsageLimitResponse | None,
) -> CreditStatusDetailsData | None:
    preferred = secondary_limit or primary_limit
    if preferred is None or preferred.limit_type != "credits":
        return None
    return CreditStatusDetailsData(
        has_credits=preferred.remaining_value > 0,
        unlimited=False,
        balance=str(preferred.remaining_value),
        approx_local_messages=None,
        approx_cloud_messages=None,
    )


async def _build_aggregate_credit_limits(session: AsyncSession) -> dict[str, V1UsageLimitResponse]:
    usage_repository = UsageRepository(session)
    primary_latest = await usage_repository.latest_by_account(window="primary")
    secondary_latest = await usage_repository.latest_by_account(window="secondary")

    primary_rows_by_account = {
        entry.account_id: usage_core.usage_window_row(entry) for entry in primary_latest.values()
    }
    secondary_rows_by_account = {
        entry.account_id: usage_core.usage_window_row(entry) for entry in secondary_latest.values()
    }
    latest_quota_key = get_latest_model_quota_key()
    if latest_quota_key:
        additional_repository = AdditionalUsageRepository(session)
        latest_primary = await additional_repository.latest_by_account(latest_quota_key, "primary")
        latest_secondary = await additional_repository.latest_by_account(latest_quota_key, "secondary")
        primary_rows_by_account.update(
            (entry.account_id, usage_core.usage_window_row(entry)) for entry in latest_primary.values()
        )
        secondary_rows_by_account.update(
            (entry.account_id, usage_core.usage_window_row(entry)) for entry in latest_secondary.values()
        )

    primary_rows = list(primary_rows_by_account.values())
    secondary_rows = list(secondary_rows_by_account.values())
    primary_rows, secondary_rows = usage_core.normalize_weekly_only_rows(primary_rows, secondary_rows)

    account_ids = {row.account_id for row in primary_rows} | {row.account_id for row in secondary_rows}
    if not account_ids:
        return {}

    account_map = {account.id: account for account in await _load_accounts_by_id(session, account_ids)}
    if not account_map:
        return {}

    active_account_ids = set(account_map)
    primary_rows = [row for row in primary_rows if row.account_id in active_account_ids]
    secondary_rows = [row for row in secondary_rows if row.account_id in active_account_ids]
    limits: dict[str, V1UsageLimitResponse] = {}

    for window_key, rows, label in (("primary", primary_rows, "5h"), ("secondary", secondary_rows, "7d")):
        if not rows:
            continue
        summary = usage_core.summarize_usage_window(rows, account_map, window_key)
        max_value = max(0, int(round(summary.capacity_credits or 0.0)))
        if max_value <= 0:
            continue
        if summary.reset_at is None:
            continue
        current_value = max(0, min(int(round(summary.used_credits or 0.0)), max_value))
        limits[label] = V1UsageLimitResponse(
            limit_type="credits",
            limit_window=label,
            max_value=max_value,
            current_value=current_value,
            remaining_value=max(0, max_value - current_value),
            model_filter=None,
            reset_at=datetime.fromtimestamp(summary.reset_at, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            source="aggregate",
        )

    return limits


async def _load_accounts_by_id(session: AsyncSession, account_ids: set[str]) -> list[Account]:
    if not account_ids:
        return []
    result = await session.execute(
        select(Account).where(
            Account.id.in_(account_ids),
            Account.status.notin_((AccountStatus.DEACTIVATED, AccountStatus.PAUSED)),
        )
    )
    return list(result.scalars().all())


@transcribe_router.post("/transcribe")
async def backend_transcribe(
    request: Request,
    file: UploadFile = File(...),
    prompt: str | None = Form(None),
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> JSONResponse:
    return await _transcribe_request(
        request=request,
        file=file,
        prompt=prompt,
        context=context,
        api_key=api_key,
    )


@v1_router.post("/audio/transcriptions")
async def v1_audio_transcriptions(
    request: Request,
    model: str = Form(...),
    file: UploadFile = File(...),
    prompt: str | None = Form(None),
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> JSONResponse:
    if model != _TRANSCRIPTION_MODEL:
        return _logged_error_json_response(
            request,
            status_code=400,
            content=_openai_invalid_transcription_model_error(model),
        )
    return await _transcribe_request(
        request=request,
        file=file,
        prompt=prompt,
        context=context,
        api_key=api_key,
    )


@v1_router.post("/images/generations", response_model=None)
async def v1_images_generations(
    request: Request,
    payload: V1ImagesGenerationsRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    return await _proxy_images_generation_request(
        request=request,
        payload=payload,
        context=context,
        api_key=api_key,
    )


@v1_router.post("/images/edits", response_model=None)
async def v1_images_edits(
    request: Request,
    model: str | None = Form(None),
    prompt: str = Form(...),
    image: list[UploadFile] | None = File(None),
    image_brackets: list[UploadFile] | None = File(None, alias="image[]"),
    mask: UploadFile | None = File(None),
    n: str | None = Form(None),
    size: str | None = Form(None),
    quality: str | None = Form(None),
    background: str | None = Form(None),
    output_format: str | None = Form(None),
    output_compression: str | None = Form(None),
    moderation: str | None = Form(None),
    partial_images: str | None = Form(None),
    stream: str | None = Form(None),
    input_fidelity: str | None = Form(None),
    user: str | None = Form(None),
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    raw_form: dict[str, object] = {
        "model": model,
        "prompt": prompt,
        "size": size if size is not None else "auto",
        "quality": quality if quality is not None else "auto",
        "background": background if background is not None else "auto",
        "output_format": output_format if output_format is not None else "png",
        "moderation": moderation if moderation is not None else "auto",
        "input_fidelity": input_fidelity,
        "user": user,
        "n": n if n is not None else 1,
        "output_compression": output_compression if output_compression is not None else 100,
        "stream": stream if stream is not None else False,
    }
    if partial_images is not None:
        raw_form["partial_images"] = partial_images
    try:
        form_payload = V1ImagesEditsForm.model_validate(raw_form)
    except ValidationError as exc:
        return _logged_error_json_response(request, 400, openai_validation_error(exc))

    merged_images: list[UploadFile] = []
    if image:
        merged_images.extend(image)
    if image_brackets:
        merged_images.extend(image_brackets)
    if not merged_images:
        return _logged_error_json_response(
            request,
            400,
            images_service_module.make_invalid_request_error(
                "At least one `image` (or `image[]`) multipart part is required.",
                param="image",
            ),
        )

    images_payload: list[tuple[bytes, str | None]] = []
    for upload in merged_images:
        try:
            data = await upload.read()
        finally:
            await upload.close()
        if not data:
            return _logged_error_json_response(
                request,
                400,
                images_service_module.make_invalid_request_error("image part is empty", param="image"),
            )
        images_payload.append((data, upload.content_type))

    mask_payload: tuple[bytes, str | None] | None = None
    if mask is not None:
        try:
            data = await mask.read()
        finally:
            await mask.close()
        if not data:
            return _logged_error_json_response(
                request,
                400,
                images_service_module.make_invalid_request_error("mask part is empty", param="mask"),
            )
        mask_payload = (data, mask.content_type)

    return await _proxy_images_edit_request(
        request=request,
        payload=form_payload,
        images=images_payload,
        mask=mask_payload,
        context=context,
        api_key=api_key,
    )


@v1_router.post("/images/variations", include_in_schema=False)
async def v1_images_variations(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    del api_key
    return _logged_error_json_response(
        request,
        status_code=404,
        content=images_service_module.make_not_found_error(
            "/v1/images/variations is not supported by codex-lb. Use /v1/images/edits with an explicit prompt instead."
        ),
    )


async def _prime_upstream_stream(
    request: Request,
    upstream: AsyncIterator[str],
    rate_limit_headers: Mapping[str, str],
    *,
    on_error: Callable[[], Awaitable[None]] | None = None,
) -> tuple[AsyncIterator[str] | None, Response | None]:
    iterator = upstream.__aiter__()
    try:
        first_chunk = await iterator.__anext__()
    except StopAsyncIteration:
        first_chunk = None
    except ProxyResponseError as exc:
        if on_error is not None:
            await on_error()
        return None, _logged_error_json_response(
            request,
            exc.status_code,
            exc.payload,
            headers=dict(rate_limit_headers),
        )

    async def _replay() -> AsyncIterator[str]:
        if first_chunk is not None:
            yield first_chunk
        async for chunk in iterator:
            yield chunk

    return _replay(), None


async def _proxy_images_generation_request(
    *,
    request: Request,
    payload: V1ImagesGenerationsRequest,
    context: ProxyContext,
    api_key: ApiKeyData | None,
) -> Response:
    settings = proxy_service_module.get_settings()
    requested_model = payload.model
    effective_model = _effective_model_for_api_key(api_key, requested_model or settings.images_default_model)
    if not images_service_module.is_supported_image_model(effective_model):
        return _logged_error_json_response(
            request,
            400,
            images_service_module.make_invalid_request_error(
                f"Effective model '{effective_model}' is not a 'gpt-image-*' model.",
                param="model",
            ),
        )
    if effective_model != requested_model:
        payload = payload.model_copy(update={"model": effective_model})

    try:
        payload = images_service_module.validate_generations_payload(payload)
    except ClientPayloadError as exc:
        return _logged_error_json_response(request, 400, _client_payload_error_envelope(exc))

    public_model = payload.model
    assert public_model is not None
    validate_model_access(api_key, effective_model)
    rate_limit_headers = await context.service.rate_limit_headers()
    reservation = await _enforce_request_limits(api_key, request_model=effective_model, request_service_tier=None)

    try:
        responses_payload = images_service_module.images_generation_to_responses_request(
            payload,
            host_model=settings.images_host_model,
        )
    except ValidationError as exc:
        await _release_reservation(reservation)
        return _logged_error_json_response(request, 400, openai_validation_error(exc), headers=rate_limit_headers)

    upstream = context.service.stream_responses(
        responses_payload,
        request.headers,
        codex_session_affinity=False,
        propagate_http_errors=True,
        openai_cache_affinity=True,
        api_key=api_key,
        api_key_reservation=None,
    )
    return await _proxy_images_upstream_result(
        request=request,
        upstream=upstream,
        payload_stream=bool(payload.stream),
        public_model=public_model,
        reservation=reservation,
        context=context,
        rate_limit_headers=rate_limit_headers,
        is_edit=False,
    )


async def _proxy_images_edit_request(
    *,
    request: Request,
    payload: V1ImagesEditsForm,
    images: list[tuple[bytes, str | None]],
    mask: tuple[bytes, str | None] | None,
    context: ProxyContext,
    api_key: ApiKeyData | None,
) -> Response:
    settings = proxy_service_module.get_settings()
    requested_model = payload.model
    effective_model = _effective_model_for_api_key(api_key, requested_model or settings.images_default_model)
    if not images_service_module.is_supported_image_model(effective_model):
        return _logged_error_json_response(
            request,
            400,
            images_service_module.make_invalid_request_error(
                f"Effective model '{effective_model}' is not a 'gpt-image-*' model.",
                param="model",
            ),
        )
    if effective_model != requested_model:
        payload = payload.model_copy(update={"model": effective_model})

    try:
        payload = images_service_module.validate_edits_payload(payload)
    except ClientPayloadError as exc:
        return _logged_error_json_response(request, 400, _client_payload_error_envelope(exc))

    public_model = payload.model
    assert public_model is not None
    validate_model_access(api_key, effective_model)
    rate_limit_headers = await context.service.rate_limit_headers()
    reservation = await _enforce_request_limits(api_key, request_model=effective_model, request_service_tier=None)

    try:
        responses_payload = images_service_module.images_edit_to_responses_request(
            payload,
            host_model=settings.images_host_model,
            images=images,
            mask=mask,
        )
    except ValidationError as exc:
        await _release_reservation(reservation)
        return _logged_error_json_response(request, 400, openai_validation_error(exc), headers=rate_limit_headers)
    except ValueError as exc:
        await _release_reservation(reservation)
        return _logged_error_json_response(
            request,
            400,
            images_service_module.make_invalid_request_error(str(exc)),
            headers=rate_limit_headers,
        )

    upstream = context.service.stream_responses(
        responses_payload,
        request.headers,
        codex_session_affinity=False,
        propagate_http_errors=True,
        openai_cache_affinity=True,
        api_key=api_key,
        api_key_reservation=None,
    )
    return await _proxy_images_upstream_result(
        request=request,
        upstream=upstream,
        payload_stream=bool(payload.stream),
        public_model=public_model,
        reservation=reservation,
        context=context,
        rate_limit_headers=rate_limit_headers,
        is_edit=True,
    )


async def _proxy_images_upstream_result(
    *,
    request: Request,
    upstream: AsyncIterator[str],
    payload_stream: bool,
    public_model: str,
    reservation: ApiKeyUsageReservationData | None,
    context: ProxyContext,
    rate_limit_headers: Mapping[str, str],
    is_edit: bool,
) -> Response:
    captured: dict[str, object] = {}
    primed_upstream, prime_error = await _prime_upstream_stream(
        request,
        upstream,
        rate_limit_headers,
        on_error=lambda: _release_reservation(reservation),
    )
    if prime_error is not None:
        return prime_error
    assert primed_upstream is not None

    if payload_stream:
        translated = images_service_module.translate_responses_stream_to_images_stream(
            primed_upstream,
            captured=captured,
            is_edit=is_edit,
        )

        async def _stream_with_accounting() -> AsyncIterator[bytes]:
            try:
                async for chunk in translated:
                    yield chunk.encode("utf-8") if isinstance(chunk, str) else chunk
            finally:
                await _finalize_image_request_accounting(context, reservation, public_model, captured)

        return _OwnedStreamingResponse(
            _stream_with_accounting(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **rate_limit_headers},
        )

    try:
        response_payload, error_envelope = await images_service_module.collect_responses_stream_for_images(
            primed_upstream,
            captured=captured,
        )
    except ProxyResponseError as exc:
        await _release_reservation(reservation)
        return _logged_error_json_response(request, exc.status_code, exc.payload, headers=rate_limit_headers)

    await _finalize_image_request_accounting(context, reservation, public_model, captured)
    if error_envelope is not None:
        return _logged_error_json_response(
            request,
            _status_for_image_error_envelope(error_envelope),
            error_envelope,
            headers=rate_limit_headers,
        )
    assert response_payload is not None
    images_result = images_service_module.images_response_from_responses(response_payload)
    if not isinstance(images_result, V1ImageResponse):
        return _logged_error_json_response(
            request,
            _status_for_image_error_envelope(images_result),
            images_result,
            headers=rate_limit_headers,
        )
    return JSONResponse(content=images_result.model_dump(mode="json", exclude_none=True), headers=rate_limit_headers)


async def _finalize_image_request_accounting(
    context: ProxyContext,
    reservation: ApiKeyUsageReservationData | None,
    public_model: str,
    captured: Mapping[str, object],
) -> None:
    response_id = captured.get("response_id")
    if isinstance(response_id, str) and response_id:
        await context.service.rewrite_request_log_model(response_id, public_model)
    input_tokens = captured.get("image_input_tokens")
    output_tokens = captured.get("image_output_tokens")
    cached_input_tokens = captured.get("image_cached_input_tokens")
    await _finalize_image_reservation(
        reservation,
        model=public_model,
        input_tokens=input_tokens if isinstance(input_tokens, int) else None,
        output_tokens=output_tokens if isinstance(output_tokens, int) else None,
        cached_input_tokens=cached_input_tokens if isinstance(cached_input_tokens, int) else None,
    )


async def _models_for_request_scope(
    api_key: ApiKeyData | None,
    request: Request | None,
) -> dict[str, UpstreamModel]:
    registry = get_model_registry()
    if request is None:
        return registry.get_models_with_fallback()
    raw_account = request.headers.get("x-codex-lb-account")
    raw_plan = request.headers.get("x-codex-lb-plan")
    if not raw_account and not raw_plan:
        return registry.get_models_with_fallback()
    try:
        resolution = await _resolve_request_routing_for_headers(
            request.headers,
            api_key=api_key,
            service_tier=None,
        )
    except ProxyInvalidRequest:
        return registry.get_models_with_fallback()
    matched_ids = resolution.scoped_account_ids
    if not matched_ids:
        return registry.get_models_with_fallback()
    merged: dict[str, UpstreamModel] = {}
    for acct_id in sorted(matched_ids):
        acct_models = registry.get_account_models(acct_id)
        if not acct_models:
            continue
        for slug, model in acct_models.items():
            if slug in merged:
                merged[slug] = _merge_upstream_models(merged[slug], model)
            else:
                merged[slug] = model
    return merged if merged else registry.get_models_with_fallback()


async def _build_codex_models_response(
    api_key: ApiKeyData | None,
    *,
    request: Request | None = None,
) -> Response:
    reservation = await _enforce_request_limits(
        api_key,
        request_model=None,
        request_service_tier=None,
    )

    allowed_models = _allowed_models_for_api_key(api_key)
    models = await _models_for_request_scope(api_key, request)

    if not models:
        await _release_reservation(reservation)
        return JSONResponse(content=CodexModelsResponse(models=[], data=[]).model_dump(mode="json"))

    entries: list[CodexModelEntry] = []
    data: list[ModelListItem] = []
    created = int(time.time())
    for slug, model in models.items():
        if not _is_model_visible_for_api_key(slug, allowed_models):
            continue
        if not is_public_model(model, allowed_models):
            continue
        entry = _to_codex_model_entry(model)
        entries.append(entry)
        if entry.visibility == "list":
            data.append(_to_model_list_item(slug, model, created=created))
    await _release_reservation(reservation)
    return JSONResponse(content=CodexModelsResponse(models=entries, data=data).model_dump(mode="json"))


async def _build_models_response(
    api_key: ApiKeyData | None,
    *,
    request: Request | None = None,
) -> Response:
    reservation = await _enforce_request_limits(
        api_key,
        request_model=None,
        request_service_tier=None,
    )

    allowed_models = _allowed_models_for_api_key(api_key)
    created = int(time.time())

    models = await _models_for_request_scope(api_key, request)

    if not models:
        await _release_reservation(reservation)
        return JSONResponse(content=ModelListResponse(data=[]).model_dump(mode="json"))

    items_by_id: dict[str, ModelListItem] = {}
    for slug, model in models.items():
        if not _is_model_visible_for_api_key(slug, allowed_models):
            continue
        if not is_public_model(model, allowed_models):
            continue
        items_by_id[slug] = _to_model_list_item(slug, model, created=created)
    provider_model_ids: set[str] = set()
    async with get_background_session() as session:
        accounts_repo = AccountsRepository(session)
        for account in await accounts_repo.list_accounts():
            if account.provider_kind != ACCOUNT_PROVIDER_API_KEY:
                continue
            if account.status in {AccountStatus.PAUSED, AccountStatus.DEACTIVATED}:
                continue
            provider_model_ids.update(_provider_supported_models(account))
    for model_id in sorted(provider_model_ids):
        if not _is_model_visible_for_api_key(model_id, allowed_models):
            continue
        items_by_id.setdefault(
            model_id,
            ModelListItem(
                id=model_id,
                created=created,
                owned_by="codex-lb",
                metadata=_provider_model_metadata(model_id),
            ),
        )
    await _release_reservation(reservation)
    items = sorted(items_by_id.values(), key=lambda item: item.id)
    return JSONResponse(content=ModelListResponse(data=items).model_dump(mode="json"))


def _allowed_models_for_api_key(api_key: ApiKeyData | None) -> set[str] | None:
    allowed_models = set(api_key.allowed_models) if api_key and api_key.allowed_models else None
    if api_key and api_key.enforced_model:
        forced = {api_key.enforced_model}
        return forced if allowed_models is None else (allowed_models & forced)
    return allowed_models


async def _validate_model_access_for_request(api_key: ApiKeyData | None, model: str | None) -> None:
    validate_model_access(api_key, model)


def _is_model_visible_for_api_key(
    model_id: str,
    allowed_models: set[str] | None,
) -> bool:
    return allowed_models is None or model_id in allowed_models


def _to_model_list_item(slug: str, model: UpstreamModel, *, created: int) -> ModelListItem:
    return ModelListItem(
        id=slug,
        created=created,
        owned_by="codex-lb",
        metadata=_to_model_metadata(model),
    )


def _to_codex_model_entry(model: UpstreamModel) -> CodexModelEntry:
    raw = model.raw

    extra: dict[str, JsonValue] = {}
    skip_keys = {
        "slug",
        "display_name",
        "description",
        "base_instructions",
        "default_reasoning_level",
        "supported_reasoning_levels",
        "supported_in_api",
        "priority",
        "minimal_client_version",
        "supports_reasoning_summaries",
        "support_verbosity",
        "default_verbosity",
        "supports_parallel_tool_calls",
        "context_window",
        "input_modalities",
        "available_in_plans",
        "prefer_websockets",
        "visibility",
    }
    for key, value in raw.items():
        if key not in skip_keys and isinstance(value, (bool, int, float, str, type(None), list, Mapping)):
            extra[key] = value

    return CodexModelEntry.model_validate(
        dict(
            slug=model.slug,
            display_name=model.display_name,
            description=model.description,
            base_instructions=model.base_instructions,
            default_reasoning_level=model.default_reasoning_level,
            supported_reasoning_levels=[
                ReasoningLevelSchema(effort=rl.effort, description=rl.description)
                for rl in model.supported_reasoning_levels
            ],
            supported_in_api=model.supported_in_api,
            priority=model.priority,
            minimal_client_version=model.minimal_client_version,
            supports_reasoning_summaries=model.supports_reasoning_summaries,
            support_verbosity=model.support_verbosity,
            default_verbosity=model.default_verbosity,
            supports_parallel_tool_calls=model.supports_parallel_tool_calls,
            context_window=_effective_context_window(model),
            input_modalities=list(model.input_modalities),
            available_in_plans=sorted(model.available_in_plans),
            prefer_websockets=model.prefer_websockets,
            visibility=_model_visibility(model),
            **extra,
        )
    )


def _effective_context_window(model: UpstreamModel) -> int:
    overrides = get_settings().model_context_window_overrides
    return overrides.get(model.slug, model.context_window)


def _model_visibility(model: UpstreamModel) -> str:
    visibility = model.raw.get("visibility")
    return visibility if isinstance(visibility, str) else "list"


def _to_model_metadata(model: UpstreamModel) -> ModelMetadata:
    return ModelMetadata(
        display_name=model.display_name,
        description=model.description,
        context_window=_effective_context_window(model),
        input_modalities=list(model.input_modalities),
        supported_reasoning_levels=[
            ReasoningLevelSchema(effort=rl.effort, description=rl.description)
            for rl in model.supported_reasoning_levels
        ],
        default_reasoning_level=model.default_reasoning_level,
        supports_reasoning_summaries=model.supports_reasoning_summaries,
        support_verbosity=model.support_verbosity,
        default_verbosity=model.default_verbosity,
        prefer_websockets=model.prefer_websockets,
        supports_parallel_tool_calls=model.supports_parallel_tool_calls,
        supported_in_api=model.supported_in_api,
        minimal_client_version=model.minimal_client_version,
        priority=model.priority,
    )


def _provider_supported_models(account: Account) -> list[str]:
    raw = account.supported_models_json
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Invalid supported_models_json for account_id=%s", account.id)
        return []
    if not isinstance(payload, list):
        return []
    return sorted({item.strip() for item in payload if isinstance(item, str) and item.strip()})


def _provider_model_metadata(model_id: str) -> ModelMetadata:
    return ModelMetadata(
        display_name=model_id,
        description="Model advertised by a configured API-key upstream provider.",
        context_window=0,
        input_modalities=["text"],
        supported_reasoning_levels=[],
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
    )


@v1_router.post(
    "/chat/completions",
    response_model=ChatCompletionResult,
    responses={
        200: {
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
async def v1_chat_completions(
    request: Request,
    payload: ChatCompletionsRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    effective_model = _effective_model_for_api_key(api_key, payload.model)
    await _validate_model_access_for_request(api_key, effective_model)

    rate_limit_headers = await context.service.rate_limit_headers()
    try:
        responses_payload = payload.to_responses_request()
    except ClientPayloadError as exc:
        error = openai_invalid_payload_error(exc.param)
        return _logged_error_json_response(request, 400, error, headers=rate_limit_headers)
    except ValidationError as exc:
        error = openai_validation_error(exc)
        return _logged_error_json_response(request, 400, error, headers=rate_limit_headers)
    reservation = await _enforce_request_limits(
        api_key,
        request_model=effective_model,
        request_service_tier=responses_payload.service_tier,
    )
    responses_payload.stream = True
    apply_api_key_enforcement(responses_payload, api_key)
    stream = context.service.stream_responses(
        responses_payload,
        request.headers,
        codex_session_affinity=False,
        propagate_http_errors=True,
        openai_cache_affinity=True,
        api_key=api_key,
        api_key_reservation=reservation,
        suppress_text_done_events=True,
    )
    try:
        first = await stream.__anext__()
    except StopAsyncIteration:
        first = None
    except ProxyResponseError as exc:
        return _logged_error_json_response(request, exc.status_code, exc.payload, headers=rate_limit_headers)

    stream_with_first = _prepend_first(first, stream)
    if payload.stream:
        stream_options = payload.stream_options
        include_usage = bool(stream_options and stream_options.include_usage)
        return _OwnedStreamingResponse(
            stream_chat_chunks(stream_with_first, model=responses_payload.model, include_usage=include_usage),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **rate_limit_headers},
        )

    result = await collect_chat_completion(stream_with_first, model=responses_payload.model)
    if isinstance(result, OpenAIErrorEnvelopeModel):
        error = result.error
        code = error.code if error else None
        status_code = 503 if code in _UNAVAILABLE_SELECTION_ERROR_CODES else 502
        return _logged_error_json_response(
            request,
            status_code,
            content=result.model_dump(mode="json", exclude_none=True),
            headers=rate_limit_headers,
        )
    return JSONResponse(
        content=result.model_dump(mode="json", exclude_none=True),
        status_code=200,
        headers=rate_limit_headers,
    )


def _public_responses_request_timing(
    payload: ResponsesRequest,
    *,
    prefer_http_bridge: bool,
) -> tuple[float, float]:
    request_started_at = time.monotonic()
    runtime_settings = get_settings()
    bridge_will_handle_request = _responses_request_uses_http_bridge(
        payload,
        settings=runtime_settings,
        prefer_http_bridge=prefer_http_bridge,
    )
    request_budget_seconds = (
        runtime_settings.http_responses_session_bridge_request_budget_seconds
        if bridge_will_handle_request
        else runtime_settings.http_responses_stream_request_budget_seconds
    )
    return request_started_at, request_started_at + request_budget_seconds


async def _validate_proxy_api_key_authorization_compatible(
    authorization: str | None,
    *,
    request: Request,
) -> ApiKeyData | None:
    if "request" in inspect.signature(validate_proxy_api_key_authorization).parameters:
        return await validate_proxy_api_key_authorization(authorization, request=request)
    return await validate_proxy_api_key_authorization(authorization)


async def _authenticate_responses_request_before_deadline(
    request: Request,
    authorization: str | None,
    context: ProxyContext,
    *,
    request_deadline_at: float,
    label: str,
) -> tuple[ApiKeyData | None, Response | None]:
    remaining = request_deadline_at - time.monotonic()
    if remaining <= 0:
        return None, _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        api_key = await _await_operation_before_hard_timeout(
            _validate_proxy_api_key_authorization_compatible(authorization, request=request),
            timeout_seconds=remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label=label,
        )
    except TimeoutError:
        return None, _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    return api_key, None


async def _validate_model_access_before_deadline(
    request: Request,
    api_key: ApiKeyData | None,
    model: str,
    context: ProxyContext,
    *,
    request_deadline_at: float,
    label: str,
) -> Response | None:
    remaining = request_deadline_at - time.monotonic()
    if remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        await _await_operation_before_hard_timeout(
            _validate_model_access_for_request(api_key, model),
            timeout_seconds=remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label=label,
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    return None


def _responses_request_uses_http_bridge(
    payload: ResponsesRequest,
    *,
    settings: Settings,
    prefer_http_bridge: bool,
) -> bool:
    return (
        prefer_http_bridge
        and settings.http_responses_session_bridge_enabled
        and not _responses_request_contains_input_image(payload)
        and not _responses_request_uses_image_generation(payload)
    )


async def _stream_responses(
    request: Request,
    payload: ResponsesRequest,
    context: ProxyContext,
    api_key: ApiKeyData | None,
    *,
    codex_session_affinity: bool = False,
    openai_cache_affinity: bool = False,
    suppress_text_done_events: bool = False,
    prefer_http_bridge: bool = False,
    skip_limit_enforcement: bool = False,
    api_key_reservation_override: ApiKeyUsageReservationData | None = None,
    include_rate_limit_headers: bool = True,
    forwarded_request: bool = False,
    forwarded_headers: Mapping[str, str] | None = None,
    forwarded_downstream_turn_state: str | None = None,
    forwarded_affinity_kind: str | None = None,
    forwarded_affinity_key: str | None = None,
    forwarded_request_deadline_unix_ms: int | None = None,
    enforce_openai_sdk_contract: bool = True,
    request_started_at: float | None = None,
    request_deadline_at: float | None = None,
) -> Response:
    request_started_at = time.monotonic() if request_started_at is None else request_started_at
    bridge_will_handle_request = prefer_http_bridge
    if forwarded_request:
        if forwarded_request_deadline_unix_ms is None:
            return _logged_error_json_response(
                request,
                400,
                openai_error(
                    "bridge_forward_invalid",
                    "Internal bridge forward request deadline is required",
                    error_type="invalid_request_error",
                ),
            )
        if request_deadline_at is None:
            forwarded_remaining = (forwarded_request_deadline_unix_ms / 1000.0) - time.time()
            request_deadline_at = request_started_at + max(0.0, forwarded_remaining)
    else:
        runtime_settings = get_settings()
        bridge_will_handle_request = _responses_request_uses_http_bridge(
            payload,
            settings=runtime_settings,
            prefer_http_bridge=prefer_http_bridge,
        )
        request_budget_seconds = (
            runtime_settings.http_responses_session_bridge_request_budget_seconds
            if bridge_will_handle_request
            else runtime_settings.http_responses_stream_request_budget_seconds
        )
        if request_deadline_at is None:
            request_deadline_at = request_started_at + request_budget_seconds

    assert request_deadline_at is not None

    apply_api_key_enforcement(payload, api_key)
    routing_headers = forwarded_headers or request.headers
    routing, routing_error = await _resolve_request_routing_before_deadline(
        request,
        routing_headers,
        api_key=api_key,
        service_tier=payload.service_tier,
        context=context,
        request_deadline_at=request_deadline_at,
        label="streaming Responses account-routing preflight",
    )
    if routing_error is not None:
        return routing_error
    api_key = routing.api_key
    scoped_account_ids = routing.scoped_account_ids
    model_access_remaining = request_deadline_at - time.monotonic()
    if model_access_remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        await _await_operation_before_hard_timeout(
            _validate_model_access_for_request(api_key, payload.model),
            timeout_seconds=model_access_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="streaming Responses model-access preflight",
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    if skip_limit_enforcement:
        reservation = api_key_reservation_override
    else:
        preflight_remaining = request_deadline_at - time.monotonic()
        if preflight_remaining <= 0:
            return _logged_error_json_response(
                request,
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
            )
        try:
            reservation = await _await_operation_before_hard_timeout(
                _enforce_request_limits(
                    api_key,
                    request_model=payload.model,
                    request_service_tier=payload.service_tier,
                ),
                timeout_seconds=preflight_remaining,
                tasks=context.service._proxy_cleanup_tasks,
                label="streaming Responses reservation preflight",
                late_result_cleanup=context.service._release_websocket_reservation,
            )
        except TimeoutError:
            return _logged_error_json_response(
                request,
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
            )
    forwarded_reservation_claimed = False
    if forwarded_request and reservation is not None:
        claim_remaining = request_deadline_at - time.monotonic()
        if claim_remaining <= 0:
            return _logged_error_json_response(
                request,
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
            )
        claim_task = asyncio.create_task(
            context.service._claim_forwarded_websocket_reservation(reservation),
            name=f"forwarded-reservation-claim-{reservation.reservation_id}",
        )
        try:
            done, _pending = await asyncio.wait({claim_task}, timeout=claim_remaining)
        except BaseException:
            context.service._schedule_forwarded_reservation_claim_reconciliation(claim_task, reservation)
            raise
        if not done:
            context.service._schedule_forwarded_reservation_claim_reconciliation(claim_task, reservation)
            return _logged_error_json_response(
                request,
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
            )
        try:
            forwarded_reservation_claimed = claim_task.result()
        except Exception:
            context.service._schedule_forwarded_reservation_claim_reconciliation(claim_task, reservation)
            return _logged_error_json_response(
                request,
                503,
                openai_error(
                    "bridge_forward_reservation_unavailable",
                    "Forwarded API-key reservation claim could not be confirmed",
                    error_type="server_error",
                ),
            )
        if not forwarded_reservation_claimed:
            return _logged_error_json_response(
                request,
                409,
                openai_error(
                    "bridge_forward_reservation_unavailable",
                    "Forwarded API-key reservation is no longer available",
                    error_type="server_error",
                ),
            )
    owns_reservation = api_key_reservation_override is None or forwarded_reservation_claimed

    try:
        if include_rate_limit_headers:
            header_remaining = request_deadline_at - time.monotonic()
            if header_remaining <= 0:
                context.service._schedule_websocket_reservation_release(
                    reservation if owns_reservation else None,
                    reason="responses-preflight-deadline",
                )
                return _logged_error_json_response(
                    request,
                    504,
                    openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
                )
            try:
                rate_limit_headers = await _await_operation_before_hard_timeout(
                    context.service.rate_limit_headers(),
                    timeout_seconds=header_remaining,
                    tasks=context.service._proxy_cleanup_tasks,
                    label="streaming Responses rate-limit header preflight",
                )
            except TimeoutError:
                context.service._schedule_websocket_reservation_release(
                    reservation if owns_reservation else None,
                    reason="responses-rate-limit-headers-timeout",
                )
                return _logged_error_json_response(
                    request,
                    504,
                    openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
                )
        else:
            rate_limit_headers = {}
        effective_headers = forwarded_headers or request.headers
        bridge_active = bridge_will_handle_request
        if bridge_active and not forwarded_request and _is_native_codex_request(effective_headers):
            try:
                dashboard_settings = await _await_operation_before_hard_timeout(
                    context.service._http_bridge_dashboard_settings(),
                    timeout_seconds=max(0.000001, request_deadline_at - time.monotonic()),
                    tasks=context.service._proxy_cleanup_tasks,
                    label="native HTTP transport preflight",
                )
            except TimeoutError:
                context.service._schedule_websocket_reservation_release(
                    reservation if owns_reservation else None,
                    reason="native-http-transport-preflight-timeout",
                )
                return _logged_error_json_response(
                    request, 504, openai_error("upstream_request_timeout", "Proxy request budget exhausted")
                )
            bridge_active = (
                _http_upstream_transport_override(effective_headers, dashboard_settings, get_settings()) != "http"
            )
        downstream_turn_state = (
            forwarded_downstream_turn_state
            if bridge_active and forwarded_downstream_turn_state is not None
            else proxy_service_module.ensure_http_downstream_turn_state(effective_headers)
            if bridge_active
            else None
        )
        turn_state_headers = (
            proxy_service_module.build_downstream_turn_state_response_headers(downstream_turn_state)
            if downstream_turn_state is not None
            else {}
        )
        payload.stream = True
        if prefer_http_bridge:
            stream = context.service.stream_http_responses(
                payload,
                effective_headers,
                codex_session_affinity=codex_session_affinity,
                propagate_http_errors=True,
                openai_cache_affinity=openai_cache_affinity,
                api_key=api_key,
                api_key_reservation=reservation,
                suppress_text_done_events=suppress_text_done_events,
                downstream_turn_state=downstream_turn_state,
                forwarded_request=forwarded_request,
                forwarded_affinity_kind=forwarded_affinity_kind,
                forwarded_affinity_key=forwarded_affinity_key,
                forwarded_request_deadline_unix_ms=forwarded_request_deadline_unix_ms,
                request_started_at=request_started_at,
                request_deadline_at=request_deadline_at,
            )
        else:
            stream = context.service.stream_responses(
                payload,
                request.headers,
                codex_session_affinity=codex_session_affinity,
                propagate_http_errors=True,
                openai_cache_affinity=openai_cache_affinity,
                api_key=api_key,
                api_key_reservation=reservation,
                suppress_text_done_events=suppress_text_done_events,
                request_started_at=request_started_at,
                request_deadline_at=request_deadline_at,
            )
    except BaseException:
        if owns_reservation:
            context.service._schedule_websocket_reservation_release(
                reservation,
                reason="responses-pre-stream-failure",
            )
        raise
    allow_remote_compaction_v2 = _allows_remote_compaction_v2_output(effective_headers)
    stream = _stream_with_request_scope(
        _normalize_public_responses_stream(
            stream,
            allow_remote_compaction_v2=allow_remote_compaction_v2,
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
        ),
        scoped_account_ids,
    )
    if (
        not bridge_active
        and not forwarded_request
        and not enforce_openai_sdk_contract
        and _is_native_codex_request(effective_headers)
    ):
        stream = _native_startup_feedback(stream)
    try:
        first = await stream.__anext__()
    except StopAsyncIteration:
        return _OwnedStreamingResponse(
            _prepend_first(None, stream),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **rate_limit_headers},
        )
    except ProxyResponseError as exc:
        return _logged_error_json_response(
            request,
            exc.status_code,
            exc.payload,
            headers=rate_limit_headers,
        )
    except (asyncio.CancelledError, GeneratorExit):

        async def cleanup_cancelled_startup() -> None:
            await _close_async_iterator(stream)

        await _await_shielded_cleanup(
            cleanup_cancelled_startup(),
            label="cancelled Responses startup cleanup",
        )
        raise
    except BaseException:

        async def cleanup_failed_startup() -> None:
            await _close_async_iterator(stream)

        await _await_shielded_cleanup(
            cleanup_failed_startup(),
            label="failed Responses startup cleanup",
        )
        raise
    response = _OwnedStreamingResponse(
        _prepend_first(first, stream),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", **turn_state_headers, **rate_limit_headers},
    )
    response.opened_stream = stream
    return response


def _strip_internal_bridge_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if not key.lower().startswith("x-codex-bridge-")}


async def _collect_responses(
    request: Request,
    payload: ResponsesRequest,
    context: ProxyContext,
    api_key: ApiKeyData | None,
    *,
    codex_session_affinity: bool = False,
    openai_cache_affinity: bool = False,
    suppress_text_done_events: bool = False,
    prefer_http_bridge: bool = False,
    request_started_at: float | None = None,
    request_deadline_at: float | None = None,
) -> Response:
    request_started_at = time.monotonic() if request_started_at is None else request_started_at
    runtime_settings = get_settings()
    bridge_will_handle_request = _responses_request_uses_http_bridge(
        payload,
        settings=runtime_settings,
        prefer_http_bridge=prefer_http_bridge,
    )
    request_budget_seconds = (
        runtime_settings.http_responses_session_bridge_request_budget_seconds
        if bridge_will_handle_request
        else runtime_settings.http_responses_stream_request_budget_seconds
    )
    if request_deadline_at is None:
        request_deadline_at = request_started_at + request_budget_seconds
    apply_api_key_enforcement(payload, api_key)
    routing, routing_error = await _resolve_request_routing_before_deadline(
        request,
        request.headers,
        api_key=api_key,
        service_tier=payload.service_tier,
        context=context,
        request_deadline_at=request_deadline_at,
        label="non-streaming Responses account-routing preflight",
    )
    if routing_error is not None:
        return routing_error
    api_key = routing.api_key
    scoped_account_ids = routing.scoped_account_ids
    model_access_remaining = request_deadline_at - time.monotonic()
    if model_access_remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        await _await_operation_before_hard_timeout(
            _validate_model_access_for_request(api_key, payload.model),
            timeout_seconds=model_access_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="non-streaming Responses model-access preflight",
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )

    reservation_remaining = request_deadline_at - time.monotonic()
    if reservation_remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        reservation = await _await_operation_before_hard_timeout(
            _enforce_request_limits(
                api_key,
                request_model=payload.model,
                request_service_tier=payload.service_tier,
            ),
            timeout_seconds=reservation_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="non-streaming Responses reservation preflight",
            late_result_cleanup=context.service._release_websocket_reservation,
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )

    try:
        header_remaining = request_deadline_at - time.monotonic()
        if header_remaining <= 0:
            context.service._schedule_websocket_reservation_release(
                reservation,
                reason="non-streaming-responses-preflight-deadline",
            )
            return _logged_error_json_response(
                request,
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
            )
        try:
            rate_limit_headers = await _await_operation_before_hard_timeout(
                context.service.rate_limit_headers(),
                timeout_seconds=header_remaining,
                tasks=context.service._proxy_cleanup_tasks,
                label="non-streaming Responses rate-limit header preflight",
            )
        except TimeoutError:
            context.service._schedule_websocket_reservation_release(
                reservation,
                reason="non-streaming-responses-rate-header-timeout",
            )
            return _logged_error_json_response(
                request,
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
            )
    except BaseException:
        context.service._schedule_websocket_reservation_release(
            reservation,
            reason="non-streaming-responses-preflight-failure",
        )
        raise

    bridge_active = bridge_will_handle_request
    downstream_turn_state = (
        proxy_service_module.ensure_http_downstream_turn_state(request.headers) if bridge_active else None
    )
    turn_state_headers = (
        proxy_service_module.build_downstream_turn_state_response_headers(downstream_turn_state)
        if downstream_turn_state is not None
        else {}
    )
    payload.stream = True
    try:
        if prefer_http_bridge:
            stream = context.service.stream_http_responses(
                payload,
                request.headers,
                codex_session_affinity=codex_session_affinity,
                propagate_http_errors=True,
                openai_cache_affinity=openai_cache_affinity,
                api_key=api_key,
                api_key_reservation=reservation,
                suppress_text_done_events=suppress_text_done_events,
                downstream_turn_state=downstream_turn_state,
                request_started_at=request_started_at,
                request_deadline_at=request_deadline_at,
            )
        else:
            stream = context.service.stream_responses(
                payload,
                request.headers,
                codex_session_affinity=codex_session_affinity,
                propagate_http_errors=True,
                openai_cache_affinity=openai_cache_affinity,
                api_key=api_key,
                api_key_reservation=reservation,
                suppress_text_done_events=suppress_text_done_events,
                request_started_at=request_started_at,
                request_deadline_at=request_deadline_at,
            )
    except BaseException:
        context.service._schedule_websocket_reservation_release(
            reservation,
            reason="non-streaming-responses-stream-creation-failure",
        )
        raise
    try:
        response_payload = await _collect_responses_payload(
            _stream_with_request_scope(stream, scoped_account_ids),
            allow_remote_compaction_v2=_allows_remote_compaction_v2_output(request.headers),
        )
    except ProxyResponseError as exc:
        error = _parse_error_envelope(exc.payload)
        return _logged_error_json_response(
            request,
            exc.status_code,
            error.model_dump(mode="json", exclude_none=True),
            headers=rate_limit_headers,
        )
    except BaseException:

        async def cleanup_interrupted_collection() -> None:
            await _close_async_iterator(stream)

        await _await_shielded_cleanup(
            cleanup_interrupted_collection(),
            label="non-streaming Responses collection interruption cleanup",
        )
        raise
    if isinstance(response_payload, OpenAIResponsePayload):
        if response_payload.status == "failed":
            error_payload = _error_envelope_from_response(response_payload.error)
            status_code = _status_for_error(error_payload.error)
            return _logged_error_json_response(
                request,
                status_code,
                error_payload.model_dump(mode="json", exclude_none=True),
                headers={**turn_state_headers, **rate_limit_headers},
            )
        return JSONResponse(
            content=response_payload.model_dump(mode="json", exclude_none=True),
            headers={**turn_state_headers, **rate_limit_headers},
        )
    status_code = _status_for_error(response_payload.error)
    return _logged_error_json_response(
        request,
        status_code,
        response_payload.model_dump(mode="json", exclude_none=True),
        headers={**turn_state_headers, **rate_limit_headers},
    )


@router.post("/responses/compact", response_model=CompactResponseResult)
async def responses_compact(
    request: Request,
    payload: ResponsesCompactRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    authorization: str | None = Security(proxy_authorization_header),
) -> JSONResponse:
    request_started_at = time.monotonic()
    request_deadline_at = request_started_at + get_settings().compact_request_budget_seconds
    api_key, auth_error = await _authenticate_responses_request_before_deadline(
        request,
        authorization,
        context,
        request_deadline_at=request_deadline_at,
        label="Codex Compact authentication preflight",
    )
    if auth_error is not None:
        return cast(JSONResponse, auth_error)
    return await _compact_responses(
        request,
        payload,
        context,
        api_key,
        codex_session_affinity=True,
        openai_cache_affinity=True,
        request_started_at=request_started_at,
        request_deadline_at=request_deadline_at,
    )


@v1_router.post("/responses/compact", response_model=CompactResponseResult)
async def v1_responses_compact(
    request: Request,
    payload: V1ResponsesCompactRequest = Body(...),
    context: ProxyContext = Depends(get_proxy_context),
    authorization: str | None = Security(proxy_authorization_header),
) -> JSONResponse:
    try:
        compact_payload = payload.to_compact_request()
    except ClientPayloadError as exc:
        error = openai_invalid_payload_error(exc.param)
        return _logged_error_json_response(request, 400, error)
    except ValidationError as exc:
        error = openai_validation_error(exc)
        return _logged_error_json_response(request, 400, error)
    request_started_at = time.monotonic()
    request_deadline_at = request_started_at + get_settings().compact_request_budget_seconds
    api_key, auth_error = await _authenticate_responses_request_before_deadline(
        request,
        authorization,
        context,
        request_deadline_at=request_deadline_at,
        label="V1 Compact authentication preflight",
    )
    if auth_error is not None:
        return cast(JSONResponse, auth_error)
    return await _compact_responses(
        request,
        compact_payload,
        context,
        api_key,
        codex_session_affinity=False,
        openai_cache_affinity=True,
        request_started_at=request_started_at,
        request_deadline_at=request_deadline_at,
    )


async def _compact_responses(
    request: Request,
    payload: ResponsesCompactRequest,
    context: ProxyContext,
    api_key: ApiKeyData | None,
    codex_session_affinity: bool = False,
    openai_cache_affinity: bool = False,
    request_started_at: float | None = None,
    request_deadline_at: float | None = None,
) -> JSONResponse:
    request_started_at = time.monotonic() if request_started_at is None else request_started_at
    if request_deadline_at is None:
        request_deadline_at = request_started_at + get_settings().compact_request_budget_seconds
    apply_api_key_enforcement(payload, api_key)
    routing, routing_error = await _resolve_request_routing_before_deadline(
        request,
        request.headers,
        api_key=api_key,
        service_tier=_compact_request_service_tier(payload),
        context=context,
        request_deadline_at=request_deadline_at,
        label="Compact account-routing preflight",
    )
    if routing_error is not None:
        return routing_error
    api_key = routing.api_key
    scoped_account_ids = routing.scoped_account_ids
    model_access_remaining = request_deadline_at - time.monotonic()
    if model_access_remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        await _await_operation_before_hard_timeout(
            _validate_model_access_for_request(api_key, payload.model),
            timeout_seconds=model_access_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="Compact model-access preflight",
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )

    reservation_remaining = request_deadline_at - time.monotonic()
    if reservation_remaining <= 0:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        reservation = await _await_operation_before_hard_timeout(
            _enforce_request_limits(
                api_key,
                request_model=payload.model,
                request_service_tier=_compact_request_service_tier(payload),
            ),
            timeout_seconds=reservation_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="Compact reservation preflight",
            late_result_cleanup=context.service._release_websocket_reservation,
        )
    except TimeoutError:
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )

    header_remaining = request_deadline_at - time.monotonic()
    if header_remaining <= 0:
        context.service._schedule_websocket_reservation_release(
            reservation,
            reason="compact-preflight-deadline",
        )
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        rate_limit_headers = await _await_operation_before_hard_timeout(
            context.service.rate_limit_headers(),
            timeout_seconds=header_remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label="Compact rate-limit header preflight",
        )
    except TimeoutError:
        context.service._schedule_websocket_reservation_release(
            reservation,
            reason="compact-rate-limit-headers-timeout",
        )
        return _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    reservation_ownership = _CompactReservationOwnership()
    try:
        with bind_request_account_scope(scoped_account_ids):
            result = await context.service.compact_responses(
                payload,
                request.headers,
                codex_session_affinity=codex_session_affinity,
                openai_cache_affinity=openai_cache_affinity,
                api_key=api_key,
                api_key_reservation=reservation,
                reservation_ownership=reservation_ownership,
                request_started_at=request_started_at,
                request_deadline_at=request_deadline_at,
            )
    except NotImplementedError:
        error = OpenAIErrorEnvelopeModel(
            error=OpenAIError(
                message="responses/compact is not implemented",
                type="server_error",
                code="not_implemented",
            )
        )
        return _logged_error_json_response(
            request,
            501,
            error.model_dump(mode="json", exclude_none=True),
            headers=rate_limit_headers,
        )
    except ProxyResponseError as exc:
        error = _parse_error_envelope(exc.payload)
        return _logged_error_json_response(
            request,
            exc.status_code,
            error.model_dump(mode="json", exclude_none=True),
            headers=rate_limit_headers,
        )
    finally:
        if not reservation_ownership.transferred:
            await _release_reservation(reservation)
    return JSONResponse(
        content=result.model_dump(mode="json", exclude_none=True),
        headers=rate_limit_headers,
    )


async def _transcribe_request(
    *,
    request: Request,
    file: UploadFile,
    prompt: str | None,
    context: ProxyContext,
    api_key: ApiKeyData | None,
) -> JSONResponse:
    await _validate_model_access_for_request(api_key, _TRANSCRIPTION_MODEL)
    reservation = await _enforce_request_limits(
        api_key,
        request_model=_TRANSCRIPTION_MODEL,
        request_service_tier=None,
    )
    rate_limit_headers = await context.service.rate_limit_headers()
    try:
        audio_bytes = await file.read()
        result = await context.service.transcribe(
            audio_bytes=audio_bytes,
            filename=file.filename or "audio.wav",
            content_type=file.content_type,
            prompt=prompt,
            headers=request.headers,
            api_key=api_key,
        )
    except ProxyResponseError as exc:
        error = _parse_error_envelope(exc.payload)
        return _logged_error_json_response(
            request,
            exc.status_code,
            error.model_dump(mode="json", exclude_none=True),
            headers=rate_limit_headers,
        )
    finally:
        await _release_reservation(reservation)
    return JSONResponse(content=result, headers=rate_limit_headers)


@usage_router.get("/api/codex/usage", response_model=RateLimitStatusPayload)
@usage_router.get("/api/codex/usage/", response_model=RateLimitStatusPayload, include_in_schema=False)
async def codex_usage(
    context: ProxyContext = Depends(get_proxy_context),
    api_key: ApiKeyData | None = Depends(validate_codex_usage_identity),
) -> RateLimitStatusPayload:
    payload = (
        await _build_codex_usage_payload_for_api_key(api_key)
        if api_key is not None
        else await context.service.get_rate_limit_payload()
    )
    return RateLimitStatusPayload.from_data(payload)


async def _stream_with_request_scope(
    stream: AsyncIterator[str],
    scoped_account_ids: frozenset[str] | None,
) -> AsyncIterator[str]:
    iterator = aiter(stream)
    try:
        while True:
            with bind_request_account_scope(scoped_account_ids):
                try:
                    line = await anext(iterator)
                except StopAsyncIteration:
                    return
            yield line
    finally:
        with bind_request_account_scope(scoped_account_ids):
            await _close_async_iterator(stream)


async def _resolve_request_routing_for_headers(
    headers: Mapping[str, str],
    *,
    api_key: ApiKeyData | None,
    service_tier: str | None,
) -> RequestRoutingResolution:
    from app.core.plan_types import canonicalize_service_tier
    from app.modules.proxy.account_targeting import HEADER_TARGET_ACCOUNT, HEADER_TARGET_PLAN

    has_headers = any(
        name.lower() in {HEADER_TARGET_ACCOUNT, HEADER_TARGET_PLAN} and value.strip() for name, value in headers.items()
    )
    canonical_tier = canonicalize_service_tier(service_tier)
    needs_key_tier_check = (
        canonical_tier in {"ultrafast", "priority"} and api_key is not None and api_key.account_assignment_scope_enabled
    )
    if not has_headers and not needs_key_tier_check:
        return RequestRoutingResolution(api_key=api_key, scoped_account_ids=None)
    async with get_background_session() as session:
        accounts = [_freeze_account_snapshot(acc) for acc in await AccountsRepository(session).list_accounts()]
    return resolve_request_routing(
        headers,
        accounts=accounts,
        api_key=api_key,
        service_tier=service_tier,
    )


async def _resolve_request_routing_before_deadline(
    request: Request,
    headers: Mapping[str, str],
    *,
    api_key: ApiKeyData | None,
    service_tier: str | None,
    context: ProxyContext,
    request_deadline_at: float,
    label: str,
) -> tuple[RequestRoutingResolution, JSONResponse | None]:
    remaining = request_deadline_at - time.monotonic()
    if remaining <= 0:
        return RequestRoutingResolution(api_key=api_key, scoped_account_ids=None), _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    try:
        routing = await _await_operation_before_hard_timeout(
            _resolve_request_routing_for_headers(
                headers,
                api_key=api_key,
                service_tier=service_tier,
            ),
            timeout_seconds=remaining,
            tasks=context.service._proxy_cleanup_tasks,
            label=label,
        )
    except TimeoutError:
        return RequestRoutingResolution(api_key=api_key, scoped_account_ids=None), _logged_error_json_response(
            request,
            504,
            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
        )
    except ProxyInvalidRequest as exc:
        return RequestRoutingResolution(api_key=api_key, scoped_account_ids=None), _logged_error_json_response(
            request,
            exc.status_code,
            openai_error(exc.code, exc.message, error_type=exc.error_type),
        )
    return routing, None


async def _build_proxy_accounts_response(api_key: ApiKeyData | None) -> ProxyAccountListResponse:
    async with get_background_session() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        all_accounts = [_freeze_account_snapshot(acc) for acc in await accounts_repo.list_accounts()]
        raw_primary = await usage_repo.latest_by_account()
        raw_secondary = await usage_repo.latest_by_account(window="secondary")
        primary_latest = {acc_id: (float(entry.used_percent), entry.reset_at) for acc_id, entry in raw_primary.items()}
        secondary_latest = {
            acc_id: (float(entry.used_percent), entry.reset_at) for acc_id, entry in raw_secondary.items()
        }

    eligible_accounts = [
        account
        for account in all_accounts
        if _api_key_allows_account(api_key, account)
        and (account.provider_kind == ACCOUNT_PROVIDER_API_KEY or not is_free_account_plan(account.plan_type))
    ]
    items: list[ProxyAccountItem] = []
    for account in sorted(eligible_accounts, key=lambda item: (item.plan_type or "", item.email or item.id)):
        primary_entry = primary_latest.get(account.id)
        secondary_entry = secondary_latest.get(account.id)
        primary_remaining = round(max(0.0, 100.0 - primary_entry[0]), 2) if primary_entry is not None else None
        secondary_remaining = round(max(0.0, 100.0 - secondary_entry[0]), 2) if secondary_entry is not None else None
        reset_primary = (
            datetime.fromtimestamp(primary_entry[1], tz=timezone.utc)
            if primary_entry is not None and primary_entry[1] is not None
            else None
        )
        reset_secondary = (
            datetime.fromtimestamp(secondary_entry[1], tz=timezone.utc)
            if secondary_entry is not None and secondary_entry[1] is not None
            else None
        )
        canonical_plan = canonicalize_account_plan_type(account.plan_type) or account.plan_type
        status_str = account.status.value if isinstance(account.status, AccountStatus) else str(account.status)
        registry = get_model_registry()
        acct_models_map = (
            registry.get_account_models(account.id) if account.provider_kind != ACCOUNT_PROVIDER_API_KEY else None
        )
        acct_models_items: list[ProxyAccountModelItem] = []
        if acct_models_map:
            ordered_models = sorted(
                acct_models_map.values(),
                key=lambda m: (0 if model_visibility(m) == "list" else 1, m.priority, m.slug),
            )
            acct_models_items = [
                ProxyAccountModelItem(
                    slug=m.slug,
                    display_name=m.display_name or m.slug,
                    visibility=model_visibility(m),
                    service_tiers=list(extract_model_speed_tiers(m)),
                )
                for m in ordered_models
                if m.supported_in_api
            ]
        elif account.provider_kind == ACCOUNT_PROVIDER_API_KEY:
            acct_models_items = [
                ProxyAccountModelItem(slug=mid, display_name=mid, visibility="list", service_tiers=[])
                for mid in _provider_supported_models(account)
            ]
        acct_refreshed_raw = (
            registry.get_account_refreshed_at(account.id) if account.provider_kind != ACCOUNT_PROVIDER_API_KEY else None
        )
        acct_refreshed = (
            acct_refreshed_raw.replace(tzinfo=timezone.utc)
            if acct_refreshed_raw is not None and acct_refreshed_raw.tzinfo is None
            else acct_refreshed_raw
        )
        raw_inst_id = getattr(account, "codex_installation_id", None)
        inst_prefix = raw_inst_id[:8] if isinstance(raw_inst_id, str) and raw_inst_id.strip() else None
        items.append(
            ProxyAccountItem(
                account_id=account.id,
                email=account.email,
                selector_alias=selector_alias_for_account(account, non_free_accounts=eligible_accounts),
                plan_type=canonical_plan,
                provider_kind=account.provider_kind,
                status=status_str,
                supported_service_tiers=list(
                    supported_service_tiers_for_plan(canonical_plan, provider_kind=account.provider_kind)
                ),
                primary_remaining_percent=primary_remaining,
                secondary_remaining_percent=secondary_remaining,
                reset_at_primary=reset_primary,
                reset_at_secondary=reset_secondary,
                codex_installation_id_prefix=inst_prefix,
                available_models=acct_models_items,
                models_refreshed_at=acct_refreshed,
            )
        )
    return ProxyAccountListResponse(accounts=items)


async def _build_proxy_session_routing_summary(
    session_id: str,
    api_key: ApiKeyData | None,
) -> ProxySessionRoutingSummaryResponse:
    cleaned_session_id = session_id.strip()
    if not cleaned_session_id:
        raise ProxyInvalidRequest("session_id is required", code="invalid_session_id")
    settings = get_settings()
    tenant_scope = resolve_tenant_scope(
        api_key_id=api_key.id if api_key is not None else None,
        anonymous_scope=(None if api_key is not None else settings.codex_session_anonymous_tenant_scope),
    )
    alias_keys: list[str] = []
    for kind in (CodexIdentityAliasKind.THREAD, CodexIdentityAliasKind.ROOT_SESSION):
        try:
            alias = resolve_codex_native_identity_alias(cleaned_session_id, tenant_scope=tenant_scope, kind=kind)
        except CodexIdentityError:
            continue
        alias_keys.append(alias.key)

    async with get_background_session() as session:
        candidate_session_ids = {cleaned_session_id}
        if alias_keys:
            alias_stmt = select(CodexSessionAlias.session_policy_id).where(
                CodexSessionAlias.tenant_scope == tenant_scope.key,
                CodexSessionAlias.alias_key.in_(alias_keys),
            )
            for (policy_id,) in (await session.execute(alias_stmt)).all():
                if policy_id:
                    candidate_session_ids.add(policy_id)

        stmt = (
            select(RequestLog, Account.email, Account.plan_type)
            .outerjoin(Account, RequestLog.account_id == Account.id)
            .where(RequestLog.session_id.in_(candidate_session_ids))
            .order_by(RequestLog.id.asc())
        )
        if api_key is not None:
            stmt = stmt.where(RequestLog.api_key_id == api_key.id)
        else:
            stmt = stmt.where(RequestLog.api_key_id.is_(None))
        raw_rows = (await session.execute(stmt)).all()
        materialized_rows = [
            (
                log_row.model,
                log_row.requested_service_tier or log_row.service_tier,
                log_row.actual_service_tier,
                int(log_row.input_tokens or 0),
                int(log_row.output_tokens or 0),
                int(log_row.cached_input_tokens or 0),
                int(log_row.reasoning_tokens or 0),
                log_row.account_id,
                email,
                log_row.plan_type or account_plan_type,
            )
            for log_row, email, account_plan_type in raw_rows
        ]

    models_seen: list[str] = []
    req_tiers_seen: list[str] = []
    act_tiers_seen: list[str] = []
    input_tokens = 0
    output_tokens = 0
    cached_input_tokens = 0
    reasoning_tokens = 0
    per_account: dict[str, tuple[str | None, str | None, int, list[str], list[str]]] = {}

    for (
        row_model,
        req_tier,
        act_tier,
        in_tok,
        out_tok,
        cached_tok,
        reas_tok,
        acc_id_val,
        email,
        plan_val,
    ) in materialized_rows:
        if row_model and row_model not in models_seen:
            models_seen.append(row_model)
        if req_tier and req_tier not in req_tiers_seen:
            req_tiers_seen.append(req_tier)
        if act_tier and act_tier not in act_tiers_seen:
            act_tiers_seen.append(act_tier)
        input_tokens += in_tok
        output_tokens += out_tok
        cached_input_tokens += cached_tok
        reasoning_tokens += reas_tok
        if acc_id_val:
            prev = per_account.get(acc_id_val)
            if prev is None:
                r_list = [req_tier] if req_tier else []
                a_list = [act_tier] if act_tier else []
                per_account[acc_id_val] = (email, plan_val, 1, r_list, a_list)
            else:
                p_email, p_plan, p_count, p_req, p_act = prev
                if req_tier and req_tier not in p_req:
                    p_req.append(req_tier)
                if act_tier and act_tier not in p_act:
                    p_act.append(act_tier)
                per_account[acc_id_val] = (
                    p_email or email,
                    p_plan or plan_val,
                    p_count + 1,
                    p_req,
                    p_act,
                )

    routed_items = [
        ProxySessionRoutedAccountItem(
            account_id=acc_id,
            email=acc_email,
            plan_type=acc_plan,
            request_count=acc_count,
            requested_service_tiers=acc_req_tiers,
            actual_service_tiers=acc_act_tiers,
        )
        for acc_id, (acc_email, acc_plan, acc_count, acc_req_tiers, acc_act_tiers) in per_account.items()
    ]
    return ProxySessionRoutingSummaryResponse(
        session_id=cleaned_session_id,
        request_count=len(materialized_rows),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_input_tokens,
        reasoning_tokens=reasoning_tokens,
        models=models_seen,
        requested_service_tiers=req_tiers_seen,
        actual_service_tiers=act_tiers_seen,
        routed_accounts=routed_items,
    )


async def _native_startup_feedback(
    stream: AsyncIterator[str], *, grace_seconds: float = 3.0, interval_seconds: float = 15.0
) -> AsyncIterator[str]:
    """Keep one first-event read alive and preserve HTTP errors until the first heartbeat."""
    pending = asyncio.ensure_future(anext(stream))
    committed = False
    heartbeat: dict[str, JsonValue] = {"type": "codex.keepalive"}

    async def close_pending() -> None:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await _close_async_iterator(stream)

    try:
        while not pending.done():
            await asyncio.wait({pending}, timeout=interval_seconds if committed else grace_seconds)
            if not pending.done():
                committed = True
                yield format_sse_event(heartbeat)
        try:
            first = pending.result()
        except StopAsyncIteration:
            return
        except ProxyResponseError as exc:
            if not committed:
                raise
            error = exc.payload["error"]
            yield format_sse_event(
                response_failed_event(
                    error.get("code") or "upstream_unavailable",
                    error.get("message") or "Upstream startup failed",
                    error.get("type") or "server_error",
                    error_param=error.get("param"),
                )
            )
            yield "data: [DONE]\n\n"
            return
        yield first
        async for line in stream:
            yield line
    finally:
        await _await_shielded_cleanup(close_pending(), label="native Responses startup close")


async def _prepend_first(first: str | None, stream: AsyncIterator[str]) -> AsyncIterator[str]:
    try:
        if first is not None:
            yield first
        async for line in stream:
            yield line
    finally:
        await _close_async_iterator(stream)


async def _close_async_iterator(stream: AsyncIterator[str]) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        await _await_shielded_cleanup(aclose(), label="public Responses child iterator close")


def _parse_sse_payload(line: str) -> dict[str, JsonValue] | None:
    return parse_sse_data_json(line)


def _logged_error_json_response(
    request: Request,
    status_code: int,
    content: Mapping[str, JsonValue] | OpenAIErrorEnvelopeModel | OpenAIErrorEnvelope,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    code, message = _error_details_from_content(content)
    effective_headers = dict(headers or {})
    if status_code == 429 and is_local_overload_error_code(code):
        effective_headers = merge_retry_after_headers(effective_headers)
    log_error_response(
        logger,
        request,
        status_code,
        code,
        message,
        category="proxy_error_response",
    )
    return JSONResponse(status_code=status_code, content=content, headers=effective_headers or None)


def _error_details_from_content(
    content: Mapping[str, JsonValue] | OpenAIErrorEnvelopeModel | OpenAIErrorEnvelope,
) -> tuple[str | None, str | None]:
    if isinstance(content, OpenAIErrorEnvelopeModel):
        error = content.error
        if error is None:
            return None, None
        return error.code, error.message
    if not isinstance(content, Mapping):
        return None, None
    error = content.get("error")
    if not is_json_mapping(error):
        return None, None
    error_mapping = error
    code = error_mapping.get("code")
    message = error_mapping.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


async def _validate_proxy_websocket_request(
    websocket: WebSocket,
) -> tuple[ApiKeyData | None, JSONResponse | None]:
    denial = await _websocket_firewall_denial_response(websocket)
    if denial is not None:
        return None, denial
    try:
        if "request" in inspect.signature(validate_proxy_api_key_authorization).parameters:
            api_key = await validate_proxy_api_key_authorization(
                websocket.headers.get("authorization"),
                request=websocket,
            )
        else:
            api_key = await validate_proxy_api_key_authorization(websocket.headers.get("authorization"))
    except ProxyAuthError as exc:
        return None, JSONResponse(
            status_code=exc.status_code,
            content=openai_error(exc.code, exc.message, error_type=exc.error_type),
        )
    return api_key, None


async def _validate_internal_bridge_api_key(
    request: Request,
) -> tuple[ApiKeyData | None, JSONResponse | None]:
    dashboard_settings = await get_settings_cache().get()
    if not dashboard_settings.api_key_auth_enabled:
        return None, None
    try:
        api_key = await validate_proxy_api_key_authorization(
            request.headers.get("authorization"),
            request=request,
        )
    except ProxyAuthError as exc:
        return None, JSONResponse(
            status_code=exc.status_code,
            content=openai_error(exc.code, exc.message, error_type=exc.error_type),
        )
    return api_key, None


async def _websocket_firewall_denial_response(websocket: WebSocket) -> JSONResponse | None:
    settings = get_settings()
    client_ip = resolve_connection_client_ip(
        websocket.headers,
        websocket.client.host if websocket.client else None,
        trust_proxy_headers=settings.firewall_trust_proxy_headers,
        trusted_proxy_networks=_parse_trusted_proxy_networks(settings.firewall_trusted_proxy_cidrs),
    )
    async with get_background_session() as session:
        repository = cast(FirewallRepositoryPort, FirewallRepository(session))
        service = FirewallService(repository)
        if await service.is_ip_allowed(client_ip):
            return None
    return JSONResponse(
        status_code=403,
        content=openai_error("ip_forbidden", "Access denied for client IP", error_type="access_error"),
    )


async def _enforce_request_limits(
    api_key: ApiKeyData | None,
    *,
    request_model: str | None,
    request_service_tier: str | None,
) -> ApiKeyUsageReservationData | None:
    if api_key is None:
        return None

    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        try:
            return await service.enforce_limits_for_request(
                api_key.id,
                request_model=request_model,
                request_service_tier=request_service_tier,
            )
        except ApiKeyRateLimitExceededError as exc:
            message = f"{exc}. Usage resets at {exc.reset_at.isoformat()}Z."
            raise ProxyRateLimitError(message) from exc
        except ApiKeyInvalidError as exc:
            raise ProxyAuthError(str(exc)) from exc


async def _release_reservation(reservation: ApiKeyUsageReservationData | None) -> None:
    if reservation is None:
        return
    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        await service.release_usage_reservation(reservation.reservation_id)


async def _finalize_image_reservation(
    reservation: ApiKeyUsageReservationData | None,
    *,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_input_tokens: int | None = None,
) -> None:
    if reservation is None:
        return
    try:
        if not input_tokens and not output_tokens:
            await _release_reservation(reservation)
            return
        async with get_background_session() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            await service.finalize_usage_reservation(
                reservation.reservation_id,
                model=model,
                input_tokens=int(input_tokens or 0),
                output_tokens=int(output_tokens or 0),
                cached_input_tokens=int(cached_input_tokens or 0),
                service_tier=None,
            )
    except Exception:
        logger.warning(
            "failed to finalize image reservation reservation_id=%s model=%s",
            reservation.reservation_id,
            model,
            exc_info=True,
        )


def _client_payload_error_envelope(exc: ClientPayloadError) -> OpenAIErrorEnvelope:
    code = exc.code or "invalid_request_error"
    error_type = exc.error_type or "invalid_request_error"
    envelope = openai_error(code, str(exc), error_type=error_type)
    if exc.param:
        envelope["error"]["param"] = exc.param
    return envelope


def _effective_model_for_api_key(api_key: ApiKeyData | None, requested_model: str) -> str:
    if api_key is None or api_key.enforced_model is None:
        return requested_model
    return api_key.enforced_model


def _compact_request_service_tier(payload: ResponsesCompactRequest) -> str | None:
    value = payload.service_tier
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


async def _collect_responses_payload(
    stream: AsyncIterator[str],
    *,
    allow_remote_compaction_v2: bool = False,
) -> OpenAIResponseResult:
    output_items: dict[int, dict[str, JsonValue]] = {}
    terminal_result: OpenAIResponseResult | None = None
    contract_violation_kind: str | None = None
    async for line in stream:
        payload = _parse_sse_payload(line)
        if not payload:
            if _looks_like_sse_data_block(line):
                contract_violation_kind = contract_violation_kind or "invalid_json"
            continue
        event_type = payload.get("type")
        _collect_output_item_event(payload, output_items)
        if terminal_result is not None:
            continue
        if event_type == "error":
            terminal_result = _parse_event_error_envelope(payload)
            continue
        if event_type == "response.failed":
            response = payload.get("response")
            if isinstance(response, dict):
                error_value = response.get("error")
                if isinstance(error_value, dict):
                    try:
                        terminal_result = OpenAIErrorEnvelopeModel.model_validate({"error": error_value})
                        continue
                    except ValidationError:
                        terminal_result = _default_error_envelope()
                        continue
                parsed = parse_response_payload(response)
                if parsed is not None and parsed.error is not None:
                    terminal_result = _error_envelope_from_response(parsed.error)
                    continue
            terminal_result = _default_error_envelope()
            continue
        if event_type in ("response.completed", "response.incomplete"):
            response = payload.get("response")
            if is_json_mapping(response):
                normalized_response, violation_kind = _normalize_public_response_mapping(
                    response,
                    output_items,
                    allow_remote_compaction_v2=allow_remote_compaction_v2,
                )
                if violation_kind is not None:
                    contract_violation_kind = contract_violation_kind or violation_kind
                if normalized_response is not None:
                    parsed = parse_response_payload(normalized_response)
                else:
                    parsed = None
                if parsed is not None:
                    terminal_result = parsed
                    continue
            error_kind = contract_violation_kind or "invalid_json"
            terminal_result = _public_contract_error_envelope(
                error_kind,
                _public_contract_error_message(error_kind),
            )

    if terminal_result is not None:
        return terminal_result
    error_kind = contract_violation_kind or "upstream_stream_truncated"
    return _public_contract_error_envelope(
        error_kind,
        _public_contract_error_message(error_kind),
    )


def _collect_output_item_event(
    payload: dict[str, JsonValue],
    output_items: dict[int, dict[str, JsonValue]],
) -> None:
    event_type = payload.get("type")
    if event_type not in ("response.output_item.added", "response.output_item.done"):
        return
    output_index = payload.get("output_index")
    item = payload.get("item")
    if not isinstance(output_index, int) or not isinstance(item, dict):
        return
    output_items[output_index] = dict(item)


def _merge_collected_output_items(
    response: Mapping[str, JsonValue],
    output_items: dict[int, dict[str, JsonValue]],
    *,
    prefer_collected_output_items: bool = False,
) -> dict[str, JsonValue]:
    merged = dict(response)
    if not output_items:
        return merged

    existing_output = response.get("output")
    if isinstance(existing_output, list) and existing_output:
        if not prefer_collected_output_items:
            return merged
        output = list(existing_output)
        for output_index, item in sorted(output_items.items()):
            if output_index < 0:
                continue
            if output_index < len(output):
                output[output_index] = item
            else:
                output.append(item)
        merged["output"] = output
        return merged

    merged["output"] = [item for _, item in sorted(output_items.items())]
    return merged


async def _normalize_public_responses_stream(
    stream: AsyncIterator[str],
    *,
    allow_remote_compaction_v2: bool = False,
    enforce_openai_sdk_contract: bool = True,
) -> AsyncIterator[str]:
    terminal_seen = False
    done_seen = False
    contract_violation_kind: str | None = None
    output_items: dict[int, dict[str, JsonValue]] = {}
    try:
        async for event_block in stream:
            if event_block.strip() == "data: [DONE]":
                done_seen = True
                if terminal_seen:
                    yield event_block
                continue
            payload = _parse_sse_payload(event_block)
            if payload is None:
                if not _looks_like_sse_data_block(event_block):
                    yield event_block
                    continue
                if _looks_like_sse_data_block(event_block):
                    contract_violation_kind = contract_violation_kind or "invalid_json"
                continue
            event_type = payload.get("type")
            if not enforce_openai_sdk_contract:
                if isinstance(event_type, str) and event_type in {
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                    "error",
                }:
                    terminal_seen = True
                yield event_block
                continue
            if allow_remote_compaction_v2:
                _collect_output_item_event(payload, output_items)
            normalized_payload, violation_kind = _normalize_public_stream_payload(
                payload,
                output_items=output_items,
                allow_remote_compaction_v2=allow_remote_compaction_v2,
            )
            if violation_kind is not None:
                contract_violation_kind = contract_violation_kind or violation_kind
            if normalized_payload is None:
                continue
            event_type = normalized_payload.get("type")
            if isinstance(event_type, str) and event_type in {
                "response.completed",
                "response.incomplete",
                "response.failed",
                "error",
            }:
                terminal_seen = True
            yield format_sse_event(normalized_payload)
        if terminal_seen:
            if not done_seen and not enforce_openai_sdk_contract:
                yield "data: [DONE]\n\n"
            return
        error_kind = contract_violation_kind or "upstream_stream_truncated"
        yield format_sse_event(
            response_failed_event(
                error_kind,
                _public_contract_error_message(error_kind),
            )
        )
    finally:
        await _close_async_iterator(stream)


def _normalize_public_stream_payload(
    payload: dict[str, JsonValue],
    output_items: dict[int, dict[str, JsonValue]] | None = None,
    *,
    allow_remote_compaction_v2: bool = False,
) -> tuple[dict[str, JsonValue] | None, str | None]:
    event_type = payload.get("type")
    if event_type in ("response.completed", "response.incomplete"):
        response = payload.get("response")
        if not is_json_mapping(response):
            return (
                cast(
                    dict[str, JsonValue],
                    response_failed_event(
                        "invalid_json",
                        _public_contract_error_message("invalid_json"),
                    ),
                ),
                "invalid_json",
            )
        normalized_response, violation_kind = _normalize_public_response_mapping(
            response,
            output_items,
            allow_remote_compaction_v2=allow_remote_compaction_v2,
        )
        if normalized_response is None:
            error_kind = violation_kind or "invalid_output_item"
            return (
                cast(
                    dict[str, JsonValue],
                    response_failed_event(
                        error_kind,
                        _public_contract_error_message(error_kind),
                    ),
                ),
                error_kind,
            )
        normalized_payload = dict(payload)
        normalized_payload["response"] = normalized_response
        return normalized_payload, violation_kind
    if event_type in ("response.output_item.added", "response.output_item.done"):
        item = payload.get("item")
        if not is_json_mapping(item):
            return None, "invalid_output_item"
        normalized_item = _normalize_public_output_item(
            item,
            allow_remote_compaction_v2=allow_remote_compaction_v2,
        )
        if normalized_item is None:
            return None, "invalid_output_item"
        normalized_payload = dict(payload)
        normalized_payload["item"] = normalized_item
        return normalized_payload, None
    return payload, None


def _normalize_public_response_mapping(
    response: Mapping[str, JsonValue],
    output_items: dict[int, dict[str, JsonValue]] | None = None,
    *,
    allow_remote_compaction_v2: bool = False,
) -> tuple[dict[str, JsonValue] | None, str | None]:
    merged = _merge_collected_output_items(
        response,
        output_items or {},
        prefer_collected_output_items=allow_remote_compaction_v2,
    )
    output = merged.get("output")
    if not isinstance(output, list):
        return merged, None
    normalized_output: list[JsonValue] = []
    dropped_items = 0
    for item in output:
        if not is_json_mapping(item):
            dropped_items += 1
            continue
        normalized_item = _normalize_public_output_item(
            item,
            allow_remote_compaction_v2=allow_remote_compaction_v2,
        )
        if normalized_item is None:
            dropped_items += 1
            continue
        normalized_output.append(normalized_item)
    if output and not normalized_output:
        _record_public_contract_violation("invalid_output_item")
        return None, "invalid_output_item"
    normalized = dict(merged)
    normalized["output"] = normalized_output
    if dropped_items:
        _record_public_contract_violation("invalid_output_item")
        return normalized, "invalid_output_item"
    return normalized, None


def _normalize_public_output_item(
    item: Mapping[str, JsonValue],
    *,
    allow_remote_compaction_v2: bool = False,
) -> dict[str, JsonValue] | None:
    item_type = item.get("type")
    if allow_remote_compaction_v2 and item_type == "compaction_summary":
        return _normalize_remote_compaction_summary_output_item(item)
    if isinstance(item_type, str) and _is_public_passthrough_output_item_type(
        item_type,
        allow_remote_compaction_v2=allow_remote_compaction_v2,
    ):
        return dict(item)
    text_value = _extract_public_output_item_text(item)
    if text_value is None:
        return None
    normalized: dict[str, JsonValue] = {
        "type": "message",
        "role": "assistant",
        "status": item.get("status") if isinstance(item.get("status"), str) else "completed",
        "content": [{"type": "output_text", "text": text_value}],
    }
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id:
        normalized["id"] = item_id
    return normalized


def _normalize_remote_compaction_summary_output_item(
    item: Mapping[str, JsonValue],
) -> dict[str, JsonValue] | None:
    encrypted_content = item.get("encrypted_content")
    if not isinstance(encrypted_content, str) or not encrypted_content:
        return None
    normalized: dict[str, JsonValue] = {
        "type": "compaction",
        "encrypted_content": encrypted_content,
    }
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id:
        normalized["id"] = item_id
    return normalized


def _is_public_passthrough_output_item_type(
    item_type: str,
    *,
    allow_remote_compaction_v2: bool = False,
) -> bool:
    if allow_remote_compaction_v2 and item_type in _REMOTE_COMPACTION_V2_OUTPUT_ITEM_TYPES:
        return True
    if item_type in _PUBLIC_RESPONSE_OUTPUT_ITEM_TYPES:
        return True
    return item_type.endswith("_call") or item_type.endswith("_call_output")


def _allows_remote_compaction_v2_output(headers: Mapping[str, str]) -> bool:
    value = _header_value_case_insensitive(headers, "x-codex-beta-features")
    if value is None:
        return False
    features = {feature.strip().lower() for feature in value.split(",")}
    return "remote_compaction_v2" in features


def _header_value_case_insensitive(headers: Mapping[str, str], name: str) -> str | None:
    expected = name.lower()
    for key, value in headers.items():
        if key.lower() == expected:
            return value
    return None


def _extract_public_output_item_text(item: Mapping[str, JsonValue]) -> str | None:
    direct_text = item.get("text")
    if isinstance(direct_text, str) and direct_text:
        return direct_text
    content = item.get("content")
    if is_json_mapping(content):
        content_parts: list[Mapping[str, JsonValue]] = [content]
    elif isinstance(content, list):
        content_parts = [part for part in content if is_json_mapping(part)]
    else:
        content_parts = []
    parts: list[str] = []
    for part in content_parts:
        part_type = part.get("type")
        if isinstance(part_type, str) and part_type in _PUBLIC_RESPONSE_TEXT_PART_TYPES:
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
                continue
        text = part.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    if parts:
        return "".join(parts)
    summary = item.get("summary")
    if isinstance(summary, str) and summary:
        return summary
    return None


def _looks_like_sse_data_block(event_block: str) -> bool:
    return "data:" in event_block


def _public_contract_error_message(kind: str) -> str:
    if kind == "invalid_json":
        return "Responses stream produced an invalid JSON payload"
    if kind == "invalid_output_item":
        return "Responses stream produced unsupported output items"
    if kind == "upstream_stream_truncated":
        return "Responses stream ended before a terminal event"
    return "Responses stream violated the public contract"


def _public_contract_error_envelope(kind: str, message: str) -> OpenAIErrorEnvelopeModel:
    _record_public_contract_violation(kind)
    return OpenAIErrorEnvelopeModel(
        error=OpenAIError(
            message=message,
            type="server_error",
            code=kind,
        )
    )


def _record_public_contract_violation(kind: str) -> None:
    logger.warning("bridge_public_contract_violation kind=%s", kind)
    if PROMETHEUS_AVAILABLE and bridge_public_contract_error_total is not None:
        bridge_public_contract_error_total.labels(kind=kind).inc()


def _parse_event_error_envelope(payload: dict[str, JsonValue]) -> OpenAIErrorEnvelopeModel:
    error_value = payload.get("error")
    if isinstance(error_value, dict):
        try:
            return OpenAIErrorEnvelopeModel.model_validate({"error": error_value})
        except ValidationError:
            return _default_error_envelope()
    return _default_error_envelope()


def _default_error_envelope() -> OpenAIErrorEnvelopeModel:
    return OpenAIErrorEnvelopeModel(
        error=OpenAIError(
            message="Upstream error",
            type="server_error",
            code="upstream_error",
        )
    )


def _parse_error_envelope(payload: JsonValue | OpenAIErrorEnvelope) -> OpenAIErrorEnvelopeModel:
    if not isinstance(payload, dict):
        return _default_error_envelope()
    try:
        return OpenAIErrorEnvelopeModel.model_validate(payload)
    except ValidationError:
        return _default_error_envelope()


def _openai_invalid_transcription_model_error(model: str) -> OpenAIErrorEnvelope:
    error = openai_error(
        "invalid_request_error",
        f"Unsupported transcription model '{model}'. Only '{_TRANSCRIPTION_MODEL}' is supported.",
        error_type="invalid_request_error",
    )
    error["error"]["param"] = "model"
    return error


def _error_envelope_from_response(error_value: OpenAIError | None) -> OpenAIErrorEnvelopeModel:
    if error_value is None:
        return _default_error_envelope()
    return OpenAIErrorEnvelopeModel(error=error_value)


def _status_for_error(error_value: OpenAIError | None) -> int:
    if error_value and error_value.code == "previous_response_not_found":
        return 400
    if error_value and error_value.code in _UNAVAILABLE_SELECTION_ERROR_CODES:
        return 503
    return 502


def _status_for_image_error_envelope(envelope: object) -> int:
    if not is_json_mapping(envelope):
        return 502
    error = envelope.get("error")
    if not is_json_mapping(error):
        return 502
    error_type = error.get("type")
    code = error.get("code")
    if error_type == "invalid_request_error":
        return 404 if code == "not_found_error" else 400
    if error_type == "permission_error":
        return 403
    if error_type == "rate_limit_error":
        return 429
    return 502
