from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

import anyio
from fastapi import WebSocket
from pydantic import ValidationError

from app.core.balancer import RoutingStrategy
from app.core.clients.proxy import ProxyResponseError, stamp_response_create_text_installation_id
from app.core.clients.proxy_websocket import UpstreamResponsesWebSocket, filter_inbound_websocket_headers
from app.core.config.settings import Settings
from app.core.errors import openai_error
from app.core.exceptions import AppError
from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.requests import ResponsesRequest
from app.core.types import JsonValue
from app.db.models import Account, AccountStatus, DashboardSettings, StickySessionKind
from app.modules.api_keys.service import ApiKeyData, ApiKeyUsageReservationData
from app.modules.codex_sessions.routing_policy import account_satisfies_established_routing_class
from app.modules.proxy._service.affinity import (
    _headers_with_turn_state,
    _owner_lookup_session_id_from_headers,
    _prompt_cache_key_from_request_model,
    _response_create_client_metadata,
    _response_create_payload_client_metadata,
    _sticky_key_from_turn_state_header,
    _upstream_turn_state_from_socket,
)
from app.modules.proxy._service.affinity import (
    _sticky_key_for_responses_request as _sticky_key_for_responses_request_impl,
)
from app.modules.proxy._service.budget import (
    _ensure_request_budget_remaining,
    _raise_proxy_budget_exhausted,
    _set_request_budget,
)
from app.modules.proxy._service.observability import (
    _maybe_log_proxy_request_shape as _maybe_log_proxy_request_shape_impl,
)
from app.modules.proxy._service.service_tier import (
    _http_bridge_text_with_account_service_tier,
    _normalize_service_tier_value,
)
from app.modules.proxy._service.session_routing import _CodexSessionRoute
from app.modules.proxy._service.support import (
    _REQUEST_TRANSPORT_WEBSOCKET,
    _AffinityPolicy,
    _await_cancelled_task,
    _await_operation_before_hard_timeout,
    _DownstreamWebSocketActivity,
    _PreparedWebSocketRequest,
    _release_websocket_response_create_gate,
    _routing_strategy,
    _schedule_tracked_background_task,
    _WebSocketRequestState,
    _WebSocketUpstreamControl,
)
from app.modules.proxy._service.upstream_account import (
    _account_codex_installation_id,
    _account_supports_required_upstream_wire_api,
    _api_key_allows_account,
)
from app.modules.proxy._service.websocket.events import (
    _app_error_to_websocket_event,
    _is_websocket_response_create,
    _parse_websocket_payload,
    _serialize_websocket_error_event,
    _wrapped_websocket_error_event,
)
from app.modules.proxy.helpers import _normalize_error_code, _parse_openai_error
from app.modules.proxy.request_policy import (
    apply_api_key_enforcement,
    normalize_responses_request_payload,
    openai_invalid_payload_error,
    openai_validation_error,
    validate_model_access,
)

logger = logging.getLogger("app.modules.proxy.service")

_DOWNSTREAM_WEBSOCKET_IDLE_CLOSE_REASON = "Idle downstream websocket timeout"
_DOWNSTREAM_WEBSOCKET_RECEIVE_POLL_SECONDS = 1.0


async def _send_upstream_websocket_before_deadline(
    operation: Callable[[], Awaitable[None]],
    *,
    request_state: _WebSocketRequestState,
    default_budget_seconds: float,
    cleanup_tasks: set[asyncio.Task[None]],
) -> None:
    remaining = _ensure_request_budget_remaining(request_state, default_budget_seconds)
    request_state.websocket_send_completed_at = None
    request_state.websocket_send_started_at = time.monotonic()
    try:
        await _await_operation_before_hard_timeout(
            operation(),
            timeout_seconds=remaining,
            tasks=cleanup_tasks,
            label=f"direct WebSocket send request_id={request_state.request_id}",
        )
    except TimeoutError:
        _raise_proxy_budget_exhausted()
    request_state.websocket_send_completed_at = time.monotonic()


def _schedule_late_direct_websocket_reader_cleanup(
    *,
    cleanup_tasks: set[asyncio.Task[None]],
    reader: asyncio.Task[None],
    upstream: UpstreamResponsesWebSocket | None,
    reason: str,
) -> None:
    async def finish() -> None:
        caller_cancellation: asyncio.CancelledError | None = None
        try:
            await asyncio.shield(reader)
        except asyncio.CancelledError as cancellation:
            if not reader.done():
                caller_cancellation = cancellation
                with anyio.CancelScope(shield=True):
                    while not reader.done():
                        try:
                            await asyncio.shield(reader)
                        except asyncio.CancelledError:
                            if reader.done():
                                break
        except Exception:
            logger.debug("Late direct WebSocket reader failed before socket close", exc_info=True)
        if upstream is not None:
            try:
                await upstream.close()
            except Exception:
                logger.debug("Failed to close upstream WebSocket after late reader shutdown", exc_info=True)
        if caller_cancellation is not None:
            raise caller_cancellation

    _schedule_tracked_background_task(
        cleanup_tasks,
        finish(),
        name=f"direct-websocket-late-reader-{time.monotonic_ns()}",
        label=f"late direct WebSocket reader cleanup reason={reason}",
    )


