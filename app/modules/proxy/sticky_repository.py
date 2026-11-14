from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Insert
from sqlalchemy.sql.elements import ColumnElement

from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import LEGACY_STICKY_TENANT_ID, Account, StickySession, StickySessionKind
from app.modules.sticky_sessions.schemas import StickySessionSortBy, StickySessionSortDir

logger = logging.getLogger(__name__)

type TenantStickySessionEntryIdentifier = tuple[str, str, StickySessionKind]
_LEGACY_ADOPTABLE_KINDS = frozenset(
    {
        StickySessionKind.CODEX_SESSION,
        StickySessionKind.PROMPT_CACHE,
    }
)


@dataclass(frozen=True, slots=True)
class StickySessionListEntryRecord:
    sticky_session: StickySession
    display_name: str


class StickySessionsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_account_id(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
        max_age_seconds: int | None = None,
        delete_expired: bool = True,
    ) -> str | None:
        tenant_id = _validated_tenant_id(tenant_id)
        if not key:
            return None
        row = await self.get_entry(key, kind=kind, tenant_id=tenant_id)
        if row is None:
            return None
        if max_age_seconds is not None:
            cutoff = utcnow() - timedelta(seconds=max_age_seconds)
            if to_utc_naive(row.updated_at) < cutoff:
                if delete_expired:
                    await self.delete(key, kind=kind, tenant_id=tenant_id)
                return None
        return row.account_id

    async def get_entry(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> StickySession | None:
        tenant_id = _validated_tenant_id(tenant_id)
        if not key:
            return None
        statement = select(StickySession).where(
            StickySession.tenant_id == tenant_id,
            StickySession.key == key,
            StickySession.kind == kind,
        )
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def upsert(
        self,
        key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> StickySession:
        tenant_id = _validated_tenant_id(tenant_id)
        try:
            statement = self._build_upsert_statement(key, account_id, kind, tenant_id=tenant_id)
            await self._session.execute(statement)
            await self._session.commit()
            row = await self.get_entry(key, kind=kind, tenant_id=tenant_id)
            if row is None:
                raise RuntimeError(
                    f"StickySession upsert failed for tenant={tenant_id!r} key={key!r} kind={kind.value!r}"
                )
            await self._session.refresh(row)
            return row
        except Exception:
            await self._rollback_after_failure("upsert", tenant_id=tenant_id, key=key, kind=kind)
            raise

    async def delete(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str = LEGACY_STICKY_TENANT_ID,
    ) -> bool:
        tenant_id = _validated_tenant_id(tenant_id)
        if not key:
            return False
        try:
            statement = delete(StickySession).where(
                StickySession.tenant_id == tenant_id,
                StickySession.key == key,
                StickySession.kind == kind,
            )
            result = await self._session.execute(statement.returning(StickySession.key))
            await self._session.commit()
            return result.scalar_one_or_none() is not None
        except Exception:
            await self._rollback_after_failure("delete", tenant_id=tenant_id, key=key, kind=kind)
            raise

    async def delete_scoped_entries(
        self,
        entries: Sequence[TenantStickySessionEntryIdentifier],
    ) -> list[TenantStickySessionEntryIdentifier]:
        """Delete explicit tenant/key/kind targets in one transaction."""

        targets: list[TenantStickySessionEntryIdentifier] = []
        seen: set[TenantStickySessionEntryIdentifier] = set()
        for tenant_id, key, kind in entries:
            if not key:
                continue
            target = (_validated_tenant_id(tenant_id), key, kind)
            if target in seen:
                continue
            seen.add(target)
            targets.append(target)
        if not targets:
            return []
        statement = delete(StickySession).where(
            or_(
                *(
                    and_(
                        StickySession.tenant_id == tenant_id,
                        StickySession.key == key,
                        StickySession.kind == kind,
                    )
                    for tenant_id, key, kind in targets
                )
            )
        )
        result = await self._session.execute(
            statement.returning(StickySession.tenant_id, StickySession.key, StickySession.kind)
        )
        await self._session.commit()
        deleted = {(tenant_id, key, kind) for tenant_id, key, kind in result.all()}
        return [target for target in targets if target in deleted]

    async def adopt_validated_legacy_binding(
        self,
        key: str,
        validated_account_id: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
        legacy_key: str | None = None,
        max_age_seconds: int | None = None,
    ) -> StickySession | None:
        """Copy one caller-validated legacy binding without overwriting scoped state.

        The caller remains responsible for validating account eligibility and session
        policy. This helper only copies an exact legacy account binding into an empty
        tenant-scoped slot; it never interprets legacy affinity as policy state.
        """

        tenant_id = _validated_tenant_id(tenant_id)
        if tenant_id == LEGACY_STICKY_TENANT_ID:
            raise ValueError("legacy sticky binding adoption requires a non-legacy tenant")
        if kind not in _LEGACY_ADOPTABLE_KINDS:
            raise ValueError(f"legacy sticky binding adoption is not supported for kind={kind.value!r}")
        if not key:
            raise ValueError("legacy sticky binding adoption requires a key")
        if not validated_account_id:
            raise ValueError("legacy sticky binding adoption requires a validated account")
        source_key = legacy_key if legacy_key is not None else key
        if not source_key:
            raise ValueError("legacy sticky binding adoption requires a legacy source key")

        try:
            statement = self._build_legacy_adoption_statement(
                key,
                source_key,
                validated_account_id,
                kind,
                tenant_id=tenant_id,
                max_age_seconds=max_age_seconds,
            )
            await self._session.execute(statement)
            await self._session.commit()
            row = await self.get_entry(key, kind=kind, tenant_id=tenant_id)
            if row is None or row.account_id != validated_account_id:
                return None
            await self._session.refresh(row)
            return row
        except Exception:
            await self._rollback_after_failure("adopt_legacy", tenant_id=tenant_id, key=key, kind=kind)
            raise

    async def get_adoptable_legacy_account_id(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        tenant_id: str,
        legacy_key: str | None = None,
        max_age_seconds: int | None = None,
    ) -> str | None:
        """Read one bounded legacy candidate only while the scoped slot is empty."""

        tenant_id = _validated_tenant_id(tenant_id)
        if tenant_id == LEGACY_STICKY_TENANT_ID or kind not in _LEGACY_ADOPTABLE_KINDS or not key:
            return None
        source_key = legacy_key if legacy_key is not None else key
        if not source_key:
            return None

        legacy = StickySession.__table__.alias("legacy_sticky")
        scoped = StickySession.__table__.alias("scoped_sticky")
        scoped_exists = (
            select(scoped.c.tenant_id)
            .where(
                scoped.c.tenant_id == tenant_id,
                scoped.c.key == key,
                scoped.c.kind == kind,
            )
            .exists()
        )
        statement = select(legacy.c.account_id).where(
            legacy.c.tenant_id == LEGACY_STICKY_TENANT_ID,
            legacy.c.key == source_key,
            legacy.c.kind == kind,
            ~scoped_exists,
        )
        if max_age_seconds is not None:
            statement = statement.where(
                legacy.c.updated_at >= self._database_clock_cutoff(max_age_seconds),
            )
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def list_scoped_entry_identifiers(
        self,
        *,
        tenant_id: str | None = None,
        kind: StickySessionKind | None = None,
        updated_before: datetime | None = None,
        account_query: str | None = None,
        key_query: str | None = None,
    ) -> list[TenantStickySessionEntryIdentifier]:
        tenant_id = _validated_optional_tenant_id(tenant_id)
        statement = (
            self._apply_filters(
                select(StickySession.tenant_id, StickySession.key, StickySession.kind),
                tenant_id=tenant_id,
                kind=kind,
                updated_before=updated_before,
                account_query=account_query,
                key_query=key_query,
            )
            .join(Account, Account.id == StickySession.account_id)
            .order_by(
                StickySession.updated_at.desc(),
                StickySession.created_at.desc(),
                StickySession.tenant_id.asc(),
                StickySession.key.asc(),
            )
        )
        result = await self._session.execute(statement)
        return [(tenant_id, key, row_kind) for tenant_id, key, row_kind in result.all()]

    async def _rollback_after_failure(
        self,
        operation: str,
        *,
        tenant_id: str,
        key: str,
        kind: StickySessionKind,
    ) -> None:
        try:
            await self._session.rollback()
        except Exception:
            logger.warning(
                "Failed to rollback sticky session repository after %s failure tenant=%r key=%r kind=%s",
                operation,
                tenant_id,
                key,
                kind.value,
                exc_info=True,
            )

    async def list_entries(
        self,
        *,
        tenant_id: str | None = LEGACY_STICKY_TENANT_ID,
        kind: StickySessionKind | None = None,
        updated_before: datetime | None = None,
        account_query: str | None = None,
        key_query: str | None = None,
        sort_by: StickySessionSortBy = "updated_at",
        sort_dir: StickySessionSortDir = "desc",
        offset: int = 0,
        limit: int | None = None,
    ) -> Sequence[StickySessionListEntryRecord]:
        tenant_id = _validated_optional_tenant_id(tenant_id)
        order_by = self._build_order_by(sort_by=sort_by, sort_dir=sort_dir)
        statement = (
            self._apply_filters(
                select(StickySession, Account.email),
                tenant_id=tenant_id,
                kind=kind,
                updated_before=updated_before,
                account_query=account_query,
                key_query=key_query,
            )
            .join(Account, Account.id == StickySession.account_id)
            .order_by(*order_by)
        )
        if offset > 0:
            statement = statement.offset(offset)
        if limit is not None:
            statement = statement.limit(limit)
        result = await self._session.execute(statement)
        return [
            StickySessionListEntryRecord(sticky_session=sticky_session, display_name=display_name)
            for sticky_session, display_name in result.all()
        ]

    async def count_entries(
        self,
        *,
        tenant_id: str | None = LEGACY_STICKY_TENANT_ID,
        kind: StickySessionKind | None = None,
        updated_before: datetime | None = None,
        account_query: str | None = None,
        key_query: str | None = None,
    ) -> int:
        tenant_id = _validated_optional_tenant_id(tenant_id)
        statement = self._apply_filters(
            select(func.count()).select_from(StickySession).join(Account, Account.id == StickySession.account_id),
            tenant_id=tenant_id,
            kind=kind,
            updated_before=updated_before,
            account_query=account_query,
            key_query=key_query,
        )
        result = await self._session.execute(statement)
        return int(result.scalar_one())

    async def purge_prompt_cache_before(
        self,
        cutoff: datetime,
        *,
        tenant_id: str | None = LEGACY_STICKY_TENANT_ID,
    ) -> int:
        return await self.purge_before(cutoff, kind=StickySessionKind.PROMPT_CACHE, tenant_id=tenant_id)

    async def purge_before(
        self,
        cutoff: datetime,
        *,
        kind: StickySessionKind | None = None,
        tenant_id: str | None = LEGACY_STICKY_TENANT_ID,
    ) -> int:
        tenant_id = _validated_optional_tenant_id(tenant_id)
        statement = delete(StickySession).where(StickySession.updated_at < to_utc_naive(cutoff))
        if kind is not None:
            statement = statement.where(StickySession.kind == kind)
        if tenant_id is not None:
            statement = statement.where(StickySession.tenant_id == tenant_id)
        result = await self._session.execute(statement.returning(StickySession.key))
        deleted = len(result.scalars().all())
        await self._session.commit()
        return deleted

    def _build_upsert_statement(
        self,
        key: str,
        account_id: str,
        kind: StickySessionKind,
        *,
        tenant_id: str,
    ) -> Insert:
        insert_fn = self._insert_function(operation="upsert")
        statement = insert_fn(StickySession).values(
            tenant_id=tenant_id,
            key=key,
            account_id=account_id,
            kind=kind,
        )
        return statement.on_conflict_do_update(
            index_elements=[StickySession.tenant_id, StickySession.key, StickySession.kind],
            set_={
                "account_id": account_id,
                "updated_at": func.now(),
            },
        )

    def _build_legacy_adoption_statement(
        self,
        key: str,
        legacy_key: str,
        validated_account_id: str,
        kind: StickySessionKind,
        *,
        tenant_id: str,
        max_age_seconds: int | None,
    ) -> Insert:
        insert_fn = self._insert_function(operation="legacy adoption")
        legacy_binding = select(
            literal(tenant_id),
            literal(key),
            StickySession.account_id,
            StickySession.kind,
        ).where(
            StickySession.tenant_id == LEGACY_STICKY_TENANT_ID,
            StickySession.key == legacy_key,
            StickySession.kind == kind,
            StickySession.account_id == validated_account_id,
        )
        if max_age_seconds is not None:
            legacy_binding = legacy_binding.where(
                StickySession.updated_at >= self._database_clock_cutoff(max_age_seconds),
            )
        statement = insert_fn(StickySession).from_select(
            ["tenant_id", "key", "account_id", "kind"],
            legacy_binding,
        )
        return statement.on_conflict_do_nothing(
            index_elements=[StickySession.tenant_id, StickySession.key, StickySession.kind]
        )

    def _insert_function(self, *, operation: str):
        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            return pg_insert
        if dialect == "sqlite":
            return sqlite_insert
        raise RuntimeError(f"StickySession {operation} unsupported for dialect={dialect!r}")

    def _database_clock_cutoff(self, max_age_seconds: int) -> ColumnElement[datetime]:
        if not isinstance(max_age_seconds, int) or isinstance(max_age_seconds, bool) or max_age_seconds < 0:
            raise ValueError("legacy sticky max_age_seconds must be a non-negative integer")
        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            return func.now() - text(f"INTERVAL '{max_age_seconds} seconds'")
        if dialect == "sqlite":
            return func.datetime("now", f"-{max_age_seconds} seconds")
        raise RuntimeError(f"StickySession legacy TTL unsupported for dialect={dialect!r}")

    @staticmethod
    def _apply_filters(
        statement,
        *,
        tenant_id: str | None,
        kind: StickySessionKind | None,
        updated_before: datetime | None,
        account_query: str | None,
        key_query: str | None,
    ):
        if tenant_id is not None:
            statement = statement.where(StickySession.tenant_id == tenant_id)
        if kind is not None:
            statement = statement.where(StickySession.kind == kind)
        if updated_before is not None:
            statement = statement.where(StickySession.updated_at < to_utc_naive(updated_before))
        if account_query:
            statement = statement.where(func.lower(Account.email).contains(account_query.lower()))
        if key_query:
            statement = statement.where(func.lower(StickySession.key).contains(key_query.lower()))
        return statement

    @staticmethod
    def _build_order_by(
        *,
        sort_by: StickySessionSortBy,
        sort_dir: StickySessionSortDir,
    ):
        sort_column_map = {
            "updated_at": StickySession.updated_at,
            "created_at": StickySession.created_at,
            "account": Account.email,
            "key": StickySession.key,
        }
        primary = sort_column_map[sort_by]
        primary_order = primary.asc() if sort_dir == "asc" else primary.desc()
        if sort_by == "updated_at":
            return (
                primary_order,
                StickySession.created_at.desc(),
                StickySession.tenant_id.asc(),
                StickySession.key.asc(),
            )
        if sort_by == "created_at":
            return (
                primary_order,
                StickySession.updated_at.desc(),
                StickySession.tenant_id.asc(),
                StickySession.key.asc(),
            )
        if sort_by == "account":
            return (
                primary_order,
                StickySession.updated_at.desc(),
                StickySession.tenant_id.asc(),
                StickySession.key.asc(),
            )
        return (
            primary_order,
            StickySession.updated_at.desc(),
            StickySession.created_at.desc(),
            StickySession.tenant_id.asc(),
        )


def _validated_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str):
        raise ValueError("sticky session tenant_id must be a string")
    normalized = tenant_id.strip()
    if not normalized:
        raise ValueError("sticky session tenant_id must not be empty")
    if len(normalized) > 255:
        raise ValueError("sticky session tenant_id must not exceed 255 characters")
    return normalized


def _validated_optional_tenant_id(tenant_id: str | None) -> str | None:
    if tenant_id is None:
        return None
    return _validated_tenant_id(tenant_id)
