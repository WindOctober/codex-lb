from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from aiohttp import web
from fastapi import FastAPI

from app.core.clients.proxy_websocket import UpstreamWebSocketMessage
from app.core.config.settings import get_settings
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_isolated_native_backend_uses_real_http_without_bridge_or_replay(
    app_instance: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submissions: list[str] = []

    async def respond(request: web.Request) -> web.StreamResponse:
        assert request.method == "POST"
        assert "upgrade" not in request.headers
        payload = await request.json()
        mode = payload["instructions"]
        submissions.append(mode)
        assert not payload.get("previous_response_id")
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        if mode == "silent":
            await asyncio.sleep(0.3)
            return stream
        if mode == "closed":
            await stream.write_eof()
            return stream
        if mode == "failure":
            event = {
                "type": "response.failed",
                "response": {
                    "id": "resp_native_test",
                    "status": "failed",
                    "error": {"code": "upstream_unavailable", "type": "server_error", "message": "test"},
                },
            }
        else:
            # Scaled long generation: real upstream SSE comments, no model
            # output for longer than the configured event-idle threshold.
            for _ in range(8):
                await stream.write(b": upstream heartbeat\n\n")
                await asyncio.sleep(0.04)
            event = {
                "type": "response.completed",
                "response": {
                    "id": "resp_native_test",
                    "status": "completed",
                    "output": [],
                    "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1},
                },
            }
        await stream.write(("data: " + json.dumps(event) + "\n\n").encode())
        await stream.write_eof()
        return stream

    upstream = web.Application()
    upstream.router.add_route("*", "/backend-api/codex/responses", respond)
    runner = web.AppRunner(upstream)
    await runner.setup()
    upstream_listener = socket.socket()
    upstream_listener.bind(("127.0.0.1", 0))
    upstream_port = upstream_listener.getsockname()[1]
    await web.SockSite(runner, upstream_listener).start()
    monkeypatch.setenv("CODEX_LB_UPSTREAM_BASE_URL", f"http://127.0.0.1:{upstream_port}")
    monkeypatch.setenv("CODEX_LB_UPSTREAM_STREAM_TRANSPORT", "auto")
    monkeypatch.setenv("CODEX_LB_UPSTREAM_EGRESS_MODE", "direct")
    monkeypatch.setenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("CODEX_LB_CODEX_SESSION_RISK_ROUTING_ENABLED", "false")
    monkeypatch.setenv("CODEX_LB_STREAM_IDLE_TIMEOUT_SECONDS", "0.15")
    monkeypatch.setenv("CODEX_LB_HTTP_RESPONSES_STREAM_REQUEST_BUDGET_SECONDS", "4")
    get_settings.cache_clear()
    service = get_proxy_service_for_app(app_instance)
    account = Account(
        id="native-http-backend-test",
        email="test@example.invalid",
        plan_type="plus",
        access_token_encrypted=service._encryptor.encrypt("test-token"),
        refresh_token_encrypted=b"unused",
        id_token_encrypted=b"unused",
        last_refresh=datetime.now(timezone.utc),
        status=AccountStatus.ACTIVE,
    )
    async with SessionLocal() as db:
        db.add(account)
        await db.commit()
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", AsyncMock(return_value=account))
    bridge_open = AsyncMock(side_effect=AssertionError("native HTTP entered WebSocket bridge"))
    monkeypatch.setattr(service, "_open_upstream_websocket_with_budget", bridge_open)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {2455, 2456} and upstream_port not in {2455, 2456}
    server = uvicorn.Server(uvicorn.Config(app_instance, host="127.0.0.1", port=port, log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if serving.done():
                    await serving
                    pytest.fail("isolated backend did not start")
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            assert (await client.get("/health/live")).status_code == 200
            assert (await client.get("/api/dashboard/bridge-runtime")).status_code == 200
            for mode, expected in [
                ("long", "response.completed"),
                ("closed", "stream_incomplete"),
                ("failure", "upstream_unavailable"),
                ("silent", "stream_idle_timeout"),
            ]:
                before = len(submissions)
                async with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={"originator": "codex_vscode", "user-agent": "codex_vscode/0.153.0"},
                    json={
                        "model": "gpt-5.4",
                        "instructions": mode,
                        "input": "test",
                        "stream": True,
                        "prompt_cache_key": f"native-http-{mode}",
                    },
                ) as response:
                    assert response.status_code == 200
                    assert "x-codex-turn-state" not in response.headers
                    chunks = []
                    iterator = response.aiter_text().__aiter__()
                    while True:
                        try:
                            async with asyncio.timeout(0.25):
                                chunks.append(await anext(iterator))
                        except StopAsyncIteration:
                            break
                    body = "".join(chunks)
                assert expected in body, body
                if mode == "long":
                    assert ": upstream heartbeat" in body
                assert len(submissions) == before + 1
            bridge_open.assert_not_awaited()
            assert not service._http_bridge_sessions
            assert (await client.get("/health/live")).status_code == 200
            print(f"native backend port={port}, upstream={upstream_port}: HTTP/comments/close/failure/idle passed")
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        listener.close()
        await runner.cleanup()


class _ControlledUpstream:
    def __init__(self) -> None:
        self.messages: asyncio.Queue[UpstreamWebSocketMessage] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.producers: list[asyncio.Task[None]] = []
        self.closed = False

    def response_header(self, _name: str) -> None:
        return None

    def _event(self, payload: dict[str, Any]) -> None:
        self.messages.put_nowait(UpstreamWebSocketMessage(kind="text", text=json.dumps(payload)))

    async def send_text(self, text: str) -> None:
        payload = json.loads(text)
        self.sent.append(payload)
        mode = payload.get("instructions", "slow")
        if mode == "disconnect":
            self.messages.put_nowait(UpstreamWebSocketMessage(kind="close", close_code=1006))
        elif mode != "silent":
            self.producers.append(asyncio.create_task(self._produce(mode)))

    async def _produce(self, mode: str) -> None:
        for _ in range(5):
            self._event({"type": "codex.rate_limits", "rate_limits": {}})
            await asyncio.sleep(0.04)
        if mode == "cancel":
            return
        response = {"id": f"resp_test_{len(self.sent)}", "object": "response", "status": "in_progress"}
        self._event({"type": "response.created", "response": response})
        self._event(
            {
                "type": "response.completed",
                "response": {
                    **response,
                    "status": "completed",
                    "output": [],
                    "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1},
                },
            }
        )

    async def receive(self) -> UpstreamWebSocketMessage:
        return await self.messages.get()

    async def close(self) -> None:
        self.closed = True
        for task in self.producers:
            task.cancel()
        await asyncio.gather(*self.producers, return_exceptions=True)


@pytest.mark.asyncio
async def test_isolated_backend_transparent_stream_lifecycle(
    app_instance: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real backend HTTP socket; only token freshness and the upstream connection
    # are stubbed. The database and encryption key are pytest-owned temporary files.
    monkeypatch.setenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("CODEX_LB_CODEX_SESSION_RISK_ROUTING_ENABLED", "false")
    monkeypatch.setenv("CODEX_LB_UPSTREAM_EGRESS_MODE", "direct")
    monkeypatch.setenv("CODEX_LB_STREAM_IDLE_TIMEOUT_SECONDS", "0.12")
    monkeypatch.setenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_REQUEST_BUDGET_SECONDS", "4")
    monkeypatch.delenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_RESPONSE_CREATED_TIMEOUT_SECONDS", raising=False)
    get_settings.cache_clear()
    account = Account(
        id="transparent-backend-test",
        email="test@example.invalid",
        plan_type="plus",
        access_token_encrypted=b"unused",
        refresh_token_encrypted=b"unused",
        id_token_encrypted=b"unused",
        last_refresh=datetime.now(timezone.utc),
        status=AccountStatus.ACTIVE,
    )
    async with SessionLocal() as db:
        db.add(account)
        await db.commit()
    service = get_proxy_service_for_app(app_instance)
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", AsyncMock(return_value=account))
    sockets: list[_ControlledUpstream] = []

    async def open_upstream(*_args: Any, **_kwargs: Any) -> _ControlledUpstream:
        upstream = _ControlledUpstream()
        sockets.append(upstream)
        return upstream

    monkeypatch.setattr(service, "_open_upstream_websocket_with_budget", open_upstream)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {2455, 2456}
    server = uvicorn.Server(uvicorn.Config(app_instance, host="127.0.0.1", port=port, log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))

    async def local_wakeups() -> None:
        while True:
            for session in tuple(service._http_bridge_sessions.values()):
                session.pending_changed.set()
            await asyncio.sleep(0.01)

    wakeups = asyncio.create_task(local_wakeups())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if serving.done():
                    await serving
                    pytest.fail("isolated backend did not start")
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            assert (await client.get("/health/live")).status_code == 200
            dashboard = await client.get("/api/dashboard/bridge-runtime")
            assert dashboard.status_code == 200, dashboard.text
            for mode, expected in [
                ("slow", "response.completed"),
                ("silent", "stream_idle_timeout"),
                ("disconnect", "stream_incomplete"),
            ]:
                before = sum(len(upstream.sent) for upstream in sockets)
                response = await client.post(
                    "/v1/responses",
                    json={
                        "model": "gpt-5.4",
                        "instructions": mode,
                        "input": "test",
                        "stream": True,
                        "prompt_cache_key": f"transport-preflight-{mode}",
                    },
                )
                assert response.status_code == 200, response.text
                assert expected in response.text, response.text
                assert "response_created_timeout" not in response.text
                assert sum(len(upstream.sent) for upstream in sockets) == before + 1
            async with client.stream(
                "POST",
                "/v1/responses",
                json={
                    "model": "gpt-5.4",
                    "instructions": "cancel",
                    "input": "test",
                    "stream": True,
                    "prompt_cache_key": "transport-preflight-cancel",
                },
            ) as response:
                assert response.status_code == 200
                async for line in response.aiter_lines():
                    if "codex.rate_limits" in line:
                        break
            async with asyncio.timeout(2):
                while any(session.pending_requests for session in service._http_bridge_sessions.values()):
                    await asyncio.sleep(0.01)
            assert sum(len(upstream.sent) for upstream in sockets) == 4
            assert (await client.get("/health/live")).status_code == 200
            print(f"isolated backend port={port}: health/dashboard/slow-start/idle/disconnect/cancel passed")
    finally:
        wakeups.cancel()
        await asyncio.gather(wakeups, return_exceptions=True)
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        listener.close()
        for upstream in sockets:
            await upstream.close()