def _schedule_direct_websocket_close(
    *,
    cleanup_tasks: set[asyncio.Task[None]],
    upstream: UpstreamResponsesWebSocket,
    reason: str,
) -> None:
    async def close() -> None:
        try:
            await upstream.close()
        except Exception:
            logger.debug("Failed to close direct upstream WebSocket reason=%s", reason, exc_info=True)

    _schedule_tracked_background_task(
        cleanup_tasks,
        close(),
        name=f"direct-websocket-close-{time.monotonic_ns()}",
        label=f"direct WebSocket close reason={reason}",
    )


def _websocket_affinity_can_reuse_account(
    existing: _AffinityPolicy,
    incoming: _AffinityPolicy,
    account: Account,
) -> bool:
    if incoming.session_policy_id is None:
        return True
    if existing.session_policy_id != incoming.session_policy_id or existing.tenant_id != incoming.tenant_id:
        return False
    if incoming.session_routing_class in {"kyc", "non_kyc"}:
        return account_satisfies_established_routing_class(
            incoming.session_routing_class,
            account_kyc_enabled=account.kyc_enabled,
        )
    if incoming.turn_risk_verdict in {"risky", "indeterminate"}:
        return account.kyc_enabled
    return True


class _WebSocketOrchestrationService(Protocol):
    _proxy_cleanup_tasks: set[asyncio.Task[None]]

    async def _resolve_codex_session_route(
        self,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        api_key: ApiKeyData | None,
        request_deadline_at: float,
        classify_new_user_turn: bool,
        client_metadata: Mapping[str, JsonValue] | None = None,
        websocket_turn_identity: bool = False,
    ) -> _CodexSessionRoute | None: ...

    async def _begin_codex_session_inference(
        self,
        route: _CodexSessionRoute | None,
    ) -> _CodexSessionRoute | None: ...

    async def _load_current_codex_session_account(self, account_id: str) -> Account: ...

    @staticmethod
    def _proxy_runtime_settings() -> Settings: ...

    @staticmethod
    async def _proxy_dashboard_settings() -> DashboardSettings: ...

    async def _release_websocket_reservation(
        self,
        reservation: ApiKeyUsageReservationData | None,
    ) -> None: ...

    def _schedule_websocket_reservation_release(
        self,
        reservation: ApiKeyUsageReservationData | None,
        *,
        reason: str,
    ) -> None: ...

    def _schedule_websocket_terminal_cleanup(
        self,
        *,
        account_id: str | None,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
        error_code: str,
        error_message: str,
    ) -> None: ...

    async def _emit_websocket_terminal_error(
        self,
        websocket: WebSocket,
        *,
        client_send_lock: anyio.Lock,
        request_state: _WebSocketRequestState,
        error_code: str,
        error_message: str,
        error_type: str = "server_error",
        error_param: str | None = None,
        downstream_activity: _DownstreamWebSocketActivity | None = None,
    ) -> None: ...

    async def _downstream_websocket_is_idle(
        self,
        pending_requests: deque[_WebSocketRequestState],
        *,
        pending_lock: anyio.Lock,
        downstream_activity: _DownstreamWebSocketActivity,
        idle_timeout_seconds: float,
    ) -> bool: ...

    async def _prepare_websocket_response_create_request(
        self,
        payload: dict[str, JsonValue],
        *,
        headers: Mapping[str, str],
        codex_session_affinity: bool,
        openai_cache_affinity: bool,
        sticky_threads_enabled: bool,
        openai_cache_affinity_max_age_seconds: int,
        api_key: ApiKeyData | None,
    ) -> _PreparedWebSocketRequest: ...

    async def _resolve_websocket_previous_response_owner(
        self,
        *,
        previous_response_id: str | None,
        api_key: ApiKeyData | None,
        session_id: str | None = None,
        surface: str,
        strict_session_scope: bool = False,
    ) -> str | None: ...

    async def _write_websocket_connect_failure(
        self,
        *,
        account_id: str | None,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
        error_code: str,
        error_message: str,
    ) -> None: ...

    async def _acquire_request_state_response_create_admission(
        self,
        request_state: _WebSocketRequestState,
        *,
        response_create_gate: asyncio.Semaphore | None,
        compact: bool = False,
    ) -> None: ...

    async def _connect_proxy_websocket(
        self,
        headers: dict[str, str],
        *,
        sticky_key: str | None,
        sticky_kind: StickySessionKind | None,
        prefer_earlier_reset: bool,
        routing_strategy: RoutingStrategy,
        model: str | None,
        request_state: _WebSocketRequestState,
        api_key: ApiKeyData | None,
        client_send_lock: anyio.Lock,
        websocket: WebSocket,
        reallocate_sticky: bool = False,
        sticky_max_age_seconds: int | None = None,
    ) -> tuple[Account | None, UpstreamResponsesWebSocket | None]: ...

    async def _relay_upstream_websocket_messages(
        self,
        websocket: WebSocket,
        upstream: UpstreamResponsesWebSocket,
        *,
        account: Account,
        account_id_value: str,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        client_send_lock: anyio.Lock,
        api_key: ApiKeyData | None,
        upstream_control: _WebSocketUpstreamControl,
        response_create_gate: asyncio.Semaphore | None,
        proxy_request_budget_seconds: float,
        stream_idle_timeout_seconds: float,
        downstream_activity: _DownstreamWebSocketActivity,
        pending_changed: asyncio.Event | None = None,
    ) -> None: ...

    async def _fail_pending_websocket_requests(
        self,
        *,
        account_id_value: str | None,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        error_code: str,
        error_message: str,
        api_key: ApiKeyData | None,
        websocket: WebSocket | None = None,
        client_send_lock: anyio.Lock | None = None,
        response_create_gate: asyncio.Semaphore | None = None,
        downstream_activity: _DownstreamWebSocketActivity | None = None,
    ) -> None: ...

    async def _transfer_pending_websocket_request_accounting(
        self,
        pending_requests: deque[_WebSocketRequestState],
        *,
        pending_lock: anyio.Lock,
        upstream_control: _WebSocketUpstreamControl,
    ) -> deque[_WebSocketRequestState] | None: ...

    async def _refresh_websocket_api_key_policy(self, api_key: ApiKeyData | None) -> ApiKeyData | None: ...

    async def _reserve_websocket_api_key_usage(
        self,
        api_key: ApiKeyData | None,
        *,
        request_model: str | None,
        request_service_tier: str | None,
    ) -> ApiKeyUsageReservationData | None: ...

    def _prepare_response_bridge_request_state(
        self,
        payload: ResponsesRequest,
        *,
        api_key: ApiKeyData | None,
        api_key_reservation: ApiKeyUsageReservationData | None,
        include_type_field: bool,
        attach_event_queue: bool,
        transport: str,
        client_metadata: Mapping[str, JsonValue] | None,
        session_id: str | None = None,
        request_id: str | None = None,
        request_log_id: str | None = None,
    ) -> tuple[_WebSocketRequestState, str]: ...


