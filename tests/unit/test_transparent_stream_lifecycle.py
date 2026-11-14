from __future__ import annotations

from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest

from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.observability import _log_http_bridge_stream_failure
from app.modules.proxy._service.support import _HTTPBridgeSession, _WebSocketRequestState

pytestmark = pytest.mark.unit


def _request(*, sent_at: float, transport: str = "http") -> _WebSocketRequestState:
    state = _WebSocketRequestState(
        request_id="private-request-id",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=sent_at,
        awaiting_response_created=True,
    )
    if transport == "http":
        state.http_bridge_send_completed_at = sent_at
    else:
        state.websocket_send_completed_at = sent_at
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_local_wakeup_does_not_restart_silence(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    state = _request(sent_at=100.0, transport=transport)
    pending = deque([state])
    kwargs = dict(pending_lock=anyio.Lock(), proxy_request_budget_seconds=7200.0, stream_idle_timeout_seconds=300.0)
    monkeypatch.setattr(proxy_service.time, "monotonic", lambda: 399.0)
    first = await service._next_websocket_receive_timeout(pending, **kwargs)
    assert first is not None and first.timeout_seconds == 1.0
    pending.append(_request(sent_at=399.0, transport=transport))
    monkeypatch.setattr(proxy_service.time, "monotonic", lambda: 400.0)
    expired = await service._next_websocket_receive_timeout(pending, **kwargs)
    assert expired is not None and expired.timeout_seconds == 0.0
    assert expired.error_code == "stream_idle_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_only_upstream_activity_refreshes_idle_not_total_budget(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    state = _request(sent_at=100.0, transport=transport)
    monkeypatch.setattr(proxy_service.time, "monotonic", lambda: 500.0)
    timeout = await service._next_websocket_receive_timeout(
        deque([state]),
        pending_lock=anyio.Lock(),
        proxy_request_budget_seconds=7200.0,
        stream_idle_timeout_seconds=300.0,
        upstream_last_received_at=499.0,
    )
    assert timeout is not None and timeout.timeout_seconds == 299.0
    assert timeout.error_code == "stream_idle_timeout"  # No hidden 120-second cutoff.
    state.request_deadline_at = 501.0
    timeout = await service._next_websocket_receive_timeout(
        deque([state]),
        pending_lock=anyio.Lock(),
        proxy_request_budget_seconds=7200.0,
        stream_idle_timeout_seconds=300.0,
        upstream_last_received_at=499.0,
    )
    assert timeout is not None and timeout.timeout_seconds == 1.0
    assert timeout.error_code == "upstream_request_timeout"


@pytest.mark.asyncio
async def test_new_turn_on_old_idle_socket_gets_full_silence_window(monkeypatch: pytest.MonkeyPatch) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    monkeypatch.setattr(proxy_service.time, "monotonic", lambda: 1000.0)
    timeout = await service._next_websocket_receive_timeout(
        deque([_request(sent_at=1000.0)]),
        pending_lock=anyio.Lock(),
        proxy_request_budget_seconds=7200.0,
        stream_idle_timeout_seconds=300.0,
        upstream_last_received_at=100.0,
    )
    assert timeout is not None and timeout.timeout_seconds == 300.0


@pytest.mark.parametrize(
    ("created", "first_event", "injected", "expected_phase", "expected_anchor"),
    [
        (False, None, False, "awaiting_first_event", "client"),
        (False, 101.0, True, "events_without_response", "proxy"),
        (True, 101.0, False, "response_started", "client"),
    ],
)
def test_failure_diagnostics_are_warning_level_and_prompt_safe(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    created: bool,
    first_event: float | None,
    injected: bool,
    expected_phase: str,
    expected_anchor: str,
) -> None:
    monkeypatch.setattr(proxy_service.time, "monotonic", lambda: 105.0)
    state = _request(sent_at=100.0)
    state.previous_response_id = "private-continuation"
    state.response_id = "private-response" if created else None
    state.proxy_injected_previous_response_id = injected
    state.http_bridge_upstream_first_event_at = first_event
    state.request_text = "private-prompt-body"
    session = cast(
        _HTTPBridgeSession,
        SimpleNamespace(
            key=proxy_service._HTTPBridgeSessionKey("prompt_cache", "private-affinity", None),
            account=SimpleNamespace(id="test-account"),
            request_model="gpt-5.4",
            pending_requests=deque([state]),
            upstream_reconnect_count=2,
            upstream_control=proxy_service._WebSocketUpstreamControl(last_received_at=101.0),
        ),
    )
    _log_http_bridge_stream_failure(session, state, error_code="stream_idle_timeout")
    assert f"phase={expected_phase}" in caplog.text
    assert f"anchor={expected_anchor}" in caplog.text
    assert "reconnect_count=2" in caplog.text and "pending=1" in caplog.text
    assert "send_age_ms=5000" in caplog.text and "last_event_age_ms=4000" in caplog.text
    assert "private-" not in caplog.text
