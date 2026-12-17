from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.clients.proxy import (
    _build_upstream_headers,
    _build_upstream_transcribe_headers,
    _build_upstream_websocket_headers,
    apply_codex_installation_headers,
    apply_codex_installation_metadata,
    compact_responses,
    filter_inbound_headers,
    stamp_response_create_text_installation_id,
    stream_responses,
)
from app.core.clients.proxy_websocket import (
    _build_upstream_websocket_headers as build_ws_client_headers,
)
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
from app.db.migrate import check_migration_policy, run_upgrade
from app.db.models import (
    ACCOUNT_PROVIDER_API_KEY,
    ACCOUNT_PROVIDER_OPENAI_OAUTH,
    Account,
    AccountStatus,
    Base,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy._service.upstream_account import (
    _account_codex_installation_id,
    _clone_account_snapshot,
)


def _make_account(
    account_id: str,
    email: str,
    *,
    chatgpt_account_id: str | None = "org_1",
    codex_installation_id: str | None = None,
    provider_kind: str = ACCOUNT_PROVIDER_OPENAI_OAUTH,
) -> Account:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    kwargs: dict[str, Any] = {
        "id": account_id,
        "chatgpt_account_id": chatgpt_account_id,
        "email": email,
        "plan_type": "plus",
        "provider_kind": provider_kind,
        "access_token_encrypted": b"enc_access",
        "refresh_token_encrypted": b"enc_refresh",
        "id_token_encrypted": b"enc_id",
        "last_refresh": now,
        "status": AccountStatus.ACTIVE,
    }
    if codex_installation_id is not None:
        kwargs["codex_installation_id"] = codex_installation_id
    return Account(**kwargs)


def test_filter_inbound_headers_strips_client_installation_id() -> None:
    filtered = filter_inbound_headers(
        {
            "X-Codex-Installation-Id": "client-uuid",
            "x-codex-turn-metadata": '{"turn_id":"t1","installation_id":"client-uuid"}',
            "session_id": "sess-1",
        }
    )
    assert all(key.lower() != "x-codex-installation-id" for key in filtered)
    assert filtered["x-codex-turn-metadata"] == '{"turn_id":"t1","installation_id":"client-uuid"}'
    assert filtered["session_id"] == "sess-1"


def test_apply_codex_installation_metadata_replaces_client_and_turn_metadata() -> None:
    payload: dict[str, Any] = {
        "model": "gpt-6-astra",
        "client_metadata": {
            "X-Codex-Installation-Id": "client-uuid",
            "x-codex-turn-metadata": '{"turn_id":"t1","installation_id":"client-uuid","sandbox":"workspace-write"}',
            "custom-key": "keep-me",
        },
    }
    apply_codex_installation_metadata(payload, "acct-a-uuid")
    metadata = payload["client_metadata"]
    assert metadata["x-codex-installation-id"] == "acct-a-uuid"
    assert "X-Codex-Installation-Id" not in metadata
    assert metadata["custom-key"] == "keep-me"
    assert json.loads(metadata["x-codex-turn-metadata"]) == {
        "turn_id": "t1",
        "installation_id": "acct-a-uuid",
        "sandbox": "workspace-write",
    }


def test_apply_codex_installation_metadata_preserves_malformed_or_missing_turn_metadata() -> None:
    payload: dict[str, Any] = {
        "client_metadata": {
            "x-codex-turn-metadata": "{not-json",
        }
    }
    apply_codex_installation_metadata(payload, "acct-a-uuid")
    assert payload["client_metadata"]["x-codex-turn-metadata"] == "{not-json"
    assert payload["client_metadata"]["x-codex-installation-id"] == "acct-a-uuid"

    payload_without_field: dict[str, Any] = {
        "client_metadata": {
            "x-codex-turn-metadata": '{"turn_id":"t2"}',
        }
    }
    apply_codex_installation_metadata(payload_without_field, "acct-a-uuid")
    assert payload_without_field["client_metadata"]["x-codex-turn-metadata"] == '{"turn_id":"t2"}'


def test_apply_codex_installation_headers_omits_standalone_and_rewrites_turn_metadata() -> None:
    headers = apply_codex_installation_headers(
        {
            "X-Codex-Installation-Id": "client-uuid",
            "X-Codex-Turn-Metadata": '{"turn_id":"t1","installation_id":"client-uuid"}',
            "session_id": "s1",
        },
        "acct-b-uuid",
    )
    assert all(k.lower() != "x-codex-installation-id" for k in headers)
    assert json.loads(headers["X-Codex-Turn-Metadata"]) == {
        "turn_id": "t1",
        "installation_id": "acct-b-uuid",
    }
    assert headers["session_id"] == "s1"


def test_header_builders_never_emit_standalone_installation_header() -> None:
    inbound = {
        "X-Codex-Installation-Id": "client-uuid",
        "x-codex-turn-metadata": '{"turn_id":"t1","installation_id":"client-uuid"}',
        "user-agent": "codex_cli_rs/0.150.1",
    }
    http_headers = _build_upstream_headers(inbound, "tok", "org_1", codex_installation_id="acct-1-uuid")
    ws_headers = _build_upstream_websocket_headers(inbound, "tok", "org_1", codex_installation_id="acct-1-uuid")
    ws_client_headers = build_ws_client_headers(dict(inbound), "tok", "org_1", codex_installation_id="acct-1-uuid")
    transcribe_headers = _build_upstream_transcribe_headers(
        inbound,
        "tok",
        "org_1",
        codex_installation_id="acct-1-uuid",
    )

    for built in (http_headers, ws_headers, ws_client_headers, transcribe_headers):
        assert all(k.lower() != "x-codex-installation-id" for k in built)
        assert json.loads(built["x-codex-turn-metadata"])["installation_id"] == "acct-1-uuid"


def test_stamp_response_create_text_installation_id_updates_on_failover() -> None:
    frame = json.dumps(
        {
            "type": "response.create",
            "model": "gpt-6-astra",
            "client_metadata": {
                "x-codex-installation-id": "client-uuid",
                "x-codex-turn-metadata": '{"turn_id":"t1","installation_id":"client-uuid"}',
            },
        }
    )
    stamped_a = stamp_response_create_text_installation_id(frame, "acct-a-uuid")
    parsed_a = json.loads(stamped_a)
    assert parsed_a["client_metadata"]["x-codex-installation-id"] == "acct-a-uuid"
    assert json.loads(parsed_a["client_metadata"]["x-codex-turn-metadata"])["installation_id"] == "acct-a-uuid"

    stamped_b = stamp_response_create_text_installation_id(stamped_a, "acct-b-uuid")
    parsed_b = json.loads(stamped_b)
    assert parsed_b["client_metadata"]["x-codex-installation-id"] == "acct-b-uuid"
    assert json.loads(parsed_b["client_metadata"]["x-codex-turn-metadata"])["installation_id"] == "acct-b-uuid"

    non_create = json.dumps({"type": "ping", "ts": 1})
    assert stamp_response_create_text_installation_id(non_create, "acct-a-uuid") == non_create


def test_account_codex_installation_id_and_clone_snapshot() -> None:
    oauth_acct = _make_account("acct_1", "a@example.com", codex_installation_id="inst-a")
    api_key_acct = _make_account(
        "acct_2",
        "b@example.com",
        codex_installation_id="inst-b",
        provider_kind=ACCOUNT_PROVIDER_API_KEY,
    )
    assert _account_codex_installation_id(oauth_acct) == "inst-a"
    assert _account_codex_installation_id(api_key_acct) is None

    cloned = _clone_account_snapshot(oauth_acct)
    assert cloned.codex_installation_id == "inst-a"


class _FakeSSEContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def iter_chunked(self, size: int):
        _ = size
        for chunk in self._chunks:
            yield chunk


class _FakePostResponse:
    def __init__(self, status: int, *, chunks: list[bytes] | None = None, json_data: dict[str, Any] | None = None):
        self.status = status
        self.reason = "OK"
        self.content = _FakeSSEContent(chunks or [])
        self._json_data = json_data or {}

    async def __aenter__(self) -> _FakePostResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def json(self, *, content_type: str | None = None) -> dict[str, Any]:
        _ = content_type
        return self._json_data

    async def text(self, *, encoding: str | None = None, errors: str = "strict") -> str:
        _ = encoding, errors
        return json.dumps(self._json_data)


class _CapturingClientSession:
    def __init__(self, response: _FakePostResponse) -> None:
        self.calls: list[dict[str, Any]] = []
        self._response = response

    def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], **kwargs: Any) -> _FakePostResponse:
        self.calls.append({"url": url, "json": json, "headers": dict(headers), "kwargs": kwargs})
        return self._response


