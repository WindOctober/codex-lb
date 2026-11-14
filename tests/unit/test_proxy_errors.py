from __future__ import annotations

import logging

import pytest

from app.core.clients.proxy import _error_event_from_response, _error_payload_from_response
from app.core.errors import response_failed_event
from app.core.openai.upstream_error_sanitization import (
    append_upstream_error_diagnostics,
    sanitize_upstream_websocket_error_detail,
    sanitized_upstream_error_from_event_payload,
    upstream_error_diagnostics,
    upstream_error_diagnostics_from_event_payload,
)
from app.core.types import JsonValue
from app.core.utils.json_guards import coerce_json_number
from app.modules.proxy._service.observability import _log_http_bridge_event
from app.modules.proxy._service.support import _HTTPBridgeSessionKey

pytestmark = pytest.mark.unit


def test_unknown_upstream_error_keeps_public_contract_and_retains_diagnostics() -> None:
    raw_error = {
        "code": "model_execution_failed",
        "type": "server_error",
        "message": "The model encountered an internal error while processing this request.",
    }

    public = sanitize_upstream_websocket_error_detail(raw_error)
    diagnostics = upstream_error_diagnostics(raw_error)

    assert public == {
        "code": "upstream_error",
        "message": "Upstream request failed",
        "type": "server_error",
    }
    assert diagnostics.category == "model_internal"
    assert diagnostics.provider_code == "model_execution_failed"
    assert diagnostics.provider_type == "server_error"
    assert diagnostics.fingerprint.startswith("sha256:")
    assert "internal error" not in diagnostics.summary()


def test_diagnostic_fingerprint_normalizes_message_whitespace_and_case() -> None:
    first = upstream_error_diagnostics(
        {"code": "upstream_error", "type": "server_error", "message": "Server   is BUSY"}
    )
    second = upstream_error_diagnostics(
        {"code": "UPSTREAM_ERROR", "type": "SERVER_ERROR", "message": " server is busy "}
    )

    assert first.category == "capacity"
    assert second.category == "capacity"
    assert first.fingerprint == second.fingerprint


def test_unsafe_provider_identifier_is_hashed_and_raw_message_is_not_persisted() -> None:
    secret_message = "Request for user@example.com failed with bearer secret-token-value"
    diagnostics = upstream_error_diagnostics(
        {
            "code": "INVALID CODE containing request-123 and spaces",
            "type": "server error with spaces",
            "message": secret_message,
        }
    )

    persisted = append_upstream_error_diagnostics("Upstream request failed", diagnostics)

    assert diagnostics.provider_code.startswith("sha256:")
    assert diagnostics.provider_type.startswith("sha256:")
    assert persisted is not None
    assert secret_message not in persisted
    assert "user@example.com" not in persisted
    assert diagnostics.fingerprint in persisted


def test_event_payload_diagnostics_supports_response_failed() -> None:
    payload = {
        "type": "response.failed",
        "response": {
            "status": "failed",
            "error": {
                "code": "upstream_error",
                "type": "server_error",
                "message": "The service is temporarily overloaded",
            },
        },
    }
    diagnostics = upstream_error_diagnostics_from_event_payload(payload)
    public_error = sanitized_upstream_error_from_event_payload(payload)

    assert diagnostics is not None
    assert diagnostics.category == "capacity"
    assert diagnostics.provider_code == "upstream_error"
    assert public_error == {
        "code": "upstream_error",
        "message": "Upstream request failed",
        "type": "server_error",
    }


def test_http_bridge_terminal_log_includes_safe_diagnostic_fields(caplog) -> None:
    key = _HTTPBridgeSessionKey("codex_session", "session-secret", None, "hard")

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.service"):
        _log_http_bridge_event(
            "terminal_error",
            key,
            account_id="account-1",
            model="gpt-5.6-sol",
            detail="upstream_error",
            request_id="request-1",
            session_id="session-1",
            upstream_error_category="capacity",
            upstream_error_code="upstream_error",
            upstream_error_type="server_error",
            upstream_error_fingerprint="sha256:1234567890abcdef",
            upstream_error_message_length=47,
        )

    message = caplog.messages[-1]
    assert "request_id=request-1" in message
    assert "session_id=session-1" in message
    assert "upstream_error_category=capacity" in message
    assert "upstream_error_code=upstream_error" in message
    assert "upstream_error_type=server_error" in message
    assert "upstream_error_fingerprint=sha256:1234567890abcdef" in message
    assert "upstream_error_message_length=47" in message


