from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.time import to_utc_naive
from app.db.models import ACCOUNT_PROVIDER_OPENAI_OAUTH, Account, AccountQualityMonitor, AccountStatus
from app.modules.accounts.quality import (
    AccountQuality,
    QualityObservation,
    QualityState,
    eligible_account,
    transition_quality,
)


@dataclass(frozen=True)
class QualityClaim:
    account: Account
    token: str
    state: QualityState


class QualityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def due_ids(self, now: datetime, limit: int = 4) -> list[str]:
        result = await self._session.scalars(
            select(Account.id)
            .outerjoin(AccountQualityMonitor, AccountQualityMonitor.account_id == Account.id)
            .where(
                Account.provider_kind == ACCOUNT_PROVIDER_OPENAI_OAUTH,
                Account.status.in_([AccountStatus.ACTIVE, AccountStatus.PAUSED]),
                ~func.lower(func.trim(Account.plan_type)).in_(["free", "", "unknown"]),
                or_(AccountQualityMonitor.next_check_at.is_(None), AccountQualityMonitor.next_check_at <= now),
                or_(AccountQualityMonitor.lease_until.is_(None), AccountQualityMonitor.lease_until <= now),
            )
            .order_by(AccountQualityMonitor.next_check_at, Account.id)
            .limit(limit)
        )
        return list(result)

    async def claim(self, account_id: str, now: datetime, lease_seconds: int) -> QualityClaim | None:
        account = await self._session.get(Account, account_id)
        if account is None or not eligible_account(account):
            return None
        insert = pg_insert if self._session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await self._session.execute(
            insert(AccountQualityMonitor)
            .values(account_id=account_id, next_check_at=now, state_json="{}")
            .on_conflict_do_nothing(index_elements=["account_id"])
        )
        token = uuid4().hex
        result = await self._session.execute(
            update(AccountQualityMonitor)
            .where(
                AccountQualityMonitor.account_id == account_id,
                AccountQualityMonitor.next_check_at <= now,
                or_(AccountQualityMonitor.lease_until.is_(None), AccountQualityMonitor.lease_until <= now),
            )
            .values(claim_token=token, lease_until=now + timedelta(seconds=lease_seconds))
            .returning(AccountQualityMonitor.state_json)
        )
        payload = result.scalar_one_or_none()
        await self._session.commit()
        return QualityClaim(account, token, QualityState.model_validate_json(payload)) if payload is not None else None

    async def complete(self, claim: QualityClaim, observation: QualityObservation, now: datetime) -> bool:
        # Lock the account before the monitor row, matching manual status writes.
        result = await self._session.execute(
            update(Account)
            .where(Account.id == claim.account.id, Account.status == claim.account.status)
            .values(status=Account.status)
            .returning(Account)
        )
        account = result.scalar_one_or_none()
        if account is None or not eligible_account(account):
            await self._session.rollback()
            return False
        outcome = transition_quality(claim.state, account.status, observation)
        result = await self._session.execute(
            update(AccountQualityMonitor)
            .where(
                AccountQualityMonitor.account_id == account.id,
                AccountQualityMonitor.claim_token == claim.token,
                AccountQualityMonitor.lease_until > now,
            )
            .values(
                state_json=outcome.state.model_dump_json(),
                next_check_at=outcome.next_check_at,
                claim_token=None,
                lease_until=None,
            )
            .returning(AccountQualityMonitor.account_id)
        )
        if result.scalar_one_or_none() is None:
            await self._session.rollback()
            return False
        if outcome.status != account.status:
            account.status = outcome.status
            account.deactivation_reason = "quality_monitor:luna" if outcome.status == AccountStatus.PAUSED else None
            account.reset_at = None
            account.blocked_at = None
        await self._session.commit()
        return True

    async def invalidate(self, account_id: str, now: datetime) -> None:
        result = await self._session.execute(
            update(AccountQualityMonitor)
            .where(AccountQualityMonitor.account_id == account_id)
            .values(claim_token=None, lease_until=None, next_check_at=now)
            .returning(AccountQualityMonitor.state_json)
        )
        payload = result.scalar_one_or_none()
        if payload is not None:
            state = QualityState.model_validate_json(payload)
            state.recovery_started_at = None
            state.recovery_passes = 0
            if state.label == "recovering":
                state.label = "unknown"
            await self._session.execute(
                update(AccountQualityMonitor)
                .where(AccountQualityMonitor.account_id == account_id)
                .values(state_json=state.model_dump_json())
            )

    async def snapshots(self, account_ids: list[str], *, enabled: bool, now: datetime) -> dict[str, AccountQuality]:
        rows = await self._session.execute(
            select(Account, AccountQualityMonitor)
            .outerjoin(AccountQualityMonitor, AccountQualityMonitor.account_id == Account.id)
            .where(Account.id.in_(account_ids))
        )
        results: dict[str, AccountQuality] = {}
        for account, record in rows:
            state = QualityState.model_validate_json(record.state_json) if record else QualityState()
            eligible = eligible_account(account)
            results[account.id] = AccountQuality(
                enabled=enabled,
                eligible=eligible,
                label="degraded" if state.last is not None and state.last.candy_answer == "invalid" else state.label,
                last=state.last,
                next_check_at=record.next_check_at if record and enabled and eligible else None,
                checking=bool(
                    enabled and eligible and record and record.lease_until and to_utc_naive(record.lease_until) > now
                ),
                recovery_started_at=state.recovery_started_at,
                recovery_passes=state.recovery_passes,
                history=state.history,
            )
        return results
