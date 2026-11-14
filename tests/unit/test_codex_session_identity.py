from __future__ import annotations

import json
import re
from collections.abc import Mapping
from uuid import UUID

import pytest

from app.core.types import JsonValue
from app.modules.codex_sessions.identity import (
    CodexIdentityAliasKind,
    CodexIdentityError,
    CodexIdentityErrorCode,
    CodexTenantKind,
    fingerprint_latest_user_turn,
    render_latest_user_turn,
    resolve_codex_native_identity_alias,
    resolve_codex_session_identity,
    resolve_codex_websocket_turn_identity,
    resolve_tenant_scope,
)

pytestmark = pytest.mark.unit

ROOT_ID = "019f6333-70eb-7e62-b5bc-c6ad7eaea812"
CHILD_THREAD_ID = "019f6766-52e0-70b0-947f-06d08b488ec8"
TURN_ID = "019f6766-a4c8-78a0-83d9-9418ace76f4e"
OTHER_ID = "019f6767-64e9-7fd1-8fb3-d73ea0d198a3"
SECOND_TURN_ID = "019f6767-e18a-7292-aa16-a80716c9e2aa"


def _headers(
    *,
    root_id: str = ROOT_ID,
    thread_id: str = ROOT_ID,
    metadata_root_id: str | None = None,
    metadata_thread_id: str | None = None,
    turn_id: str = TURN_ID,
    parent_thread_id: str | None = None,
    thread_source: str | None = "user",
) -> dict[str, str]:
    metadata: dict[str, JsonValue] = {
        "session_id": metadata_root_id or root_id,
        "thread_id": metadata_thread_id or thread_id,
        "turn_id": turn_id,
    }
    if parent_thread_id is not None:
        metadata["parent_thread_id"] = parent_thread_id
    if thread_source is not None:
        metadata["thread_source"] = thread_source
    return {
        "sEsSiOn-Id": root_id,
        "THREAD-ID": thread_id,
        "x-CoDeX-tUrN-mEtAdAtA": json.dumps(metadata),
    }


def _scope(api_key_id: str = "api-key-row-1"):
    return resolve_tenant_scope(api_key_id=api_key_id)


def _assert_error_code(error: pytest.ExceptionInfo[CodexIdentityError], code: CodexIdentityErrorCode) -> None:
    assert error.value.code == code


def test_resolves_case_insensitive_root_thread_and_turn_headers() -> None:
    identity = resolve_codex_session_identity(_headers(), tenant_scope=_scope())

    assert identity.root_session_id == UUID(ROOT_ID)
    assert identity.thread_id == UUID(ROOT_ID)
    assert identity.turn_id == UUID(TURN_ID)
    assert identity.parent_thread_id is None
    assert identity.thread_source == "user"
    assert identity.turn_metadata.session_id == UUID(ROOT_ID)
    assert identity.turn_metadata.thread_id == UUID(ROOT_ID)

    assert identity.policy_key.startswith("codex-policy:v1:")
    assert identity.activity_key.startswith("codex-activity:v1:")
    assert identity.affinity_key.startswith("codex-affinity:v1:")
    assert identity.transport_affinity_key.startswith("codex-transport-affinity:v1:")
    assert (
        len(
            {
                identity.policy_key,
                identity.activity_key,
                identity.affinity_key,
                identity.transport_affinity_key,
            }
        )
        == 4
    )
    assert ROOT_ID not in identity.policy_key

    assert [alias.kind for alias in identity.aliases] == [
        CodexIdentityAliasKind.ROOT_SESSION,
        CodexIdentityAliasKind.THREAD,
        CodexIdentityAliasKind.TURN,
    ]
    assert identity.root_alias_key != identity.thread_alias_key
    assert all(re.fullmatch(r"codex-alias:v1:[0-9a-f]{64}", alias.key) for alias in identity.aliases)


def test_native_root_session_alias_matches_canonical_identity_alias() -> None:
    scope = _scope()
    identity = resolve_codex_session_identity(_headers(), tenant_scope=scope)

    alias = resolve_codex_native_identity_alias(
        ROOT_ID,
        tenant_scope=scope,
        kind=CodexIdentityAliasKind.ROOT_SESSION,
    )

    assert alias.kind == CodexIdentityAliasKind.ROOT_SESSION
    assert alias.key == identity.root_alias_key


