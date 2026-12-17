from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import socket
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import (
    AsyncContextManager,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Protocol,
    TypeAlias,
    TypedDict,
    TypeVar,
    cast,
)
from urllib.parse import ParseResult, urlparse, urlunparse

import aiohttp
from aiohttp import hdrs
from aiohttp.client_ws import DEFAULT_WS_CLIENT_TIMEOUT, WebSocketDataQueue
from aiohttp.http_websocket import WS_KEY, WebSocketReader, WebSocketWriter
from multidict import CIMultiDict

from app.core.clients.http import _compact_json, get_http_client
from app.core.clients.response_diagnostics import ResponseDiagnostics
from app.core.clients.response_timing import ResponseTiming, TimedJSONBody, elapsed
from app.core.clients.upstream import build_compact_responses_url, build_responses_url
from app.core.config.settings import Settings, get_settings
from app.core.egress import get_upstream_egress_runtime, select_upstream_egress
from app.core.errors import (
    OpenAIErrorDetail,
    OpenAIErrorEnvelope,
    ResponseFailedEvent,
    openai_error,
    response_failed_event,
)
from app.core.openai.model_registry import get_model_registry
from app.core.openai.models import CompactResponsePayload, OpenAIError
from app.core.openai.parsing import (
    parse_compact_response_payload,
    parse_error_payload,
    parse_sse_event,
)
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
from app.core.openai.response_create import (
    _RESPONSE_CREATE_IMAGE_OMISSION_NOTICE as _RESPONSE_CREATE_IMAGE_OMISSION_NOTICE,
)
from app.core.openai.response_create import (
    _RESPONSE_CREATE_TOOL_OUTPUT_OMISSION_NOTICE as _RESPONSE_CREATE_TOOL_OUTPUT_OMISSION_NOTICE,
)
from app.core.openai.response_create import (
    _response_create_too_large_error_envelope as _response_create_too_large_error_envelope,
)
from app.core.openai.response_create import (
    _slim_response_create_payload_for_upstream as _slim_response_create_payload_for_upstream,
)
from app.core.openai.upstream_error_sanitization import (
    sanitize_upstream_openai_error_envelope,
    sanitize_upstream_websocket_event_payload,
)
from app.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    _is_server_error,
    get_circuit_breaker_for_account,
)
from app.core.types import JsonObject, JsonValue
from app.core.utils.request_id import get_request_id
from app.core.utils.sse import format_sse_event, parse_sse_data_json

CODEX_INSTALLATION_ID_HEADER = "x-codex-installation-id"
CODEX_TURN_METADATA_HEADER = "x-codex-turn-metadata"

IGNORE_INBOUND_HEADERS = {
    "authorization",
    "chatgpt-account-id",
    "content-length",
    "host",
    "forwarded",
    "x-real-ip",
    "true-client-ip",
    CODEX_INSTALLATION_ID_HEADER,
    "x-codex-lb-account",
    "x-codex-lb-plan",
}

_ERROR_TYPE_CODE_MAP = {
    "rate_limit_exceeded": "rate_limit_exceeded",
    "usage_not_included": "usage_not_included",
    "insufficient_quota": "insufficient_quota",
    "quota_exceeded": "quota_exceeded",
}

_SSE_EVENT_TYPE_ALIASES = {
    "response.text.delta": "response.output_text.delta",
    "response.audio.delta": "response.output_audio.delta",
    "response.audio_transcript.delta": "response.output_audio_transcript.delta",
}

_SSE_READ_CHUNK_SIZE = 1 * 1024
_IMAGE_INLINE_MAX_BYTES = 8 * 1024 * 1024


class _AiohttpProxyKwargs(TypedDict, total=False):
    proxy: str


def _aiohttp_proxy_kwargs(proxy_url: str | None) -> _AiohttpProxyKwargs:
    if proxy_url is None:
        return {}
    return {"proxy": proxy_url}


_IMAGE_INLINE_CHUNK_SIZE = 64 * 1024
_IMAGE_INLINE_TIMEOUT_SECONDS = 8.0
_BLOCKED_LITERAL_HOSTS = {"localhost", "localhost.localdomain"}
_UPSTREAM_RESPONSE_CREATE_WARN_BYTES = 12 * 1024 * 1024
_UPSTREAM_RESPONSE_CREATE_MAX_BYTES = 15 * 1024 * 1024
_UPSTREAM_TRACE_HEADER_ALLOWLIST = frozenset(
    {
        "accept",
        "chatgpt-account-id",
        "content-type",
        "request-id",
        "session_id",
        "user-agent",
        "x-codex-conversation-id",
        "x-codex-session-id",
        "x-openai-client-arch",
        "x-openai-client-id",
        "x-openai-client-os",
        "x-openai-client-user-agent",
        "x-openai-client-version",
        "x-request-id",
    }
)
_NATIVE_CODEX_ORIGINATORS = frozenset(
    {
        "Codex Desktop",
        "codex_atlas",
        "codex_chatgpt_desktop",
        "codex_cli_rs",
        "codex_exec",
        "codex_vscode",
    }
)
_NATIVE_CODEX_STREAM_HEADER_KEYS = frozenset(
    {
        "x-codex-turn-state",
        "x-codex-turn-metadata",
        "x-codex-beta-features",
    }
)
_HOP_BY_HOP_HEADER_NAMES = frozenset(
    {
        "accept",
        "connection",
        "content-type",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES = frozenset({403, 426})
_WEBSOCKET_RESPONSE_CREATE_EXCLUDED_FIELDS = frozenset({"background", "stream"})
_WEBSOCKET_HANDSHAKE_ERROR_HINTS = (
    ("account_deactivated", "account has been deactivated"),
    ("usage_not_included", "usage not included"),
    ("insufficient_quota", "insufficient quota"),
    ("quota_exceeded", "quota exceeded"),
    ("usage_limit_reached", "usage limit reached"),
    ("rate_limit_exceeded", "rate limit"),
)

logger = logging.getLogger(__name__)
_STREAM_CONNECT_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "stream_connect_timeout_override",
    default=None,
)
_STREAM_IDLE_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "stream_idle_timeout_override",
    default=None,
)
_STREAM_TOTAL_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "stream_total_timeout_override",
    default=None,
)
_COMPACT_CONNECT_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "compact_connect_timeout_override",
    default=None,
)
_COMPACT_TOTAL_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "compact_total_timeout_override",
    default=None,
)
_TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "transcribe_connect_timeout_override",
    default=None,
)
_TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "transcribe_total_timeout_override",
    default=None,
)

R = TypeVar("R")


@asynccontextmanager
async def _service_circuit_breaker_context(
    cm: AsyncContextManager[aiohttp.ClientResponse],
    *,
    settings: Settings | None = None,
    account_id: str | None = None,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """Wrap an async context manager with circuit breaker protection."""
    effective_settings = settings or get_settings()
    cb = get_circuit_breaker_for_account(account_id, effective_settings) if account_id else None
    is_probe = False
    if cb is not None:
        try:
            is_probe = await cb.pre_call_check()
        except BaseException:
            close = getattr(cm, "close", None)
            if callable(close):
                close()
            raise
    resp_ref: aiohttp.ClientResponse | None = None
    try:
        async with cm as resp:
            resp_ref = resp
            yield resp
        if cb is not None:
            if hasattr(resp, "status") and resp.status >= 500:
                await cb._record_failure(Exception(f"HTTP {resp.status}"))
            else:
                await cb._record_success()
    except CircuitBreakerOpenError:
        raise
    except Exception as e:
        if cb is not None:
            if (
                resp_ref is not None
                and hasattr(resp_ref, "status")
                and resp_ref.status < 500
                and not _is_server_error(e)
            ):
                await cb._record_success()
            else:
                await cb._record_failure(e)
        raise
    finally:
        if is_probe and cb is not None:
            await cb.release_half_open_probe()


_HELD_HALF_OPEN_PROBE_FLAG = "_codex_lb_half_open_probe_held"
_HELD_HALF_OPEN_PROBE_BREAKER = "_codex_lb_half_open_probe_breaker"


def _bind_half_open_probe(
    websocket: aiohttp.ClientWebSocketResponse,
    circuit_breaker: "CircuitBreaker",
) -> None:
    setattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, True)
    setattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, circuit_breaker)


async def _release_bound_half_open_probe(websocket: aiohttp.ClientWebSocketResponse | None) -> None:
    if websocket is None or not getattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, False):
        return
    circuit_breaker = cast("CircuitBreaker | None", getattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, None))
    setattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, False)
    setattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, None)
    if circuit_breaker is not None:
        await circuit_breaker.release_half_open_probe()


class StreamIdleTimeoutError(Exception):
    pass


class UpstreamWebSocketConnectTimeoutError(aiohttp.ConnectionTimeoutError):
    pass


class _ResponseBodyOptions(TypedDict, total=False):
    data: TimedJSONBody
    trace_request_ctx: ResponseTiming
    json: JsonObject


@dataclass(slots=True)
class _HTTPStreamDiagnostics:
    request_started_at: float
    first_chunk_at: float | None = None
    last_chunk_at: float | None = None
    chunk_count: int = 0
    bytes_received: int = 0
    event_count: int = 0
    last_event_at: float | None = None
    last_event_type: str | None = None
    last_event_size: int = 0
    partial_buffer_bytes: int = 0


class StreamEventTooLargeError(Exception):
    def __init__(self, size_bytes: int, limit_bytes: int) -> None:
        super().__init__(f"SSE event exceeded {limit_bytes} bytes (received {size_bytes} bytes)")
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes


class ErrorResponseProtocol(Protocol):
    status: int
    reason: str | None

    async def json(self, *, content_type: str | None = None) -> JsonValue: ...

    async def text(self, *, encoding: str | None = None, errors: str = "strict") -> str: ...


ErrorResponse: TypeAlias = aiohttp.ClientResponse | ErrorResponseProtocol


class SSEContentProtocol(Protocol):
    def iter_chunked(self, size: int) -> "SSEChunkIteratorProtocol": ...


class SSEChunkIteratorProtocol(Protocol):
    def __aiter__(self) -> "SSEChunkIteratorProtocol": ...

    def __anext__(self) -> Awaitable[bytes]: ...


class SSEResponseProtocol(Protocol):
    content: SSEContentProtocol


SSEResponse: TypeAlias = aiohttp.ClientResponse | SSEResponseProtocol


class ProxyResponseError(Exception):
    status_code: int
    payload: OpenAIErrorEnvelope

    def __init__(
        self,
        status_code: int,
        payload: OpenAIErrorEnvelope,
        *,
        failure_phase: str | None = None,
        retryable_same_contract: bool = False,
        failure_detail: str | None = None,
        failure_exception_type: str | None = None,
        upstream_status_code: int | None = None,
    ) -> None:
        super().__init__(f"Proxy response error ({status_code})")
        self.status_code = status_code
        self.payload = payload
        self.failure_phase = failure_phase
        self.retryable_same_contract = retryable_same_contract
        self.failure_detail = failure_detail
        self.failure_exception_type = failure_exception_type
        self.upstream_status_code = upstream_status_code