def test_response_failed_event_includes_incomplete_details():
    event = response_failed_event("stream_incomplete", "Upstream closed stream", response_id="resp_1")

    response = event["response"]
    assert "incomplete_details" in response
    assert response["incomplete_details"] is None


def test_response_failed_event_accepts_incomplete_details():
    event = response_failed_event(
        "stream_incomplete",
        "Upstream closed stream",
        response_id="resp_1",
        incomplete_details={"reason": "max_output_tokens"},
    )

    response = event["response"]
    assert response.get("incomplete_details") == {"reason": "max_output_tokens"}


def _payload_error_code(payload) -> str | None:
    return payload["error"].get("code")


def _payload_error_message(payload) -> str | None:
    return payload["error"].get("message")


class MockResponse:
    def __init__(self, status, reason=None, json_data=None, text_data=""):
        self.status = status
        self.reason = reason
        self._json = json_data
        self._text = text_data

    async def json(self, *, content_type=None):
        if self._json is None:
            raise Exception("No JSON")
        return self._json

    async def text(self, *, encoding=None, errors="strict"):
        return self._text


@pytest.mark.asyncio
async def test_error_event_includes_reason_in_fallback():
    resp = MockResponse(402, reason="Payment Required", json_data=None, text_data="")
    event = await _error_event_from_response(resp)

    assert event["response"]["error"].get("code") == "upstream_error"
    message = event["response"]["error"].get("message")
    assert "Upstream error: HTTP 402 Payment Required" == message


@pytest.mark.asyncio
async def test_error_payload_includes_reason_in_fallback():
    resp = MockResponse(402, reason="Payment Required", json_data=None, text_data="")
    payload = await _error_payload_from_response(resp)

    assert _payload_error_code(payload) == "upstream_error"
    message = _payload_error_message(payload)
    assert "Upstream error: HTTP 402 Payment Required" == message


@pytest.mark.asyncio
async def test_error_event_uses_text_if_present():
    resp = MockResponse(502, reason="Bad Gateway", json_data=None, text_data="My Custom Error")
    event = await _error_event_from_response(resp)

    assert event["response"]["error"].get("message") == "My Custom Error"


@pytest.mark.asyncio
async def test_error_payload_uses_json_if_valid():
    json_data = {"error": {"message": "OpenAI says no", "type": "server_error", "code": "oops"}}
    resp = MockResponse(400, reason="Bad Request", json_data=json_data, text_data="")
    payload = await _error_payload_from_response(resp)

    assert _payload_error_message(payload) == "OpenAI says no"
    assert _payload_error_code(payload) == "oops"


@pytest.mark.asyncio
async def test_error_payload_uses_message_field():
    json_data = {"message": "Plain message"}
    resp = MockResponse(400, reason="Bad Request", json_data=json_data, text_data="")
    payload = await _error_payload_from_response(resp)

    assert _payload_error_message(payload) == "Plain message"


@pytest.mark.asyncio
async def test_error_payload_uses_detail_field():
    json_data = {"detail": "Bad request"}
    resp = MockResponse(400, reason="Bad Request", json_data=json_data, text_data="")
    payload = await _error_payload_from_response(resp)

    assert _payload_error_message(payload) == "Bad request"


@pytest.mark.asyncio
async def test_error_event_uses_detail_field():
    json_data = {"detail": "Bad request"}
    resp = MockResponse(400, reason="Bad Request", json_data=json_data, text_data="")
    event = await _error_event_from_response(resp)

    assert event["response"]["error"].get("message") == "Bad request"


@pytest.mark.asyncio
async def test_error_event_fallback_no_reason():
    resp = MockResponse(500, reason=None, json_data=None, text_data="")
    event = await _error_event_from_response(resp)

    assert event["response"]["error"].get("message") == "Upstream error: HTTP 500"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (42, 42),
        (3.5, 3.5),
        (" 12.75 ", 12.75),
        ("1e3", 1000.0),
        ("-8.25", -8.25),
        (-7, -7),
        ("", None),
        ("   ", None),
        ("not-a-number", None),
        (None, None),
        ({}, None),
        ([], None),
    ],
)
def test_numeric_error_metadata_coercion(value: JsonValue, expected: int | float | None) -> None:
    assert coerce_json_number(value) == expected