def test_native_session_alias_is_tenant_scoped() -> None:
    first = resolve_codex_native_identity_alias(
        ROOT_ID,
        tenant_scope=_scope("api-key-row-1"),
        kind=CodexIdentityAliasKind.ROOT_SESSION,
    )
    second = resolve_codex_native_identity_alias(
        ROOT_ID,
        tenant_scope=_scope("api-key-row-2"),
        kind=CodexIdentityAliasKind.ROOT_SESSION,
    )

    assert first.key != second.key


@pytest.mark.parametrize("value", ["", "search-session", "019f6333-70eb-7e62-b5bc"])
def test_native_session_alias_rejects_malformed_uuid(value: str) -> None:
    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_native_identity_alias(
            value,
            tenant_scope=_scope(),
            kind=CodexIdentityAliasKind.ROOT_SESSION,
        )

    _assert_error_code(error, CodexIdentityErrorCode.MALFORMED)


def test_extracts_spawned_thread_parent_and_source_as_distinct_aliases() -> None:
    identity = resolve_codex_session_identity(
        _headers(
            thread_id=CHILD_THREAD_ID,
            parent_thread_id=ROOT_ID,
            thread_source="subagent",
        ),
        tenant_scope=_scope(),
    )

    assert identity.root_session_id == UUID(ROOT_ID)
    assert identity.thread_id == UUID(CHILD_THREAD_ID)
    assert identity.parent_thread_id == UUID(ROOT_ID)
    assert identity.thread_source == "subagent"
    assert identity.parent_thread_alias_key is not None
    assert identity.parent_thread_alias_key != identity.root_alias_key
    assert len(identity.aliases) == 4


def test_sibling_threads_share_policy_and_stickiness_but_not_transport() -> None:
    root = resolve_codex_session_identity(_headers(), tenant_scope=_scope())
    child = resolve_codex_session_identity(
        _headers(
            thread_id=CHILD_THREAD_ID,
            parent_thread_id=ROOT_ID,
            thread_source="subagent",
        ),
        tenant_scope=_scope(),
    )

    assert root.policy_key == child.policy_key
    assert root.affinity_key == child.affinity_key
    assert root.transport_affinity_key != child.transport_affinity_key


def test_matching_case_colliding_headers_are_accepted_after_typed_normalization() -> None:
    headers = _headers()
    headers["session-id"] = ROOT_ID.upper()
    headers["thread-id"] = ROOT_ID.upper()
    headers["X-CODEX-TURN-METADATA"] = json.dumps(
        {
            "turn_id": TURN_ID.upper(),
            "thread_id": ROOT_ID.upper(),
            "session_id": ROOT_ID.upper(),
            "thread_source": "user",
        }
    )

    identity = resolve_codex_session_identity(headers, tenant_scope=_scope())

    assert identity.root_session_id == UUID(ROOT_ID)
    assert identity.thread_id == UUID(ROOT_ID)


@pytest.mark.parametrize(
    ("headers", "client_metadata"),
    [
        (_headers(metadata_root_id=OTHER_ID), None),
        (_headers(metadata_thread_id=OTHER_ID), None),
        ({**_headers(), "session-id": OTHER_ID}, None),
        (_headers(), {"session_id": OTHER_ID}),
        (_headers(), {"thread_id": OTHER_ID}),
        (_headers(), {"turn_id": OTHER_ID}),
        (
            _headers(),
            {"x-codex-turn-metadata": json.dumps({"session_id": ROOT_ID, "thread_id": ROOT_ID, "turn_id": OTHER_ID})},
        ),
    ],
)
def test_conflicting_identity_evidence_fails_closed(
    headers: Mapping[str, str],
    client_metadata: Mapping[str, JsonValue] | None,
) -> None:
    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_session_identity(
            headers,
            tenant_scope=_scope(),
            client_metadata=client_metadata,
        )

    _assert_error_code(error, CodexIdentityErrorCode.CONFLICT)
    assert OTHER_ID not in str(error.value)


def test_matching_payload_client_metadata_only_corroborates_headers() -> None:
    serialized_metadata = _headers()["x-CoDeX-tUrN-mEtAdAtA"]
    identity = resolve_codex_session_identity(
        _headers(),
        tenant_scope=_scope(),
        client_metadata={
            "session_id": ROOT_ID,
            "thread_id": ROOT_ID,
            "turn_id": TURN_ID,
            "thread_source": "user",
            "x-codex-turn-metadata": serialized_metadata,
            "unrelated": {"preserved": True},
        },
    )

    assert identity.root_session_id == UUID(ROOT_ID)


