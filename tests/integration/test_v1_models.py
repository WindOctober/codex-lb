from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.openai.model_registry import ReasoningLevel, UpstreamModel, get_model_registry
from app.core.utils.time import utcnow
from app.db.models import ACCOUNT_PROVIDER_API_KEY, Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.proxy import api as proxy_api

pytestmark = pytest.mark.integration

BOOTSTRAP_MODEL_SLUGS = {
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6-sol",
    "gpt-6-astra",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.2",
    "codex-auto-review",
}


def _make_upstream_model(
    slug: str,
    *,
    supported_in_api: bool = True,
    base_instructions: str = "",
    raw: dict | None = None,
) -> UpstreamModel:
    return UpstreamModel(
        slug=slug,
        display_name=slug,
        description=f"Test model {slug}",
        context_window=272000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(ReasoningLevel(effort="medium", description="default"),),
        default_reasoning_level="medium",
        supports_reasoning_summaries=True,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=supported_in_api,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
        base_instructions=base_instructions,
        raw=raw
        or {
            "shell_type": "shell_command",
            "visibility": "list",
            "availability_nux": None,
        },
    )


@pytest.mark.asyncio
async def test_models_response_projects_provider_models_before_repository_rollback(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with SessionLocal() as session:
        session.add(
            Account(
                id="provider-account",
                email="provider@example.com",
                plan_type="api_key_provider",
                provider_kind=ACCOUNT_PROVIDER_API_KEY,
                supported_models_json=json.dumps(["provider-only-model"]),
                access_token_encrypted=b"encrypted-access",
                refresh_token_encrypted=b"",
                id_token_encrypted=b"",
                last_refresh=utcnow(),
                status=AccountStatus.ACTIVE,
            )
        )
        await session.commit()

    rolled_back = False

    @asynccontextmanager
    async def background_session() -> AsyncIterator[AsyncSession]:
        nonlocal rolled_back
        async with SessionLocal() as session:
            try:
                yield session
            finally:
                if session.in_transaction():
                    await session.rollback()
                    rolled_back = True

    await _populate_test_registry()
    monkeypatch.setattr(proxy_api, "get_background_session", background_session)
    response = await async_client.get("/v1/models")

    assert response.status_code == 200
    assert rolled_back is True
    assert "provider-only-model" in {item["id"] for item in response.json()["data"]}


async def _populate_test_registry() -> None:
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
    ]
    await registry.update({"plus": models, "pro": models})


@pytest.mark.asyncio
async def test_v1_models_list(async_client):
    await _populate_test_registry()
    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["object"] == "list"
    data = payload["data"]
    assert isinstance(data, list)
    ids = {item["id"] for item in data}
    assert "gpt-5.2" in ids
    assert "gpt-5.3-codex" in ids
    for item in data:
        assert item["object"] == "model"
        assert item["owned_by"] == "codex-lb"
        assert "metadata" in item


@pytest.mark.asyncio
async def test_v1_models_uses_bootstrap_models_when_registry_not_populated(async_client):
    registry = get_model_registry()
    registry._snapshot = None
    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["object"] == "list"
    ids = {item["id"] for item in payload["data"]}
    assert ids == BOOTSTRAP_MODEL_SLUGS
    assert "gpt-5.6-sol" in ids


