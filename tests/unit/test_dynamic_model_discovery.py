from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.clients.codex_version import CodexVersionCache
from app.core.openai.model_catalog_repository import ModelCatalogRepository
from app.core.openai.model_registry import (
    ModelRegistry,
    UpstreamModel,
    extract_model_speed_tiers,
)
from app.db.migrate import check_migration_policy, run_upgrade
from app.db.models import ACCOUNT_PROVIDER_OPENAI_OAUTH, Account, AccountStatus, Base
from app.modules.proxy.load_balancer import _filter_accounts_for_model


def _make_model(
    slug: str,
    *,
    display_name: str | None = None,
    priority: int = 0,
    visibility: str = "list",
    speed_tiers: list[str] | None = None,
    plans: frozenset[str] = frozenset({"pro", "promax"}),
) -> UpstreamModel:
    tiers = speed_tiers or ["fast"]
    service_tiers = []
    for tier in tiers:
        if tier == "fast":
            service_tiers.append({"id": "priority", "name": "Fast"})
        elif tier == "ultrafast":
            service_tiers.append({"id": "ultrafast", "name": "Ultra Fast"})
    return UpstreamModel(
        slug=slug,
        display_name=display_name or slug,
        description=display_name or slug,
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level="medium",
        supports_reasoning_summaries=True,
        support_verbosity=True,
        default_verbosity="low",
        prefer_websockets=True,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version="0.166.0",
        priority=priority,
        available_in_plans=plans,
        raw={
            "visibility": visibility,
            "additional_speed_tiers": list(tiers),
            "service_tiers": service_tiers,
        },
    )


def _make_account(account_id: str, email: str, plan_type: str) -> Account:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return Account(
        id=account_id,
        chatgpt_account_id=f"org_{account_id}",
        email=email,
        plan_type=plan_type,
        provider_kind=ACCOUNT_PROVIDER_OPENAI_OAUTH,
        access_token_encrypted=b"a",
        refresh_token_encrypted=b"r",
        id_token_encrypted=b"i",
        last_refresh=now,
        status=AccountStatus.ACTIVE,
    )


@pytest.mark.asyncio
async def test_registry_merge_preserves_ultrafast_and_tracks_per_account_models() -> None:
    registry = ModelRegistry()
    now = datetime(2026, 12, 12, 1, 0, 0)
    promax_astra = _make_model("gpt-6.2-astra", speed_tiers=["fast", "ultrafast"], plans=frozenset({"promax"}))
    pro_astra = _make_model("gpt-6.2-astra", speed_tiers=["fast"], plans=frozenset({"pro"}))
    beta_only = _make_model("gpt-6.3-beta", speed_tiers=["fast", "ultrafast"], plans=frozenset({"promax"}))

    await registry.update(
        {"promax": [promax_astra, beta_only], "pro": [pro_astra]},
        per_account_results={
            "acct_promax": [promax_astra, beta_only],
            "acct_pro": [pro_astra],
        },
        client_version="0.177.1",
        refreshed_at=now,
    )

    merged_astra = registry.get_models_with_fallback()["gpt-6.2-astra"]
    assert extract_model_speed_tiers(merged_astra) == ("fast", "ultrafast")

    promax_map = registry.get_account_models("acct_promax")
    pro_map = registry.get_account_models("acct_pro")
    assert promax_map is not None and "gpt-6.3-beta" in promax_map
    assert extract_model_speed_tiers(promax_map["gpt-6.2-astra"]) == ("fast", "ultrafast")
    assert pro_map is not None and "gpt-6.3-beta" not in pro_map
    assert extract_model_speed_tiers(pro_map["gpt-6.2-astra"]) == ("fast",)

    assert registry.account_supports_model("acct_promax", "promax", "gpt-6.3-beta") is True
    assert registry.account_supports_model("acct_pro", "pro", "gpt-6.3-beta") is False
    assert registry.get_account_refreshed_at("acct_promax") == now