def test_websocket_turn_metadata_advances_turn_under_stable_handshake_identity() -> None:
    headers = _headers(turn_id=TURN_ID)

    first = resolve_codex_websocket_turn_identity(
        headers,
        tenant_scope=_scope(),
        client_metadata={
            "x-codex-turn-metadata": json.dumps(
                {
                    "session_id": ROOT_ID,
                    "thread_id": ROOT_ID,
                    "turn_id": TURN_ID,
                    "request_kind": "turn",
                }
            )
        },
    )
    second = resolve_codex_websocket_turn_identity(
        headers,
        tenant_scope=_scope(),
        client_metadata={
            "session_id": ROOT_ID,
            "thread_id": ROOT_ID,
            "turn_id": SECOND_TURN_ID,
            "x-codex-turn-metadata": json.dumps(
                {
                    "session_id": ROOT_ID,
                    "thread_id": ROOT_ID,
                    "turn_id": SECOND_TURN_ID,
                    "request_kind": "turn",
                }
            ),
        },
    )

    assert first.root_session_id == second.root_session_id == UUID(ROOT_ID)
    assert first.thread_id == second.thread_id == UUID(ROOT_ID)
    assert first.turn_id == UUID(TURN_ID)
    assert second.turn_id == UUID(SECOND_TURN_ID)
    assert first.policy_key == second.policy_key
    assert first.turn_alias_key != second.turn_alias_key


@pytest.mark.parametrize("field", ["session_id", "thread_id"])
def test_websocket_turn_metadata_cannot_change_handshake_root_or_thread(field: str) -> None:
    metadata = {
        "session_id": ROOT_ID,
        "thread_id": ROOT_ID,
        "turn_id": SECOND_TURN_ID,
    }
    metadata[field] = OTHER_ID

    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_websocket_turn_identity(
            _headers(),
            tenant_scope=_scope(),
            client_metadata={"x-codex-turn-metadata": json.dumps(metadata)},
        )

    _assert_error_code(error, CodexIdentityErrorCode.CONFLICT)


def test_websocket_turn_does_not_reuse_handshake_turn_when_payload_metadata_is_missing() -> None:
    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_websocket_turn_identity(
            _headers(turn_id=TURN_ID),
            tenant_scope=_scope(),
            client_metadata=None,
        )

    _assert_error_code(error, CodexIdentityErrorCode.REQUIRED)


def test_client_metadata_cannot_fill_a_missing_current_header() -> None:
    headers = _headers()
    headers.pop("sEsSiOn-Id")

    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_session_identity(
            headers,
            tenant_scope=_scope(),
            client_metadata={"session_id": ROOT_ID, "thread_id": ROOT_ID, "turn_id": TURN_ID},
        )

    _assert_error_code(error, CodexIdentityErrorCode.REQUIRED)


def test_continuity_and_cache_signals_cannot_establish_identity() -> None:
    headers = {
        "X-Codex-Turn-State": "opaque-turn-state",
        "X-Client-Request-Id": ROOT_ID,
        "Prompt-Cache-Key": ROOT_ID,
    }

    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_session_identity(
            headers,
            tenant_scope=_scope(),
            client_metadata={
                "session_id": ROOT_ID,
                "thread_id": ROOT_ID,
                "turn_id": TURN_ID,
                "prompt_cache_key": ROOT_ID,
            },
        )

    _assert_error_code(error, CodexIdentityErrorCode.REQUIRED)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {key: value for key, value in _headers().items() if key.lower() != "thread-id"},
        {key: value for key, value in _headers().items() if key.lower() != "x-codex-turn-metadata"},
        {
            "Session-Id": ROOT_ID,
            "Thread-Id": ROOT_ID,
            "X-Codex-Turn-Metadata": json.dumps({"session_id": ROOT_ID, "thread_id": ROOT_ID}),
        },
    ],
)
def test_missing_required_identity_has_stable_code(headers: Mapping[str, str]) -> None:
    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_session_identity(headers, tenant_scope=_scope())

    _assert_error_code(error, CodexIdentityErrorCode.REQUIRED)