def _should_drop_inbound_header(name: str) -> bool:
    normalized = name.lower()
    if normalized in IGNORE_INBOUND_HEADERS:
        return True
    if normalized.startswith("x-forwarded-"):
        return True
    if normalized.startswith("cf-"):
        return True
    return False


def filter_inbound_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if not _should_drop_inbound_header(key)}


def _rewrite_turn_metadata_installation_id(value: JsonValue, codex_installation_id: str | None) -> JsonValue:
    if not codex_installation_id or not isinstance(value, str):
        return value
    try:
        metadata = json.loads(value)
    except json.JSONDecodeError:
        return value
    if not isinstance(metadata, dict) or "installation_id" not in metadata:
        return value
    metadata["installation_id"] = codex_installation_id
    return json.dumps(metadata, ensure_ascii=True, separators=(",", ":"))


def apply_codex_installation_metadata(payload: dict[str, JsonValue], codex_installation_id: str | None) -> None:
    raw_metadata = payload.get("client_metadata")
    client_metadata: dict[str, JsonValue] = {}
    if isinstance(raw_metadata, Mapping):
        for key, value in cast(JsonObject, raw_metadata).items():
            if not isinstance(key, str) or key.lower() == CODEX_INSTALLATION_ID_HEADER:
                continue
            client_metadata[key] = (
                _rewrite_turn_metadata_installation_id(value, codex_installation_id)
                if key.lower() == CODEX_TURN_METADATA_HEADER
                else value
            )
    if codex_installation_id:
        client_metadata[CODEX_INSTALLATION_ID_HEADER] = codex_installation_id
    if client_metadata:
        payload["client_metadata"] = client_metadata
    else:
        payload.pop("client_metadata", None)


def apply_codex_installation_headers(
    headers: Mapping[str, str],
    codex_installation_id: str | None,
) -> dict[str, str]:
    """Strip standalone installation headers and normalize turn-metadata installation IDs."""
    updated: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if lowered == CODEX_INSTALLATION_ID_HEADER:
            continue
        if lowered == CODEX_TURN_METADATA_HEADER:
            rewritten = _rewrite_turn_metadata_installation_id(value, codex_installation_id)
            updated[key] = rewritten if isinstance(rewritten, str) else value
            continue
        updated[key] = value
    return updated


def stamp_response_create_text_installation_id(text_data: str, codex_installation_id: str | None) -> str:
    """Stamp selected-account installation metadata onto a WebSocket response.create JSON frame."""
    try:
        payload = json.loads(text_data)
    except json.JSONDecodeError:
        return text_data
    if not isinstance(payload, dict):
        return text_data
    if payload.get("type") != "response.create":
        return text_data
    before = payload.get("client_metadata")
    before_serialized = json.dumps(before, ensure_ascii=True, separators=(",", ":")) if before is not None else None
    apply_codex_installation_metadata(cast(dict[str, JsonValue], payload), codex_installation_id)
    after = payload.get("client_metadata")
    after_serialized = json.dumps(after, ensure_ascii=True, separators=(",", ":")) if after is not None else None
    if before_serialized == after_serialized:
        return text_data
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _build_upstream_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    accept: str = "text/event-stream",
    *,
    codex_installation_id: str | None = None,
) -> dict[str, str]:
    headers = apply_codex_installation_headers(inbound, codex_installation_id)
    lower_keys = {key.lower() for key in headers}
    if "x-request-id" not in lower_keys and "request-id" not in lower_keys:
        request_id = get_request_id()
        if request_id:
            headers["x-request-id"] = request_id
    headers["Authorization"] = f"Bearer {access_token}"
    headers["Accept"] = accept
    headers["Content-Type"] = "application/json"
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


_TRANSCRIBE_FORWARD_HEADER_PREFIXES = ("x-openai-", "x-codex-")


def _build_upstream_transcribe_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    *,
    codex_installation_id: str | None = None,
) -> dict[str, str]:
    # Minimal header set matching Codex CLI ``/transcribe`` fingerprint.
    # Omit Accept, x-request-id, and bulk-forwarded inbound headers to
    # avoid upstream WAF rejection.
    normalized_inbound = apply_codex_installation_headers(inbound, codex_installation_id)
    headers: dict[str, str] = {}
    headers["Authorization"] = f"Bearer {access_token}"
    if account_id:
        headers["chatgpt-account-id"] = account_id
    for key, value in normalized_inbound.items():
        lower = key.lower()
        if lower == "user-agent":
            headers[key] = value
        elif lower.startswith(_TRANSCRIBE_FORWARD_HEADER_PREFIXES):
            headers[key] = value
    return headers


def _build_upstream_websocket_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    *,
    codex_installation_id: str | None = None,
) -> dict[str, str]:
    connected_header_tokens: set[str] = set()
    for key, value in inbound.items():
        if key.lower() != "connection":
            continue
        connected_header_tokens.update(
            token.strip().lower() for token in value.split(",") if isinstance(value, str) and token.strip()
        )
    blocked_header_names = _HOP_BY_HOP_HEADER_NAMES | connected_header_tokens
    filtered_inbound = {key: value for key, value in inbound.items() if key.lower() not in blocked_header_names}
    headers = apply_codex_installation_headers(filtered_inbound, codex_installation_id)
    lower_keys = {key.lower() for key in headers}
    if "x-request-id" not in lower_keys and "request-id" not in lower_keys:
        request_id = get_request_id()
        if request_id:
            headers["x-request-id"] = request_id
    headers["Authorization"] = f"Bearer {access_token}"
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


def _interesting_upstream_header_keys(headers: Mapping[str, str]) -> list[str]:
    return sorted({key.lower() for key in headers if key.lower() in _UPSTREAM_TRACE_HEADER_ALLOWLIST})