@pytest.mark.asyncio
async def test_v1_models_excludes_supported_in_api_false_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
        _make_upstream_model("gpt-hidden", supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    ids = {item["id"] for item in resp.json()["data"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(ids)
    assert "gpt-hidden" not in ids


@pytest.mark.asyncio
async def test_backend_codex_models_returns_format1(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
                "availability_nux": None,
                "upgrade": {"model": "gpt-5.4", "migration_markdown": "Upgrade!"},
            },
        ),
        _make_upstream_model(
            "gpt-5.2",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert "models" in payload
    assert isinstance(payload["models"], list)
    slugs = {m["slug"] for m in payload["models"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(slugs)
    assert payload["object"] == "list"
    data_ids = {m["id"] for m in payload["data"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(data_ids)


@pytest.mark.asyncio
async def test_backend_codex_models_entry_has_upstream_fields(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
                "availability_nux": None,
                "upgrade": {"model": "gpt-5.4", "migration_markdown": "Upgrade!"},
            },
            base_instructions="You are a helpful coding assistant.",
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entries = resp.json()["models"]
    entry = next(m for m in entries if m["slug"] == "gpt-5.3-codex")

    assert entry["display_name"] == "gpt-5.3-codex"
    assert entry["description"] == "Test model gpt-5.3-codex"
    assert entry["base_instructions"] == "You are a helpful coding assistant."
    assert entry["context_window"] == 272000
    assert entry["supported_in_api"] is True
    assert entry["shell_type"] == "shell_command"
    assert entry["visibility"] == "list"
    assert entry["availability_nux"] is None
    assert entry["upgrade"] == {"model": "gpt-5.4", "migration_markdown": "Upgrade!"}


@pytest.mark.asyncio
async def test_backend_codex_models_preserves_upstream_visibility(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entries = resp.json()["models"]
    entry = next(m for m in entries if m["slug"] == "gpt-5.3-codex")
    assert entry["visibility"] == "hide"


@pytest.mark.asyncio
async def test_backend_codex_models_filters_disallowed_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2", base_instructions="allowed"),
        _make_upstream_model("gpt-5.3-codex", base_instructions="blocked"),
    ]
    await registry.update({"plus": models, "pro": models})

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "codex-restricted",
            "allowedModels": ["gpt-5.2"],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    resp = await async_client.get("/backend-api/codex/models", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200
    entries = resp.json()["models"]
    assert [entry["slug"] for entry in entries] == ["gpt-5.2"]
    assert entries[0]["base_instructions"] == "allowed"


@pytest.mark.asyncio
async def test_backend_codex_models_excludes_supported_in_api_false_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
        _make_upstream_model("gpt-hidden", supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    slugs = {m["slug"] for m in resp.json()["models"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(slugs)
    assert "gpt-hidden" not in slugs


@pytest.mark.asyncio
async def test_backend_codex_models_uses_bootstrap_models_when_registry_not_populated(async_client):
    registry = get_model_registry()
    registry._snapshot = None
    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    slugs = {item["slug"] for item in payload["models"]}
    assert slugs == BOOTSTRAP_MODEL_SLUGS
    data_ids = {item["id"] for item in payload["data"]}
    assert data_ids == BOOTSTRAP_MODEL_SLUGS - {"codex-auto-review"}
    assert "gpt-5.6-sol" in slugs
    assert all(item["experimental_supported_tools"] == [] for item in payload["models"])


@pytest.mark.asyncio
async def test_codex_catalog_preserves_upstream_experimental_tools(async_client):
    model = _make_upstream_model("tool-model", raw={"experimental_supported_tools": ["test_tool"]})
    await get_model_registry().update({"pro": [model]})
    response = await async_client.get("/backend-api/codex/models")
    assert response.status_code == 200
    assert response.json()["models"][0]["experimental_supported_tools"] == ["test_tool"]


@pytest.mark.asyncio
async def test_model_sets_are_consistent_across_api_endpoints(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
        _make_upstream_model("gpt-hidden", supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    dashboard = await async_client.get("/api/models")
    v1 = await async_client.get("/v1/models")
    codex = await async_client.get("/backend-api/codex/models")

    assert dashboard.status_code == 200
    assert v1.status_code == 200
    assert codex.status_code == 200

    dashboard_ids = {item["id"] for item in dashboard.json()["models"]}
    v1_ids = {item["id"] for item in v1.json()["data"]}
    codex_slugs = {item["slug"] for item in codex.json()["models"]}
    assert "gpt-hidden" not in dashboard_ids
    assert "gpt-hidden" not in v1_ids
    assert "gpt-hidden" not in codex_slugs
    assert dashboard_ids == v1_ids == codex_slugs


@pytest.mark.asyncio
async def test_model_context_window_override(async_client, monkeypatch):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.4")]
    await registry.update({"pro": models})

    from app.core.config.settings import get_settings
    from app.modules.proxy import api as proxy_api_module

    original_settings = get_settings()
    patched = original_settings.model_copy(update={"model_context_window_overrides": {"gpt-5.4": 515000}})
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: patched)

    # /backend-api/codex/models
    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entry = next(m for m in resp.json()["models"] if m["slug"] == "gpt-5.4")
    assert entry["context_window"] == 515000

    # /v1/models
    resp_v1 = await async_client.get("/v1/models")
    assert resp_v1.status_code == 200
    v1_entry = next(m for m in resp_v1.json()["data"] if m["id"] == "gpt-5.4")
    assert v1_entry["metadata"]["context_window"] == 515000


@pytest.mark.asyncio
async def test_model_context_window_no_override(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.4")]
    await registry.update({"pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entry = next(m for m in resp.json()["models"] if m["slug"] == "gpt-5.4")
    assert entry["context_window"] == 272000


@pytest.mark.asyncio
@pytest.mark.parametrize("model_slug", ["gpt-6-astra", "gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"])
async def test_astra_bootstrap_discovery_and_key_filtering(async_client, model_slug):
    registry = get_model_registry()
    registry._snapshot = None
    for endpoint in ("/backend-api/codex/models", "/v1/models", "/api/models"):
        response = await async_client.get(endpoint)
        assert response.status_code == 200
        payload = response.json()
        field, identity = (
            ("models", "slug")
            if endpoint == "/backend-api/codex/models"
            else (("data", "id") if endpoint == "/v1/models" else ("models", "id"))
        )
        assert model_slug in {model[identity] for model in payload[field]}
        if endpoint == "/backend-api/codex/models":
            astra = next(model for model in payload["models"] if model["slug"] == "gpt-6-astra")
            assert astra["max_context_window"] == 872_000
            assert astra["default_reasoning_level"] == "medium"
            assert astra["visibility"] == "list"
            assert astra["availability_nux"]["message"].startswith("This is GPT-6,")
            assert astra["service_tiers"][0]["id"] == "priority"
            assert "gpt-6-astra" in {model["id"] for model in payload["data"]}
        elif endpoint == "/v1/models":
            assert "gpt-6-astra" in {model["id"] for model in payload["data"]}
        else:
            assert "gpt-6-astra" in {model["id"] for model in payload["models"]}

    enabled = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enabled.status_code == 200
    created = await async_client.post(
        "/api/api-keys/", json={"name": "astra-restricted", "allowedModels": ["gpt-5.6-sol"]}
    )
    assert created.status_code == 200
    headers = {"Authorization": f"Bearer {created.json()['key']}"}
    for endpoint, field, identity in (("/backend-api/codex/models", "models", "slug"), ("/v1/models", "data", "id")):
        response = await async_client.get(endpoint, headers=headers)
        assert response.status_code == 200
        assert "gpt-6-astra" not in {model[identity] for model in response.json()[field]}
        assert model_slug not in {model[identity] for model in response.json()[field]}


@pytest.mark.asyncio
async def test_codex_models_respects_account_header_and_dashboard_models_endpoint(
    async_client: AsyncClient,
) -> None:
    from app.core.openai.model_catalog_repository import ModelCatalogRepository

    now = utcnow()
    async with SessionLocal() as session:
        session.add_all(
            [
                Account(
                    id="acct-promax-1",
                    email="promax.user@example.com",
                    plan_type="promax",
                    access_token_encrypted=b"enc",
                    refresh_token_encrypted=b"enc",
                    id_token_encrypted=b"enc",
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                ),
                Account(
                    id="acct-pro-1",
                    email="pro.user@example.com",
                    plan_type="pro",
                    access_token_encrypted=b"enc",
                    refresh_token_encrypted=b"enc",
                    id_token_encrypted=b"enc",
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                ),
            ]
        )
        await session.commit()

    promax_astra = _make_upstream_model(
        "gpt-6.2-astra",
        raw={"visibility": "list", "additional_speed_tiers": ["fast", "ultrafast"]},
    )
    pro_astra = _make_upstream_model(
        "gpt-6.2-astra",
        raw={"visibility": "list", "additional_speed_tiers": ["fast"]},
    )
    brand_new = _make_upstream_model(
        "gpt-6.5-nova",
        raw={"visibility": "list", "additional_speed_tiers": ["fast", "ultrafast"]},
    )

    registry = get_model_registry()
    await registry.update(
        {"promax": [promax_astra, brand_new], "pro": [pro_astra]},
        per_account_results={
            "acct-promax-1": [promax_astra, brand_new],
            "acct-pro-1": [pro_astra],
        },
        client_version="0.177.1",
        refreshed_at=now,
    )

    async with SessionLocal() as session:
        repo = ModelCatalogRepository(session)
        await repo.persist_refresh(
            merged_models={"gpt-6.2-astra": pro_astra},
            per_account_models={"acct-pro-1": [pro_astra]},
            client_version="0.177.1",
            refreshed_at=now,
        )
        await session.commit()

    async with SessionLocal() as session:
        repo = ModelCatalogRepository(session)
        await repo.persist_refresh(
            merged_models={"gpt-6.2-astra": promax_astra, "gpt-6.5-nova": brand_new},
            per_account_models={
                "acct-promax-1": [promax_astra, brand_new],
                "acct-pro-1": [pro_astra],
            },
            client_version="0.177.1",
            refreshed_at=now,
        )
        await session.commit()

    promax_resp = await async_client.get(
        "/backend-api/codex/models",
        headers={"X-Codex-Lb-Account": "promax.user"},
    )
    assert promax_resp.status_code == 200
    promax_models = {m["slug"]: m for m in promax_resp.json()["models"]}
    assert promax_models["gpt-6.2-astra"]["additional_speed_tiers"] == ["fast", "ultrafast"]
    assert "gpt-6.5-nova" in promax_models

    pro_resp = await async_client.get(
        "/backend-api/codex/models",
        headers={"X-Codex-Lb-Account": "pro.user"},
    )
    assert pro_resp.status_code == 200
    pro_models = {m["slug"]: m for m in pro_resp.json()["models"]}
    assert pro_models["gpt-6.2-astra"]["additional_speed_tiers"] == ["fast"]
    assert "gpt-6.5-nova" not in pro_models

    dash_resp = await async_client.get("/api/dashboard/models")
    assert dash_resp.status_code == 200
    dash = dash_resp.json()
    assert dash["clientVersion"] == "0.177.1"
    assert dash["newModelCount"] == 1
    assert dash["models"][0]["slug"] == "gpt-6.5-nova"
    assert dash["models"][0]["isNew"] is True
    assert dash["models"][0]["firstSeenAt"] is not None
    assert dash["models"][0]["accountEmails"] == ["promax.user@example.com"]