@pytest.mark.asyncio
async def test_filter_accounts_for_model_uses_per_account_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ModelRegistry()
    a_with = _make_account("acct_a", "a@example.com", "pro")
    b_without = _make_account("acct_b", "b@example.com", "pro")
    new_model = _make_model("gpt-6.3-preview", plans=frozenset({"pro"}))
    old_model = _make_model("gpt-6.2-astra", plans=frozenset({"pro"}))

    await registry.update(
        {"pro": [new_model, old_model]},
        per_account_results={
            "acct_a": [new_model, old_model],
            "acct_b": [old_model],
        },
        client_version="0.177.1",
        refreshed_at=datetime(2026, 12, 12, 1, 0, 0),
    )
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    eligible_new = _filter_accounts_for_model([a_with, b_without], "gpt-6.3-preview")
    assert [a.id for a in eligible_new] == ["acct_a"]

    eligible_old = _filter_accounts_for_model([a_with, b_without], "gpt-6.2-astra")
    assert [a.id for a in eligible_old] == ["acct_a", "acct_b"]


@pytest.mark.asyncio
async def test_catalog_repository_marks_newly_launched_models_after_initial_seed() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        t1 = datetime(2026, 12, 12, 1, 0, 0)
        t2 = t1 + timedelta(minutes=5)
        acct = _make_account("acct_1", "one@example.com", "promax")
        m1 = _make_model("gpt-6.2-astra", priority=0, speed_tiers=["fast", "ultrafast"])
        m2 = _make_model("gpt-6.3-nova", priority=0, speed_tiers=["fast", "ultrafast"])

        async with session_factory() as session:
            session.add(acct)
            await session.commit()

            repo = ModelCatalogRepository(session)
            new_first = await repo.persist_refresh(
                merged_models={"gpt-6.2-astra": m1},
                per_account_models={"acct_1": [m1]},
                client_version="0.177.1",
                refreshed_at=t1,
            )
            assert new_first == []

            new_second = await repo.persist_refresh(
                merged_models={"gpt-6.2-astra": m1, "gpt-6.3-nova": m2},
                per_account_models={"acct_1": [m2, m1]},
                client_version="0.178.0",
                refreshed_at=t2,
            )
            assert new_second == ["gpt-6.3-nova"]

            discovered = {row.slug: row for row in await repo.list_discovered_models()}
            assert discovered["gpt-6.2-astra"].is_initial_seed is True
            assert discovered["gpt-6.2-astra"].first_seen_at == t1
            assert discovered["gpt-6.2-astra"].last_seen_at == t2

            assert discovered["gpt-6.3-nova"].is_initial_seed is False
            assert discovered["gpt-6.3-nova"].first_seen_at == t2
            assert discovered["gpt-6.3-nova"].last_seen_at == t2

            acct_snaps = await repo.list_account_snapshots()
            assert "acct_1" in acct_snaps
            assert [m.slug for m in acct_snaps["acct_1"].models] == ["gpt-6.3-nova", "gpt-6.2-astra"]
            assert acct_snaps["acct_1"].refreshed_at == t2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_codex_version_cache_falls_back_to_npm_on_github_failure() -> None:
    cache = CodexVersionCache(ttl_seconds=60)

    gh_resp = MagicMock()
    gh_resp.status = 403
    gh_resp.__aenter__ = AsyncMock(return_value=gh_resp)
    gh_resp.__aexit__ = AsyncMock(return_value=False)

    npm_resp = MagicMock()
    npm_resp.status = 200
    npm_resp.json = AsyncMock(return_value={"name": "@openai/codex", "version": "0.179.0"})
    npm_resp.__aenter__ = AsyncMock(return_value=npm_resp)
    npm_resp.__aexit__ = AsyncMock(return_value=False)

    gh_session = MagicMock()
    gh_session.get = MagicMock(return_value=gh_resp)
    gh_session.__aenter__ = AsyncMock(return_value=gh_session)
    gh_session.__aexit__ = AsyncMock(return_value=False)

    npm_session = MagicMock()
    npm_session.get = MagicMock(return_value=npm_resp)
    npm_session.__aenter__ = AsyncMock(return_value=npm_session)
    npm_session.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "app.core.clients.codex_version.aiohttp.ClientSession",
        side_effect=[gh_session, npm_session],
    ):
        version = await cache.get_version()

    assert version == "0.179.0"


def test_dynamic_model_discovery_migration_passes_check(tmp_path: Path) -> None:
    db_file = tmp_path / "dynamic_models_mig.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    run_upgrade(db_url, "20261212_000000_add_accounts_codex_installation_id", bootstrap_legacy=False)
    run_upgrade(db_url, "head", bootstrap_legacy=False)
    check_migration_policy(db_url)