def _summarize_upstream_target(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def _summarize_input_value(value: JsonValue | None) -> str:
    if value is None:
        return "0"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        if not value:
            return "0"
        type_counts: dict[str, int] = {}
        for item in value:
            type_name = type(item).__name__
            type_counts[type_name] = type_counts.get(type_name, 0) + 1
        summary = ",".join(f"{key}={type_counts[key]}" for key in sorted(type_counts))
        return f"{len(value)}({summary})"
    return type(value).__name__


def _summarize_json_payload(payload: Mapping[str, JsonValue]) -> str:
    keys = sorted(payload.keys())
    model = payload.get("model")
    stream = payload.get("stream")
    input_summary = _summarize_input_value(payload.get("input"))
    return f"model={model} stream={stream} input={input_summary} keys={keys}"


def _summarize_transcription_payload(
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    audio_bytes: bytes,
) -> dict[str, JsonValue]:
    return {
        "filename": filename,
        "content_type": content_type,
        "prompt_present": prompt is not None,
        "audio_bytes": len(audio_bytes),
    }


def _error_details_from_envelope(payload: OpenAIErrorEnvelope) -> tuple[str | None, str | None]:
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


def _error_details_from_failed_event(payload: ResponseFailedEvent) -> tuple[str | None, str | None]:
    response = payload.get("response")
    if not isinstance(response, dict):
        return None, None
    error = response.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


def _extract_json_object_from_text(text: str) -> JsonValue | None:
    if not text:
        return None
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        return value
    return None


def _infer_websocket_handshake_error_code(status: int | None, message: str) -> str:
    lowered = message.lower()
    for code, hint in _WEBSOCKET_HANDSHAKE_ERROR_HINTS:
        if hint in lowered:
            return code
    if status == 401:
        return "invalid_api_key"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limit_exceeded"
    return "upstream_error"


def _error_payload_from_websocket_handshake_error(exc: aiohttp.WSServerHandshakeError) -> OpenAIErrorEnvelope:
    message = exc.message or str(exc)
    extracted = _extract_json_object_from_text(message)
    if extracted is not None:
        error = parse_error_payload(extracted)
        if error is not None:
            return sanitize_upstream_openai_error_envelope({"error": _openai_error_detail(error)})

    code = _infer_websocket_handshake_error_code(exc.status, message)
    if code == "invalid_api_key":
        raw = openai_error(code, message, error_type="authentication_error")
    elif code == "not_found":
        raw = openai_error(code, message, error_type="invalid_request_error")
    elif code == "rate_limit_exceeded":
        raw = openai_error(code, message, error_type="rate_limit_error")
    else:
        raw = openai_error(code, message)
    return sanitize_upstream_openai_error_envelope(raw)


def _maybe_log_upstream_request_start(
    *,
    kind: str,
    url: str,
    headers: Mapping[str, str],
    method: str,
    payload_summary: str | JsonObject,
    payload_json: str | None = None,
) -> None:
    settings = get_settings()
    if not settings.log_upstream_request_summary and not settings.log_upstream_request_payload:
        return

    request_id = get_request_id()
    target = _summarize_upstream_target(url)
    account_id = headers.get("chatgpt-account-id")
    header_keys = _interesting_upstream_header_keys(headers)

    if settings.log_upstream_request_summary:
        logger.info(
            "upstream_request_start request_id=%s kind=%s method=%s target=%s account_id=%s headers=%s payload=%s",
            request_id,
            kind,
            method,
            target,
            account_id,
            header_keys,
            payload_summary if isinstance(payload_summary, str) else _summarize_json_payload(payload_summary),
        )
    if settings.log_upstream_request_payload and payload_json is not None:
        logger.info(
            "upstream_request_payload request_id=%s kind=%s target=%s payload=%s",
            request_id,
            kind,
            target,
            payload_json,
        )


def _maybe_log_upstream_request_complete(
    *,
    kind: str,
    url: str,
    headers: Mapping[str, str],
    method: str,
    started_at: float,
    status_code: int | None,
    error_code: str | None,
    error_message: str | None,
    failure_phase: str | None = None,
    payload_object: str | None = None,
    failure_detail: str | None = None,
    failure_exception_type: str | None = None,
    retryable_same_contract: bool | None = None,
) -> None:
    settings = get_settings()
    if not settings.log_upstream_request_summary:
        return

    level = logging.INFO
    if status_code is not None and status_code >= 500:
        level = logging.ERROR
    elif (status_code is not None and status_code >= 400) or error_code is not None:
        level = logging.WARNING

    logger.log(
        level,
        (
            "upstream_request_complete request_id=%s kind=%s method=%s target=%s "
            "account_id=%s status=%s duration_ms=%s error_code=%s error_message=%s "
            "failure_phase=%s payload_object=%s failure_detail=%s failure_exception_type=%s "
            "retryable_same_contract=%s"
        ),
        get_request_id(),
        kind,
        method,
        _summarize_upstream_target(url),
        headers.get("chatgpt-account-id"),
        status_code,
        int((time.monotonic() - started_at) * 1000),
        error_code,
        error_message,
        failure_phase,
        payload_object,
        failure_detail,
        failure_exception_type,
        retryable_same_contract,
    )


def _normalize_error_code(code: str | None, error_type: str | None) -> str:
    if code:
        normalized_code = code.lower()
        mapped = _ERROR_TYPE_CODE_MAP.get(normalized_code)
        return mapped or normalized_code
    normalized_type = error_type.lower() if error_type else None
    if normalized_type:
        mapped = _ERROR_TYPE_CODE_MAP.get(normalized_type)
        return mapped or normalized_type
    return "upstream_error"


def _effective_stream_timeout(configured_timeout_seconds: float, timeout_kind: str) -> float:
    if timeout_kind == "connect":
        override = _STREAM_CONNECT_TIMEOUT_OVERRIDE.get()
    elif timeout_kind == "idle":
        override = _STREAM_IDLE_TIMEOUT_OVERRIDE.get()
    else:
        override = _STREAM_TOTAL_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_compact_connect_timeout(configured_timeout_seconds: float) -> float:
    override = _COMPACT_CONNECT_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_compact_total_timeout(configured_timeout_seconds: float | None) -> float | None:
    override = _COMPACT_TOTAL_TIMEOUT_OVERRIDE.get()
    if configured_timeout_seconds is None:
        return None if override is None else max(0.001, override)
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_transcribe_connect_timeout(configured_timeout_seconds: float) -> float:
    override = _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_transcribe_total_timeout(configured_timeout_seconds: float) -> float:
    override = _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _remaining_total_timeout(timeout_seconds: float | None, started_at: float, now: float) -> float | None:
    if timeout_seconds is None:
        return None
    return max(0.001, timeout_seconds - max(0.0, now - started_at))


_DETACHED_DIRECT_TRANSPORT_TASKS: set[asyncio.Task[None]] = set()


def _track_direct_transport_task(
    task: asyncio.Task[object],
    *,
    cleanup_tasks: set[asyncio.Task[None]] | None,
    label: str,
) -> None:
    registry = cleanup_tasks if cleanup_tasks is not None else _DETACHED_DIRECT_TRANSPORT_TASKS
    tracked = cast(asyncio.Task[None], task)
    if tracked in registry:
        return
    registry.add(tracked)

    def consume(completed: asyncio.Task[object]) -> None:
        registry.discard(tracked)
        try:
            completed.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("Detached direct transport %s failed", label, exc_info=True)

    task.add_done_callback(consume)


async def _await_direct_transport_before_hard_timeout(
    operation: Awaitable[R],
    *,
    timeout_seconds: float | None,
    cleanup_tasks: set[asyncio.Task[None]] | None,
    label: str,
    late_result_cleanup: Callable[[R], Awaitable[None]] | None = None,
    late_completion_cleanup: Callable[[], Awaitable[None]] | None = None,
    on_detach: Callable[[], None] | None = None,
) -> R:
    if timeout_seconds is not None and timeout_seconds <= 0:
        if asyncio.iscoroutine(operation):
            operation.close()
        raise asyncio.TimeoutError
    task = asyncio.ensure_future(operation)

    def retain_late_operation() -> None:
        if on_detach is not None:
            on_detach()
        task.cancel()
        if late_result_cleanup is None and late_completion_cleanup is None:
            _track_direct_transport_task(
                cast(asyncio.Task[object], task),
                cleanup_tasks=cleanup_tasks,
                label=label,
            )
            return

        async def reconcile() -> None:
            try:
                result = await task
            except asyncio.CancelledError:
                pass
            else:
                if late_result_cleanup is not None:
                    await late_result_cleanup(result)
            finally:
                if late_completion_cleanup is not None:
                    await late_completion_cleanup()

        reconciliation = asyncio.create_task(reconcile())
        _track_direct_transport_task(
            cast(asyncio.Task[object], reconciliation),
            cleanup_tasks=cleanup_tasks,
            label=f"late {label} reconciliation",
        )

    try:
        done, _pending = await asyncio.wait({task}, timeout=timeout_seconds)
    except BaseException:
        retain_late_operation()
        raise
    if task not in done:
        retain_late_operation()
        raise asyncio.TimeoutError
    return task.result()


def _find_sse_separator(buffer: bytes | bytearray) -> tuple[int, int] | None:
    separators = (b"\r\n\r\n", b"\n\n")
    positions = [(buffer.find(separator), len(separator)) for separator in separators]
    valid_positions = [position for position in positions if position[0] >= 0]
    if not valid_positions:
        return None
    return min(valid_positions, key=lambda item: item[0])


def _pop_sse_event(buffer: bytearray) -> bytes | None:
    separator = _find_sse_separator(buffer)
    if separator is None:
        return None
    index, separator_len = separator
    event_end = index + separator_len
    event = bytes(buffer[:event_end])
    del buffer[:event_end]
    return event


async def _iter_sse_events(
    resp: SSEResponse,
    idle_timeout_seconds: float,
    max_event_bytes: int,
    diagnostics: _HTTPStreamDiagnostics | None = None,
    cleanup_tasks: set[asyncio.Task[None]] | None = None,
    on_chunk_detach: Callable[[asyncio.Task[bytes]], None] | None = None,
) -> AsyncIterator[str]:
    async def _next_chunk() -> bytes:
        return await iterator.__anext__()

    def _detach_pending_chunk(task: asyncio.Task[bytes]) -> None:
        if task.done():
            return
        if on_chunk_detach is not None:
            on_chunk_detach(task)
            return
        task.cancel()
        _track_direct_transport_task(
            cast(asyncio.Task[object], task),
            cleanup_tasks=cleanup_tasks,
            label="HTTP SSE chunk read",
        )

    buffer = bytearray()
    chunk_iterator = resp.content.iter_chunked(_SSE_READ_CHUNK_SIZE)
    iterator = chunk_iterator.__aiter__()

    while True:
        next_chunk = asyncio.create_task(_next_chunk())
        try:
            done, _ = await asyncio.wait({next_chunk}, timeout=idle_timeout_seconds)
            if not done:
                _detach_pending_chunk(next_chunk)
                if diagnostics is not None:
                    diagnostics.partial_buffer_bytes = len(buffer)
                raise StreamIdleTimeoutError()
            chunk = next_chunk.result()
        except StopAsyncIteration:
            break
        except asyncio.CancelledError:
            _detach_pending_chunk(next_chunk)
            raise

        if not chunk:
            continue

        if diagnostics is not None:
            now = time.monotonic()
            diagnostics.chunk_count += 1
            diagnostics.bytes_received += len(chunk)
            diagnostics.last_chunk_at = now
            diagnostics.partial_buffer_bytes = 0
            if diagnostics.first_chunk_at is None:
                diagnostics.first_chunk_at = now

        buffer.extend(chunk)
        while True:
            raw_event = _pop_sse_event(buffer)
            if raw_event is None:
                if len(buffer) > max_event_bytes:
                    if diagnostics is not None:
                        diagnostics.partial_buffer_bytes = len(buffer)
                    raise StreamEventTooLargeError(len(buffer), max_event_bytes)
                if diagnostics is not None:
                    diagnostics.partial_buffer_bytes = len(buffer)
                break

            if len(raw_event) > max_event_bytes:
                raise StreamEventTooLargeError(len(raw_event), max_event_bytes)

            if raw_event.strip():
                if diagnostics is not None:
                    diagnostics.event_count += 1
                    diagnostics.last_event_at = time.monotonic()
                    diagnostics.last_event_size = len(raw_event)
                    diagnostics.partial_buffer_bytes = len(buffer)
                yield raw_event.decode("utf-8", errors="replace")

    if buffer:
        if len(buffer) > max_event_bytes:
            if diagnostics is not None:
                diagnostics.partial_buffer_bytes = len(buffer)
            raise StreamEventTooLargeError(len(buffer), max_event_bytes)
        if diagnostics is not None:
            diagnostics.partial_buffer_bytes = len(buffer)
        yield bytes(buffer).decode("utf-8", errors="replace")


def _maybe_log_http_stream_idle_timeout(
    *,
    settings: object,
    url: str,
    headers: Mapping[str, str],
    diagnostics: _HTTPStreamDiagnostics,
    idle_timeout_seconds: float,
) -> None:
    if not getattr(settings, "log_stream_idle_timeout_debug", False):
        return

    now = time.monotonic()
    request_age_ms = int((now - diagnostics.request_started_at) * 1000)
    first_chunk_after_ms = (
        None
        if diagnostics.first_chunk_at is None
        else int((diagnostics.first_chunk_at - diagnostics.request_started_at) * 1000)
    )
    last_chunk_ago_ms = None if diagnostics.last_chunk_at is None else int((now - diagnostics.last_chunk_at) * 1000)
    last_event_ago_ms = None if diagnostics.last_event_at is None else int((now - diagnostics.last_event_at) * 1000)

    logger.warning(
        (
            "http_stream_idle_timeout_debug request_id=%s target=%s account_id=%s "
            "idle_timeout_s=%s request_age_ms=%s first_chunk_after_ms=%s "
            "last_chunk_ago_ms=%s last_event_ago_ms=%s chunk_count=%s "
            "event_count=%s bytes_received=%s partial_buffer_bytes=%s "
            "last_event_type=%s last_event_size=%s"
        ),
        get_request_id(),
        _summarize_upstream_target(url),
        headers.get("chatgpt-account-id"),
        int(idle_timeout_seconds),
        request_age_ms,
        first_chunk_after_ms,
        last_chunk_ago_ms,
        last_event_ago_ms,
        diagnostics.chunk_count,
        diagnostics.event_count,
        diagnostics.bytes_received,
        diagnostics.partial_buffer_bytes,
        diagnostics.last_event_type,
        diagnostics.last_event_size,
    )


async def _error_event_from_response(
    resp: ErrorResponse, *, diagnostics: ResponseDiagnostics | None = None
) -> ResponseFailedEvent:
    fallback_message = f"Upstream error: HTTP {resp.status}"
    if resp.reason:
        fallback_message += f" {resp.reason}"
    try:
        data = await resp.json(content_type=None)
    except Exception:
        if diagnostics is not None:
            diagnostics.reject(None)
        text = await resp.text()
        message = text.strip() or fallback_message
        return response_failed_event("upstream_error", message, response_id=get_request_id())
    if diagnostics is not None:
        diagnostics.reject(data)

    if isinstance(data, dict):
        error = parse_error_payload(data)
        if error:
            payload = error.model_dump(exclude_none=True)
            event = response_failed_event(
                _normalize_error_code(payload.get("code"), payload.get("type")),
                payload.get("message", fallback_message),
                error_type=payload.get("type") or "server_error",
                response_id=get_request_id(),
                error_param=payload.get("param"),
            )
            for key in ("plan_type", "resets_at", "resets_in_seconds"):
                if key in payload:
                    event["response"]["error"][key] = payload[key]
            return event
        message = _extract_upstream_message(data)
        if message:
            return response_failed_event("upstream_error", message, response_id=get_request_id())
    return response_failed_event("upstream_error", fallback_message, response_id=get_request_id())


async def _error_payload_from_response(
    resp: ErrorResponse, *, diagnostics: ResponseDiagnostics | None = None
) -> OpenAIErrorEnvelope:
    fallback_message = f"Upstream error: HTTP {resp.status}"
    if resp.reason:
        fallback_message += f" {resp.reason}"
    try:
        data = await resp.json(content_type=None)
    except Exception:
        if diagnostics is not None:
            diagnostics.reject(None)
        text = await resp.text()
        message = text.strip() or fallback_message
        return openai_error("upstream_error", message)
    if diagnostics is not None:
        diagnostics.reject(data)

    if isinstance(data, dict):
        error = parse_error_payload(data)
        if error:
            return {"error": _openai_error_detail(error)}
        message = _extract_upstream_message(data)
        if message:
            return openai_error("upstream_error", message)
    return openai_error("upstream_error", fallback_message)


def _openai_error_detail(error: OpenAIError) -> OpenAIErrorDetail:
    detail: OpenAIErrorDetail = {}
    if error.message is not None:
        detail["message"] = error.message
    if error.type is not None:
        detail["type"] = error.type
    if error.code is not None:
        detail["code"] = error.code
    if error.param is not None:
        detail["param"] = error.param
    if error.plan_type is not None:
        detail["plan_type"] = error.plan_type
    if error.resets_at is not None:
        detail["resets_at"] = error.resets_at
    if error.resets_in_seconds is not None:
        detail["resets_in_seconds"] = error.resets_in_seconds
    return detail


def _extract_upstream_message(data: Mapping[str, JsonValue]) -> str | None:
    for key in ("message", "detail", "error"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _normalize_sse_data_line(line: str) -> str:
    if not line.startswith("data:"):
        return line
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return line
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return line
    if not isinstance(payload, dict):
        return line
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        payload["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        return f"data: {json.dumps(payload, ensure_ascii=True, separators=(',', ':'))}"
    return line


def _normalize_sse_event_block(event_block: str) -> str:
    if not event_block:
        return event_block

    if '"type":' not in event_block:
        return event_block

    if event_block.endswith("\r\n\r\n"):
        line_separator = "\r\n"
        terminator = "\r\n\r\n"
        body = event_block[: -len(terminator)]
    elif event_block.endswith("\n\n"):
        line_separator = "\n"
        terminator = "\n\n"
        body = event_block[: -len(terminator)]
    else:
        line_separator = "\r\n" if "\r\n" in event_block else "\n"
        terminator = ""
        body = event_block

    lines = body.splitlines()
    if not lines:
        return event_block

    normalized_lines: list[str] = []
    changed = False
    for line in lines:
        normalized_line = _normalize_sse_data_line(line)
        if normalized_line != line:
            changed = True
        normalized_lines.append(normalized_line)
    if not changed:
        return event_block

    normalized = line_separator.join(normalized_lines)
    if terminator:
        return normalized + terminator
    return normalized


def _normalize_stream_event_payload(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        normalized = dict(payload)
        normalized["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        return normalized
    return payload


def _to_websocket_upstream_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "https":
        scheme = "wss"
    elif parsed.scheme == "http":
        scheme = "ws"
    else:
        scheme = parsed.scheme
    return urlunparse((scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


def _configured_stream_transport(
    *,
    transport: str,
    transport_override: str | None = None,
) -> str:
    return transport_override if transport_override is not None else transport


def _has_native_codex_transport_headers(headers: Mapping[str, str]) -> bool:
    normalized = {key.lower(): value for key, value in headers.items()}
    originator = normalized.get("originator")
    if _is_native_codex_originator(originator):
        return True
    return any(key in normalized for key in _NATIVE_CODEX_STREAM_HEADER_KEYS)


def _is_native_codex_request(headers: Mapping[str, str]) -> bool:
    normalized = {key.lower(): value for key, value in headers.items()}
    if _is_native_codex_originator(normalized.get("originator")):
        return True
    user_agent = normalized.get("user-agent", "").strip().lower()
    return user_agent.startswith(
        ("codex_cli_rs", "codex-tui", "codex_exec", "codex_sdk_ts", "codex_vscode", "codex desktop", "codex ")
    )


def _is_native_codex_originator(originator: str | None) -> bool:
    if originator is None:
        return False
    stripped = originator.strip()
    if not stripped:
        return False
    return stripped in _NATIVE_CODEX_ORIGINATORS


def _payload_uses_image_generation_tool(payload: Mapping[str, JsonValue]) -> bool:
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if tool_type == "image_generation":
            return True
    return False


def _resolve_stream_transport(
    *,
    transport: str,
    transport_override: str | None,
    wire_api: str | None = None,
    model: str | None,
    headers: Mapping[str, str],
    has_image_generation_tool: bool = False,
) -> str:
    configured = _configured_stream_transport(transport=transport, transport_override=transport_override)
    if wire_api in {"responses", "v1"}:
        return "http"
    if configured == "websocket":
        return "websocket"
    if configured == "http":
        return "http"
    if has_image_generation_tool:
        return "http"
    if _has_native_codex_transport_headers(headers):
        return "websocket"

    registry = get_model_registry()
    prefers_websockets = getattr(registry, "prefers_websockets", None)
    if callable(prefers_websockets):
        if prefers_websockets(model):
            return "websocket"
        return "http"

    snapshot = registry.get_snapshot()
    if snapshot is None or not isinstance(model, str):
        return "http"
    upstream_model = snapshot.models.get(model)
    if upstream_model and upstream_model.prefer_websockets:
        return "websocket"
    return "http"


def _should_fallback_to_http_after_websocket_handshake_error(
    transport_mode: str,
    exc: aiohttp.WSServerHandshakeError,
) -> bool:
    return transport_mode == "auto" and exc.status in _AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES


async def _open_upstream_websocket(
    *,
    session: aiohttp.ClientSession,
    url: str,
    headers: Mapping[str, str],
    connect_timeout_seconds: float,
    max_msg_size: int,
    account_id: str | None = None,
    hold_half_open_probe: bool = False,
    proxy_url: str | None = None,
    cleanup_tasks: set[asyncio.Task[None]] | None = None,
) -> tuple[AsyncContextManager[aiohttp.ClientWebSocketResponse], aiohttp.ClientWebSocketResponse]:
    settings = get_settings()
    circuit_breaker = get_circuit_breaker_for_account(account_id, settings) if account_id else None
    is_probe = False
    if circuit_breaker is not None:
        is_probe = await circuit_breaker.pre_call_check()

    request_obj = getattr(session, "request", None)
    if not callable(request_obj):
        try:
            websocket_cm = session.ws_connect(
                url,
                headers=headers,
                receive_timeout=None,
                autoping=True,
                autoclose=True,
                max_msg_size=max_msg_size,
                **_aiohttp_proxy_kwargs(proxy_url),
            )

            async def close_late_websocket_context(_websocket: aiohttp.ClientWebSocketResponse) -> None:
                await websocket_cm.__aexit__(None, None, None)

            websocket = await _await_direct_transport_before_hard_timeout(
                websocket_cm.__aenter__(),
                timeout_seconds=connect_timeout_seconds,
                cleanup_tasks=cleanup_tasks,
                label="native WebSocket connect",
                late_result_cleanup=close_late_websocket_context,
            )
            if hold_half_open_probe and is_probe and circuit_breaker is not None:
                _bind_half_open_probe(websocket, circuit_breaker)
            return websocket_cm, websocket
        except asyncio.TimeoutError as exc:
            if circuit_breaker is not None:
                await circuit_breaker._record_failure(exc)
            raise UpstreamWebSocketConnectTimeoutError("Upstream WebSocket connect timed out") from exc
        except Exception as exc:
            if circuit_breaker is not None:
                await circuit_breaker._record_failure(exc)
            raise
        finally:
            if is_probe and circuit_breaker is not None and not hold_half_open_probe:
                await circuit_breaker.release_half_open_probe()
    request = cast(Callable[..., Awaitable[aiohttp.ClientResponse]], request_obj)

    request_headers = CIMultiDict(headers)
    request_headers.setdefault(hdrs.UPGRADE, "websocket")
    request_headers.setdefault(hdrs.CONNECTION, "Upgrade")
    request_headers.setdefault(hdrs.SEC_WEBSOCKET_VERSION, "13")
    sec_key = base64.b64encode(os.urandom(16)).decode()
    request_headers[hdrs.SEC_WEBSOCKET_KEY] = sec_key

    connect_deadline_at = time.monotonic() + connect_timeout_seconds
    timeout = aiohttp.ClientTimeout(total=connect_timeout_seconds, sock_connect=connect_timeout_seconds)
    try:
        try:

            async def close_late_response(response: aiohttp.ClientResponse) -> None:
                response.close()

            resp = await _await_direct_transport_before_hard_timeout(
                request(
                    hdrs.METH_GET,
                    url,
                    headers=request_headers,
                    timeout=timeout,
                    read_until_eof=False,
                    **_aiohttp_proxy_kwargs(proxy_url),
                ),
                timeout_seconds=connect_timeout_seconds,
                cleanup_tasks=cleanup_tasks,
                label="aiohttp WebSocket connect",
                late_result_cleanup=close_late_response,
            )
        except asyncio.TimeoutError as exc:
            if circuit_breaker is not None:
                await circuit_breaker._record_failure(exc)
            raise UpstreamWebSocketConnectTimeoutError("Upstream WebSocket connect timed out") from exc
        except Exception as exc:
            if circuit_breaker is not None:
                await circuit_breaker._record_failure(exc)
            raise

        async def _raise_handshake_error(message: str) -> None:
            body_text = ""
            remaining = connect_deadline_at - time.monotonic()
            if remaining > 0:
                try:
                    body_text = (
                        await _await_direct_transport_before_hard_timeout(
                            resp.text(),
                            timeout_seconds=remaining,
                            cleanup_tasks=cleanup_tasks,
                            label="aiohttp WebSocket handshake rejection body",
                        )
                    ).strip()
                except Exception:
                    body_text = ""
            raise aiohttp.WSServerHandshakeError(
                resp.request_info,
                resp.history,
                message=body_text or message,
                status=resp.status,
                headers=resp.headers,
            )

        _cb_recorded = False
        try:
            if circuit_breaker is not None:
                if resp.status >= 500:
                    await circuit_breaker._record_failure(Exception(f"WebSocket handshake failed: HTTP {resp.status}"))
                    _cb_recorded = True
                elif resp.status != 101:
                    await circuit_breaker._record_success()
                    _cb_recorded = True

            if resp.status != 101:
                await _raise_handshake_error("Invalid response status")

            if resp.headers.get(hdrs.UPGRADE, "").lower() != "websocket":
                await _raise_handshake_error("Invalid upgrade header")

            if resp.headers.get(hdrs.CONNECTION, "").lower() != "upgrade":
                await _raise_handshake_error("Invalid connection header")

            response_key = resp.headers.get(hdrs.SEC_WEBSOCKET_ACCEPT, "")
            expected_key = base64.b64encode(hashlib.sha1(sec_key.encode() + WS_KEY).digest()).decode()
            if response_key != expected_key:
                await _raise_handshake_error("Invalid challenge response")

            conn = resp.connection
            assert conn is not None
            conn_proto = conn.protocol
            assert conn_proto is not None
            conn_proto.read_timeout = None

            transport = conn.transport
            assert transport is not None
            reader = WebSocketDataQueue(conn_proto, 2**16, loop=session._loop)
            parser = WebSocketReader(
                reader,
                max_msg_size,
                compress=False,
                decode_text=True,
            )
            conn_proto.set_parser(parser, reader)
            writer = WebSocketWriter(conn_proto, transport, use_mask=True, compress=0, notakeover=False)
        except BaseException as exc:
            if circuit_breaker is not None and not _cb_recorded and isinstance(exc, Exception):
                await circuit_breaker._record_failure(exc)
                _cb_recorded = True
            resp.close()
            raise

        websocket = session._ws_response_class(
            reader,
            writer,
            None,
            resp,
            DEFAULT_WS_CLIENT_TIMEOUT,
            True,
            True,
            session._loop,
            heartbeat=None,
            compress=0,
            client_notakeover=False,
        )
        if hold_half_open_probe and is_probe and circuit_breaker is not None:
            _bind_half_open_probe(websocket, circuit_breaker)
        return websocket, websocket
    finally:
        if is_probe and circuit_breaker is not None and not hold_half_open_probe:
            await circuit_breaker.release_half_open_probe()


async def _stream_websocket_events(
    websocket: aiohttp.ClientWebSocketResponse,
    *,
    idle_timeout_seconds: float,
    total_timeout_seconds: float | None,
    max_event_bytes: int,
    cleanup_tasks: set[asyncio.Task[None]] | None = None,
    late_receive_cleanup: Callable[[], Awaitable[None]] | None = None,
    on_receive_detach: Callable[[], None] | None = None,
) -> AsyncIterator[str]:
    deadline = None if total_timeout_seconds is None else time.monotonic() + total_timeout_seconds

    while True:
        timeout_seconds = idle_timeout_seconds
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            timeout_seconds = min(timeout_seconds, remaining)

        try:
            message = await _await_direct_transport_before_hard_timeout(
                websocket.receive(),
                timeout_seconds=timeout_seconds,
                cleanup_tasks=cleanup_tasks,
                label="native WebSocket receive",
                late_completion_cleanup=late_receive_cleanup,
                on_detach=on_receive_detach,
            )
        except asyncio.TimeoutError as exc:
            if deadline is not None and deadline - time.monotonic() <= 0:
                raise
            raise StreamIdleTimeoutError() from exc

        if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED}:
            break
        if message.type == aiohttp.WSMsgType.ERROR:
            exc = websocket.exception()
            if exc is None and isinstance(message.data, BaseException):
                exc = message.data
            raise exc or aiohttp.ClientError("Upstream websocket error")
        if message.type not in {aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY}:
            continue

        if message.type == aiohttp.WSMsgType.TEXT:
            text = message.data
        else:
            text = message.data.decode("utf-8", errors="replace")
        text_bytes = text.encode("utf-8")
        if len(text_bytes) > max_event_bytes:
            raise StreamEventTooLargeError(len(text_bytes), max_event_bytes)

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        normalized = _normalize_stream_event_payload(payload)
        public_payload = sanitize_upstream_websocket_event_payload(normalized)
        event_type = payload.get("type")
        yield format_sse_event(public_payload)
        if isinstance(event_type, str) and event_type in (
            "response.completed",
            "response.failed",
            "response.incomplete",
        ):
            break


async def _stream_responses_via_websocket(
    *,
    payload_dict: JsonObject,
    url: str,
    headers: Mapping[str, str],
    client_session: aiohttp.ClientSession,
    effective_total_timeout: float,
    effective_connect_timeout: float,
    effective_idle_timeout: float,
    max_event_bytes: int,
    raise_for_status: bool,
    account_id: str | None = None,
    proxy_url: str | None = None,
    cleanup_tasks: set[asyncio.Task[None]] | None = None,
) -> AsyncIterator[str]:
    websocket_url = _to_websocket_upstream_url(url)
    request_started_at = time.monotonic()
    request_payload = _prepare_websocket_response_create_payload(payload_dict)
    websocket_cm: AsyncContextManager[aiohttp.ClientWebSocketResponse] | None = None
    websocket: aiohttp.ClientWebSocketResponse | None = None
    circuit_breaker = None
    lifecycle_recorded = False
    seen_terminal = False
    websocket_operation_detached = False
    websocket_context_close_started = False
    settings = get_settings()
    if account_id is not None:
        circuit_breaker = get_circuit_breaker_for_account(account_id, settings)

    async def _record_lifecycle_success() -> None:
        nonlocal lifecycle_recorded
        if circuit_breaker is None or lifecycle_recorded:
            return
        await circuit_breaker._record_success()
        lifecycle_recorded = True

    async def _record_lifecycle_failure(exc: Exception) -> None:
        nonlocal lifecycle_recorded
        if circuit_breaker is None or lifecycle_recorded:
            return
        await circuit_breaker._record_failure(exc)
        lifecycle_recorded = True

    def mark_websocket_operation_detached() -> None:
        nonlocal websocket_operation_detached
        websocket_operation_detached = True

    async def close_websocket_context() -> None:
        nonlocal websocket_context_close_started
        if websocket_context_close_started or websocket_cm is None:
            return
        websocket_context_close_started = True
        await _await_direct_transport_before_hard_timeout(
            websocket_cm.__aexit__(None, None, None),
            timeout_seconds=1.0,
            cleanup_tasks=cleanup_tasks,
            label="native WebSocket close",
        )

    connect_timeout_seconds = min(
        effective_connect_timeout,
        _remaining_total_timeout(effective_total_timeout, request_started_at, time.monotonic())
        or effective_connect_timeout,
    )
    websocket_cm, websocket = await _open_upstream_websocket(
        session=client_session,
        url=websocket_url,
        headers=headers,
        connect_timeout_seconds=connect_timeout_seconds,
        max_msg_size=max_event_bytes,
        account_id=account_id,
        hold_half_open_probe=True,
        proxy_url=proxy_url,
        cleanup_tasks=cleanup_tasks,
    )

    try:
        send_json = getattr(websocket, "send_json", None)
        remaining_total_timeout = _remaining_total_timeout(
            effective_total_timeout,
            request_started_at,
            time.monotonic(),
        )
        if callable(send_json):
            await _await_direct_transport_before_hard_timeout(
                cast(Callable[[JsonObject], Awaitable[None]], send_json)(request_payload),
                timeout_seconds=remaining_total_timeout,
                cleanup_tasks=cleanup_tasks,
                label="native WebSocket response.create send",
                late_completion_cleanup=close_websocket_context,
                on_detach=mark_websocket_operation_detached,
            )
        else:
            await _await_direct_transport_before_hard_timeout(
                websocket.send_str(json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))),
                timeout_seconds=remaining_total_timeout,
                cleanup_tasks=cleanup_tasks,
                label="aiohttp WebSocket response.create send",
                late_completion_cleanup=close_websocket_context,
                on_detach=mark_websocket_operation_detached,
            )
        remaining_total_timeout = _remaining_total_timeout(
            effective_total_timeout,
            request_started_at,
            time.monotonic(),
        )
        async for event in _stream_websocket_events(
            websocket,
            idle_timeout_seconds=effective_idle_timeout,
            total_timeout_seconds=remaining_total_timeout,
            max_event_bytes=max_event_bytes,
            cleanup_tasks=cleanup_tasks,
            late_receive_cleanup=close_websocket_context,
            on_receive_detach=mark_websocket_operation_detached,
        ):
            parsed_event = parse_sse_event(event)
            if parsed_event and parsed_event.type in ("response.completed", "response.failed", "response.incomplete"):
                seen_terminal = True
                await _record_lifecycle_success()
            yield event
        if not seen_terminal:
            await _record_lifecycle_failure(aiohttp.ClientError("Upstream websocket closed without terminal event"))
    except Exception as exc:
        await _record_lifecycle_failure(exc)
        raise
    finally:
        try:
            if not websocket_operation_detached:
                await close_websocket_context()
        finally:
            await _release_bound_half_open_probe(websocket)


def _build_websocket_response_create_payload(payload_dict: JsonObject) -> JsonObject:
    request_payload: JsonObject = {
        key: value for key, value in payload_dict.items() if key not in _WEBSOCKET_RESPONSE_CREATE_EXCLUDED_FIELDS
    }
    request_payload["type"] = "response.create"
    return request_payload


def _prepare_websocket_response_create_payload(payload_dict: JsonObject) -> JsonObject:
    request_payload = _build_websocket_response_create_payload(payload_dict)
    payload_text = json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))
    payload_size = len(payload_text.encode("utf-8"))
    if payload_size > _UPSTREAM_RESPONSE_CREATE_MAX_BYTES:
        slimmed_payload, slim_summary = _slim_response_create_payload_for_upstream(
            request_payload,
            max_bytes=_UPSTREAM_RESPONSE_CREATE_MAX_BYTES,
        )
        if slim_summary is not None:
            request_payload = cast(JsonObject, slimmed_payload)
            slimmed_text = json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))
            logger.warning(
                (
                    "Slimmed response.create before upstream websocket connect request_id=%s "
                    "original_bytes=%s slimmed_bytes=%s historical_tool_outputs_slimmed=%s "
                    "historical_images_slimmed=%s"
                ),
                get_request_id(),
                payload_size,
                len(slimmed_text.encode("utf-8")),
                slim_summary["historical_tool_outputs_slimmed"],
                slim_summary["historical_images_slimmed"],
            )
            payload_text = slimmed_text
            payload_size = len(payload_text.encode("utf-8"))
    if payload_size > _UPSTREAM_RESPONSE_CREATE_WARN_BYTES:
        previous_response_id = request_payload.get("previous_response_id")
        logger.warning(
            "Large response.create prepared request_id=%s bytes=%s previous_response_id=%s",
            get_request_id(),
            payload_size,
            previous_response_id if isinstance(previous_response_id, str) else None,
        )
    if payload_size <= _UPSTREAM_RESPONSE_CREATE_MAX_BYTES:
        return request_payload
    raise ProxyResponseError(
        413,
        _response_create_too_large_error_envelope(payload_size, _UPSTREAM_RESPONSE_CREATE_MAX_BYTES),
        failure_phase="validation",
        failure_detail=f"response.create_bytes={payload_size}",
    )


