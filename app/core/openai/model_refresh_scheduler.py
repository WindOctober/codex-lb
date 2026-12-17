from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, cast

from app.core.auth.refresh import RefreshError
from app.core.clients.codex_version import get_codex_version_cache
from app.core.clients.model_fetcher import ModelFetchError, fetch_models_for_plan
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.openai.model_catalog_repository import (
    ModelCatalogRepository,
    stored_summary_to_upstream_model,
)
from app.core.openai.model_registry import UpstreamModel, get_model_registry
from app.core.utils.time import utcnow
from app.db.models import ACCOUNT_PROVIDER_OPENAI_OAUTH, Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.repository import AccountsRepository

logger = logging.getLogger(__name__)

_PER_ACCOUNT_STAGGER_SECONDS = 0.25


class _LeaderElectionLike(Protocol):
    async def try_acquire(self) -> bool: ...


def _get_leader_election() -> _LeaderElectionLike:
    module = importlib.import_module("app.core.scheduling.leader_election")
    return cast(_LeaderElectionLike, module.get_leader_election())


@dataclass(slots=True)
class ModelRefreshScheduler:
    interval_seconds: int
    enabled: bool
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        await self._hydrate_from_db()
        if not self.enabled:
            return
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if not self._task:
            return
        self._stop.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            await self._refresh_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _hydrate_from_db(self) -> None:
        try:
            async with get_background_session() as session:
                accounts_repo = AccountsRepository(session)
                catalog_repo = ModelCatalogRepository(session)
                accounts = await accounts_repo.list_accounts()
                snapshots = await catalog_repo.list_account_snapshots()
                if not snapshots:
                    return
                account_by_id = {account.id: account for account in accounts}
                per_plan_results: dict[str, list[UpstreamModel]] = {}
                per_account_results: dict[str, list[UpstreamModel]] = {}
                latest_refreshed_at: datetime | None = None
                latest_client_version: str | None = None
                for account_id, snap in snapshots.items():
                    account = account_by_id.get(account_id)
                    plan_type = account.plan_type if account is not None else None
                    models = [stored_summary_to_upstream_model(item, plan_type=plan_type) for item in snap.models]
                    if not models:
                        continue
                    per_account_results[account_id] = models
                    if plan_type:
                        per_plan_results.setdefault(plan_type, []).extend(models)
                    if latest_refreshed_at is None or snap.refreshed_at > latest_refreshed_at:
                        latest_refreshed_at = snap.refreshed_at
                        latest_client_version = snap.client_version
                if per_account_results:
                    await get_model_registry().update(
                        per_plan_results,
                        per_account_results=per_account_results,
                        client_version=latest_client_version,
                        refreshed_at=latest_refreshed_at,
                    )
                    logger.info(
                        "Hydrated persisted model catalog accounts=%d refreshed_at=%s",
                        len(per_account_results),
                        latest_refreshed_at.isoformat() if latest_refreshed_at else None,
                    )
        except Exception:
            logger.warning("Failed to hydrate persisted model catalog", exc_info=True)

    async def refresh_now(self, *, require_leader: bool = False) -> bool:
        return await self._refresh_once(require_leader=require_leader)

    async def _refresh_once(self, *, require_leader: bool = True) -> bool:
        if require_leader:
            is_leader = await _get_leader_election().try_acquire()
            if not is_leader:
                return False
        async with self._refresh_lock:
            try:
                async with get_background_session() as session:
                    accounts_repo = AccountsRepository(session)
                    catalog_repo = ModelCatalogRepository(session)
                    accounts = await accounts_repo.list_accounts()
                    eligible = _eligible_oauth_accounts(accounts)
                    if not eligible:
                        logger.debug("No active accounts for model registry refresh")
                        return False

                    client_version = await get_codex_version_cache().get_version()
                    encryptor = TokenEncryptor()
                    per_plan_results: dict[str, list[UpstreamModel]] = {}
                    per_account_results: dict[str, list[UpstreamModel]] = {}

                    for index, account in enumerate(eligible):
                        if index > 0:
                            await asyncio.sleep(_PER_ACCOUNT_STAGGER_SECONDS)
                        models = await _fetch_for_account(
                            account,
                            encryptor,
                            accounts_repo,
                            client_version=client_version,
                        )
                        if models is None:
                            continue
                        per_account_results[account.id] = models
                        if account.plan_type:
                            per_plan_results.setdefault(account.plan_type, []).extend(models)

                    if not per_account_results:
                        logger.warning("Model registry refresh failed for all active accounts")
                        return False

                    refreshed_at = utcnow()
                    registry = get_model_registry()
                    await registry.update(
                        per_plan_results,
                        per_account_results=per_account_results,
                        client_version=client_version,
                        refreshed_at=refreshed_at,
                    )
                    snapshot = registry.get_snapshot()
                    merged_models = snapshot.models if snapshot is not None else {}
                    newly_discovered = await catalog_repo.persist_refresh(
                        merged_models=merged_models,
                        per_account_models=per_account_results,
                        client_version=client_version,
                        refreshed_at=refreshed_at,
                    )
                    logger.info(
                        "Model registry refreshed accounts=%d plans=%d total_models=%d client_version=%s new=%s",
                        len(per_account_results),
                        len(per_plan_results),
                        len(merged_models),
                        client_version,
                        newly_discovered or "[]",
                    )
                    return True
            except Exception:
                logger.exception("Model registry refresh loop failed")
                return False


