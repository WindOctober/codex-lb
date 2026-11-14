from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import cast

from sqlalchemy import case, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import HttpBridgeSessionAlias, HttpBridgeSessionRecord, HttpBridgeSessionState

_ANONYMOUS_API_KEY_SCOPE = "__anonymous__"
REQUIRED_DURABLE_BRIDGE_TABLES = (
    "http_bridge_sessions",
    "http_bridge_session_aliases",
)


def durable_bridge_api_key_scope(api_key_id: str | None) -> str:
    if api_key_id is None:
        return _ANONYMOUS_API_KEY_SCOPE
    stripped = api_key_id.strip()
    return stripped or _ANONYMOUS_API_KEY_SCOPE


def durable_bridge_hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class DurableBridgeSessionSnapshot:
    id: str
    session_key_kind: str
    session_key_value: str
    session_key_hash: str
    api_key_scope: str
    owner_instance_id: str | None
    owner_epoch: int
    lease_expires_at: datetime | None
    state: HttpBridgeSessionState
    account_id: str | None
    model: str | None
    service_tier: str | None
    latest_turn_state: str | None
    latest_response_id: str | None
    latest_input_item_count: int | None
    latest_input_full_fingerprint: str | None
    closed_at: datetime | None


class DurableBridgeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_session(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = select(HttpBridgeSessionRecord).where(
            HttpBridgeSessionRecord.session_key_kind == session_key_kind,
            HttpBridgeSessionRecord.session_key_hash == durable_bridge_hash(session_key_value),
            HttpBridgeSessionRecord.api_key_scope == api_key_scope,
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def resolve_alias(
        self,
        *,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .join(HttpBridgeSessionAlias, HttpBridgeSessionAlias.session_id == HttpBridgeSessionRecord.id)
            .where(
                HttpBridgeSessionAlias.alias_kind == alias_kind,
                HttpBridgeSessionAlias.alias_hash == durable_bridge_hash(alias_value),
                HttpBridgeSessionAlias.api_key_scope == api_key_scope,
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def find_session_by_latest_turn_state(
        self,
        *,
        turn_state: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.latest_turn_state == turn_state,
                HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
            )
            .order_by(
                case((HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE, 0), else_=1),
                HttpBridgeSessionRecord.last_seen_at.desc(),
                HttpBridgeSessionRecord.updated_at.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def find_session_by_latest_response_id(
        self,
        *,
        response_id: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.latest_response_id == response_id,
                HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
            )
            .order_by(
                case((HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE, 0), else_=1),
                HttpBridgeSessionRecord.last_seen_at.desc(),
                HttpBridgeSessionRecord.updated_at.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def claim_session(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        instance_id: str,
        lease_ttl_seconds: float,
        account_id: str | None,
        model: str | None,
        service_tier: str | None,
        latest_turn_state: str | None,
        latest_response_id: str | None,
        allow_takeover: bool,
        latest_input_item_count: int | None = None,
        latest_input_full_fingerprint: str | None = None,
    ) -> DurableBridgeSessionSnapshot:
        session_key_hash = durable_bridge_hash(session_key_value)
        for attempt in range(2):
            now = utcnow()
            lease_expires_at = now + timedelta(seconds=max(1.0, lease_ttl_seconds))
            row = await self._session.execute(
                select(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.session_key_kind == session_key_kind,
                    HttpBridgeSessionRecord.session_key_hash == session_key_hash,
                    HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                )
                .with_for_update()
            )
            existing = row.scalar_one_or_none()
            if existing is None:
                record = HttpBridgeSessionRecord(
                    session_key_kind=session_key_kind,
                    session_key_value=session_key_value,
                    session_key_hash=session_key_hash,
                    api_key_scope=api_key_scope,
                    owner_instance_id=instance_id,
                    owner_epoch=1,
                    lease_expires_at=lease_expires_at,
                    state=HttpBridgeSessionState.ACTIVE,
                    account_id=account_id,
                    model=model,
                    service_tier=service_tier,
                    latest_turn_state=latest_turn_state,
                    latest_response_id=latest_response_id,
                    latest_input_item_count=latest_input_item_count,
                    latest_input_full_fingerprint=latest_input_full_fingerprint,
                    last_seen_at=now,
                    closed_at=None,
                )
                self._session.add(record)
                try:
                    await self._session.commit()
                except IntegrityError:
                    await self._session.rollback()
                    if attempt == 0:
                        continue
                    raise
                await self._session.refresh(record)
                return _to_snapshot_required(record)

            state_allows_takeover = existing.state in {
                HttpBridgeSessionState.DRAINING,
                HttpBridgeSessionState.CLOSED,
            }
            previous_state = existing.state
            account_changed = existing.account_id != account_id
            owner_changed = existing.owner_instance_id != instance_id
            expected_owner_instance_id = existing.owner_instance_id
            expected_owner_epoch = existing.owner_epoch
            if not owner_changed:
                # claim_session represents publication of a new live socket;
                # steady-state lease refreshes use renew_session. Fence an old
                # same-instance close owner from retiring its replacement.
                next_epoch = existing.owner_epoch + 1
            else:
                lease_expired = existing.lease_expires_at is None or to_utc_naive(existing.lease_expires_at) <= now
                if not allow_takeover and not lease_expired and not state_allows_takeover:
                    return _to_snapshot_required(existing)
                next_epoch = existing.owner_epoch + 1

            values: dict[str, object] = {
                "owner_instance_id": instance_id,
                "owner_epoch": next_epoch,
                "lease_expires_at": lease_expires_at,
                "state": HttpBridgeSessionState.ACTIVE,
                "account_id": account_id,
                "model": model,
                "service_tier": service_tier,
                "last_seen_at": now,
                "closed_at": None,
            }
            if account_changed:
                values["latest_turn_state"] = latest_turn_state
                values["latest_response_id"] = latest_response_id
                _set_latest_input_metadata_values(
                    values,
                    latest_input_item_count,
                    latest_input_full_fingerprint,
                    clear_when_absent=True,
                )
            elif owner_changed:
                if latest_turn_state is not None or previous_state == HttpBridgeSessionState.CLOSED:
                    values["latest_turn_state"] = latest_turn_state
                if latest_response_id is not None or previous_state == HttpBridgeSessionState.CLOSED:
                    values["latest_response_id"] = latest_response_id
                _set_latest_input_metadata_values(
                    values,
                    latest_input_item_count,
                    latest_input_full_fingerprint,
                    clear_when_absent=latest_response_id is not None or previous_state == HttpBridgeSessionState.CLOSED,
                )
            else:
                if latest_turn_state is not None:
                    values["latest_turn_state"] = latest_turn_state
                if latest_response_id is not None:
                    values["latest_response_id"] = latest_response_id
                _set_latest_input_metadata_values(
                    values,
                    latest_input_item_count,
                    latest_input_full_fingerprint,
                    clear_when_absent=latest_response_id is not None,
                )

            # SQLite ignores SELECT ... FOR UPDATE. Claiming through an
            # explicit owner/epoch CAS keeps a retiring same-instance socket
            # from committing owner=NULL after its replacement was read, and
            # also fences concurrent claimers on dialects without row locks.
            claim_result = cast(
                CursorResult[tuple[object, ...]],
                await self._session.execute(
                    update(HttpBridgeSessionRecord)
                    .where(
                        HttpBridgeSessionRecord.id == existing.id,
                        HttpBridgeSessionRecord.owner_instance_id == expected_owner_instance_id,
                        HttpBridgeSessionRecord.owner_epoch == expected_owner_epoch,
                    )
                    .values(**values)
                    .execution_options(synchronize_session=False)
                ),
            )
            if claim_result.rowcount != 1:
                await self._session.rollback()
                if attempt == 0:
                    continue
                raise RuntimeError("Durable bridge ownership changed during claim")
            if account_changed:
                await self._clear_aliases_for_session(existing.id)
            await self._session.commit()
            await self._session.refresh(existing)
            return _to_snapshot_required(existing)
        raise RuntimeError("Failed to claim durable bridge session after retry")

    async def renew_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        lease_ttl_seconds: float,
        latest_turn_state: str | None = None,
        latest_response_id: str | None = None,
        latest_input_item_count: int | None = None,
        latest_input_full_fingerprint: str | None = None,
        state: HttpBridgeSessionState | None = None,
    ) -> DurableBridgeSessionSnapshot | None:
        now = utcnow()
        values: dict[str, object] = {
            "lease_expires_at": now + timedelta(seconds=max(1.0, lease_ttl_seconds)),
            "last_seen_at": now,
        }
        if latest_turn_state is not None:
            values["latest_turn_state"] = latest_turn_state
        if latest_response_id is not None:
            values["latest_response_id"] = latest_response_id
        if latest_input_item_count is not None and latest_input_full_fingerprint is not None:
            values["latest_input_item_count"] = latest_input_item_count
            values["latest_input_full_fingerprint"] = latest_input_full_fingerprint
        elif latest_response_id is not None:
            values["latest_input_item_count"] = None
            values["latest_input_full_fingerprint"] = None
        if state is not None:
            values["state"] = state
        result = cast(
            CursorResult[tuple[object, ...]],
            await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .values(**values)
            ),
        )
        await self._session.commit()
        if result.rowcount != 1:
            return None
        row = await self._session.get(HttpBridgeSessionRecord, session_id)
        return _to_snapshot(row)

    async def release_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        draining: bool,
    ) -> DurableBridgeSessionSnapshot | None:
        now = utcnow()
        await self._session.execute(
            update(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.id == session_id,
                HttpBridgeSessionRecord.owner_instance_id == instance_id,
                HttpBridgeSessionRecord.owner_epoch == owner_epoch,
            )
            .values(
                owner_instance_id=None,
                lease_expires_at=now,
                last_seen_at=now,
                state=HttpBridgeSessionState.DRAINING if draining else HttpBridgeSessionState.CLOSED,
                closed_at=None if draining else now,
            )
        )
        await self._session.commit()
        row = await self._session.get(HttpBridgeSessionRecord, session_id)
        return _to_snapshot(row)

    async def mark_owner_draining(self, *, instance_id: str) -> int:
        result = await self._session.execute(
            select(HttpBridgeSessionRecord).where(
                HttpBridgeSessionRecord.owner_instance_id == instance_id,
                HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE,
            )
        )
        rows = list(result.scalars().all())
        now = utcnow()
        for row in rows:
            row.state = HttpBridgeSessionState.DRAINING
            row.last_seen_at = now
        await self._session.commit()
        return len(rows)

    async def upsert_alias(
        self,
        *,
        session_id: str,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
        instance_id: str,
        owner_epoch: int,
    ) -> bool:
        ownership_result = cast(
            CursorResult[tuple[object, ...]],
            await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .values(owner_epoch=owner_epoch)
            ),
        )
        if ownership_result.rowcount != 1:
            await self._session.rollback()
            return False
        dialect = self._session.get_bind().dialect.name
        values = {
            "session_id": session_id,
            "alias_kind": alias_kind,
            "alias_value": alias_value,
            "alias_hash": durable_bridge_hash(alias_value),
            "api_key_scope": api_key_scope,
        }
        if dialect == "postgresql":
            statement = (
                pg_insert(HttpBridgeSessionAlias)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        HttpBridgeSessionAlias.alias_kind,
                        HttpBridgeSessionAlias.alias_hash,
                        HttpBridgeSessionAlias.api_key_scope,
                    ],
                    set_={
                        "session_id": session_id,
                        "alias_value": alias_value,
                        "updated_at": utcnow(),
                    },
                )
            )
        elif dialect == "sqlite":
            statement = (
                sqlite_insert(HttpBridgeSessionAlias)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        HttpBridgeSessionAlias.alias_kind,
                        HttpBridgeSessionAlias.alias_hash,
                        HttpBridgeSessionAlias.api_key_scope,
                    ],
                    set_={
                        "session_id": session_id,
                        "alias_value": alias_value,
                        "updated_at": utcnow(),
                    },
                )
            )
        else:
            raise RuntimeError(f"DurableBridgeRepository alias upsert unsupported for dialect={dialect!r}")
        await self._session.execute(statement)
        await self._session.commit()
        return True

    async def _clear_aliases_for_session(self, session_id: str) -> None:
        await self._session.execute(
            delete(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.session_id == session_id)
        )