class _WebSocketOrchestrationMixin:
    async def proxy_responses_websocket(
        self: _WebSocketOrchestrationService,
        websocket: WebSocket,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        openai_cache_affinity: bool,
        api_key: ApiKeyData | None,
    ) -> None:
        filtered_headers = filter_inbound_websocket_headers(dict(headers))
        runtime_settings = self._proxy_runtime_settings()
        settings = await self._proxy_dashboard_settings()
        prefer_earlier_reset = settings.prefer_earlier_reset_accounts
        sticky_threads_enabled = settings.sticky_threads_enabled
        openai_cache_affinity_max_age_seconds = settings.openai_cache_affinity_max_age_seconds
        routing_strategy = _routing_strategy(settings)
        pending_requests: deque[_WebSocketRequestState] = deque()
        pending_lock = anyio.Lock()
        pending_changed = asyncio.Event()
        client_send_lock = anyio.Lock()
        response_create_gate = asyncio.Semaphore(1)
        upstream: UpstreamResponsesWebSocket | None = None
        upstream_reader: asyncio.Task[None] | None = None
        upstream_control: _WebSocketUpstreamControl | None = None
        account: Account | None = None
        upstream_affinity = _AffinityPolicy()
        upstream_turn_state: str | None = _sticky_key_from_turn_state_header(headers)
        downstream_activity = _DownstreamWebSocketActivity()
        replay_request_state: _WebSocketRequestState | None = None

        try:
            while True:
                if upstream_reader is not None and upstream_reader.done():
                    try:
                        await upstream_reader
                    except asyncio.CancelledError:
                        pass
                    if replay_request_state is None and upstream_control is not None:
                        replay_request_state = upstream_control.replay_request_state
                    detached_receive_owned = bool(
                        upstream_control is not None
                        and (upstream_control.detached_receive_pending or upstream_control.upstream_close_owned)
                    )
                    upstream_reader = None
                    upstream_control = None
                    if detached_receive_owned:
                        upstream = None
                    elif upstream is not None:
                        _schedule_direct_websocket_close(
                            cleanup_tasks=self._proxy_cleanup_tasks,
                            upstream=upstream,
                            reason="reader-complete",
                        )
                    upstream = None
                    account = None

                text_data: str | None = None
                bytes_data: bytes | None = None
                request_state: _WebSocketRequestState | None = None
                request_state_registered = False
                request_affinity = _AffinityPolicy()
                payload: dict[str, JsonValue] | None = None

                if replay_request_state is not None:
                    request_state = replay_request_state
                    replay_request_state = None
                    if request_state.request_deadline_at is None:
                        _set_request_budget(
                            request_state,
                            runtime_settings.proxy_request_budget_seconds,
                        )
                    request_affinity = request_state.affinity_policy
                    text_data = request_state.request_text
                    if text_data is None:
                        self._schedule_websocket_terminal_cleanup(
                            account_id=account.id if account else None,
                            api_key=request_state.api_key,
                            request_state=request_state,
                            error_code="stream_incomplete",
                            error_message="Upstream websocket closed before response.completed",
                        )
                        await self._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code="stream_incomplete",
                            error_message="Upstream websocket closed before response.completed",
                            error_type="server_error",
                            downstream_activity=downstream_activity,
                        )
                        _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    payload = _parse_websocket_payload(text_data)
                    if payload is None:
                        self._schedule_websocket_terminal_cleanup(
                            account_id=account.id if account else None,
                            api_key=request_state.api_key,
                            request_state=request_state,
                            error_code="upstream_error",
                            error_message="Invalid replay request payload",
                        )
                        await self._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code="upstream_error",
                            error_message="Invalid replay request payload",
                            error_type="server_error",
                            downstream_activity=downstream_activity,
                        )
                        _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    async with pending_lock:
                        request_state.websocket_send_completed_at = None
                        request_state.websocket_send_started_at = time.monotonic()
                        pending_requests.append(request_state)
                        pending_changed.set()
                    request_state_registered = True
                else:
                    downstream_idle_timeout_seconds = runtime_settings.proxy_downstream_websocket_idle_timeout_seconds
                    try:
                        message = await asyncio.wait_for(
                            websocket.receive(),
                            timeout=min(downstream_idle_timeout_seconds, _DOWNSTREAM_WEBSOCKET_RECEIVE_POLL_SECONDS),
                        )
                    except asyncio.TimeoutError:
                        if not await self._downstream_websocket_is_idle(
                            pending_requests,
                            pending_lock=pending_lock,
                            downstream_activity=downstream_activity,
                            idle_timeout_seconds=downstream_idle_timeout_seconds,
                        ):
                            continue
                        idle_close = False
                        async with client_send_lock:
                            if await self._downstream_websocket_is_idle(
                                pending_requests,
                                pending_lock=pending_lock,
                                downstream_activity=downstream_activity,
                                idle_timeout_seconds=downstream_idle_timeout_seconds,
                            ):
                                try:
                                    message = await asyncio.wait_for(websocket.receive(), timeout=0.05)
                                except asyncio.TimeoutError:
                                    try:
                                        await websocket.close(code=1001, reason=_DOWNSTREAM_WEBSOCKET_IDLE_CLOSE_REASON)
                                    except Exception:
                                        logger.debug("Failed to close idle downstream websocket", exc_info=True)
                                    idle_close = True
                        if idle_close:
                            break
                    downstream_activity.mark()
                    message_type = message["type"]

                    if message_type == "websocket.disconnect":
                        break
                    if message_type != "websocket.receive":
                        continue

                    text_data = message.get("text")
                    bytes_data = message.get("bytes")

                    if text_data is not None:
                        payload = _parse_websocket_payload(text_data)
                        if payload is not None and _is_websocket_response_create(payload):
                            try:
                                prepared_request = await self._prepare_websocket_response_create_request(
                                    payload,
                                    headers=headers,
                                    codex_session_affinity=codex_session_affinity,
                                    openai_cache_affinity=openai_cache_affinity,
                                    sticky_threads_enabled=sticky_threads_enabled,
                                    openai_cache_affinity_max_age_seconds=openai_cache_affinity_max_age_seconds,
                                    api_key=api_key,
                                )
                                request_state = prepared_request.request_state
                                request_affinity = prepared_request.affinity_policy
                                text_data = prepared_request.text_data
                            except ProxyResponseError as exc:
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(
                                            _wrapped_websocket_error_event(exc.status_code, exc.payload)
                                        )
                                    )
                                continue
                            except AppError as exc:
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(_app_error_to_websocket_event(exc))
                                    )
                                continue
                            except ClientPayloadError as exc:
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(
                                            _wrapped_websocket_error_event(400, openai_invalid_payload_error(exc.param))
                                        )
                                    )
                                continue
                            except ValidationError as exc:
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(
                                            _wrapped_websocket_error_event(400, openai_validation_error(exc))
                                        )
                                    )
                                continue

                if upstream_reader is not None and upstream_reader.done():
                    try:
                        await upstream_reader
                    except asyncio.CancelledError:
                        pass
                    if replay_request_state is None and upstream_control is not None:
                        replay_request_state = upstream_control.replay_request_state
                    detached_receive_owned = bool(
                        upstream_control is not None
                        and (upstream_control.detached_receive_pending or upstream_control.upstream_close_owned)
                    )
                    upstream_reader = None
                    upstream_control = None
                    if detached_receive_owned:
                        upstream = None
                    elif upstream is not None:
                        _schedule_direct_websocket_close(
                            cleanup_tasks=self._proxy_cleanup_tasks,
                            upstream=upstream,
                            reason="reader-complete-after-downstream-receive",
                        )
                    upstream = None
                    account = None

                if (
                    request_state is not None
                    and upstream_control is not None
                    and upstream_control.reconnect_requested
                    and upstream_reader is not None
                ):
                    await upstream_reader
                    if replay_request_state is None:
                        replay_request_state = upstream_control.replay_request_state
                    detached_receive_owned = (
                        upstream_control.detached_receive_pending or upstream_control.upstream_close_owned
                    )
                    upstream_reader = None
                    upstream_control = None
                    if detached_receive_owned:
                        upstream = None
                    elif upstream is not None:
                        _schedule_direct_websocket_close(
                            cleanup_tasks=self._proxy_cleanup_tasks,
                            upstream=upstream,
                            reason="reconnect-reader-complete",
                        )
                    upstream = None
                    account = None

                if (
                    request_state is not None
                    and request_state.previous_response_id is not None
                    and request_state.preferred_account_id is None
                ):
                    try:
                        owner_lookup_remaining = _ensure_request_budget_remaining(
                            request_state,
                            runtime_settings.proxy_request_budget_seconds,
                        )
                        try:
                            request_state.preferred_account_id = await _await_operation_before_hard_timeout(
                                self._resolve_websocket_previous_response_owner(
                                    previous_response_id=request_state.previous_response_id,
                                    api_key=request_state.api_key,
                                    session_id=request_state.session_id,
                                    surface="websocket",
                                    strict_session_scope=(
                                        request_state.affinity_policy.session_policy_id is not None
                                        and request_state.affinity_policy.session_routing_class != "unestablished"
                                    ),
                                ),
                                timeout_seconds=owner_lookup_remaining,
                                tasks=self._proxy_cleanup_tasks,
                                label=f"direct WebSocket owner lookup request_id={request_state.request_id}",
                            )
                        except TimeoutError:
                            _raise_proxy_budget_exhausted()
                    except ProxyResponseError as exc:
                        error = _parse_openai_error(exc.payload)
                        error_code = _normalize_error_code(
                            error.code if error else None,
                            error.type if error else None,
                        )
                        error_message = error.message if error and error.message else "Upstream error"
                        error_type = error.type if error and error.type else "server_error"
                        self._schedule_websocket_terminal_cleanup(
                            account_id=None,
                            api_key=request_state.api_key,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                        )
                        await self._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                            error_type=error_type,
                            downstream_activity=downstream_activity,
                        )
                        request_state = None
                        text_data = None
                        payload = None
                        continue
                    except asyncio.CancelledError:
                        if not request_state_registered:
                            self._schedule_websocket_terminal_cleanup(
                                account_id=account.id if account is not None else None,
                                api_key=request_state.api_key,
                                request_state=request_state,
                                error_code="stream_incomplete",
                                error_message="Previous response owner lookup was cancelled",
                            )
                        raise
                    except Exception:
                        if not request_state_registered:
                            self._schedule_websocket_terminal_cleanup(
                                account_id=account.id if account is not None else None,
                                api_key=request_state.api_key,
                                request_state=request_state,
                                error_code="upstream_unavailable",
                                error_message="Previous response owner lookup failed",
                            )
                        raise

                if (
                    request_state is not None
                    and not request_state_registered
                    and account is not None
                    and not _account_supports_required_upstream_wire_api(
                        account,
                        request_affinity.required_upstream_wire_api,
                    )
                ):
                    capability_message = (
                        "The active upstream connection does not support GPT-5.6 prompt cache controls; "
                        "open a new connection so the request can be routed to a compatible provider."
                    )
                    self._schedule_websocket_terminal_cleanup(
                        account_id=account.id,
                        api_key=request_state.api_key,
                        request_state=request_state,
                        error_code="upstream_capability_unavailable",
                        error_message=capability_message,
                    )
                    await self._emit_websocket_terminal_error(
                        websocket,
                        client_send_lock=client_send_lock,
                        request_state=request_state,
                        error_code="upstream_capability_unavailable",
                        error_message=capability_message,
                        error_type="server_error",
                        downstream_activity=downstream_activity,
                    )
                    request_state = None
                    text_data = None
                    payload = None
                    continue

                if request_state is not None and not request_state_registered:
                    try:
                        admission_request_state = request_state

                        async def release_late_admission(_result: None) -> None:
                            _release_websocket_response_create_gate(
                                admission_request_state,
                                response_create_gate,
                            )

                        admission_remaining = _ensure_request_budget_remaining(
                            request_state,
                            runtime_settings.proxy_request_budget_seconds,
                        )
                        try:
                            await _await_operation_before_hard_timeout(
                                self._acquire_request_state_response_create_admission(
                                    request_state,
                                    response_create_gate=response_create_gate,
                                ),
                                timeout_seconds=admission_remaining,
                                tasks=self._proxy_cleanup_tasks,
                                label=f"direct WebSocket admission request_id={request_state.request_id}",
                                late_result_cleanup=release_late_admission,
                            )
                        except TimeoutError:
                            _raise_proxy_budget_exhausted()
                        resident_policy_refresh_required = (
                            request_affinity.session_policy_id is not None or request_state.api_key is not None
                        )
                        if upstream is not None and account is not None and resident_policy_refresh_required:
                            account = await self._load_current_codex_session_account(account.id)
                        if (
                            upstream is not None
                            and account is not None
                            and (
                                (resident_policy_refresh_required and account.status != AccountStatus.ACTIVE)
                                or not _api_key_allows_account(request_state.api_key, account)
                                or (
                                    request_affinity.session_policy_id is not None
                                    and not _websocket_affinity_can_reuse_account(
                                        upstream_affinity,
                                        request_affinity,
                                        account,
                                    )
                                )
                            )
                        ):
                            if upstream_control is not None:
                                upstream_control.reconnect_requested = True
                            retire_downstream = False
                            if upstream_reader is not None:
                                reader_stopped = await _await_cancelled_task(
                                    upstream_reader,
                                    label="policy-incompatible direct WebSocket reader",
                                )
                                if not reader_stopped:
                                    _schedule_late_direct_websocket_reader_cleanup(
                                        cleanup_tasks=self._proxy_cleanup_tasks,
                                        reader=upstream_reader,
                                        upstream=upstream,
                                        reason="session-policy-change",
                                    )
                                    upstream = None
                                    retire_downstream = True
                                upstream_reader = None
                            if upstream is not None:
                                _schedule_direct_websocket_close(
                                    cleanup_tasks=self._proxy_cleanup_tasks,
                                    upstream=upstream,
                                    reason="session-policy-change",
                                )
                            upstream = None
                            account = None
                            upstream_control = None
                            upstream_turn_state = None
                            upstream_affinity = _AffinityPolicy()
                            if retire_downstream:
                                self._schedule_websocket_terminal_cleanup(
                                    account_id=None,
                                    api_key=request_state.api_key,
                                    request_state=request_state,
                                    error_code="upstream_retirement_pending",
                                    error_message=(
                                        "The previous upstream connection could not be retired safely; "
                                        "open a new WebSocket connection."
                                    ),
                                )
                                await self._emit_websocket_terminal_error(
                                    websocket,
                                    client_send_lock=client_send_lock,
                                    request_state=request_state,
                                    error_code="upstream_retirement_pending",
                                    error_message=(
                                        "The previous upstream connection could not be retired safely; "
                                        "open a new WebSocket connection."
                                    ),
                                    error_type="server_error",
                                    downstream_activity=downstream_activity,
                                )
                                _release_websocket_response_create_gate(
                                    request_state,
                                    response_create_gate,
                                )
                                return
                        async with pending_lock:
                            request_state.websocket_send_completed_at = None
                            request_state.websocket_send_started_at = time.monotonic()
                            pending_requests.append(request_state)
                            pending_changed.set()
                        request_state_registered = True
                    except ProxyResponseError as exc:
                        error = _parse_openai_error(exc.payload)
                        error_code = _normalize_error_code(
                            error.code if error else None,
                            error.type if error else None,
                        )
                        error_message = error.message if error and error.message else "Upstream error"
                        error_type = error.type if error and error.type else "server_error"
                        self._schedule_websocket_terminal_cleanup(
                            account_id=account.id if account else None,
                            api_key=request_state.api_key,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                        )
                        await self._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                            error_type=error_type,
                            downstream_activity=downstream_activity,
                        )
                        _release_websocket_response_create_gate(request_state, response_create_gate)
                        request_state = None
                        text_data = None
                        payload = None
                        continue
                    except asyncio.CancelledError:
                        reservation = request_state.api_key_reservation
                        request_state.api_key_reservation = None
                        self._schedule_websocket_reservation_release(
                            reservation,
                            reason=f"websocket-admission-cancelled-{request_state.request_id}",
                        )
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                        _release_websocket_response_create_gate(request_state, response_create_gate)
                        raise
                    except Exception:
                        reservation = request_state.api_key_reservation
                        request_state.api_key_reservation = None
                        self._schedule_websocket_reservation_release(
                            reservation,
                            reason=f"websocket-admission-failed-{request_state.request_id}",
                        )
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                        _release_websocket_response_create_gate(request_state, response_create_gate)
                        raise

                if upstream is None:
                    if text_data is not None and payload is None:
                        async with client_send_lock:
                            await websocket.send_text(
                                _serialize_websocket_error_event(
                                    _wrapped_websocket_error_event(400, openai_invalid_payload_error())
                                )
                            )
                        continue
                    if request_state is None:
                        async with client_send_lock:
                            await websocket.send_text(
                                _serialize_websocket_error_event(
                                    _wrapped_websocket_error_event(
                                        400,
                                        openai_error(
                                            "invalid_request_error",
                                            "WebSocket connection has no active upstream session",
                                            error_type="invalid_request_error",
                                        ),
                                    )
                                )
                            )
                        continue
                    connect_headers = _headers_with_turn_state(filtered_headers, upstream_turn_state)
                    account, upstream = await self._connect_proxy_websocket(
                        connect_headers,
                        sticky_key=request_affinity.key,
                        sticky_kind=request_affinity.kind,
                        reallocate_sticky=request_affinity.reallocate_sticky,
                        sticky_max_age_seconds=request_affinity.max_age_seconds,
                        prefer_earlier_reset=prefer_earlier_reset,
                        routing_strategy=routing_strategy,
                        model=request_state.model,
                        request_state=request_state,
                        api_key=request_state.api_key,
                        client_send_lock=client_send_lock,
                        websocket=websocket,
                    )
                    if upstream is None or account is None:
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                            _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    upstream_turn_state = _upstream_turn_state_from_socket(upstream) or upstream_turn_state
                    upstream_affinity = request_affinity
                    upstream_control = _WebSocketUpstreamControl()
                    upstream_reader = asyncio.create_task(
                        self._relay_upstream_websocket_messages(
                            websocket,
                            upstream,
                            account=account,
                            account_id_value=account.id,
                            pending_requests=pending_requests,
                            pending_lock=pending_lock,
                            client_send_lock=client_send_lock,
                            api_key=request_state.api_key,
                            upstream_control=upstream_control,
                            response_create_gate=response_create_gate,
                            proxy_request_budget_seconds=runtime_settings.proxy_request_budget_seconds,
                            stream_idle_timeout_seconds=runtime_settings.stream_idle_timeout_seconds,
                            downstream_activity=downstream_activity,
                            pending_changed=pending_changed,
                        )
                    )

                try:
                    active_upstream = upstream
                    if active_upstream is None:
                        raise RuntimeError("Upstream websocket is unavailable")
                    if text_data is not None:
                        if account is not None and request_state is not None:
                            text_data, forwarded_service_tier = _http_bridge_text_with_account_service_tier(
                                text_data,
                                account,
                                api_key=request_state.api_key,
                            )
                            text_data = stamp_response_create_text_installation_id(
                                text_data,
                                _account_codex_installation_id(account),
                            )
                            if forwarded_service_tier is not None:
                                request_state.service_tier = forwarded_service_tier
                                request_state.requested_service_tier = forwarded_service_tier
                        if request_state is None:
                            await active_upstream.send_text(text_data)
                        else:
                            await _send_upstream_websocket_before_deadline(
                                lambda: active_upstream.send_text(text_data),
                                request_state=request_state,
                                default_budget_seconds=runtime_settings.proxy_request_budget_seconds,
                                cleanup_tasks=self._proxy_cleanup_tasks,
                            )
                    elif bytes_data is not None:
                        if request_state is None:
                            await active_upstream.send_bytes(bytes_data)
                        else:
                            await _send_upstream_websocket_before_deadline(
                                lambda: active_upstream.send_bytes(bytes_data),
                                request_state=request_state,
                                default_budget_seconds=runtime_settings.proxy_request_budget_seconds,
                                cleanup_tasks=self._proxy_cleanup_tasks,
                            )
                except Exception:
                    reader_cleanup_owns_late_result = False
                    requests_to_fail = pending_requests
                    requests_to_fail_lock = pending_lock
                    if upstream_control is not None:
                        # This caller owns the public terminal below. Prevent
                        # the cancelled reader's finalizer from closing the
                        # downstream socket before that terminal is delivered.
                        upstream_control.reconnect_requested = True
                    if upstream_reader is not None:
                        reader_stopped = await _await_cancelled_task(
                            upstream_reader,
                            label="proxy websocket upstream reader",
                        )
                        if not reader_stopped:
                            _schedule_late_direct_websocket_reader_cleanup(
                                cleanup_tasks=self._proxy_cleanup_tasks,
                                reader=upstream_reader,
                                upstream=upstream,
                                reason="send-failure",
                            )
                            upstream = None
                            reader_cleanup_owns_late_result = True
                        elif upstream_control is not None and (
                            upstream_control.detached_receive_pending or upstream_control.upstream_close_owned
                        ):
                            upstream = None
                            reader_cleanup_owns_late_result = upstream_control.detached_receive_pending
                        upstream_reader = None
                    if upstream_control is not None and (
                        reader_cleanup_owns_late_result or upstream_control.detached_receive_pending
                    ):
                        transferred_requests = await self._transfer_pending_websocket_request_accounting(
                            pending_requests,
                            pending_lock=pending_lock,
                            upstream_control=upstream_control,
                        )
                        if transferred_requests is not None:
                            requests_to_fail = transferred_requests
                            requests_to_fail_lock = anyio.Lock()
                    await self._fail_pending_websocket_requests(
                        account_id_value=account.id if account else None,
                        pending_requests=requests_to_fail,
                        pending_lock=requests_to_fail_lock,
                        error_code="stream_incomplete",
                        error_message="Upstream websocket closed before response.completed",
                        api_key=request_state.api_key if request_state is not None else api_key,
                        websocket=websocket,
                        client_send_lock=client_send_lock,
                        response_create_gate=response_create_gate,
                        downstream_activity=downstream_activity,
                    )
                    upstream_control = None
                    if upstream is not None:
                        _schedule_direct_websocket_close(
                            cleanup_tasks=self._proxy_cleanup_tasks,
                            upstream=upstream,
                            reason="initial-send-failure",
                        )
                    upstream = None
                    account = None
                    continue
        finally:
            reader_cleanup_owns_late_result = False
            requests_to_fail = pending_requests
            requests_to_fail_lock = pending_lock
            if upstream_control is not None and (
                upstream_control.detached_receive_pending or upstream_control.upstream_close_owned
            ):
                upstream = None
                reader_cleanup_owns_late_result = upstream_control.detached_receive_pending
            if upstream_reader is not None:
                reader_stopped = await _await_cancelled_task(
                    upstream_reader,
                    label="proxy websocket upstream reader",
                )
                if not reader_stopped:
                    _schedule_late_direct_websocket_reader_cleanup(
                        cleanup_tasks=self._proxy_cleanup_tasks,
                        reader=upstream_reader,
                        upstream=upstream,
                        reason="downstream-close",
                    )
                    upstream = None
                    reader_cleanup_owns_late_result = True
                elif upstream_control is not None and (
                    upstream_control.detached_receive_pending or upstream_control.upstream_close_owned
                ):
                    upstream = None
                    reader_cleanup_owns_late_result = upstream_control.detached_receive_pending
            if upstream_control is not None and (
                reader_cleanup_owns_late_result or upstream_control.detached_receive_pending
            ):
                transferred_requests = await self._transfer_pending_websocket_request_accounting(
                    pending_requests,
                    pending_lock=pending_lock,
                    upstream_control=upstream_control,
                )
                if transferred_requests is not None:
                    requests_to_fail = transferred_requests
                    requests_to_fail_lock = anyio.Lock()
            if upstream is not None:
                _schedule_direct_websocket_close(
                    cleanup_tasks=self._proxy_cleanup_tasks,
                    upstream=upstream,
                    reason="downstream-close",
                )
            await self._fail_pending_websocket_requests(
                account_id_value=account.id if account else None,
                pending_requests=requests_to_fail,
                pending_lock=requests_to_fail_lock,
                error_code="stream_incomplete",
                error_message="Upstream websocket closed before response.completed",
                api_key=api_key,
                websocket=websocket,
                client_send_lock=client_send_lock,
                response_create_gate=response_create_gate,
                downstream_activity=downstream_activity,
            )

    async def _prepare_websocket_response_create_request(
        self: _WebSocketOrchestrationService,
        payload: dict[str, JsonValue],
        *,
        headers: Mapping[str, str],
        codex_session_affinity: bool,
        openai_cache_affinity: bool,
        sticky_threads_enabled: bool,
        openai_cache_affinity_max_age_seconds: int,
        api_key: ApiKeyData | None,
    ) -> _PreparedWebSocketRequest:
        request_started_at = time.monotonic()
        request_budget_seconds = float(getattr(self._proxy_runtime_settings(), "proxy_request_budget_seconds", 480.0))
        request_deadline_at = request_started_at + request_budget_seconds
        try:
            refreshed_api_key = await _await_operation_before_hard_timeout(
                self._refresh_websocket_api_key_policy(api_key),
                timeout_seconds=max(0.0, request_deadline_at - time.monotonic()),
                tasks=self._proxy_cleanup_tasks,
                label="direct WebSocket API-key policy refresh",
            )
        except TimeoutError:
            _raise_proxy_budget_exhausted()
        client_metadata = _response_create_client_metadata(payload, headers=headers)
        turn_client_metadata = _response_create_payload_client_metadata(payload)
        responses_payload = normalize_responses_request_payload(payload, openai_compat=openai_cache_affinity)
        apply_api_key_enforcement(responses_payload, refreshed_api_key)
        validate_model_access(refreshed_api_key, responses_payload.model)
        session_route = await self._resolve_codex_session_route(
            responses_payload,
            headers,
            codex_session_affinity=codex_session_affinity,
            api_key=refreshed_api_key,
            request_deadline_at=request_deadline_at,
            classify_new_user_turn=payload.get("generate") is not False,
            client_metadata=turn_client_metadata,
            websocket_turn_identity=True,
        )
        try:
            reservation = await _await_operation_before_hard_timeout(
                self._reserve_websocket_api_key_usage(
                    refreshed_api_key,
                    request_model=responses_payload.model,
                    request_service_tier=_normalize_service_tier_value(
                        dict(responses_payload.to_payload()).get("service_tier")
                    ),
                ),
                timeout_seconds=max(0.0, request_deadline_at - time.monotonic()),
                tasks=self._proxy_cleanup_tasks,
                label="direct WebSocket API-key reservation",
                late_result_cleanup=self._release_websocket_reservation,
            )
        except TimeoutError:
            _raise_proxy_budget_exhausted()
        try:
            session_id = _owner_lookup_session_id_from_headers(headers)
            request_state, text_data = self._prepare_response_bridge_request_state(
                responses_payload,
                api_key=refreshed_api_key,
                api_key_reservation=reservation,
                include_type_field=True,
                attach_event_queue=False,
                transport=_REQUEST_TRANSPORT_WEBSOCKET,
                client_metadata=client_metadata,
                session_id=session_id,
            )
        except ProxyResponseError:
            self._schedule_websocket_reservation_release(
                reservation,
                reason="websocket-request-preparation-failed",
            )
            raise
        had_prompt_cache_key = _prompt_cache_key_from_request_model(responses_payload) is not None
        affinity_policy = _sticky_key_for_responses_request_impl(
            responses_payload,
            headers,
            codex_session_affinity=codex_session_affinity,
            openai_cache_affinity=openai_cache_affinity,
            openai_cache_affinity_max_age_seconds=openai_cache_affinity_max_age_seconds,
            sticky_threads_enabled=sticky_threads_enabled,
            settings=self._proxy_runtime_settings(),
            api_key=refreshed_api_key,
            session_identity=session_route.identity if session_route is not None else None,
            session_policy_id=session_route.session_policy_id if session_route is not None else None,
            turn_risk_verdict=(
                session_route.turn_risk_verdict.value
                if session_route is not None and session_route.turn_risk_verdict is not None
                else None
            ),
            session_routing_class=(session_route.routing_class.value if session_route is not None else None),
        )
        sticky_key_source = "none"
        if affinity_policy.kind == StickySessionKind.CODEX_SESSION:
            sticky_key_source = (
                "turn_state_header" if _sticky_key_from_turn_state_header(headers) is not None else "session_header"
            )
        elif affinity_policy.key:
            sticky_key_source = "payload" if had_prompt_cache_key else "derived"
        _maybe_log_proxy_request_shape_impl(
            "websocket",
            responses_payload,
            headers,
            settings=self._proxy_runtime_settings(),
            sticky_kind=affinity_policy.kind.value if affinity_policy.kind is not None else None,
            sticky_key_source=sticky_key_source,
            prompt_cache_key_set=_prompt_cache_key_from_request_model(responses_payload) is not None,
        )
        request_state.affinity_policy = affinity_policy
        if affinity_policy.session_policy_id is not None:
            request_state.session_id = affinity_policy.session_policy_id
        request_state.started_at = request_started_at
        _set_request_budget(request_state, request_budget_seconds)
        try:
            session_route = await self._begin_codex_session_inference(session_route)
        except BaseException:
            self._schedule_websocket_reservation_release(
                reservation,
                reason="websocket-activity-publish-failed",
            )
            raise
        if session_route is not None and session_route.thread_activity_generation > 0:
            request_state.codex_thread_activity_id = session_route.thread_activity_id
            request_state.codex_turn_identity_key = session_route.identity.turn_alias_key
            request_state.codex_activity_generation = session_route.thread_activity_generation

        return _PreparedWebSocketRequest(
            text_data=text_data,
            request_state=request_state,
            affinity_policy=affinity_policy,
        )