async def _inline_input_image_urls(
    payload: JsonObject,
    session: "ImageFetchSession",
    connect_timeout: float,
) -> dict[str, JsonValue]:
    payload_dict = dict(payload)
    input_value = payload_dict.get("input")
    if not isinstance(input_value, list):
        return payload_dict
    updated_input: list[JsonValue] = []
    changed = False
    for item in input_value:
        if not isinstance(item, dict):
            updated_input.append(item)
            continue
        content = item.get("content")
        updated_content, content_changed = await _inline_content_images(content, session, connect_timeout)
        if content_changed:
            new_item = dict(item)
            new_item["content"] = updated_content
            updated_input.append(new_item)
            changed = True
        else:
            updated_input.append(item)
    if not changed:
        return payload_dict
    payload_dict["input"] = updated_input
    return payload_dict


async def _inline_content_images(
    content: JsonValue,
    session: "ImageFetchSession",
    connect_timeout: float,
) -> tuple[JsonValue, bool]:
    if content is None:
        return content, False
    parts = content if isinstance(content, list) else [content]
    updated_parts: list[JsonValue] = []
    changed = False
    for part in parts:
        if not isinstance(part, dict):
            updated_parts.append(part)
            continue
        part_type = part.get("type")
        image_url = part.get("image_url") if part_type == "input_image" else None
        if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
            data_url = await _fetch_image_data_url(session, image_url, connect_timeout)
            if data_url:
                new_part = dict(part)
                new_part["image_url"] = data_url
                updated_parts.append(new_part)
                changed = True
                continue
        updated_parts.append(part)
    if isinstance(content, list):
        return updated_parts, changed
    return (updated_parts[0] if updated_parts else ""), changed


