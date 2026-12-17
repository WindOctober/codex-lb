from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.core import egress
from app.core.clients import http, proxy
from app.core.config.settings import Settings
from app.core.egress import EgressSelection, UpstreamEgressRuntime
from app.core.errors import openai_error
from app.core.openai.requests import ResponsesRequest
from app.modules.proxy.api import _native_startup_feedback

pytestmark = pytest.mark.unit


def test_auto_latency_needs_streak_cooldown_and_significant_gap():
    runtime = UpstreamEgressRuntime(Settings(upstream_proxy_url="http://127.0.0.1:7897"))

    def probe(t, direct, proxy_ms):
        runtime._apply_probe_result(
            direct_ok=True, proxy_ok=True, direct_latency_ms=direct, proxy_latency_ms=proxy_ms, now=t
        )
        return runtime.select().route

    assert probe(1, 900, 300) == "direct"
    assert probe(2, 340, 300) == "direct"
    assert [probe(t, 900, 300) for t in (3, 4, 5)] == ["direct", "direct", "proxy"]
    assert [probe(t, 200, 500) for t in (6, 7, 8)] == ["proxy"] * 3
    assert probe(70, 295, 300) == "proxy"
    assert [probe(t, 200, 500) for t in (71, 72, 73)] == ["proxy", "proxy", "direct"]


def test_auto_uses_recent_cold_connections_and_expires_samples():
    runtime = UpstreamEgressRuntime(Settings(upstream_proxy_url="http://127.0.0.1:7897"))
    for _ in range(3):
        runtime.observe_connection("direct", 1200)
        runtime.observe_connection("proxy", 300)
    now = time.monotonic()
    assert runtime._faster_route(400, 405, now) == "proxy"
    assert runtime._faster_route(400, 405, now + 181) is None


@pytest.mark.asyncio
async def test_startup_does_not_commit_early_errors():
    async def fail() -> AsyncIterator[str]:
        raise proxy.ProxyResponseError(429, openai_error("limited", "busy"))
        yield ""

    with pytest.raises(proxy.ProxyResponseError) as exc:
        await anext(_native_startup_feedback(fail()))
    assert exc.value.status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["success", "error", "cancel"])
async def test_pending_native_read_is_owned(action):
    ready = asyncio.Event()
    stopped = asyncio.Event()

    async def source() -> AsyncIterator[str]:
        try:
            await ready.wait()
            if action == "error":
                raise proxy.ProxyResponseError(429, openai_error("limited", "busy"))
            yield "first"
            yield "last"
        finally:
            stopped.set()

    stream = _native_startup_feedback(source(), grace_seconds=0.005)
    assert "codex.keepalive" in await anext(stream)
    if action == "cancel":
        await stream.aclose()
    else:
        ready.set()
        frames = [frame async for frame in stream]
        if action == "error":
            assert len(frames) == 2 and "response.failed" in frames[0] and "limited" in frames[0]
            assert "[DONE]" in frames[1]
        else:
            assert frames == ["first", "last"]
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_http_timing_reuse_compact_body_and_no_sensitive_logging(monkeypatch, caplog):
    bodies = []

    async def handle(request):
        bodies.append(await request.read())
        return web.Response(
            body=b'data: {"type":"response.completed","response":{"id":"test"}}\n\n', content_type="text/event-stream"
        )

    app = web.Application()
    app.router.add_post("/backend-api/codex/responses", handle)
    async with TestServer(app) as server:
        await http.close_http_client()
        await http.init_http_client()
        caplog.set_level(logging.INFO, logger="app.core.clients.response_timing")
        try:
            settings = Settings(upstream_base_url=str(server.make_url("/")), upstream_stream_transport="http")
            monkeypatch.setattr(proxy, "get_settings", lambda: settings)
            monkeypatch.setattr(proxy, "select_upstream_egress", lambda account_id: EgressSelection(route="direct"))
            for _ in range(2):
                payload = ResponsesRequest(model="gpt-5", instructions="测试内容", input="test-private-context")
                frames = [
                    frame async for frame in proxy.stream_responses(payload, {}, "test-private-token", "test-account")
                ]
                assert "response.completed" in frames[0]
            assert len(bodies) == 2
            assert json.loads(bodies[0])["instructions"] == "测试内容"
            assert "测试内容".encode() in bodies[0]
            records = [m for m in caplog.messages if m.startswith("responses_http_timing")]
            assert len(records) == 2
            assert "reused=False" in records[0] and "reused=True" in records[1]
            for record in records:
                assert f"body_bytes={len(bodies[0])}" in record
                assert "egress=direct" in record and "first_event_ms=None" not in record
                assert "upload_ms=" in record and "upload_ms=None" not in record
                assert "test-private" not in record
        finally:
            await http.close_http_client()


@pytest.mark.parametrize(
    "key,port", [("", 18000), (" padded", 18000), ("a", 80), ("a", 65536), ("a", True), ("a", "1234")]
)
def test_invalid_account_proxy_ports(key, port):
    with pytest.raises(ValueError):
        Settings(account_proxy_ports={key: port})


@pytest.mark.asyncio
async def test_account_proxy_isolation_and_failure(monkeypatch, caplog):
    seen = []

    async def handle(request):
        await request.read()
        seen.append((request.headers["chatgpt-account-id"], request.transport.get_extra_info("sockname")[1]))
        return web.Response(
            body=b'data: {"type":"response.completed","response":{"id":"test"}}\n\n', content_type="text/event-stream"
        )

    def listener():
        app = web.Application()
        app.router.add_post("/backend-api/codex/responses", handle)
        return TestServer(app)

    async with listener() as direct, listener() as shared, listener() as independent:
        ports = {"first": shared.port, "second": shared.port, "third": independent.port}
        settings = Settings(
            upstream_base_url=str(direct.make_url("/")),
            upstream_stream_transport="http",
            upstream_egress_mode="direct",
            account_proxy_ports=ports,
        )
        runtime = UpstreamEgressRuntime(settings)
        monkeypatch.setattr(egress, "_runtime", runtime)
        monkeypatch.setattr(egress, "get_settings", lambda: settings)
        monkeypatch.setattr(proxy, "get_settings", lambda: settings)
        monkeypatch.setattr(runtime, "observe_connection", lambda *_: pytest.fail("unexpected global sample"))
        caplog.set_level(logging.INFO, logger="app.core.clients.response_timing")

        async def send(account_id):
            payload = ResponsesRequest(model="gpt-5", instructions="test", input="test")
            headers = {"chatgpt-account-id": "third"}
            return [frame async for frame in proxy.stream_responses(payload, headers, "test", account_id)]

        await http.close_http_client()
        await http.init_http_client()
        try:
            results = await asyncio.gather(*(send(key) for key in ports))
            assert all("response.completed" in frames[0] for frames in results)
            assert sorted(seen) == sorted(ports.items())
            records = [m for m in caplog.messages if m.startswith("responses_http_timing")]
            assert sum(f"pinned_port={shared.port}" in m for m in records) == 2
            assert sum(f"pinned_port={independent.port}" in m for m in records) == 1
            assert egress.select_upstream_egress("other").route == egress.select_upstream_egress().route == "direct"
            await independent.close()
            assert "response.failed" in (await send("third"))[0]
            assert len(seen) == 3
        finally:
            await http.close_http_client()