def _eligible_oauth_accounts(accounts: list[Account]) -> list[Account]:
    return [
        account
        for account in accounts
        if account.status == AccountStatus.ACTIVE
        and account.provider_kind == ACCOUNT_PROVIDER_OPENAI_OAUTH
        and bool(account.plan_type)
    ]


async def _fetch_for_account(
    account: Account,
    encryptor: TokenEncryptor,
    accounts_repo: AccountsRepository,
    *,
    client_version: str | None = None,
) -> list[UpstreamModel] | None:
    auth_manager = AuthManager(accounts_repo)
    try:
        account = await auth_manager.ensure_fresh(account)
        access_token = encryptor.decrypt(account.access_token_encrypted)
        return await fetch_models_for_plan(
            access_token,
            account.chatgpt_account_id,
            client_version=client_version,
        )
    except ModelFetchError as exc:
        if exc.status_code == 401:
            try:
                account = await auth_manager.ensure_fresh(account, force=True)
                access_token = encryptor.decrypt(account.access_token_encrypted)
                return await fetch_models_for_plan(
                    access_token,
                    account.chatgpt_account_id,
                    client_version=client_version,
                )
            except (ModelFetchError, RefreshError):
                logger.warning(
                    "Model fetch 401 retry failed account=%s plan=%s",
                    account.id,
                    account.plan_type,
                    exc_info=True,
                )
                return None
        logger.warning(
            "Model fetch failed account=%s plan=%s status=%d",
            account.id,
            account.plan_type,
            exc.status_code,
            exc_info=True,
        )
        return None
    except RefreshError:
        logger.warning(
            "Token refresh failed for model fetch account=%s plan=%s",
            account.id,
            account.plan_type,
            exc_info=True,
        )
        return None
    except Exception:
        logger.warning(
            "Unexpected error during model fetch account=%s plan=%s",
            account.id,
            account.plan_type,
            exc_info=True,
        )
        return None


_active_scheduler: ModelRefreshScheduler | None = None


def build_model_refresh_scheduler() -> ModelRefreshScheduler:
    global _active_scheduler
    settings = get_settings()
    scheduler = ModelRefreshScheduler(
        interval_seconds=settings.model_registry_refresh_interval_seconds,
        enabled=settings.model_registry_enabled,
    )
    _active_scheduler = scheduler
    return scheduler


async def refresh_model_catalog_now() -> bool:
    scheduler = _active_scheduler or build_model_refresh_scheduler()
    return await scheduler.refresh_now(require_leader=False)