async def _fetch_image_data_url(
    session: "ImageFetchSession",
    image_url: str,
    connect_timeout: float,
) -> str | None:
    target = await _resolve_safe_image_fetch_target(image_url, connect_timeout=connect_timeout)
    if target is None:
        return None
    timeout = aiohttp.ClientTimeout(
        total=_IMAGE_INLINE_TIMEOUT_SECONDS,
        sock_connect=connect_timeout,
        sock_read=_IMAGE_INLINE_TIMEOUT_SECONDS,
    )
    headers = {"Host": target.host_header}
    for request_url in target.request_urls:
        try:
            async with session.get(
                request_url,
                timeout=timeout,
                allow_redirects=False,
                headers=headers,
                server_hostname=target.server_hostname,
            ) as resp:
                if resp.status != 200:
                    continue
                content_type = resp.headers.get("Content-Type")
                mime_type = content_type.split(";", 1)[0].strip() if isinstance(content_type, str) else ""
                if not mime_type:
                    mime_type = "application/octet-stream"
                data = bytearray()
                async for chunk in resp.content.iter_chunked(_IMAGE_INLINE_CHUNK_SIZE):
                    if not chunk:
                        continue
                    data.extend(chunk)
                    if len(data) > _IMAGE_INLINE_MAX_BYTES:
                        return None
                if not data:
                    continue
                encoded = base64.b64encode(data).decode("ascii")
                return f"data:{mime_type};base64,{encoded}"
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue
    return None