@pytest.mark.parametrize(
    "headers",
    [
        {**_headers(), "sEsSiOn-Id": "not-a-uuid"},
        {**_headers(), "THREAD-ID": "00000000-0000-0000-0000-000000000000"},
        {
            "Session-Id": ROOT_ID,
            "Thread-Id": ROOT_ID,
            "X-Codex-Turn-Metadata": "{not-json",
        },
        {
            "Session-Id": ROOT_ID,
            "Thread-Id": ROOT_ID,
            "X-Codex-Turn-Metadata": "[]",
        },
        {
            "Session-Id": ROOT_ID,
            "Thread-Id": ROOT_ID,
            "X-Codex-Turn-Metadata": json.dumps({"session_id": ROOT_ID, "thread_id": ROOT_ID, "turn_id": "not-a-uuid"}),
        },
        {
            "Session-Id": ROOT_ID,
            "Thread-Id": ROOT_ID,
            "X-Codex-Turn-Metadata": (
                '{"session_id":"'
                + ROOT_ID
                + '","session_id":"'
                + OTHER_ID
                + '","thread_id":"'
                + ROOT_ID
                + '","turn_id":"'
                + TURN_ID
                + '"}'
            ),
        },
    ],
)
def test_malformed_identity_has_stable_prompt_safe_error(headers: Mapping[str, str]) -> None:
    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_session_identity(headers, tenant_scope=_scope())

    _assert_error_code(error, CodexIdentityErrorCode.MALFORMED)
    assert "not-a-uuid" not in str(error.value)
    assert OTHER_ID not in str(error.value)


def test_malformed_payload_metadata_is_rejected_without_echoing_it() -> None:
    secret = "private prompt that must not appear"

    with pytest.raises(CodexIdentityError) as error:
        resolve_codex_session_identity(
            _headers(),
            tenant_scope=_scope(),
            client_metadata={"x-codex-turn-metadata": "{" + secret},
        )

    _assert_error_code(error, CodexIdentityErrorCode.MALFORMED)
    assert secret not in str(error.value)


def test_tenant_scope_is_server_derived_hashed_and_explicit() -> None:
    first = resolve_tenant_scope(api_key_id="api-key-row-1")
    same = resolve_tenant_scope(api_key_id="api-key-row-1")
    second = resolve_tenant_scope(api_key_id="api-key-row-2")
    anonymous = resolve_tenant_scope(anonymous_scope="deployment-local")

    assert first.kind == CodexTenantKind.API_KEY
    assert anonymous.kind == CodexTenantKind.ANONYMOUS
    assert first == same
    assert first != second
    assert first != anonymous
    assert first.key.startswith("codex-tenant:v1:")
    assert "api-key-row-1" not in first.key


@pytest.mark.parametrize(
    ("api_key_id", "anonymous_scope", "expected_code"),
    [
        (None, None, CodexIdentityErrorCode.REQUIRED),
        ("api-key-row-1", "deployment-local", CodexIdentityErrorCode.CONFLICT),
        ("", None, CodexIdentityErrorCode.MALFORMED),
        (None, "   ", CodexIdentityErrorCode.MALFORMED),
    ],
)
def test_invalid_server_tenant_context_fails_closed(
    api_key_id: str | None,
    anonymous_scope: str | None,
    expected_code: CodexIdentityErrorCode,
) -> None:
    with pytest.raises(CodexIdentityError) as error:
        resolve_tenant_scope(api_key_id=api_key_id, anonymous_scope=anonymous_scope)

    _assert_error_code(error, expected_code)


def test_same_wire_identity_is_isolated_across_server_tenants() -> None:
    first = resolve_codex_session_identity(_headers(), tenant_scope=_scope("api-key-row-1"))
    second = resolve_codex_session_identity(_headers(), tenant_scope=_scope("api-key-row-2"))

    assert first.root_session_id == second.root_session_id
    assert first.policy_key != second.policy_key
    assert first.activity_key != second.activity_key
    assert first.affinity_key != second.affinity_key
    assert first.root_alias_key != second.root_alias_key
    assert first.thread_alias_key != second.thread_alias_key
    assert first.turn_alias_key != second.turn_alias_key


def test_client_tenant_headers_cannot_change_server_scope() -> None:
    headers = {**_headers(), "X-Tenant-Id": "attacker-selected-tenant"}

    identity = resolve_codex_session_identity(headers, tenant_scope=_scope("trusted-api-key-row"))
    baseline = resolve_codex_session_identity(_headers(), tenant_scope=_scope("trusted-api-key-row"))

    assert identity.policy_key == baseline.policy_key
    assert "attacker-selected-tenant" not in identity.policy_key


