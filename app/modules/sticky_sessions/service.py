from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import LEGACY_STICKY_TENANT_ID, StickySessionKind
from app.modules.proxy.sticky_repository import (
    StickySessionListEntryRecord,
    StickySessionsRepository,
    TenantStickySessionEntryIdentifier,
)
from app.modules.settings.repository import SettingsRepository
from app.modules.sticky_sessions.schemas import StickySessionSortBy, StickySessionSortDir


@dataclass(frozen=True, slots=True)
class StickySessionEntryData:
    tenant_id: str
    key: str
    display_name: str
    kind: StickySessionKind
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None
    is_stale: bool


@dataclass(frozen=True, slots=True)
class StickySessionListData:
    entries: list[StickySessionEntryData]
    stale_prompt_cache_count: int
    total: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class StickySessionDeleteFailureData:
    tenant_id: str
    key: str
    kind: StickySessionKind
    reason: str


@dataclass(frozen=True, slots=True)
class StickySessionsDeleteData:
    deleted: list[TenantStickySessionEntryIdentifier]
    failed: list[StickySessionDeleteFailureData]

    @property
    def deleted_count(self) -> int:
        return len(self.deleted)


class StickySessionsService:
    def __init__(
        self,
        repository: StickySessionsRepository,
        settings_repository: SettingsRepository,
    ) -> None:
        self._repository = repository
        self._settings_repository = settings_repository

    async def list_entries(
        self,
        *,
        tenant_id: str | None = None,
        kind: StickySessionKind | None = None,
        stale_only: bool = False,
        account_query: str | None = None,
        key_query: str | None = None,
        sort_by: StickySessionSortBy = "updated_at",
        sort_dir: StickySessionSortDir = "desc",
        offset: int = 0,
        limit: int = 100,
    ) -> StickySessionListData:
        settings = await self._settings_repository.get_or_create()
        ttl_seconds = settings.openai_cache_affinity_max_age_seconds
        stale_cutoff = utcnow() - timedelta(seconds=ttl_seconds)
        normalized_account_query = account_query.strip() if account_query else None
        normalized_key_query = key_query.strip() if key_query else None
        stale_prompt_cache_count = await self._count_stale_prompt_cache_entries(
            tenant_id=tenant_id,
            kind=kind,
            stale_cutoff=stale_cutoff,
        )
        if stale_only and kind not in (None, StickySessionKind.PROMPT_CACHE):
            return StickySessionListData(
                entries=[],
                stale_prompt_cache_count=stale_prompt_cache_count,
                total=0,
                has_more=False,
            )
        effective_kind = StickySessionKind.PROMPT_CACHE if stale_only else kind
        total = await self._repository.count_entries(
            tenant_id=tenant_id,
            kind=effective_kind,
            updated_before=stale_cutoff if stale_only else None,
            account_query=normalized_account_query,
            key_query=normalized_key_query,
        )
        rows = await self._repository.list_entries(
            tenant_id=tenant_id,
            kind=effective_kind,
            updated_before=stale_cutoff if stale_only else None,
            account_query=normalized_account_query,
            key_query=normalized_key_query,
            sort_by=sort_by,
            sort_dir=sort_dir,
            offset=offset,
            limit=limit,
        )
        entries = [self._to_entry(row, ttl_seconds=ttl_seconds) for row in rows]
        return StickySessionListData(
            entries=entries,
            stale_prompt_cache_count=stale_prompt_cache_count,
            total=total,
            has_more=offset + len(entries) < total,
        )

    async def delete_entry(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> bool:
        return await self._repository.delete(key, kind=kind, tenant_id=tenant_id)

    async def delete_entries(
        self,
        entries: Sequence[TenantStickySessionEntryIdentifier],
    ) -> StickySessionsDeleteData:
        failed: list[StickySessionDeleteFailureData] = []
        seen: set[TenantStickySessionEntryIdentifier] = set()
        targets: list[TenantStickySessionEntryIdentifier] = []

        for tenant_id, key, kind in entries:
            if not tenant_id or not key:
                continue
            target = (tenant_id, key, kind)
            if target in seen:
                continue
            seen.add(target)
            targets.append(target)

        deleted = await self._repository.delete_scoped_entries(targets)
        deleted_set = set(deleted)

        for tenant_id, key, kind in targets:
            if (tenant_id, key, kind) not in deleted_set:
                failed.append(
                    StickySessionDeleteFailureData(
                        tenant_id=tenant_id,
                        key=key,
                        kind=kind,
                        reason="not_found",
                    )
                )

        return StickySessionsDeleteData(deleted=deleted, failed=failed)

    async def delete_filtered_entries(
        self,
        *,
        tenant_id: str | None = None,
        kind: StickySessionKind | None = None,
        stale_only: bool = False,
        account_query: str | None = None,
        key_query: str | None = None,
    ) -> int:
        settings = await self._settings_repository.get_or_create()
        stale_cutoff = utcnow() - timedelta(seconds=settings.openai_cache_affinity_max_age_seconds)
        if stale_only and kind not in (None, StickySessionKind.PROMPT_CACHE):
            return 0
        effective_kind = StickySessionKind.PROMPT_CACHE if stale_only else kind
        normalized_account_query = account_query.strip() if account_query else None
        normalized_key_query = key_query.strip() if key_query else None
        targets = await self._repository.list_scoped_entry_identifiers(
            tenant_id=tenant_id,
            kind=effective_kind,
            updated_before=stale_cutoff if stale_only else None,
            account_query=normalized_account_query,
            key_query=normalized_key_query,
        )
        deleted = await self._repository.delete_scoped_entries(targets)
        return len(deleted)

    async def purge_entries(self, *, tenant_id: str | None = None) -> int:
        settings = await self._settings_repository.get_or_create()
        cutoff = utcnow() - timedelta(seconds=settings.openai_cache_affinity_max_age_seconds)
        return await self._repository.purge_prompt_cache_before(cutoff, tenant_id=tenant_id)

    def _to_entry(self, row: StickySessionListEntryRecord, *, ttl_seconds: int) -> StickySessionEntryData:
        sticky_session = row.sticky_session
        expires_at: datetime | None = None
        is_stale = False
        if sticky_session.kind == StickySessionKind.PROMPT_CACHE:
            expires_at = to_utc_naive(sticky_session.updated_at) + timedelta(seconds=ttl_seconds)
            is_stale = expires_at <= utcnow()
        return StickySessionEntryData(
            tenant_id=sticky_session.tenant_id,
            key=sticky_session.key,
            display_name=row.display_name,
            kind=sticky_session.kind,
            created_at=sticky_session.created_at,
            updated_at=sticky_session.updated_at,
            expires_at=expires_at,
            is_stale=is_stale,
        )

    async def _count_stale_prompt_cache_entries(
        self,
        *,
        tenant_id: str | None,
        kind: StickySessionKind | None,
        stale_cutoff: datetime,
    ) -> int:
        if kind not in (None, StickySessionKind.PROMPT_CACHE):
            return 0
        return await self._repository.count_entries(
            tenant_id=tenant_id,
            kind=StickySessionKind.PROMPT_CACHE,
            updated_before=stale_cutoff,
        )