@dataclass(slots=True, frozen=True)
class SafeImageFetchTarget:
    request_urls: tuple[str, ...]
    host_header: str
    server_hostname: str


def _build_pinned_request_url(parsed: ParseResult, resolved_ip: str) -> str:
    path = parsed.path or "/"
    ip_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
    try:
        parsed_port = parsed.port
    except ValueError:
        parsed_port = None
    netloc = f"{ip_host}:{parsed_port}" if parsed_port is not None else ip_host
    return urlunparse((parsed.scheme, netloc, path, parsed.params, parsed.query, parsed.fragment))


async def _resolve_safe_image_fetch_target(
    url: str,
    *,
    connect_timeout: float,
) -> SafeImageFetchTarget | None:
    settings = get_settings()
    if not settings.image_inline_fetch_enabled:
        return None

    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    if parsed.username or parsed.password:
        return None
    hostname = parsed.hostname
    if not hostname:
        return None
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return None
    if host in _BLOCKED_LITERAL_HOSTS:
        return None

    allowed_hosts = settings.image_inline_allowed_hosts
    if allowed_hosts and host not in allowed_hosts:
        return None

    literal_ip = _parse_ip_literal(host)
    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            return None
        resolved_ips = [literal_ip.compressed]
    else:
        resolve_timeout = min(connect_timeout, _IMAGE_INLINE_TIMEOUT_SECONDS)
        resolved_ips = await _resolve_global_ips(host, timeout_seconds=resolve_timeout)
        if not resolved_ips:
            return None

    request_urls = tuple(_build_pinned_request_url(parsed, resolved_ip) for resolved_ip in resolved_ips)
    if not request_urls:
        return None

    try:
        parsed_port = parsed.port
    except ValueError:
        return None
    host_header = host if parsed_port in (None, 443) else f"{host}:{parsed_port}"
    return SafeImageFetchTarget(
        request_urls=request_urls,
        host_header=host_header,
        server_hostname=host,
    )


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


async def _resolve_global_ips(host: str, *, timeout_seconds: float) -> list[str] | None:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, proto=socket.IPPROTO_TCP),
            timeout=timeout_seconds,
        )
    except (OSError, asyncio.TimeoutError):
        return None
    if not infos:
        return None

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return None
        addr = sockaddr[0]
        ip = _parse_ip_literal(addr)
        if ip is None:
            return None
        if _is_disallowed_ip(ip):
            return None
        normalized_ip = ip.compressed
        if normalized_ip in seen:
            continue
        seen.add(normalized_ip)
        resolved_ips.append(normalized_ip)
    return resolved_ips or None


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_multicast:
        return True
    return not ip.is_global


class ImageFetchContent(Protocol):
    def iter_chunked(self, size: int) -> AsyncIterator[bytes]: ...


class ImageFetchResponse(Protocol):
    status: int
    headers: Mapping[str, str]
    content: ImageFetchContent


class ImageFetchSession(Protocol):
    def get(
        self,
        url: str,
        timeout: aiohttp.ClientTimeout,
        *,
        allow_redirects: bool = False,
        headers: Mapping[str, str] | None = None,
        server_hostname: str | None = None,
    ) -> AsyncContextManager[ImageFetchResponse]: ...


def _as_image_fetch_session(session: aiohttp.ClientSession) -> ImageFetchSession:
    return cast(ImageFetchSession, session)


