from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.core.clients.proxy import _is_native_codex_request
from app.core.clients.proxy_websocket import WebsocketsResponsesWebSocket, _websocket_close_category
from app.core.config.settings import Settings
from app.core.openai.requests import ResponsesRequest
from app.db.models import DashboardSettings
from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.transport_policy import _http_upstream_transport_override
from app.modules.proxy.load_balancer import AccountSelection
from tests.unit.test_proxy_utils import (
    _make_account,
    _make_proxy_settings,
    _repo_factory,
    _RequestLogsRecorder,
    _SettingsCache,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("headers", "native"),
    [
        ({"Originator": "codex_vscode"}, True),
        ({"User-Agent": "codex_vscode/0.153.0"}, True),
        ({"User-Agent": "codex_cli_rs/0.153.0"}, True),
        ({"User-Agent": "codex-tui/0.153.0"}, True),
        ({"User-Agent": "codex_sdk_ts/1.0"}, True),
        ({"x-codex-turn-state": "opaque", "session_id": "sticky"}, False),
        ({"originator": "sdk", "User-Agent": "python-httpx/1"}, False),
    ],
)
def test_native_identity_excludes_continuity_only(headers: dict[str, str], native: bool) -> None:
    assert _is_native_codex_request(headers) is native


@pytest.mark.parametrize(
    ("dashboard", "base", "native", "expected"),
    [
        ("default", "auto", True, "http"),
        ("auto", "websocket", True, "http"),
        ("default", "websocket", True, "websocket"),
        ("websocket", "auto", True, "websocket"),
        ("http", "websocket", True, "http"),
        ("default", "auto", False, None),
    ],
)
def test_native_http_override_precedence(dashboard: str, base: str, native: bool, expected: str | None) -> None:
    headers = {"originator": "codex_vscode"} if native else {"x-codex-turn-state": "opaque"}
    assert (
        _http_upstream_transport_override(
            headers,
            cast(DashboardSettings, SimpleNamespace(upstream_stream_transport=dashboard)),
            cast(Settings, SimpleNamespace(upstream_stream_transport=base)),
        )
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code", [None, "stream_idle_timeout", "stream_incomplete", "upstream_unavailable", "upstream_error"]
)
async def test_native_http_bypasses_bridge_and_never_replays_ambiguous_failure(
    monkeypatch: pytest.MonkeyPatch, code: str | None
) -> None:
    settings = _make_proxy_settings(log_proxy_service_tier_trace=False)
    settings.upstream_stream_transport = "auto"
    settings.http_responses_session_bridge_enabled = True
    settings.http_responses_session_bridge_prompt_cache_idle_ttl_seconds = 60.0
    service = proxy_service.ProxyService(_repo_factory(_RequestLogsRecorder()))
    account = _make_account("native-http-parity")
    monkeypatch.setattr(proxy_service, "get_settings_cache", lambda: _SettingsCache(settings))
    base_settings = Settings(_env_file=None, http_responses_session_bridge_enabled=True)
    monkeypatch.setattr(proxy_service, "get_settings", lambda: base_settings)
    monkeypatch.setattr(
        service._load_balancer,
        "select_account",
        AsyncMock(return_value=AccountSelection(account=account, error_message=None)),
    )
    monkeypatch.setattr(service, "_ensure_fresh", AsyncMock(return_value=account))
    monkeypatch.setattr(service, "_settle_stream_api_key_usage", AsyncMock(return_value=True))
    health_failure = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "record_error", health_failure)
    bridge_open = AsyncMock(side_effect=AssertionError("native HTTP must not open upstream WebSocket"))
    monkeypatch.setattr(service, "_open_upstream_websocket_with_budget", bridge_open)
    submissions: list[str | None] = []

    async def upstream(payload: ResponsesRequest, *_args: Any, **kwargs: Any):
        submissions.append(kwargs.get("upstream_stream_transport_override"))
        assert payload.previous_response_id is None
        if code is None:
            event = {"type": "response.completed", "response": {"id": "resp_native_http", "status": "completed"}}
        else:
            event = {
                "type": "response.failed",
                "response": {
                    "id": "resp_native_http",
                    "status": "failed",
                    "error": {"code": code, "type": "server_error", "message": "synthetic transport failure"},
                },
            }
        yield "data: " + json.dumps(event) + "\n\n"

    monkeypatch.setattr(proxy_service, "core_stream_responses", upstream)
    payload = ResponsesRequest(model="gpt-5.4", instructions="test", input=[], stream=True, prompt_cache_key="sticky")
    chunks = [
        chunk
        async for chunk in service.stream_http_responses(
            payload, {"originator": "codex_vscode", "session_id": "sticky", "x-codex-turn-state": "opaque"}
        )
    ]
    assert (code or "response.completed") in "".join(chunks)
    assert submissions == ["http"]
    bridge_open.assert_not_awaited()
    health_failure.assert_not_awaited()


@pytest.mark.parametrize(
    ("received", "sent", "peer_first", "category"),
    [
        (None, Close(1011, "keepalive ping timeout secret"), None, "local_keepalive_timeout"),
        (
            Close(1011, "keepalive ping timeout secret"),
            Close(1011, "keepalive ping timeout secret"),
            True,
            "peer_close",
        ),
        (Close(1011, "secret"), Close(1011, "keepalive ping timeout secret"), False, "local_keepalive_timeout"),
        (None, None, None, "connection_lost"),
    ],
)
@pytest.mark.asyncio
async def test_websocket_close_diagnostics_are_safe(
    received: Close | None,
    sent: Close | None,
    peer_first: bool | None,
    category: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = ConnectionClosedError(received, sent, peer_first)
    assert _websocket_close_category(exc) == category
    adapter = WebsocketsResponsesWebSocket(cast(Any, SimpleNamespace(recv=AsyncMock(side_effect=exc))))
    message = await adapter.receive()
    assert message.kind == "error"
    assert category in caplog.text
    assert "secret" not in caplog.text
    assert "secret" not in (message.error or "")
