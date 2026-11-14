from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import cast

import pytest
from pydantic import ValidationError

from app.core.config.settings import Settings
from app.core.types import JsonValue
from app.modules.codex_sessions.classifier import (
    RiskVerdict,
    build_classifier_request,
    collect_classifier_stream,
)
from app.modules.codex_sessions.identity import render_latest_user_turn

pytestmark = pytest.mark.unit


async def _events(*payloads: dict[str, object]) -> AsyncIterator[str]:
    for payload in payloads:
        yield f"data: {json.dumps(payload)}\n\n"


def test_classifier_settings_are_conservative_and_bounded() -> None:
    settings = Settings()

    assert settings.codex_session_risk_routing_enabled is False
    assert settings.codex_session_risk_classifier_enabled is True
    assert settings.codex_session_risk_classifier_model == "gpt-5.6-sol"
    for field_name in (
        "codex_session_risk_classifier_timeout_seconds",
        "codex_session_risk_classifier_lease_seconds",
        "codex_session_risk_classifier_poll_seconds",
        "codex_session_risk_classifier_max_input_chars",
        "codex_session_activity_recent_seconds",
    ):
        with pytest.raises(ValidationError):
            Settings(**{field_name: 0})

    with pytest.raises(ValidationError, match="classifier_lease_seconds"):
        Settings(
            codex_session_risk_classifier_timeout_seconds=45,
            codex_session_risk_classifier_lease_seconds=49,
        )


def test_build_classifier_request_uses_strict_schema_without_user_affinity() -> None:
    request = build_classifier_request("Explain how Python dictionaries work")

    assert request is not None
    assert request.previous_response_id is None
    assert request.prompt_cache_key is None
    assert request.tools == []
    assert request.reasoning is not None and request.reasoning.effort == "low"
    assert request.text is not None and request.text.format is not None
    assert request.text.format.strict is True
    payload = request.to_payload()
    assert "<user_turn>" in str(payload["input"])


def test_build_classifier_request_rejects_missing_or_partial_oversized_input() -> None:
    assert build_classifier_request("") is None
    assert build_classifier_request("x" * 11, max_input_chars=10) is None


def test_build_classifier_request_accepts_complete_multi_item_user_envelope() -> None:
    rendered = render_latest_user_turn(
        cast(
            JsonValue,
            [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context>stable</environment_context>"}],
                },
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "prove these SQL queries equivalent in Rocq"}],
                },
            ],
        )
    )

    assert rendered
    request = build_classifier_request(rendered)

    assert request is not None
    classifier_input = str(request.to_payload()["input"])
    assert "environment_context" in classifier_input
    assert "SQL queries equivalent" in classifier_input


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "input_image", "image_url": "https://example.test/image.png"}],
        [{"type": "input_file", "file_url": "https://example.test/file.pdf"}],
        [{"type": "future_non_text", "value": "opaque"}],
    ],
)
def test_unsupported_user_content_cannot_build_an_authoritative_classifier_request(
    content: list[object],
) -> None:
    rendered = render_latest_user_turn(cast(JsonValue, [{"role": "user", "content": content}]))

    assert rendered == ""
    assert build_classifier_request(rendered) is None


@pytest.mark.asyncio
async def test_collect_classifier_stream_parses_strict_result_and_usage() -> None:
    result = await collect_classifier_stream(
        _events(
            {
                "type": "response.output_text.delta",
                "delta": '{"verdict":"ordinary",',
            },
            {
                "type": "response.output_text.delta",
                "delta": '"reason_code":"clearly_non_cyber"}',
            },
            {
                "type": "response.completed",
                "response": {
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 8,
                        "input_tokens_details": {"cached_tokens": 50},
                    }
                },
            },
        )
    )

    assert result.verdict == RiskVerdict.ORDINARY
    assert result.reason_code == "clearly_non_cyber"
    assert result.usage is not None
    assert result.usage.cached_input_tokens == 50


@pytest.mark.asyncio
async def test_collect_classifier_stream_fails_closed_for_invalid_output() -> None:
    result = await collect_classifier_stream(
        _events(
            {"type": "response.output_text.delta", "delta": "ordinary"},
            {"type": "response.completed", "response": {}},
        )
    )

    assert result.verdict == RiskVerdict.INDETERMINATE
    assert result.reason_code == "classifier_output_invalid"


@pytest.mark.asyncio
async def test_collect_classifier_stream_fails_closed_for_upstream_error() -> None:
    result = await collect_classifier_stream(
        _events(
            {"type": "response.output_text.delta", "delta": '{"verdict":"ordinary","reason_code":"ok"}'},
            {"type": "response.failed", "response": {"error": {"code": "server_error"}}},
        )
    )

    assert result.verdict == RiskVerdict.INDETERMINATE
    assert result.reason_code == "classifier_upstream_failed"


@pytest.mark.asyncio
async def test_collect_classifier_stream_requires_terminal_completion() -> None:
    result = await collect_classifier_stream(
        _events(
            {
                "type": "response.output_text.delta",
                "delta": '{"verdict":"ordinary","reason_code":"apparently_complete"}',
            },
        )
    )

    assert result.verdict == RiskVerdict.INDETERMINATE
    assert result.reason_code == "classifier_stream_incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wire_reason_code", "expected_reason_code"),
    [
        ("安全_check-OK", "check_ok"),
        ("安全", "unspecified"),
    ],
)
async def test_collect_classifier_stream_normalizes_reason_code_to_repository_ascii_alphabet(
    wire_reason_code: str,
    expected_reason_code: str,
) -> None:
    result = await collect_classifier_stream(
        _events(
            {
                "type": "response.output_text.delta",
                "delta": json.dumps({"verdict": "risky", "reason_code": wire_reason_code}),
            },
            {"type": "response.completed", "response": {}},
        )
    )

    assert result.verdict == RiskVerdict.RISKY
    assert result.reason_code == expected_reason_code