async def stream_responses(
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    wire_api: str | None = None,
    raise_for_status: bool = False,
    session: aiohttp.ClientSession | None = None,
    upstream_stream_transport_override: str | None = None,
    cleanup_tasks: set[asyncio.Task[None]] | None = None,
    on_response_started: Callable[[], None] | None = None,
    codex_installation_id: str | None = None,
    diagnostics: ResponseDiagnostics | None = None,
) -> AsyncIterator[str]:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = build_responses_url(upstream_base, wire_api or "codex")
    pre_request_started_at = time.monotonic()
    # Keep a default total timeout so direct callers cannot hang forever before
    # response headers or the first SSE event. ProxyService stream attempts clamp
    # this further by installing per-attempt overrides from the remaining budget.
    request_total_timeout = _effective_stream_timeout(
        settings.proxy_request_budget_seconds,
        "total",
    )
    effective_connect_timeout = _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect")
    effective_idle_timeout = _effective_stream_timeout(settings.stream_idle_timeout_seconds, "idle")

    seen_terminal = False
    upstream_response_id: str | None = None
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    client_session = session or get_http_client().session
    egress = select_upstream_egress(account_id) if session is None else None
    upstream_proxy_url = egress.proxy_url if egress is not None else None
    payload_dict = payload.to_payload()
    if (wire_api or "codex") == "codex":
        apply_codex_installation_metadata(payload_dict, codex_installation_id)
    if settings.image_inline_fetch_enabled:
        payload_dict = await _inline_input_image_urls(
            payload_dict,
            _as_image_fetch_session(client_session),
            effective_connect_timeout,
        )
    transport_mode = _configured_stream_transport(
        transport=settings.upstream_stream_transport,
        transport_override=upstream_stream_transport_override,
    )
    transport = _resolve_stream_transport(
        transport=settings.upstream_stream_transport,
        transport_override=upstream_stream_transport_override,
        wire_api=wire_api,
        model=payload.model,
        headers=headers,
        has_image_generation_tool=_payload_uses_image_generation_tool(payload_dict),
    )
    if transport == "websocket":
        upstream_headers = _build_upstream_websocket_headers(
            headers,
            access_token,
            account_id,
            codex_installation_id=codex_installation_id,
        )
        method = "GET"
    else:
        upstream_headers = _build_upstream_headers(
            headers,
            access_token,
            account_id,
            codex_installation_id=codex_installation_id,
        )
        method = "POST"
    remaining_request_timeout = _remaining_total_timeout(
        request_total_timeout,
        pre_request_started_at,
        time.monotonic(),
    )
    timeout = aiohttp.ClientTimeout(
        total=remaining_request_timeout,
        sock_connect=effective_connect_timeout,
        sock_read=None,
    )
    started_at = time.monotonic()
    http_stream_diagnostics = _HTTPStreamDiagnostics(request_started_at=started_at)

    timing: ResponseTiming | None = None
    outcome = diagnostics or ResponseDiagnostics.from_headers(headers)

    def terminal_response_id() -> str | None:
        return upstream_response_id or get_request_id()

    async def _stream_via_http(
        current_headers: Mapping[str, str],
        current_timeout: aiohttp.ClientTimeout,
    ) -> AsyncIterator[str]:
        nonlocal status_code, error_code, error_message, seen_terminal, upstream_response_id, timing

        encoded = _compact_json(payload_dict) if session is None else None
        for attempt in (1, 2):
            timing = ResponseTiming(
                time.monotonic(),
                egress.route if egress is not None else "custom",
                pinned_port=egress.pinned_port if egress is not None else None,
            )
            body: _ResponseBodyOptions
            if encoded is not None:
                body = {"data": TimedJSONBody(encoded, timing), "trace_request_ctx": timing}
            else:
                body = {"json": payload_dict}
            response_context = _service_circuit_breaker_context(
                client_session.post(
                    url,
                    headers=current_headers,
                    timeout=current_timeout,
                    **body,
                    **_aiohttp_proxy_kwargs(upstream_proxy_url),
                ),
                settings=settings,
                account_id=account_id,
            )
            if attempt == 1:
                outcome.started = timing.started
            try:
                resp = await response_context.__aenter__()
                break
            except aiohttp.ClientConnectorError as exc:
                # A proxy CONNECT can succeed and then reset during TLS setup.
                # Never replay a POST on an established or unobserved connection.
                now = time.monotonic()
                remaining = _remaining_total_timeout(request_total_timeout, pre_request_started_at, now)
                if (
                    attempt != 1
                    or not timing.pinned_connect_pending()
                    or not isinstance(exc.os_error, ConnectionResetError)
                    or isinstance(exc, aiohttp.ClientSSLError)
                    or (remaining is not None and remaining < 1.0)
                ):
                    raise
                timing.report_connect_retry(now)
                await asyncio.sleep(0.15)
                remaining = _remaining_total_timeout(request_total_timeout, pre_request_started_at, time.monotonic())
                if remaining is not None and remaining <= 0.001:
                    raise
                current_timeout = aiohttp.ClientTimeout(total=remaining, sock_connect=effective_connect_timeout)
        assert timing is not None
        timing.headers_received = time.monotonic()
        response_headers = resp.headers if isinstance(resp, aiohttp.ClientResponse) else {}
        outcome.received(resp.status, response_headers.get("x-request-id"), response_headers.get("cf-ray"))
        if on_response_started is not None:
            on_response_started()
        response_context_exit_owned = False
        response_context_exited = False

        async def exit_response_context() -> None:
            nonlocal response_context_exited
            if response_context_exited:
                return
            response_context_exited = True
            await response_context.__aexit__(None, None, None)

        def transfer_chunk_read_and_response_close(task: asyncio.Task[bytes]) -> None:
            nonlocal response_context_exit_owned
            response_context_exit_owned = True
            task.cancel()

            async def reconcile() -> None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                finally:
                    await exit_response_context()

            reconciliation = asyncio.create_task(reconcile())
            _track_direct_transport_task(
                cast(asyncio.Task[object], reconciliation),
                cleanup_tasks=cleanup_tasks,
                label="late HTTP SSE chunk read and response close",
            )

        try:
            status_code = resp.status
            runtime = get_upstream_egress_runtime()
            connect_ms = elapsed(timing.connecting, timing.connected)
            if (
                runtime is not None
                and egress is not None
                and egress.pinned_port is None
                and connect_ms is not None
                and upstream_base == settings.upstream_base_url.rstrip("/")
                and 200 <= resp.status < 300
            ):
                runtime.observe_connection(egress.route, connect_ms)
            if resp.status >= 400:
                if raise_for_status:
                    error_payload = await _error_payload_from_response(resp, diagnostics=outcome)
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    raise ProxyResponseError(resp.status, error_payload)
                event = await _error_event_from_response(resp, diagnostics=outcome)
                error_code, error_message = _error_details_from_failed_event(event)
                yield format_sse_event(event)
                return

            async for event_block in _iter_sse_events(
                resp,
                effective_idle_timeout,
                settings.max_sse_event_bytes,
                diagnostics=http_stream_diagnostics,
                cleanup_tasks=cleanup_tasks,
                on_chunk_detach=transfer_chunk_read_and_response_close,
            ):
                if not timing.logged:
                    timing.report(status_code, http_stream_diagnostics.first_chunk_at, time.monotonic())
                event_block = _normalize_sse_event_block(event_block)
                event = parse_sse_event(event_block)
                if event:
                    http_stream_diagnostics.last_event_type = event.type
                    event_type = event.type
                    if event.response is not None and event.response.id and event.response.id != upstream_response_id:
                        upstream_response_id = event.response.id
                        outcome.response_id_seen(upstream_response_id)
                    outcome.observe(
                        event_type,
                        parse_sse_data_json(event_block) if event_type in ("error", "response.failed") else None,
                    )
                    if event_type in ("response.completed", "response.failed", "response.incomplete"):
                        seen_terminal = True
                yield event_block
                if seen_terminal:
                    break
        finally:
            if not response_context_exit_owned:
                await exit_response_context()

    _maybe_log_upstream_request_start(
        kind="responses",
        url=url,
        headers=upstream_headers,
        method=method,
        payload_summary=payload_dict,
        payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
        if settings.log_upstream_request_payload
        else None,
    )
    try:
        if transport == "websocket":
            try:
                async for event_block in _stream_responses_via_websocket(
                    payload_dict=payload_dict,
                    url=url,
                    headers=upstream_headers,
                    client_session=client_session,
                    effective_total_timeout=(remaining_request_timeout or settings.proxy_request_budget_seconds),
                    effective_connect_timeout=effective_connect_timeout,
                    effective_idle_timeout=effective_idle_timeout,
                    max_event_bytes=settings.max_sse_event_bytes,
                    raise_for_status=raise_for_status,
                    account_id=account_id,
                    proxy_url=upstream_proxy_url,
                    cleanup_tasks=cleanup_tasks,
                ):
                    if status_code is None:
                        status_code = 101
                    event = parse_sse_event(event_block)
                    if event:
                        event_type = event.type
                        if event.response is not None and event.response.id:
                            upstream_response_id = event.response.id
                        if event_type in ("response.completed", "response.failed", "response.incomplete"):
                            seen_terminal = True
                    yield event_block
                    if seen_terminal:
                        break
            except aiohttp.WSServerHandshakeError as exc:
                if not _should_fallback_to_http_after_websocket_handshake_error(transport_mode, exc):
                    error_payload = _error_payload_from_websocket_handshake_error(exc)
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    status_code = exc.status
                    if error_message is None:
                        error_message = exc.message or str(exc)
                    if error_code is None:
                        error_code = "upstream_error"
                    if raise_for_status:
                        raise ProxyResponseError(exc.status, error_payload) from exc
                    yield format_sse_event(
                        response_failed_event(error_code, error_message, response_id=terminal_response_id())
                    )
                    return

                logger.warning(
                    "upstream_websocket_handshake_rejected request_id=%s status=%s target=%s retrying_transport=http",
                    get_request_id(),
                    exc.status,
                    _summarize_upstream_target(url),
                )
                _maybe_log_upstream_request_complete(
                    kind="responses",
                    url=url,
                    headers=upstream_headers,
                    method=method,
                    started_at=started_at,
                    status_code=exc.status,
                    error_code="upstream_websocket_handshake_rejected",
                    error_message=str(exc),
                )

                transport = "http"
                upstream_headers = _build_upstream_headers(
                    headers,
                    access_token,
                    account_id,
                    codex_installation_id=codex_installation_id,
                )
                method = "POST"
                remaining_request_timeout = _remaining_total_timeout(
                    request_total_timeout,
                    pre_request_started_at,
                    time.monotonic(),
                )
                timeout = aiohttp.ClientTimeout(
                    total=remaining_request_timeout,
                    sock_connect=effective_connect_timeout,
                    sock_read=None,
                )
                started_at = time.monotonic()
                _maybe_log_upstream_request_start(
                    kind="responses",
                    url=url,
                    headers=upstream_headers,
                    method=method,
                    payload_summary=payload_dict,
                    payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
                    if settings.log_upstream_request_payload
                    else None,
                )
                async for event_block in _stream_via_http(upstream_headers, timeout):
                    yield event_block
        else:
            async for event_block in _stream_via_http(upstream_headers, timeout):
                yield event_block
    except ProxyResponseError as exc:
        status_code = exc.status_code
        raise
    except StreamIdleTimeoutError:
        error_code = "stream_idle_timeout"
        error_message = "Upstream stream idle timeout"
        _maybe_log_http_stream_idle_timeout(
            settings=settings,
            url=url,
            headers=upstream_headers,
            diagnostics=http_stream_diagnostics,
            idle_timeout_seconds=effective_idle_timeout,
        )
        yield format_sse_event(
            response_failed_event(
                "stream_idle_timeout",
                "Upstream stream idle timeout",
                response_id=terminal_response_id(),
            ),
        )
        return
    except StreamEventTooLargeError as exc:
        error_code = "stream_event_too_large"
        error_message = str(exc)
        yield format_sse_event(
            response_failed_event(
                "stream_event_too_large",
                str(exc),
                response_id=terminal_response_id(),
            ),
        )
        return
    except CircuitBreakerOpenError:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        yield format_sse_event(
            response_failed_event("upstream_unavailable", error_message, response_id=terminal_response_id()),
        )
        return
    except aiohttp.ClientError as exc:
        error_code = (
            "upstream_connect_timeout"
            if isinstance(exc, UpstreamWebSocketConnectTimeoutError)
            else "upstream_unavailable"
        )
        logger.warning("Direct Responses upstream transport failed", exc_info=True)
        error_message = "Upstream connection failed"
        status_code = 502
        yield format_sse_event(
            response_failed_event(error_code, error_message, response_id=terminal_response_id()),
        )
        return
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        if isinstance(exc, aiohttp.ClientError):
            error_code = "upstream_unavailable"
            logger.warning("Direct Responses upstream transport timed out", exc_info=True)
            error_message = "Upstream connection timed out"
            yield format_sse_event(
                response_failed_event("upstream_unavailable", error_message, response_id=terminal_response_id()),
            )
            return
        error_code = "upstream_request_timeout"
        error_message = "Proxy request budget exhausted"
        yield format_sse_event(
            response_failed_event(
                "upstream_request_timeout",
                "Proxy request budget exhausted",
                response_id=terminal_response_id(),
            ),
        )
        return
    except Exception:
        error_code = "upstream_error"
        logger.warning("Direct Responses upstream stream failed", exc_info=True)
        error_message = "Upstream request failed"
        yield format_sse_event(
            response_failed_event("upstream_error", error_message, response_id=terminal_response_id())
        )
        return
    else:
        if not seen_terminal:
            error_code = "stream_incomplete"
            error_message = "Upstream closed stream without completion"
            yield format_sse_event(
                response_failed_event(
                    "stream_incomplete",
                    "Upstream closed stream without completion",
                    response_id=terminal_response_id(),
                ),
            )
    finally:
        if timing is not None:
            timing.report(status_code, http_stream_diagnostics.first_chunk_at, None)
            outcome.close(error_code)
        _maybe_log_upstream_request_complete(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            started_at=started_at,
            status_code=status_code,
            error_code=error_code,
            error_message=error_message,
        )


def push_stream_timeout_overrides(
    *,
    connect_timeout_seconds: float | None = None,
    idle_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[
    float | None,
    float | None,
    float | None,
]:
    previous = (
        _STREAM_CONNECT_TIMEOUT_OVERRIDE.get(),
        _STREAM_IDLE_TIMEOUT_OVERRIDE.get(),
        _STREAM_TOTAL_TIMEOUT_OVERRIDE.get(),
    )
    _STREAM_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout_seconds)
    _STREAM_IDLE_TIMEOUT_OVERRIDE.set(idle_timeout_seconds)
    _STREAM_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout_seconds)
    return previous