async def missing_durable_bridge_tables(session: AsyncSession) -> tuple[str, ...]:
    dialect = session.get_bind().dialect.name
    expected = set(REQUIRED_DURABLE_BRIDGE_TABLES)
    if dialect == "sqlite":
        result = await session.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name IN ('http_bridge_sessions', 'http_bridge_session_aliases')"
            )
        )
    else:
        result = await session.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' "
                "AND table_name IN ('http_bridge_sessions', 'http_bridge_session_aliases')"
            )
        )
    present = {str(row[0]) for row in result.fetchall()}
    return tuple(sorted(expected - present))


def _to_snapshot(row: HttpBridgeSessionRecord | None) -> DurableBridgeSessionSnapshot | None:
    if row is None:
        return None
    return DurableBridgeSessionSnapshot(
        id=row.id,
        session_key_kind=row.session_key_kind,
        session_key_value=row.session_key_value,
        session_key_hash=row.session_key_hash,
        api_key_scope=row.api_key_scope,
        owner_instance_id=row.owner_instance_id,
        owner_epoch=row.owner_epoch,
        lease_expires_at=row.lease_expires_at,
        state=row.state,
        account_id=row.account_id,
        model=row.model,
        service_tier=row.service_tier,
        latest_turn_state=row.latest_turn_state,
        latest_response_id=row.latest_response_id,
        latest_input_item_count=row.latest_input_item_count,
        latest_input_full_fingerprint=row.latest_input_full_fingerprint,
        closed_at=row.closed_at,
    )


def _to_snapshot_required(row: HttpBridgeSessionRecord) -> DurableBridgeSessionSnapshot:
    snapshot = _to_snapshot(row)
    if snapshot is None:
        raise RuntimeError("Expected durable bridge session snapshot")
    return snapshot


def _set_latest_input_metadata_values(
    values: dict[str, object],
    item_count: int | None,
    full_fingerprint: str | None,
    *,
    clear_when_absent: bool,
) -> None:
    if item_count is not None and full_fingerprint is not None:
        values["latest_input_item_count"] = item_count
        values["latest_input_full_fingerprint"] = full_fingerprint
        return
    if clear_when_absent:
        values["latest_input_item_count"] = None
        values["latest_input_full_fingerprint"] = None
