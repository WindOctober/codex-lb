"""Bounded diagnostics for one direct HTTP Responses attempt."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256

from app.core.openai.upstream_error_sanitization import (
    UpstreamErrorDiagnostics,
    upstream_error_diagnostics,
)
from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_mapping
from app.core.utils.request_id import get_request_id

logger = logging.getLogger("app.core.clients.response_timing")
_TRACE_ID = re.compile(
    r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|req_[a-zA-Z0-9_-]{1,80})"
)
_EDGE_ID = re.compile(r"[0-9a-fA-F]{16,32}(?:-[A-Z]{3})?")
_EVENT_TYPE = re.compile(r"response\.[a-z_]+(?:\.[a-z_]+){0,3}")
_TERMINAL = frozenset({"error", "response.failed", "response.completed", "response.incomplete"})


def _digest(value: str) -> str:
    return "sha256:" + sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


def trace_id(value: str | None) -> str:
    if not value:
        return "missing"
    return value if _TRACE_ID.fullmatch(value) else _digest(value)


def _turn_hash(headers: Mapping[str, str]) -> str:
    raw = next((v for k, v in headers.items() if k.lower() == "x-codex-turn-metadata"), None)
    if not raw:
        return "missing"
    try:
        metadata = json.loads(raw)
    except (ValueError, RecursionError):
        return "missing"
    turn = metadata.get("turn_id") if isinstance(metadata, dict) else None
    return _digest(turn) if isinstance(turn, str) and turn.strip() else "missing"


@dataclass(slots=True)
class ResponseDiagnostics:
    request_id: str
    turn_hash: str
    upstream_request_id: str = "missing"
    cf_ray: str = "missing"
    response_hash: str = "missing"
    status: int | None = None
    started: float = field(default_factory=time.monotonic)
    previous: str = "none"
    events: int = 0
    text_seen: bool = False
    finished: bool = False
    failure: str | None = None

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> ResponseDiagnostics:
        return cls(trace_id(get_request_id()), _turn_hash(headers))

    def received(self, status: int, request_id: str | None, cf_ray: str | None = None) -> None:
        self.status = status
        self.upstream_request_id = trace_id(request_id)
        if cf_ray:
            self.cf_ray = cf_ray if _EDGE_ID.fullmatch(cf_ray) else _digest(cf_ray)

    def response_id_seen(self, response_id: str) -> None:
        self.response_hash = _digest(response_id)

    def reject(self, body: JsonValue) -> None:
        error = body.get("error") if is_json_mapping(body) else None
        detail = error if is_json_mapping(error) else body
        self._finish("http_error", upstream_error_diagnostics(detail if is_json_mapping(detail) else {}))

    def observe(self, event_type: str, payload: Mapping[str, JsonValue] | None = None) -> None:
        if self.finished:
            return
        if event_type in _TERMINAL:
            error = None
            if event_type in {"error", "response.failed"}:
                source = payload or {}
                response = source.get("response")
                if event_type == "response.failed" and is_json_mapping(response):
                    source = response
                detail = source.get("error")
                # A flat error event uses "type" for the event name, not the provider error type.
                if not is_json_mapping(detail):
                    detail = {"code": source.get("code"), "message": source.get("message")}
                error = upstream_error_diagnostics(detail)
            self._finish(event_type, error)
            return
        self.events += 1
        if event_type in {"response.output_text.delta", "response.refusal.delta"}:
            self.text_seen = True
        self.previous = event_type if len(event_type) <= 64 and _EVENT_TYPE.fullmatch(event_type) else "other"

    def close(self, error_code: str | None) -> None:
        if not self.finished:
            self._finish("transport_error" if error_code else "closed_without_terminal")

    def _finish(self, event: str, error: UpstreamErrorDiagnostics | None = None) -> None:
        if self.finished:
            return
        self.finished = True
        if self.status is None:
            phase = "before_headers"
        elif self.status >= 400:
            phase = "http_rejection"
        elif not self.events:
            phase = "first_event"
        else:
            phase = "after_text" if self.text_seen else "before_text"
        fields = (
            f"request_id={self.request_id} turn_hash={self.turn_hash} upstream_request_id={self.upstream_request_id} "
            f"cf_ray={self.cf_ray} response_hash={self.response_hash} "
            f"http_status={self.status} event={event} phase={phase} previous_event={self.previous} "
            f"prior_events={self.events} elapsed_ms={round((time.monotonic() - self.started) * 1000)}"
        )
        if error is not None:
            fields = f"{fields} {error.summary()}"
            self.failure = fields
        logger.info("responses_http_outcome %s", fields)

    def history_message(self, message: str | None) -> str | None:
        if self.failure is None:
            return message
        label = "Request blocked." if message == "Request blocked." else "Upstream request failed"
        return f"{label} [{self.failure}]"
