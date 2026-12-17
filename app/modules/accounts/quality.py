from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import Field, model_validator

from app.core.utils.time import to_utc_naive
from app.db.models import ACCOUNT_PROVIDER_OPENAI_OAUTH, Account, AccountStatus
from app.modules.shared.schemas import DashboardModel

type QualityLabel = Literal["unknown", "smart", "suspect", "degraded", "recovering"]
type CandyAnswer = Literal[21, 29, "invalid"]


class FingerprintResult(DashboardModel):
    model: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    valid_samples: int = Field(default=0, ge=0, le=3)

    def confirms(self, family: Literal["astra", "luna"]) -> bool:
        if self.valid_samples != 3 or self.confidence is None or self.confidence < 0.90:
            return False
        if family == "astra":
            return self.model == "gpt-6-astra"
        return self.model == "gpt-5.6-luna"


class QualityObservation(DashboardModel):
    checked_at: datetime
    candy_answer: CandyAnswer | None = None
    fingerprint: FingerprintResult | None = None
    error: str | None = None
    action: Literal["paused", "activated"] | None = None

    @model_validator(mode="after")
    def normalize_stored_format_failure(self) -> Self:
        if self.candy_answer is None and self.error == "Candy answer was not an unambiguous 21 or 29":
            self.candy_answer = "invalid"
            self.error = None
        return self


class QualityState(DashboardModel):
    label: QualityLabel = "unknown"
    last: QualityObservation | None = None
    last_candy_answer: CandyAnswer | None = None
    recovery_started_at: datetime | None = None
    recovery_passes: int = Field(default=0, ge=0, le=3)
    history: list[QualityObservation] = Field(default_factory=list)


class AccountQuality(DashboardModel):
    enabled: bool
    eligible: bool
    label: QualityLabel = "unknown"
    next_check_at: datetime | None = None
    checking: bool = False
    last: QualityObservation | None = None
    recovery_started_at: datetime | None = None
    recovery_passes: int = 0
    history: list[QualityObservation] = Field(default_factory=list)


def eligible_account(account: Account) -> bool:
    return (
        account.provider_kind == ACCOUNT_PROVIDER_OPENAI_OAUTH
        and account.plan_type.strip().lower() not in {"free", "", "unknown"}
        and account.status in {AccountStatus.ACTIVE, AccountStatus.PAUSED}
    )


def fingerprint_needed(state: QualityState, status: AccountStatus, answer: CandyAnswer | None) -> bool:
    if status == AccountStatus.ACTIVE:
        return answer in (29, "invalid")
    return (
        status == AccountStatus.PAUSED
        and answer == 21
        and state.recovery_started_at is not None
        and state.recovery_passes >= 2
    )


@dataclass(frozen=True)
class QualityTransition:
    state: QualityState
    next_check_at: datetime
    status: AccountStatus


def transition_quality(
    previous: QualityState,
    status: AccountStatus,
    observation: QualityObservation,
) -> QualityTransition:
    state = previous.model_copy(deep=True)
    result = observation.model_copy(deep=True)
    now = to_utc_naive(result.checked_at)
    interval = 3600 if status == AccountStatus.ACTIVE else 1800
    next_status = status
    if result.candy_answer is None:
        state.recovery_started_at = None
        state.recovery_passes = 0
    elif result.candy_answer in (29, "invalid"):
        state.recovery_started_at = None
        state.recovery_passes = 0
        state.label = "degraded"
        if (
            status == AccountStatus.ACTIVE
            and result.error is None
            and result.fingerprint is not None
            and result.fingerprint.confirms("luna")
        ):
            next_status = AccountStatus.PAUSED
            result.action = "paused"
        interval = 3600 if next_status == AccountStatus.ACTIVE else 1800
    elif status == AccountStatus.PAUSED:
        if state.recovery_started_at is None:
            state.recovery_started_at = now
            state.recovery_passes = 0
        else:
            if state.last is not None and (now - to_utc_naive(state.last.checked_at)).total_seconds() < 600:
                raise ValueError("Recovery samples must be at least ten minutes apart")
            state.recovery_passes += 1
        state.label = "smart"
        interval = 600
        if state.recovery_passes >= 3:
            elapsed = (now - to_utc_naive(state.recovery_started_at)).total_seconds()
            if (
                elapsed >= 1800
                and result.error is None
                and result.fingerprint is not None
                and result.fingerprint.confirms("astra")
            ):
                next_status = AccountStatus.ACTIVE
                result.action = "activated"
                interval = 3600
            else:
                interval = 1800
            state.recovery_started_at = None
            state.recovery_passes = 0
    else:
        state.label = "smart"
        state.recovery_started_at = None
        state.recovery_passes = 0
    if result.candy_answer is not None:
        state.last_candy_answer = result.candy_answer
    state.last = result
    state.history = [*state.history[-47:], result]
    return QualityTransition(state, now + timedelta(seconds=interval), next_status)
