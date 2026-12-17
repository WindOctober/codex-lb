from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query

from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.config.settings import get_settings
from app.core.openai.model_catalog_repository import ModelCatalogRepository
from app.core.openai.model_refresh_scheduler import refresh_model_catalog_now
from app.core.openai.model_registry import (
    extract_model_speed_tiers,
    get_model_registry,
    is_public_model,
    model_visibility,
)
from app.db.session import get_background_session
from app.dependencies import DashboardContext, ProxyContext, get_dashboard_context, get_proxy_context
from app.modules.accounts.repository import AccountsRepository
from app.modules.dashboard.reset_trackers import ResetTrackersService, get_reset_trackers_service
from app.modules.dashboard.schemas import (
    DashboardBridgeRuntimeResponse,
    DashboardDiscoveredModel,
    DashboardModelCatalogResponse,
    DashboardOverviewResponse,
    DashboardOverviewTimeframeKey,
    DashboardResetTrackersResponse,
)

router = APIRouter(
    prefix="/api",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@router.get("/dashboard/overview", response_model=DashboardOverviewResponse)
async def get_overview(
    timeframe: DashboardOverviewTimeframeKey = Query("7d"),
    context: DashboardContext = Depends(get_dashboard_context),
) -> DashboardOverviewResponse:
    return await context.service.get_overview(timeframe)


@router.get("/dashboard/bridge-runtime", response_model=DashboardBridgeRuntimeResponse)
async def get_bridge_runtime(
    limit: int = Query(100, ge=1, le=500),
    context: ProxyContext = Depends(get_proxy_context),
) -> DashboardBridgeRuntimeResponse:
    snapshot = await context.service.get_http_bridge_runtime_snapshot(session_sample_limit=limit)
    return DashboardBridgeRuntimeResponse.model_validate(snapshot, from_attributes=True)


@router.get("/dashboard/reset-trackers", response_model=DashboardResetTrackersResponse)
async def get_reset_trackers(
    refresh: bool = Query(False),
    service: ResetTrackersService = Depends(get_reset_trackers_service),
) -> DashboardResetTrackersResponse:
    snapshot = await service.get_trackers(refresh=refresh)
    return DashboardResetTrackersResponse.model_validate(snapshot, from_attributes=True)


@router.get("/dashboard/models", response_model=DashboardModelCatalogResponse)
async def get_dashboard_models(
    refresh: bool = Query(False),
) -> DashboardModelCatalogResponse:
    if refresh:
        await refresh_model_catalog_now()

    settings = get_settings()
    registry = get_model_registry()
    snapshot = registry.get_snapshot()

    async with get_background_session() as session:
        catalog_repo = ModelCatalogRepository(session)
        accounts_repo = AccountsRepository(session)
        discovered_rows = await catalog_repo.list_discovered_models()
        acct_snapshots = await catalog_repo.list_account_snapshots()
        accounts = await accounts_repo.list_accounts()
        account_info_by_id = {account.id: (account.email, account.plan_type) for account in accounts}

    discovered_by_slug = {row.slug: row for row in discovered_rows}

    # Build slug -> account_ids / emails / plans from live or persisted account snapshots
    slug_account_ids: dict[str, list[str]] = {}
    slug_account_emails: dict[str, list[str]] = {}
    slug_plans: dict[str, set[str]] = {}
    latest_refreshed_at: datetime | None = snapshot.refreshed_at if snapshot is not None else None
    client_version: str | None = snapshot.client_version if snapshot is not None else None

    if snapshot is not None and snapshot.account_models:
        for acct_id, acct_models in snapshot.account_models.items():
            acct_info = account_info_by_id.get(acct_id)
            for slug in acct_models:
                slug_account_ids.setdefault(slug, []).append(acct_id)
                if acct_info is not None:
                    acct_email, acct_plan = acct_info
                    slug_account_emails.setdefault(slug, []).append(acct_email)
                    if acct_plan:
                        slug_plans.setdefault(slug, set()).add(acct_plan)
    else:
        for acct_id, acct_snap in acct_snapshots.items():
            acct_info = account_info_by_id.get(acct_id)
            if latest_refreshed_at is None or acct_snap.refreshed_at > latest_refreshed_at:
                latest_refreshed_at = acct_snap.refreshed_at
                client_version = acct_snap.client_version or client_version
            for model_item in acct_snap.models:
                slug_account_ids.setdefault(model_item.slug, []).append(acct_id)
                if acct_info is not None:
                    acct_email, acct_plan = acct_info
                    slug_account_emails.setdefault(model_item.slug, []).append(acct_email)
                    if acct_plan:
                        slug_plans.setdefault(model_item.slug, set()).add(acct_plan)

    items: list[DashboardDiscoveredModel] = []
    if discovered_rows:
        for row in discovered_rows:
            if latest_refreshed_at is None or row.last_seen_at > latest_refreshed_at:
                latest_refreshed_at = row.last_seen_at
                client_version = row.last_client_version or client_version
            items.append(
                DashboardDiscoveredModel(
                    slug=row.slug,
                    display_name=row.display_name,
                    visibility=row.visibility,
                    priority=row.priority,
                    service_tiers=list(row.service_tiers),
                    minimal_client_version=row.minimal_client_version,
                    context_window=row.context_window,
                    first_seen_at=_as_utc(row.first_seen_at),
                    last_seen_at=_as_utc(row.last_seen_at),
                    is_new=not row.is_initial_seed,
                    account_ids=sorted(set(slug_account_ids.get(row.slug, []))),
                    account_emails=sorted(set(slug_account_emails.get(row.slug, []))),
                    plans=sorted(slug_plans.get(row.slug, set())),
                )
            )
    else:
        for slug, model in registry.get_models_with_fallback().items():
            if not is_public_model(model, None):
                continue
            row = discovered_by_slug.get(slug)
            items.append(
                DashboardDiscoveredModel(
                    slug=slug,
                    display_name=model.display_name or slug,
                    visibility=model_visibility(model),
                    priority=model.priority,
                    service_tiers=list(extract_model_speed_tiers(model)),
                    minimal_client_version=model.minimal_client_version,
                    context_window=model.context_window,
                    first_seen_at=_as_utc(row.first_seen_at) if row else None,
                    last_seen_at=_as_utc(row.last_seen_at) if row else None,
                    is_new=(not row.is_initial_seed) if row else False,
                    account_ids=sorted(set(slug_account_ids.get(slug, []))),
                    account_emails=sorted(set(slug_account_emails.get(slug, []))),
                    plans=sorted(slug_plans.get(slug, set()) or set(model.available_in_plans)),
                )
            )

    items.sort(
        key=lambda m: (
            0 if m.is_new else 1,
            -(m.first_seen_at.timestamp()) if m.is_new and m.first_seen_at else 0.0,
            0 if m.visibility == "list" else 1,
            m.priority,
            m.slug,
        )
    )
    new_count = sum(1 for m in items if m.is_new)
    return DashboardModelCatalogResponse(
        refreshed_at=_as_utc(latest_refreshed_at),
        client_version=client_version,
        auto_refresh_enabled=settings.model_registry_enabled,
        refresh_interval_seconds=settings.model_registry_refresh_interval_seconds,
        new_model_count=new_count,
        models=items,
    )


@router.get("/models")
async def list_models() -> dict:
    registry = get_model_registry()
    models_by_slug = registry.get_models_with_fallback()
    if not models_by_slug:
        return {"models": []}
    models = [
        {"id": slug, "name": model.display_name or slug}
        for slug, model in models_by_slug.items()
        if is_public_model(model, None)
    ]
    return {"models": models}