def test_latest_user_turn_fingerprint_is_deterministic_for_complete_content() -> None:
    first_input: JsonValue = [
        {"role": "assistant", "content": "answer"},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "new"},
                {"detail": "high", "type": "input_image", "image_url": "data:image/png;base64,abc"},
            ],
        },
    ]
    reordered_objects: JsonValue = [
        {"content": "answer", "role": "assistant"},
        {
            "content": [
                {"text": "new", "type": "input_text"},
                {"image_url": "data:image/png;base64,abc", "type": "input_image", "detail": "high"},
            ],
            "role": "user",
        },
    ]

    fingerprint = fingerprint_latest_user_turn(first_input)

    assert fingerprint == fingerprint_latest_user_turn(reordered_objects)
    assert fingerprint is not None
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint)


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "input_image", "image_url": "https://example.test/private.png", "detail": "high"}],
        [{"type": "input_file", "file_url": "https://example.test/private.pdf", "filename": "private.pdf"}],
        [{"type": "unknown_future_block", "payload": "private"}],
        [{"type": "input_text", "text": ""}],
    ],
)
def test_classifier_render_rejects_non_text_or_incomplete_user_content(content: JsonValue) -> None:
    input_value: JsonValue = [{"role": "user", "content": content}]

    assert render_latest_user_turn(input_value) == ""
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint_latest_user_turn(input_value) or "")


def test_multiple_text_only_user_items_render_and_fingerprint_all_user_content() -> None:
    first: JsonValue = [
        {"role": "user", "content": [{"type": "input_text", "text": "first private intent"}]},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": [{"type": "input_text", "text": "latest text"}]},
    ]
    changed_earlier_user: JsonValue = [
        {"role": "user", "content": [{"type": "input_text", "text": "changed private intent"}]},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": [{"type": "input_text", "text": "latest text"}]},
    ]

    rendered = render_latest_user_turn(first)

    assert rendered
    assert json.loads(rendered) == [
        [{"text": "first private intent", "type": "input_text"}],
        [{"text": "latest text", "type": "input_text"}],
    ]
    assert fingerprint_latest_user_turn(first) != fingerprint_latest_user_turn(changed_earlier_user)


def test_multiple_user_items_fail_closed_when_any_item_is_not_text_only() -> None:
    input_value: JsonValue = [
        {"role": "user", "content": [{"type": "input_text", "text": "environment context"}]},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "classify this prompt"},
                {"type": "input_image", "image_url": "https://example.test/private.png"},
            ],
        },
    ]

    assert render_latest_user_turn(input_value) == ""
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint_latest_user_turn(input_value) or "")


def test_text_only_user_content_remains_classifier_representable() -> None:
    input_value: JsonValue = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "first"},
                {"type": "input_text", "text": "second"},
            ],
        }
    ]

    rendered = render_latest_user_turn(input_value)

    assert rendered
    assert "first" in rendered
    assert "second" in rendered


def test_latest_user_turn_fingerprint_does_not_truncate_long_content() -> None:
    shared_prefix = "x" * 20_000
    first: JsonValue = [{"role": "user", "content": shared_prefix + "A"}]
    second: JsonValue = [{"role": "user", "content": shared_prefix + "B"}]

    assert fingerprint_latest_user_turn(first) != fingerprint_latest_user_turn(second)


def test_latest_user_turn_fingerprint_preserves_content_order() -> None:
    first: JsonValue = [{"role": "user", "content": ["a", "b"]}]
    second: JsonValue = [{"role": "user", "content": ["b", "a"]}]

    assert fingerprint_latest_user_turn(first) != fingerprint_latest_user_turn(second)


def test_latest_user_turn_fingerprint_returns_none_for_continuation_without_user_item() -> None:
    continuation: JsonValue = [
        {"type": "function_call_output", "call_id": "call-1", "output": "done"},
        {"role": "assistant", "content": "continuing"},
    ]

    assert fingerprint_latest_user_turn(continuation) is None


def test_fingerprint_failure_does_not_expose_content(caplog: pytest.LogCaptureFixture) -> None:
    private_content = "do not log this private content"
    malformed: JsonValue = [{"role": "user", "content": {"private": private_content, "invalid_number": float("nan")}}]

    with pytest.raises(CodexIdentityError) as error:
        fingerprint_latest_user_turn(malformed)

    _assert_error_code(error, CodexIdentityErrorCode.MALFORMED)
    assert private_content not in str(error.value)
    assert private_content not in caplog.text