def pop_stream_timeout_overrides(
    tokens: tuple[
        float | None,
        float | None,
        float | None,
    ],
) -> None:
    connect_timeout, idle_timeout, total_timeout = tokens
    _STREAM_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout)
    _STREAM_IDLE_TIMEOUT_OVERRIDE.set(idle_timeout)
    _STREAM_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout)


@contextlib.contextmanager
def override_stream_timeouts(
    *,
    connect_timeout_seconds: float | None = None,
    idle_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
):
    tokens = push_stream_timeout_overrides(
        connect_timeout_seconds=connect_timeout_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        total_timeout_seconds=total_timeout_seconds,
    )
    try:
        yield
    finally:
        pop_stream_timeout_overrides(tokens)


def push_compact_timeout_overrides(
    *,
    connect_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[contextvars.Token[float | None], contextvars.Token[float | None]]:
    return (
        _COMPACT_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout_seconds),
        _COMPACT_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout_seconds),
    )


def pop_compact_timeout_overrides(
    tokens: tuple[contextvars.Token[float | None], contextvars.Token[float | None]],
) -> None:
    connect_token, total_token = tokens
    _COMPACT_CONNECT_TIMEOUT_OVERRIDE.reset(connect_token)
    _COMPACT_TOTAL_TIMEOUT_OVERRIDE.reset(total_token)


def push_transcribe_timeout_overrides(
    *,
    connect_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[contextvars.Token[float | None], contextvars.Token[float | None]]:
    return (
        _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout_seconds),
        _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout_seconds),
    )


def pop_transcribe_timeout_overrides(
    tokens: tuple[contextvars.Token[float | None], contextvars.Token[float | None]],
) -> None:
    connect_token, total_token = tokens
    _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE.reset(connect_token)
    _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE.reset(total_token)


async def compact_responses(
    payload: ResponsesCompactRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    wire_api: str | None = None,
    session: aiohttp.ClientSession | None = None,
    codex_installation_id: str | None = None,
) -> CompactResponsePayload:
    transport = _CompactCommandTransport(
        payload=payload,
        headers=headers,
        access_token=access_token,
        account_id=account_id,
        base_url=base_url,
        wire_api=wire_api or "codex",
        session=session or get_http_client().session,
        proxy_url=None if session is not None else select_upstream_egress(account_id).proxy_url,
        codex_installation_id=codex_installation_id,
    )
    return await transport.execute()


def _is_retryable_compact_status(status_code: int) -> bool:
    return status_code in {401, 500, 502, 503, 504}


@dataclass(slots=True)
class _CompactCommandTransport:
    payload: ResponsesCompactRequest
    headers: Mapping[str, str]
    access_token: str
    account_id: str | None
    base_url: str | None
    wire_api: str
    session: aiohttp.ClientSession
    proxy_url: str | None = None
    codex_installation_id: str | None = None

    async def execute(self) -> CompactResponsePayload:
        settings = get_settings()
        upstream_base = (self.base_url or settings.upstream_base_url).rstrip("/")
        url = build_compact_responses_url(upstream_base, self.wire_api)
        upstream_headers = _build_upstream_headers(
            self.headers,
            self.access_token,
            self.account_id,
            accept="application/json",
            codex_installation_id=self.codex_installation_id,
        )
        pre_request_started_at = time.monotonic()
        compact_timeout_seconds = _effective_compact_total_timeout(settings.upstream_compact_timeout_seconds)
        effective_connect_timeout = _effective_compact_connect_timeout(settings.upstream_connect_timeout_seconds)
        payload_dict = self.payload.to_payload()
        payload_dict.pop("client_metadata", None)
        if settings.image_inline_fetch_enabled:
            payload_dict = await _inline_input_image_urls(
                payload_dict,
                _as_image_fetch_session(self.session),
                effective_connect_timeout,
            )
        now = time.monotonic()
        compact_timeout_seconds = _remaining_total_timeout(
            compact_timeout_seconds,
            pre_request_started_at,
            now,
        )
        effective_connect_timeout = max(
            0.001,
            _remaining_total_timeout(
                effective_connect_timeout,
                pre_request_started_at,
                now,
            )
            or effective_connect_timeout,
        )
        timeout = aiohttp.ClientTimeout(
            total=compact_timeout_seconds,
            sock_connect=effective_connect_timeout,
            sock_read=compact_timeout_seconds,
        )
        started_at = time.monotonic()
        status_code: int | None = None
        error_code: str | None = None
        error_message: str | None = None
        failure_phase: str | None = None
        payload_object: str | None = None
        failure_detail: str | None = None
        failure_exception_type: str | None = None
        retryable_same_contract: bool | None = None
        _maybe_log_upstream_request_start(
            kind="responses_compact",
            url=url,
            headers=upstream_headers,
            method="POST",
            payload_summary=payload_dict,
            payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
            if settings.log_upstream_request_payload
            else None,
        )
        try:
            async with _service_circuit_breaker_context(
                self.session.post(
                    url,
                    json=payload_dict,
                    headers=upstream_headers,
                    timeout=timeout,
                    **_aiohttp_proxy_kwargs(self.proxy_url),
                ),
                settings=settings,
                account_id=self.account_id,
            ) as resp:
                status_code = resp.status
                if resp.status >= 400:
                    error_payload = await _error_payload_from_response(resp)
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    failure_phase = "status"
                    failure_detail = error_message
                    retryable_same_contract = _is_retryable_compact_status(resp.status)
                    raise ProxyResponseError(
                        resp.status,
                        error_payload,
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        upstream_status_code=resp.status,
                    )
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = "upstream_unavailable"
                    error_message = message
                    failure_phase = "body_read"
                    failure_detail = message
                    failure_exception_type = type(exc).__name__
                    retryable_same_contract = True
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_unavailable", message),
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=resp.status,
                    ) from exc
                except Exception as exc:
                    error_code = "upstream_error"
                    error_message = "Invalid JSON from upstream"
                    failure_phase = "parse"
                    failure_detail = str(exc) or error_message
                    failure_exception_type = type(exc).__name__
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_error", "Invalid JSON from upstream"),
                        failure_phase=failure_phase,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=resp.status,
                    ) from exc
                parsed = parse_compact_response_payload(data)
                if parsed:
                    payload_object = parsed.object
                    return parsed
                error_code = "upstream_error"
                error_message = "Unexpected upstream payload"
                failure_phase = "parse"
                failure_detail = f"payload_type={type(data).__name__}"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Unexpected upstream payload"),
                    failure_phase=failure_phase,
                    failure_detail=failure_detail,
                    upstream_status_code=resp.status,
                )
        except ProxyResponseError as exc:
            if error_code is None and error_message is None:
                error_code, error_message = _error_details_from_envelope(exc.payload)
            failure_phase = failure_phase or exc.failure_phase
            failure_detail = failure_detail or exc.failure_detail
            failure_exception_type = failure_exception_type or exc.failure_exception_type
            if retryable_same_contract is None:
                retryable_same_contract = exc.retryable_same_contract
            raise
        except CircuitBreakerOpenError as exc:
            error_code = "upstream_unavailable"
            error_message = "Upstream circuit breaker is open"
            failure_phase = "connect"
            failure_detail = str(exc)
            failure_exception_type = type(exc).__name__
            retryable_same_contract = True
            raise ProxyResponseError(
                503,
                openai_error("upstream_unavailable", error_message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            message = str(exc) or "Request to upstream timed out"
            error_code = "upstream_unavailable"
            error_message = message
            failure_phase = "connect"
            failure_detail = message
            failure_exception_type = type(exc).__name__
            retryable_same_contract = True
            raise ProxyResponseError(
                502,
                openai_error("upstream_unavailable", message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        finally:
            _maybe_log_upstream_request_complete(
                kind="responses_compact",
                url=url,
                headers=upstream_headers,
                method="POST",
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
                failure_phase=failure_phase,
                payload_object=payload_object,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                retryable_same_contract=retryable_same_contract,
            )


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    codex_installation_id: str | None = None,
) -> dict[str, JsonValue]:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/transcribe"
    upstream_headers = _build_upstream_transcribe_headers(
        headers,
        access_token,
        account_id,
        codex_installation_id=codex_installation_id,
    )

    effective_total_timeout = _effective_transcribe_total_timeout(
        settings.transcription_request_budget_seconds,
    )
    effective_connect_timeout = _effective_transcribe_connect_timeout(settings.upstream_connect_timeout_seconds)
    timeout = aiohttp.ClientTimeout(
        total=effective_total_timeout,
        sock_connect=effective_connect_timeout,
        sock_read=effective_total_timeout,
    )

    normalized_filename = filename.strip() if filename else ""
    if not normalized_filename:
        normalized_filename = "audio.wav"
    normalized_content_type = content_type.strip() if content_type else ""
    if not normalized_content_type:
        normalized_content_type = "application/octet-stream"

    form = aiohttp.FormData()
    form.add_field(
        "file",
        audio_bytes,
        filename=normalized_filename,
        content_type=normalized_content_type,
    )
    if prompt is not None:
        form.add_field("prompt", prompt)

    client_session = session or get_http_client().session
    egress = select_upstream_egress(account_id) if session is None else None
    upstream_proxy_url = egress.proxy_url if egress is not None else None
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    metadata = _summarize_transcription_payload(
        filename=normalized_filename,
        content_type=normalized_content_type,
        prompt=prompt,
        audio_bytes=audio_bytes,
    )
    _maybe_log_upstream_request_start(
        kind="transcribe",
        url=url,
        headers=upstream_headers,
        method="POST",
        payload_summary=json.dumps(metadata, ensure_ascii=True, separators=(",", ":")),
        payload_json=json.dumps(metadata, ensure_ascii=True, separators=(",", ":"))
        if settings.log_upstream_request_payload
        else None,
    )
    try:
        async with _service_circuit_breaker_context(
            client_session.post(
                url,
                data=form,
                headers=upstream_headers,
                timeout=timeout,
                **_aiohttp_proxy_kwargs(upstream_proxy_url),
            ),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            if resp.status >= 400:
                error_payload = await _error_payload_from_response(resp)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload)
            try:
                data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                ) from exc
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                ) from exc
            if isinstance(data, dict):
                return data
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
            )
    except ProxyResponseError as exc:
        if error_code is None and error_message is None:
            error_code, error_message = _error_details_from_envelope(exc.payload)
        raise
    except CircuitBreakerOpenError as exc:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        raise ProxyResponseError(
            503,
            openai_error("upstream_unavailable", error_message),
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        message = str(exc) or "Request to upstream timed out"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
        ) from exc
    finally:
        _maybe_log_upstream_request_complete(
            kind="transcribe",
            url=url,
            headers=upstream_headers,
            method="POST",
            started_at=started_at,
            status_code=status_code,
            error_code=error_code,
            error_message=error_message,
        )