@pytest.mark.asyncio
async def test_stream_responses_stamps_codex_client_metadata_and_omits_standalone_header() -> None:
    completed_event = b'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed"}}\n\n'
    fake_session = _CapturingClientSession(_FakePostResponse(200, chunks=[completed_event]))
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-6-astra",
            "instructions": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "stream": True,
            "client_metadata": {
                "x-codex-installation-id": "client-uuid",
                "x-codex-turn-metadata": '{"turn_id":"t1","installation_id":"client-uuid"}',
            },
        }
    )
    events = [
        ev
        async for ev in stream_responses(
            payload,
            {
                "X-Codex-Installation-Id": "client-uuid",
                "x-codex-turn-metadata": '{"turn_id":"t1","installation_id":"client-uuid"}',
            },
            "access-tok",
            "org_1",
            wire_api="codex",
            session=fake_session,  # type: ignore[arg-type]
            upstream_stream_transport_override="http",
            codex_installation_id="acct-owned-uuid",
        )
    ]
    assert len(events) == 1
    assert len(fake_session.calls) == 1
    sent = fake_session.calls[0]
    assert all(k.lower() != "x-codex-installation-id" for k in sent["headers"])
    assert json.loads(sent["headers"]["x-codex-turn-metadata"])["installation_id"] == "acct-owned-uuid"
    assert sent["json"]["client_metadata"]["x-codex-installation-id"] == "acct-owned-uuid"
    assert json.loads(sent["json"]["client_metadata"]["x-codex-turn-metadata"])["installation_id"] == "acct-owned-uuid"


