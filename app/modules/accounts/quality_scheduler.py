from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from app.core.config.settings import get_settings
from app.core.utils.time import utcnow
from app.db.session import get_background_session
from app.modules.accounts.quality_probe import AccountQualityProbe, FingerprintDetector
from app.modules.accounts.quality_repository import QualityRepository
from app.modules.proxy.account_cache import get_account_selection_cache

logger = logging.getLogger(__name__)


class AccountQualityScheduler:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._probe: AccountQualityProbe | None = None

    async def start(self) -> None:
        settings = get_settings()
        if not settings.account_quality_monitor_enabled or (self._task is not None and not self._task.done()):
            return
        if not settings.account_quality_fingerprint_dir:
            raise ValueError("Enabled quality monitoring requires account_quality_fingerprint_dir")
        detector = await asyncio.to_thread(FingerprintDetector, Path(settings.account_quality_fingerprint_dir))
        self._probe = AccountQualityProbe(detector)
        self._task = asyncio.create_task(self._run(), name="account-quality-monitor")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("Account quality monitor iteration failed")
            await asyncio.sleep(15)

    async def run_once(self) -> None:
        if not get_settings().account_quality_monitor_enabled:
            return
        async with get_background_session() as session:
            account_ids = await QualityRepository(session).due_ids(utcnow(), limit=2)
        async with asyncio.TaskGroup() as group:
            for account_id in account_ids:
                group.create_task(self._check(account_id))

    async def _check(self, account_id: str) -> None:
        assert self._probe is not None
        async with get_background_session() as session:
            claim = await QualityRepository(session).claim(account_id, utcnow(), lease_seconds=660)
        if claim is None:
            return
        observation = await self._probe.run(claim.account, claim.state)
        if not get_settings().account_quality_monitor_enabled:
            return
        async with get_background_session() as session:
            committed = await QualityRepository(session).complete(claim, observation, utcnow())
        if committed:
            get_account_selection_cache().invalidate()
