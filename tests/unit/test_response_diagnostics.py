from __future__ import annotations

import json
import logging
from uuid import uuid4

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from app.core.clients import proxy
from app.core.clients.response_diagnostics import ResponseDiagnostics
from app.core.config.settings import Settings
from app.core.openai.requests import ResponsesRequest
from app.core.utils.request_id import reset_request_id, set_request_id

pytestmark = pytest.mark.unit


def test_bad_metadata_and_private_provider_tokens(caplog):
    caplog.set_level(logging.INFO)
    for value in ["bad-json", "[]", '{"turn_id": 42}', "{" * 5000]:
        assert ResponseDiagnostics.from_headers({"X-Codex-Turn-Metadata": value}).turn_hash == "missing"
    diag = ResponseDiagnostics.from_headers({})
    diag.received(200, "secret\ninjected")
    diag.observe("not an event")
    diag.observe("response.output_text.delta")
    diag.observe("error", {"error": {"message": "private body", "code": "sk-private", "type": "10.0.0.1"}})
    diag.close(None)
    (record,) = [m for m in caplog.messages if m.startswith("responses_http_outcome")]
    assert "phase=after_text previous_event=response.output_text.delta" in record
    assert "provider_code=sha256:" in record and "provider_type=sha256:" in record
    assert "upstream_request_id=sha256:" in record and "turn_hash=missing" in record
    assert all(v not in record for v in ("private", "10.0.0.1", "injected", "secret"))
    assert "private" not in diag.history_message("private body")


@pytest.mark.asyncio
async def test_same_turn_error_then_success_is_correlated(monkeypatch, caplog):
    attempts = iter(["failed", "completed"])
    turn = str(uuid4())
    headers = {"X-Codex-Turn-Metadata": json.dumps({"turn_id": turn, "session_id": "private-session"})}

    async def handle(request):
        await request.read()
        status = next(attempts)
        response = {"id": "resp_private", "status": status}
        if status == "failed":
            response["error"] = {"type": "invalid_request_error", "message": "Request blocked."}
        events = [{"type": "response.created"}, {"type": "response." + status, "response": response}]
        return web.Response(
            content_type="text/event-stream",
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
            headers={"X-Request-ID": "req_" + status, "CF-Ray": "0123456789abcdef-TPE"},
        )

    app = web.Application()
    app.router.add_post("/backend-api/codex/responses", handle)
    caplog.set_level(logging.INFO)
    async with TestServer(app) as server, ClientSession() as session:
        settings = Settings(upstream_base_url=str(server.make_url("/")), upstream_stream_transport="http")
        monkeypatch.setattr(proxy, "get_settings", lambda: settings)
        for i in range(2):
            token = set_request_id(f"req_local{i}")
            try:
                diag = ResponseDiagnostics.from_headers(headers)
                payload = ResponsesRequest(model="gpt-5", instructions="private-prompt", input="test")
                frames = [
                    frame
                    async for frame in proxy.stream_responses(
                        payload, headers, "private-token", "private-account", session=session, diagnostics=diag
                    )
                ]
                if i == 0:
                    assert "Request blocked." in frames[-1] and "turn_hash" not in frames[-1]
                    assert "Request blocked. [" in diag.history_message("Request blocked.")
                else:
                    assert "response.completed" in frames[-1] and diag.history_message(None) is None
            finally:
                reset_request_id(token)

    failure, success = [m for m in caplog.messages if m.startswith("responses_http_outcome")]
    assert "request_id=req_local0" in failure and "upstream_request_id=req_failed" in failure
    assert "http_status=200 event=response.failed phase=before_text previous_event=response.created" in failure
    assert "provider_code=missing provider_type=invalid_request_error fingerprint=sha256:" in failure
    assert "request_id=req_local1" in success and "upstream_request_id=req_completed" in success
    assert "event=response.completed" in success and "provider_code" not in success
    for m in (failure, success):
        assert "cf_ray=0123456789abcdef-TPE response_hash=sha256:" in m
        assert f"turn_hash={diag.turn_hash}" in m and diag.turn_hash.startswith("sha256:")
        assert all(v not in m for v in (turn, "private", "Request blocked."))


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_for_status", [True, False])
async def test_rejection_preserves_missing_type_and_original_code(monkeypatch, caplog, raise_for_status):
    async def handle(request):
        await request.read()
        return web.json_response({"error": {"code": "bad_input", "message": "sensitive details"}}, status=400)

    app = web.Application()
    app.router.add_post("/backend-api/codex/responses", handle)
    caplog.set_level(logging.INFO)
    async with TestServer(app) as server, ClientSession() as session:
        settings = Settings(upstream_base_url=str(server.make_url("/")), upstream_stream_transport="http")
        monkeypatch.setattr(proxy, "get_settings", lambda: settings)
        stream = proxy.stream_responses(
            ResponsesRequest(model="gpt-5", instructions="test", input="test"),
            {},
            "test",
            None,
            raise_for_status=raise_for_status,
            session=session,
        )
        if raise_for_status:
            with pytest.raises(proxy.ProxyResponseError) as exc:
                await anext(stream)
            assert exc.value.status_code == 400
        else:
            assert "bad_input" in (await anext(stream))
        await stream.aclose()
    (record,) = [m for m in caplog.messages if m.startswith("responses_http_outcome")]
    assert "http_status=400 event=http_error phase=http_rejection" in record
    assert "provider_code=bad_input provider_type=missing" in record
    assert "sensitive" not in record


def test_first_event_flat_error_has_no_invented_provider_type(caplog):
    caplog.set_level(logging.INFO)
    diag = ResponseDiagnostics.from_headers({})
    diag.received(200, None)
    diag.observe("error", {"type": "error", "code": "bad_input", "message": "private"})
    assert "phase=first_event previous_event=none" in caplog.text
    assert "provider_code=bad_input provider_type=missing" in caplog.text
    assert "private" not in caplog.text


def test_transport_failure_before_headers_and_interrupted_stream(caplog):
    caplog.set_level(logging.INFO)
    diag = ResponseDiagnostics.from_headers({})
    diag.close("upstream_unavailable")
    assert "event=transport_error phase=before_headers" in caplog.text
    diag = ResponseDiagnostics.from_headers({})
    diag.received(200, None)
    diag.observe("response.created")
    diag.close(None)
    assert "event=closed_without_terminal phase=before_text" in caplog.text


def test_missing_upstream_id_is_not_inferred_from_edge_or_response(caplog):
    caplog.set_level(logging.INFO)
    diag = ResponseDiagnostics.from_headers({})
    diag.received(200, None, "unsafe edge")
    diag.response_id_seen("resp_private")
    diag.observe("response.created")
    diag.observe("response.failed", {"response": {"error": {"type": "invalid_request_error"}}})
    assert "upstream_request_id=missing cf_ray=sha256:" in caplog.text
    assert "response_hash=sha256:" in caplog.text
    assert "unsafe edge" not in caplog.text and "resp_private" not in caplog.text
