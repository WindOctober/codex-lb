from __future__ import annotations

import asyncio
import logging

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.core.clients import http, proxy
from app.core.clients.response_timing import ResponseTiming
from app.core.config.settings import Settings
from app.core.egress import EgressSelection
from app.core.openai.requests import ResponsesRequest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "field", ["connected", "headers_sent", "body_submitted", "upload_finished", "headers_received"]
)
def test_no_replay_after_connection_or_submission(field):
    timing = ResponseTiming(1.0, "proxy", pinned_port=17806, connecting=1.1, reused=False)
    setattr(timing, field, 1.2)
    assert not timing.pinned_connect_pending()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "attempts"),
    [("recover", 2), ("persistent", 2), ("short-budget", 1), ("unbound", 1), ("ssl", 1), ("cancel", 1)],
)
async def test_pinned_connect_reset(monkeypatch, caplog, mode, attempts):
    delivered = []
    connections = []

    async def handle(request):
        delivered.append((request.headers["chatgpt-account-id"], await request.json()))
        return web.Response(
            body=b'data: {"type":"response.completed","response":{"id":"test"}}\n\n', content_type="text/event-stream"
        )

    app = web.Application()
    app.router.add_post("/backend-api/codex/responses", handle)
    async with TestServer(app) as listener:
        url = str(listener.make_url("/")).rstrip("/")
        settings = Settings(
            upstream_base_url=url + "/backend-api",
            upstream_stream_transport="http",
            proxy_request_budget_seconds=0.5 if mode == "short-budget" else 30,
        )
        pin = None if mode == "unbound" else listener.port
        selection = EgressSelection(route="proxy", proxy_url=url, pinned_port=pin)
        monkeypatch.setattr(proxy, "get_settings", lambda: settings)
        monkeypatch.setattr(proxy, "select_upstream_egress", lambda _: selection)
        caplog.set_level(logging.INFO, logger="app.core.clients.response_timing")
        original = aiohttp.TCPConnector._create_connection

        async def connect(self, req, traces, timeout):
            connections.append((str(req.proxy), timeout.total))
            if mode == "cancel":
                raise asyncio.CancelledError
            if mode == "ssl":
                raise aiohttp.ClientConnectorSSLError(req.connection_key, ConnectionResetError())
            if mode != "recover" or len(connections) == 1:
                raise aiohttp.ClientConnectorError(req.connection_key, ConnectionResetError())
            return await original(self, req, traces, timeout)

        monkeypatch.setattr(aiohttp.TCPConnector, "_create_connection", connect)
        await http.close_http_client()
        await http.init_http_client()
        try:
            payload = ResponsesRequest(model="gpt-5", instructions="test", input="test")
            stream = proxy.stream_responses(payload, {}, "sample", "bound")
            if mode == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await anext(stream)
            else:
                frames = [frame async for frame in stream]
                assert len(frames) == 1
                assert ("response.completed" if mode == "recover" else "response.failed") in frames[0]
            assert len(connections) == attempts
            assert all(port == url for port, _ in connections)
            assert len(delivered) == (1 if mode == "recover" else 0)
            if delivered:
                assert delivered[0][0] == "bound" and delivered[0][1]["model"] == "gpt-5"
            if attempts == 2:
                assert connections[1][1] < connections[0][1]
                assert sum("responses_pinned_connect_retry" in log for log in caplog.messages) == 1
        finally:
            await http.close_http_client()
