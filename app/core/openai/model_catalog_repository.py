from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.openai.model_registry import (
    ReasoningLevel,
    UpstreamModel,
    extract_model_speed_tiers,
    model_visibility,
)
from app.core.types import JsonValue
from app.db.models import AccountModelSnapshot, DiscoveredModel


@dataclass(frozen=True)
class StoredAccountModelSummary:
    slug: str
    display_name: str
    visibility: str
    priority: int
    service_tiers: tuple[str, ...]
    context_window: int
    minimal_client_version: str | None


@dataclass(frozen=True)
class StoredAccountModelCatalog:
    account_id: str
    models: tuple[StoredAccountModelSummary, ...]
    client_version: str | None
    refreshed_at: datetime


@dataclass(frozen=True)
class StoredDiscoveredModel:
    slug: str
    display_name: str
    visibility: str
    priority: int
    service_tiers: tuple[str, ...]
    minimal_client_version: str | None
    context_window: int
    first_seen_at: datetime
    last_seen_at: datetime
    is_initial_seed: bool
    last_client_version: str | None


def _parse_str_tuple(raw_json: str) -> tuple[str, ...]:
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(item for item in parsed if isinstance(item, str) and item)


def _serialize_account_models(models: list[UpstreamModel]) -> str:
    payload = [
        {
            "slug": model.slug,
            "display_name": model.display_name or model.slug,
            "visibility": model_visibility(model),
            "priority": model.priority,
            "service_tiers": list(extract_model_speed_tiers(model)),
            "context_window": model.context_window,
            "minimal_client_version": model.minimal_client_version,
        }
        for model in models
    ]
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _parse_account_models(raw_json: str) -> tuple[StoredAccountModelSummary, ...]:
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    items: list[StoredAccountModelSummary] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        display_name = entry.get("display_name")
        visibility = entry.get("visibility")
        priority = entry.get("priority")
        raw_tiers = entry.get("service_tiers")
        tiers = tuple(t for t in raw_tiers if isinstance(t, str) and t) if isinstance(raw_tiers, list) else ()
        ctx = entry.get("context_window")
        min_ver = entry.get("minimal_client_version")
        items.append(
            StoredAccountModelSummary(
                slug=slug,
                display_name=display_name if isinstance(display_name, str) and display_name else slug,
                visibility=visibility if isinstance(visibility, str) and visibility else "list",
                priority=int(priority) if isinstance(priority, (int, float)) and not isinstance(priority, bool) else 0,
                service_tiers=tiers,
                context_window=int(ctx) if isinstance(ctx, (int, float)) and not isinstance(ctx, bool) else 0,
                minimal_client_version=min_ver if isinstance(min_ver, str) and min_ver else None,
            )
        )
    return tuple(items)


def stored_summary_to_upstream_model(
    item: StoredAccountModelSummary,
    *,
    plan_type: str | None = None,
) -> UpstreamModel:
    service_tiers_payload: list[JsonValue] = []
    for tier in item.service_tiers:
        if tier == "fast":
            service_tiers_payload.append({"id": "priority", "name": "Fast"})
        elif tier == "ultrafast":
            service_tiers_payload.append({"id": "ultrafast", "name": "Ultra Fast"})
    raw: dict[str, JsonValue] = {
        "visibility": item.visibility,
        "additional_speed_tiers": cast(JsonValue, list(item.service_tiers)),
        "service_tiers": cast(JsonValue, service_tiers_payload),
    }
    return UpstreamModel(
        slug=item.slug,
        display_name=item.display_name,
        description=item.display_name,
        context_window=item.context_window,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(
            ReasoningLevel(effort="low", description="Low reasoning effort"),
            ReasoningLevel(effort="medium", description="Medium reasoning effort"),
            ReasoningLevel(effort="high", description="High reasoning effort"),
            ReasoningLevel(effort="xhigh", description="Extra high reasoning effort"),
        ),
        default_reasoning_level="medium",
        supports_reasoning_summaries=True,
        support_verbosity=True,
        default_verbosity="low",
        prefer_websockets=True,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=item.minimal_client_version,
        priority=item.priority,
        available_in_plans=frozenset({plan_type}) if plan_type else frozenset(),
        raw=raw,
    )


class ModelCatalogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_discovered_models(self) -> list[StoredDiscoveredModel]:
        result = await self._session.execute(select(DiscoveredModel))
        rows = result.scalars().all()
        return [
            StoredDiscoveredModel(
                slug=row.slug,
                display_name=row.display_name,
                visibility=row.visibility,
                priority=row.priority,
                service_tiers=_parse_str_tuple(row.service_tiers_json),
                minimal_client_version=row.minimal_client_version,
                context_window=row.context_window,
                first_seen_at=row.first_seen_at,
                last_seen_at=row.last_seen_at,
                is_initial_seed=bool(row.is_initial_seed),
                last_client_version=row.last_client_version,
            )
            for row in rows
        ]

    async def list_account_snapshots(self) -> dict[str, StoredAccountModelCatalog]:
        result = await self._session.execute(select(AccountModelSnapshot))
        rows = result.scalars().all()
        return {
            row.account_id: StoredAccountModelCatalog(
                account_id=row.account_id,
                models=_parse_account_models(row.models_json),
                client_version=row.client_version,
                refreshed_at=row.refreshed_at,
            )
            for row in rows
        }

    async def persist_refresh(
        self,
        *,
        merged_models: dict[str, UpstreamModel],
        per_account_models: dict[str, list[UpstreamModel]],
        client_version: str | None,
        refreshed_at: datetime,
    ) -> list[str]:
        """Persist discovered models and per-account snapshots; return newly discovered slugs."""
        existing_rows_res = await self._session.execute(select(DiscoveredModel))
        existing_by_slug = {row.slug: row for row in existing_rows_res.scalars().all()}
        is_seed_pass = len(existing_by_slug) == 0
        newly_discovered: list[str] = []

        for slug, model in merged_models.items():
            tiers = list(extract_model_speed_tiers(model))
            tiers_json = json.dumps(tiers, ensure_ascii=True, separators=(",", ":"))
            vis = model_visibility(model)
            existing = existing_by_slug.get(slug)
            if existing is None:
                self._session.add(
                    DiscoveredModel(
                        slug=slug,
                        display_name=model.display_name or slug,
                        visibility=vis,
                        priority=model.priority,
                        service_tiers_json=tiers_json,
                        minimal_client_version=model.minimal_client_version,
                        context_window=model.context_window,
                        first_seen_at=refreshed_at,
                        last_seen_at=refreshed_at,
                        is_initial_seed=is_seed_pass,
                        last_client_version=client_version,
                    )
                )
                if not is_seed_pass:
                    newly_discovered.append(slug)
            else:
                existing.display_name = model.display_name or existing.display_name
                existing.visibility = vis
                existing.priority = model.priority
                existing.service_tiers_json = tiers_json
                existing.minimal_client_version = model.minimal_client_version or existing.minimal_client_version
                if model.context_window > 0:
                    existing.context_window = model.context_window
                existing.last_seen_at = refreshed_at
                existing.last_client_version = client_version

        existing_acct_res = await self._session.execute(select(AccountModelSnapshot))
        existing_acct = {row.account_id: row for row in existing_acct_res.scalars().all()}
        for account_id, models_list in per_account_models.items():
            models_json = _serialize_account_models(models_list)
            row = existing_acct.get(account_id)
            if row is None:
                self._session.add(
                    AccountModelSnapshot(
                        account_id=account_id,
                        models_json=models_json,
                        client_version=client_version,
                        refreshed_at=refreshed_at,
                    )
                )
            else:
                row.models_json = models_json
                row.client_version = client_version
                row.refreshed_at = refreshed_at

        await self._session.commit()
        return newly_discovered