@pytest.mark.asyncio
async def test_compact_responses_strips_client_metadata_and_normalizes_turn_metadata_header() -> None:
    fake_session = _CapturingClientSession(
        _FakePostResponse(
            200,
            json_data={"id": "cmp_1", "object": "response.compaction", "output": []},
        )
    )
    payload = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-6-astra",
            "instructions": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "client_metadata": {"x-codex-installation-id": "client-uuid"},
        }
    )
    result = await compact_responses(
        payload,
        {
            "X-Codex-Installation-Id": "client-uuid",
            "x-codex-turn-metadata": '{"turn_id":"t2","installation_id":"client-uuid"}',
        },
        "access-tok",
        "org_1",
        wire_api="codex",
        session=fake_session,  # type: ignore[arg-type]
        codex_installation_id="acct-compact-uuid",
    )
    assert result.id == "cmp_1"
    sent = fake_session.calls[0]
    assert "client_metadata" not in sent["json"]
    assert all(k.lower() != "x-codex-installation-id" for k in sent["headers"])
    assert json.loads(sent["headers"]["x-codex-turn-metadata"])["installation_id"] == "acct-compact-uuid"


@pytest.mark.asyncio
async def test_account_repository_preserves_codex_installation_id_on_upsert_and_reauth() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        async with session_factory() as session:
            repo = AccountsRepository(session)
            created = await repo.upsert(
                _make_account("acct_1", "user@example.com", chatgpt_account_id="org_a"),
                merge_by_email=True,
            )
            original_id = created.codex_installation_id
            assert original_id
            uuid.UUID(original_id)

            updated = await repo.upsert(
                _make_account(
                    "acct_1",
                    "user@example.com",
                    chatgpt_account_id="org_a",
                    codex_installation_id="different-uuid-should-not-overwrite",
                ),
                merge_by_email=True,
            )
            assert updated.codex_installation_id == original_id

            reauthed = await repo.upsert_openai_reauth(
                _make_account(
                    "acct_1",
                    "user@example.com",
                    chatgpt_account_id="org_a",
                    codex_installation_id="another-uuid-should-not-overwrite",
                )
            )
            assert reauthed.codex_installation_id == original_id

            targeted = await repo.update_openai_reauth_target(
                "acct_1",
                _make_account(
                    "acct_1",
                    "user@example.com",
                    chatgpt_account_id="org_a",
                    codex_installation_id="third-uuid-should-not-overwrite",
                ),
            )
            assert targeted.codex_installation_id == original_id
    finally:
        await engine.dispose()


def test_migration_backfills_accounts_codex_installation_id_and_passes_check(tmp_path: Path) -> None:
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    run_upgrade(db_url, "20261114_000000_add_account_quality_monitor", bootstrap_legacy=False)

    sync_engine = sa.create_engine(f"sqlite:///{db_file}")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with sync_engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO accounts (id, chatgpt_account_id, email, plan_type, provider_kind, "
                "upstream_priority, kyc_enabled, fast_service_tier_enabled, primary_drain_priority_enabled, "
                "access_token_encrypted, refresh_token_encrypted, id_token_encrypted, last_refresh, status) "
                "VALUES (:id, :cgpt, :email, 'plus', 'openai_oauth', 100, 0, 0, 0, :a, :r, :i, :lr, 'active')"
            ),
            [
                {
                    "id": "acct_m1",
                    "cgpt": "org1",
                    "email": "m1@example.com",
                    "a": b"a",
                    "r": b"r",
                    "i": b"i",
                    "lr": now,
                },
                {
                    "id": "acct_m2",
                    "cgpt": "org2",
                    "email": "m2@example.com",
                    "a": b"a",
                    "r": b"r",
                    "i": b"i",
                    "lr": now,
                },
            ],
        )

    run_upgrade(db_url, "head", bootstrap_legacy=False)
    check_migration_policy(db_url)

    with sync_engine.connect() as conn:
        rows = conn.execute(sa.text("SELECT id, codex_installation_id FROM accounts ORDER BY id")).fetchall()
    sync_engine.dispose()

    assert len(rows) == 2
    ids = [row[1] for row in rows]
    assert all(isinstance(val, str) and val for val in ids)
    assert len(set(ids)) == 2
    for val in ids:
        uuid.UUID(val)
