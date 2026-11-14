from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import cast

from sqlalchemy import Table, and_, bindparam, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import (
    Account,
    CodexRiskRoutingMode,
    CodexSessionAlias,
    CodexSessionPolicy,
    CodexSessionRoutingClass,
    CodexThreadActivity,
    CodexThreadActivityStatus,
    CodexTurnDecisionState,
    CodexTurnRiskDecision,
    CodexTurnRiskVerdict,
)
from app.db.types import UTCDateTime
from app.modules.codex_sessions.routing_policy import account_satisfies_established_routing_class

_OPAQUE_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,31}:v[1-9][0-9]*:[0-9a-f]{64}$")
_ALIAS_KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CONTENT_FINGERPRINT_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REASON_CODE_PATTERN = re.compile(r"^[a-z0-9_]{1,64}$")
_MAX_LEASE_SECONDS = 3600.0
_DEFAULT_RECENT_ACTIVITY_SECONDS = 600.0
_SAFE_THREAD_SOURCES = frozenset({"user", "subagent", "vscode", "exec", "unknown"})
CODEX_SESSION_CYBER_POLICY_REASON = "upstream_cyber_policy"
CODEX_SESSION_REPAIRABLE_INPUT_REASON = "classifier_input_unsupported"
CODEX_SESSION_ADMIN_REPAIR_REASON = "admin_repaired_classifier_input"


class CodexSessionRepositoryError(RuntimeError):
    """Base class for stable, prompt-safe repository failures."""

    code = "codex_session_policy_unavailable"


class CodexSessionInputError(CodexSessionRepositoryError, ValueError):
    code = "codex_session_repository_input_invalid"


class CodexSessionNotFoundError(CodexSessionRepositoryError):
    code = "codex_session_policy_not_found"


class CodexThreadActivityNotFoundError(CodexSessionRepositoryError):
    code = "codex_thread_activity_not_found"


class CodexTurnDecisionNotFoundError(CodexSessionRepositoryError):
    code = "codex_turn_decision_not_found"


class CodexSessionIdentityConflictError(CodexSessionRepositoryError):
    code = "codex_session_identity_conflict"


class CodexSessionAliasConflictError(CodexSessionIdentityConflictError):
    pass


class CodexTurnClaimLostError(CodexSessionRepositoryError):
    code = "codex_turn_claim_lost"


class CodexSessionRoutingConflictError(CodexSessionRepositoryError):
    code = "codex_session_new_required"


class CodexSessionRepairConflictError(CodexSessionRepositoryError):
    code = "codex_session_repair_conflict"


class CodexSessionRepairActiveError(CodexSessionRepairConflictError):
    code = "codex_session_repair_active"


class CodexSessionVersionConflictError(CodexSessionRepositoryError):
    code = "codex_session_policy_version_conflict"


class CodexSelectedAccountClassConflictError(CodexSessionRepositoryError):
    code = "codex_session_account_class_conflict"


class CodexSelectedAccountNotFoundError(CodexSessionRepositoryError):
    code = "codex_session_account_not_found"


class CodexActivityFenceError(CodexSessionRepositoryError):
    code = "codex_activity_fence_conflict"


class CodexSessionUnsupportedDatabaseError(CodexSessionRepositoryError):
    code = "codex_session_database_unsupported"


@dataclass(frozen=True, slots=True)
class CodexSessionAliasInput:
    kind: str
    key: str


@dataclass(frozen=True, slots=True)
class CodexSessionSnapshot:
    id: str
    tenant_scope: str
    root_identity_key: str
    routing_class: CodexSessionRoutingClass
    routing_version: int
    established_account_id: str | None
    established_at: datetime | None
    created_at: datetime
    updated_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None
    codex_risk_routing_mode: CodexRiskRoutingMode = CodexRiskRoutingMode.CLASSIFY_ONCE


@dataclass(frozen=True, slots=True)
class CodexThreadActivitySnapshot:
    id: str
    session_policy_id: str
    thread_identity_key: str
    parent_thread_identity_key: str | None
    thread_source: str | None
    status: CodexThreadActivityStatus
    activity_generation: int
    active_turn_identity_key: str | None
    status_observed_at: datetime
    created_at: datetime
    updated_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True, slots=True)
class CodexTurnDecisionSnapshot:
    id: str
    session_policy_id: str
    thread_activity_id: str
    turn_identity_key: str
    content_fingerprint: str
    state: CodexTurnDecisionState
    verdict: CodexTurnRiskVerdict | None
    classifier_policy_version: str
    classifier_model: str
    classifier_account_id: str | None
    reason_code: str | None
    lease_expires_at: datetime | None
    fencing_generation: int
    started_at: datetime
    updated_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class CodexTurnDecisionClaim:
    decision: CodexTurnDecisionSnapshot
    owns_claim: bool


@dataclass(frozen=True, slots=True)
class CodexSessionRoutingState:
    session: CodexSessionSnapshot
    latest_decision: CodexTurnDecisionSnapshot | None


@dataclass(frozen=True, slots=True)
class CodexSessionRepairResult:
    session: CodexSessionSnapshot
    repaired_decision_count: int
    idempotent: bool


@dataclass(frozen=True, slots=True)
class CodexLogicalActivitySnapshot:
    activity_id: str
    session: CodexSessionSnapshot
    status: CodexThreadActivityStatus
    status_observed_at: datetime
    threads: tuple[CodexThreadActivitySnapshot, ...]
    latest_decision: CodexTurnDecisionSnapshot | None


class CodexSessionRepository:
    """Durable tenant-scoped session policy and activity operations.

    Identity arguments are versioned opaque keys produced by the canonical identity
    resolver. This repository never accepts or persists raw session UUIDs or prompt
    content. Mutations commit on success and roll back before propagating a failure.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def observe_session(
        self,
        *,
        tenant_scope: str,
        root_identity_key: str,
        aliases: Sequence[CodexSessionAliasInput] = (),
        observed_at: datetime | None = None,
        codex_risk_routing_mode: CodexRiskRoutingMode = CodexRiskRoutingMode.CLASSIFY_ONCE,
    ) -> CodexSessionSnapshot:
        tenant_scope = _require_opaque_key(tenant_scope, field="tenant_scope")
        root_identity_key = _require_opaque_key(root_identity_key, field="root_identity_key")
        normalized_aliases = _normalize_aliases(aliases)
        codex_risk_routing_mode = _coerce_risk_routing_mode(codex_risk_routing_mode)
        now = _normalize_time(observed_at)
        session_id = str(uuid.uuid4())
        try:
            await self._insert_do_nothing(
                cast(Table, CodexSessionPolicy.__table__),
                values={
                    "id": session_id,
                    "tenant_scope": tenant_scope,
                    "root_identity_key": root_identity_key,
                    "codex_risk_routing_mode": codex_risk_routing_mode.value,
                    "routing_class": CodexSessionRoutingClass.UNESTABLISHED.value,
                    "routing_version": 0,
                    "created_at": now,
                    "updated_at": now,
                    "last_seen_at": now,
                },
                index_elements=("tenant_scope", "root_identity_key"),
            )
            row = await self._select_session_by_identity(
                tenant_scope=tenant_scope,
                root_identity_key=root_identity_key,
                for_update=True,
            )
            if row is None:
                raise CodexSessionRepositoryError("Failed to establish durable Codex session policy.")
            await self._ensure_aliases(
                session_policy_id=row.id,
                tenant_scope=tenant_scope,
                aliases=normalized_aliases,
                observed_at=now,
            )
            if now >= row.last_seen_at:
                row.last_seen_at = now
                row.updated_at = now
                if row.ended_at is None or now >= row.ended_at:
                    row.ended_at = None
            await self._session.flush()
            snapshot = _session_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def resolve_session_alias(
        self,
        *,
        tenant_scope: str,
        alias_kind: str,
        alias_key: str,
    ) -> CodexSessionSnapshot | None:
        tenant_scope = _require_opaque_key(tenant_scope, field="tenant_scope")
        alias_kind = _require_alias_kind(alias_kind)
        alias_key = _require_opaque_key(alias_key, field="alias_key")
        result = await self._session.execute(
            select(CodexSessionPolicy)
            .join(CodexSessionAlias, CodexSessionAlias.session_policy_id == CodexSessionPolicy.id)
            .where(
                CodexSessionAlias.tenant_scope == tenant_scope,
                CodexSessionAlias.alias_kind == alias_kind,
                CodexSessionAlias.alias_key == alias_key,
            )
        )
        return _optional_session_snapshot(result.scalar_one_or_none())

    async def observe_thread(
        self,
        *,
        session_policy_id: str,
        thread_identity_key: str,
        status: CodexThreadActivityStatus = CodexThreadActivityStatus.RECENTLY_SEEN,
        active_turn_identity_key: str | None = None,
        parent_thread_identity_key: str | None = None,
        thread_source: str | None = None,
        observed_at: datetime | None = None,
    ) -> CodexThreadActivitySnapshot:
        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        thread_identity_key = _require_opaque_key(thread_identity_key, field="thread_identity_key")
        status = _coerce_activity_status(status)
        active_turn_identity_key = _normalize_optional_opaque_key(
            active_turn_identity_key,
            field="active_turn_identity_key",
        )
        parent_thread_identity_key = _normalize_optional_opaque_key(
            parent_thread_identity_key,
            field="parent_thread_identity_key",
        )
        thread_source = _normalize_thread_source(thread_source)
        if status == CodexThreadActivityStatus.INFERENCE_ACTIVE and active_turn_identity_key is None:
            raise CodexSessionInputError("Active inference requires an opaque turn identity key.")
        if status != CodexThreadActivityStatus.INFERENCE_ACTIVE:
            active_turn_identity_key = None
        now = _normalize_time(observed_at)
        activity_id = str(uuid.uuid4())
        try:
            session_policy = await self._select_session_by_id(session_policy_id, for_update=True)
            if session_policy is None:
                raise CodexSessionNotFoundError("Codex session policy was not found.")
            aliases = [CodexSessionAliasInput(kind="thread", key=thread_identity_key)]
            if parent_thread_identity_key is not None:
                aliases.append(CodexSessionAliasInput(kind="thread", key=parent_thread_identity_key))
            await self._ensure_aliases(
                session_policy_id=session_policy_id,
                tenant_scope=session_policy.tenant_scope,
                aliases=aliases,
                observed_at=now,
            )
            await self._insert_do_nothing(
                cast(Table, CodexThreadActivity.__table__),
                values={
                    "id": activity_id,
                    "session_policy_id": session_policy_id,
                    "thread_identity_key": thread_identity_key,
                    "parent_thread_identity_key": parent_thread_identity_key,
                    "thread_source": thread_source,
                    "status": status.value,
                    "activity_generation": 1 if status == CodexThreadActivityStatus.INFERENCE_ACTIVE else 0,
                    "active_turn_identity_key": active_turn_identity_key,
                    "status_observed_at": now,
                    "created_at": now,
                    "updated_at": now,
                    "last_seen_at": now,
                    "ended_at": now if status == CodexThreadActivityStatus.ENDED else None,
                },
                index_elements=("session_policy_id", "thread_identity_key"),
            )
            result = await self._session.execute(
                select(CodexThreadActivity)
                .where(
                    CodexThreadActivity.session_policy_id == session_policy_id,
                    CodexThreadActivity.thread_identity_key == thread_identity_key,
                )
                .with_for_update()
            )
            row = result.scalar_one_or_none()
            if row is None:
                raise CodexSessionRepositoryError("Failed to establish durable Codex thread activity.")
            _merge_thread_observation(
                row,
                status=status,
                active_turn_identity_key=active_turn_identity_key,
                parent_thread_identity_key=parent_thread_identity_key,
                thread_source=thread_source,
                observed_at=now,
            )
            if now >= session_policy.last_seen_at:
                session_policy.last_seen_at = now
                session_policy.updated_at = now
                if session_policy.ended_at is None or now >= session_policy.ended_at:
                    session_policy.ended_at = None
            await self._session.flush()
            snapshot = _thread_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def complete_thread_activity(
        self,
        *,
        thread_activity_id: str,
        turn_identity_key: str,
        expected_generation: int,
        completed_at: datetime | None = None,
    ) -> CodexThreadActivitySnapshot:
        """Apply a terminal turn signal without allowing stale completion writes."""

        thread_activity_id = _require_id(thread_activity_id, field="thread_activity_id")
        turn_identity_key = _require_opaque_key(turn_identity_key, field="turn_identity_key")
        expected_generation = _require_generation(expected_generation)
        now = _normalize_time(completed_at)
        typed_now = bindparam("codex_thread_completed_at", now, type_=UTCDateTime())
        try:
            result = _cursor_result(
                await self._session.execute(
                    update(CodexThreadActivity)
                    .where(
                        CodexThreadActivity.id == thread_activity_id,
                        CodexThreadActivity.status == CodexThreadActivityStatus.INFERENCE_ACTIVE,
                        CodexThreadActivity.active_turn_identity_key == turn_identity_key,
                        CodexThreadActivity.activity_generation == expected_generation,
                    )
                    .values(
                        status=CodexThreadActivityStatus.RECENTLY_SEEN,
                        active_turn_identity_key=None,
                        status_observed_at=now,
                        last_seen_at=case(
                            (CodexThreadActivity.last_seen_at < typed_now, typed_now),
                            else_=CodexThreadActivity.last_seen_at,
                        ),
                        updated_at=now,
                        ended_at=None,
                    )
                )
            )
            if result.rowcount != 1:
                row = await self._session.get(CodexThreadActivity, thread_activity_id)
                if row is None:
                    raise CodexThreadActivityNotFoundError("Codex thread activity was not found.")
                raise CodexActivityFenceError("A stale turn completion cannot replace newer activity evidence.")
            row = await self._session.get(CodexThreadActivity, thread_activity_id)
            if row is None:
                raise CodexThreadActivityNotFoundError("Codex thread activity was not found.")
            await self._session.execute(
                update(CodexSessionPolicy)
                .where(
                    CodexSessionPolicy.id == row.session_policy_id,
                    CodexSessionPolicy.last_seen_at < now,
                )
                .values(
                    last_seen_at=now,
                    updated_at=now,
                )
            )
            snapshot = _thread_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def complete_session_activity(
        self,
        *,
        session_policy_id: str,
        expected_last_seen_at: datetime | None = None,
        completed_at: datetime | None = None,
    ) -> CodexSessionSnapshot:
        """Mark a logical root session and its child threads ended.

        Callers that obtained an inventory snapshot should pass its ``last_seen_at``
        as a fence so a stale UI action cannot end a subsequently resumed session.
        """

        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        expected_last_seen = None if expected_last_seen_at is None else to_utc_naive(expected_last_seen_at)
        now = _normalize_time(completed_at)
        try:
            row = await self._select_session_by_id(session_policy_id, for_update=True)
            if row is None:
                raise CodexSessionNotFoundError("Codex session policy was not found.")
            if expected_last_seen is not None and row.last_seen_at != expected_last_seen:
                raise CodexActivityFenceError("A stale activity completion cannot end a resumed session.")
            if row.ended_at is None or now >= row.ended_at:
                row.ended_at = now
                row.updated_at = now
            await self._session.execute(
                update(CodexThreadActivity)
                .where(
                    CodexThreadActivity.session_policy_id == session_policy_id,
                    CodexThreadActivity.status != CodexThreadActivityStatus.ENDED,
                )
                .values(
                    status=CodexThreadActivityStatus.ENDED,
                    active_turn_identity_key=None,
                    status_observed_at=now,
                    updated_at=now,
                    ended_at=now,
                )
            )
            await self._session.flush()
            snapshot = _session_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def claim_turn_decision(
        self,
        *,
        session_policy_id: str,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        claimant_token: str,
        lease_ttl_seconds: float,
        classifier_policy_version: str,
        classifier_model: str,
        claimed_at: datetime | None = None,
    ) -> CodexTurnDecisionClaim:
        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        thread_activity_id = _require_id(thread_activity_id, field="thread_activity_id")
        turn_identity_key = _require_opaque_key(turn_identity_key, field="turn_identity_key")
        content_fingerprint = _require_content_fingerprint(content_fingerprint)
        claim_token_hash = _hash_claim_token(claimant_token)
        lease_ttl_seconds = _require_lease_ttl(lease_ttl_seconds)
        classifier_policy_version = _require_text(
            classifier_policy_version,
            field="classifier_policy_version",
            max_length=128,
        )
        classifier_model = _require_text(classifier_model, field="classifier_model", max_length=255)
        now = _normalize_time(claimed_at)
        lease_expires_at = now + timedelta(seconds=lease_ttl_seconds)

        for attempt in range(3):
            try:
                claim = await self._claim_turn_once(
                    session_policy_id=session_policy_id,
                    thread_activity_id=thread_activity_id,
                    turn_identity_key=turn_identity_key,
                    content_fingerprint=content_fingerprint,
                    claim_token_hash=claim_token_hash,
                    lease_expires_at=lease_expires_at,
                    classifier_policy_version=classifier_policy_version,
                    classifier_model=classifier_model,
                    claimed_at=now,
                )
                if claim is None:
                    await self._session.rollback()
                    if attempt < 2:
                        continue
                    raise CodexTurnClaimLostError("The classifier claim changed during takeover.")
                await self._session.commit()
                return claim
            except BaseException:
                await self._rollback()
                raise
        raise CodexTurnClaimLostError("The classifier claim could not be acquired.")

    async def complete_turn_decision(
        self,
        *,
        decision_id: str,
        claimant_token: str,
        fencing_generation: int,
        verdict: CodexTurnRiskVerdict,
        reason_code: str,
        classifier_account_id: str | None,
        completed_at: datetime | None = None,
    ) -> CodexTurnDecisionSnapshot:
        decision_id = _require_id(decision_id, field="decision_id")
        claim_token_hash = _hash_claim_token(claimant_token)
        fencing_generation = _require_generation(fencing_generation)
        verdict = _coerce_verdict(verdict)
        reason_code = _require_reason_code(reason_code)
        classifier_account_id = _normalize_optional_text(
            classifier_account_id,
            field="classifier_account_id",
            max_length=255,
        )
        now = _normalize_time(completed_at)
        try:
            result = _cursor_result(
                await self._session.execute(
                    update(CodexTurnRiskDecision)
                    .where(
                        CodexTurnRiskDecision.id == decision_id,
                        CodexTurnRiskDecision.state == CodexTurnDecisionState.PENDING,
                        CodexTurnRiskDecision.claim_token_hash == claim_token_hash,
                        CodexTurnRiskDecision.fencing_generation == fencing_generation,
                    )
                    .values(
                        state=CodexTurnDecisionState.COMPLETE,
                        verdict=verdict,
                        classifier_account_id=classifier_account_id,
                        reason_code=reason_code,
                        lease_expires_at=None,
                        updated_at=now,
                        completed_at=now,
                    )
                )
            )
            row = await self._session.get(CodexTurnRiskDecision, decision_id)
            if row is None:
                raise CodexTurnDecisionNotFoundError("Codex turn decision was not found.")
            if result.rowcount != 1:
                if not _is_idempotent_completion(
                    row,
                    claim_token_hash=claim_token_hash,
                    fencing_generation=fencing_generation,
                    verdict=verdict,
                    reason_code=reason_code,
                    classifier_account_id=classifier_account_id,
                ):
                    raise CodexTurnClaimLostError("A stale classifier owner cannot complete this decision.")
            snapshot = _decision_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def establish_routing_class(
        self,
        *,
        session_policy_id: str,
        expected_version: int,
        routing_class: CodexSessionRoutingClass,
        selected_account_id: str,
        established_at: datetime | None = None,
    ) -> CodexSessionSnapshot:
        """Immutably establish the session risk policy before normal payload admission."""

        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        expected_version = _require_nonnegative_int(expected_version, field="expected_version")
        routing_class = _coerce_routing_class(routing_class)
        if routing_class == CodexSessionRoutingClass.UNESTABLISHED:
            raise CodexSessionInputError("Routing class must be KYC or non-KYC when establishing a session.")
        selected_account_id = _require_text(
            selected_account_id,
            field="selected_account_id",
            max_length=255,
        )
        now = _normalize_time(established_at)
        try:
            locked_session = await self._select_session_by_id(session_policy_id, for_update=True)
            if locked_session is None:
                raise CodexSessionNotFoundError("Codex session policy was not found.")
            if locked_session.routing_class not in {
                CodexSessionRoutingClass.UNESTABLISHED,
                routing_class,
            }:
                raise CodexSessionRoutingConflictError(
                    "An established Codex session cannot change its KYC routing class."
                )
            account = await self._session.get(Account, selected_account_id)
            if account is None:
                raise CodexSelectedAccountNotFoundError("The selected routing account was not found.")
            if not account_satisfies_established_routing_class(
                routing_class,
                account_kyc_enabled=account.kyc_enabled,
            ):
                raise CodexSelectedAccountClassConflictError(
                    "The selected account does not satisfy the requested session routing policy."
                )
            if locked_session.routing_class == routing_class:
                if locked_session.established_account_id is None:
                    if locked_session.routing_version != expected_version:
                        raise CodexSessionVersionConflictError("The Codex session policy version changed.")
                    result = _cursor_result(
                        await self._session.execute(
                            update(CodexSessionPolicy)
                            .where(
                                CodexSessionPolicy.id == session_policy_id,
                                CodexSessionPolicy.routing_class == routing_class,
                                CodexSessionPolicy.routing_version == expected_version,
                                CodexSessionPolicy.established_account_id.is_(None),
                            )
                            .values(
                                routing_version=expected_version + 1,
                                established_account_id=selected_account_id,
                                established_at=now,
                                updated_at=now,
                            )
                        )
                    )
                    refreshed = await self._select_session_by_id(session_policy_id, for_update=True)
                    if refreshed is None:
                        raise CodexSessionNotFoundError("Codex session policy was not found.")
                    if result.rowcount != 1 and refreshed.established_account_id is None:
                        raise CodexSessionVersionConflictError("The Codex session policy version changed.")
                    snapshot = _session_snapshot(refreshed)
                    await self._session.commit()
                    return snapshot
                snapshot = _session_snapshot(locked_session)
                await self._session.commit()
                return snapshot
            if locked_session.routing_version != expected_version:
                raise CodexSessionVersionConflictError("The Codex session policy version changed.")
            eligible_account_query = select(Account.id).where(Account.id == selected_account_id)
            if routing_class == CodexSessionRoutingClass.KYC:
                eligible_account_query = eligible_account_query.where(Account.kyc_enabled.is_(True))
            eligible_account_exists = eligible_account_query.exists()
            result = _cursor_result(
                await self._session.execute(
                    update(CodexSessionPolicy)
                    .where(
                        CodexSessionPolicy.id == session_policy_id,
                        CodexSessionPolicy.routing_class == CodexSessionRoutingClass.UNESTABLISHED,
                        CodexSessionPolicy.routing_version == expected_version,
                        eligible_account_exists,
                    )
                    .values(
                        routing_class=routing_class,
                        routing_version=expected_version + 1,
                        established_account_id=selected_account_id,
                        established_at=now,
                        updated_at=now,
                    )
                )
            )
            row = await self._select_session_by_id(session_policy_id, for_update=True)
            if row is None:
                raise CodexSessionNotFoundError("Codex session policy was not found.")
            if result.rowcount != 1:
                if row.routing_class == routing_class:
                    snapshot = _session_snapshot(row)
                    await self._session.commit()
                    return snapshot
                if row.routing_class != CodexSessionRoutingClass.UNESTABLISHED:
                    raise CodexSessionRoutingConflictError(
                        "An established Codex session cannot change its KYC routing class."
                    )
                refreshed_account = await self._session.get(Account, selected_account_id)
                if refreshed_account is None:
                    raise CodexSelectedAccountNotFoundError("The selected routing account was not found.")
                if not account_satisfies_established_routing_class(
                    routing_class,
                    account_kyc_enabled=refreshed_account.kyc_enabled,
                ):
                    raise CodexSelectedAccountClassConflictError(
                        "The selected account no longer satisfies the session routing policy."
                    )
                raise CodexSessionVersionConflictError("The Codex session policy version changed.")
            snapshot = _session_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def get_routing_state(self, *, session_policy_id: str) -> CodexSessionRoutingState:
        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        row = await self._select_session_by_id(session_policy_id)
        if row is None:
            raise CodexSessionNotFoundError("Codex session policy was not found.")
        return CodexSessionRoutingState(
            session=_session_snapshot(row),
            latest_decision=await self._latest_decision(session_policy_id),
        )

    async def repair_false_indeterminate_to_non_kyc(
        self,
        *,
        session_policy_id: str,
        repaired_at: datetime | None = None,
    ) -> CodexSessionRepairResult:
        """Repair only the historical multi-user-item false-indeterminate state.

        The policy row is locked before checking active thread state. Request paths lock
        the same row before publishing ``inference_active``, so an operator repair and a
        newly starting turn cannot both cross the admission boundary.
        """

        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        now = _normalize_time(repaired_at)
        try:
            session_policy = await self._select_session_by_id(session_policy_id, for_update=True)
            if session_policy is None:
                raise CodexSessionNotFoundError("Codex session policy was not found.")

            active_thread_id = await self._session.scalar(
                select(CodexThreadActivity.id)
                .where(
                    CodexThreadActivity.session_policy_id == session_policy_id,
                    CodexThreadActivity.status == CodexThreadActivityStatus.INFERENCE_ACTIVE,
                )
                .limit(1)
            )
            if active_thread_id is not None:
                raise CodexSessionRepairActiveError("An active Codex inference cannot be administratively rerouted.")

            decisions_statement = (
                select(CodexTurnRiskDecision)
                .where(CodexTurnRiskDecision.session_policy_id == session_policy_id)
                .order_by(CodexTurnRiskDecision.started_at, CodexTurnRiskDecision.id)
            )
            if self._session.get_bind().dialect.name != "sqlite":
                decisions_statement = decisions_statement.with_for_update()
            decisions = list((await self._session.execute(decisions_statement)).scalars().all())
            if not decisions:
                raise CodexSessionRepairConflictError(
                    "The Codex session has no risk decision eligible for administrative repair."
                )
            if any(row.state != CodexTurnDecisionState.COMPLETE for row in decisions):
                raise CodexSessionRepairConflictError(
                    "A pending Codex risk decision cannot be administratively repaired."
                )
            if any(
                row.verdict == CodexTurnRiskVerdict.RISKY or row.reason_code == CODEX_SESSION_CYBER_POLICY_REASON
                for row in decisions
            ):
                raise CodexSessionRepairConflictError("A risky Codex session cannot be administratively downgraded.")

            nonrepairable_indeterminate = [
                row
                for row in decisions
                if row.verdict == CodexTurnRiskVerdict.INDETERMINATE
                and row.reason_code != CODEX_SESSION_REPAIRABLE_INPUT_REASON
            ]
            if nonrepairable_indeterminate:
                raise CodexSessionRepairConflictError(
                    "Only classifier_input_unsupported decisions are eligible for administrative repair."
                )
            repairable = [
                row
                for row in decisions
                if row.verdict == CodexTurnRiskVerdict.INDETERMINATE
                and row.reason_code == CODEX_SESSION_REPAIRABLE_INPUT_REASON
            ]
            already_repaired = (
                not repairable
                and session_policy.routing_class == CodexSessionRoutingClass.NON_KYC
                and session_policy.established_account_id is None
                and any(row.reason_code == CODEX_SESSION_ADMIN_REPAIR_REASON for row in decisions)
            )
            if already_repaired:
                if now > session_policy.last_seen_at:
                    session_policy.last_seen_at = now
                    session_policy.updated_at = now
                    await self._session.flush()
                result = CodexSessionRepairResult(
                    session=_session_snapshot(session_policy),
                    repaired_decision_count=0,
                    idempotent=True,
                )
                await self._session.commit()
                return result
            if not repairable:
                raise CodexSessionRepairConflictError(
                    "The Codex session has no repairable false-indeterminate decision."
                )

            for row in repairable:
                row.verdict = CodexTurnRiskVerdict.ORDINARY
                row.reason_code = CODEX_SESSION_ADMIN_REPAIR_REASON
                row.lease_expires_at = None
                row.fencing_generation += 1
                row.updated_at = now
                row.completed_at = now
            session_policy.routing_class = CodexSessionRoutingClass.NON_KYC
            session_policy.routing_version += 1
            session_policy.established_account_id = None
            session_policy.established_at = None
            session_policy.updated_at = now
            if now > session_policy.last_seen_at:
                session_policy.last_seen_at = now
            await self._session.flush()
            result = CodexSessionRepairResult(
                session=_session_snapshot(session_policy),
                repaired_decision_count=len(repairable),
                idempotent=False,
            )
            await self._session.commit()
            return result
        except BaseException:
            await self._rollback()
            raise

    async def get_session_risk_decision(
        self,
        *,
        session_policy_id: str,
    ) -> CodexTurnDecisionSnapshot | None:
        """Return the one conservative authoritative risk decision for a root session."""

        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        row = await self._select_session_decision_row(session_policy_id)
        return None if row is None else _decision_snapshot(row)

    async def escalate_session_risk_for_cyber_policy(
        self,
        *,
        session_policy_id: str,
        escalated_at: datetime | None = None,
    ) -> CodexTurnDecisionSnapshot:
        """Persist exact upstream cyber-policy evidence as a one-way session marker."""

        session_policy_id = _require_id(session_policy_id, field="session_policy_id")
        now = _normalize_time(escalated_at)
        try:
            session_policy = await self._select_session_by_id(session_policy_id, for_update=True)
            if session_policy is None:
                raise CodexSessionNotFoundError("Codex session policy was not found.")
            row = await self._select_session_decision_row(session_policy_id, for_update=True)
            if row is None:
                raise CodexTurnDecisionNotFoundError(
                    "The Codex session has no authoritative risk decision to escalate."
                )
            reactive_mode = session_policy.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC
            if (
                row.state == CodexTurnDecisionState.COMPLETE
                and row.verdict == CodexTurnRiskVerdict.RISKY
                and row.reason_code == CODEX_SESSION_CYBER_POLICY_REASON
                and (not reactive_mode or session_policy.routing_class == CodexSessionRoutingClass.KYC)
            ):
                snapshot = _decision_snapshot(row)
                await self._session.commit()
                return snapshot

            row.state = CodexTurnDecisionState.COMPLETE
            row.verdict = CodexTurnRiskVerdict.RISKY
            row.reason_code = CODEX_SESSION_CYBER_POLICY_REASON
            row.lease_expires_at = None
            row.fencing_generation += 1
            row.updated_at = now
            row.completed_at = now
            session_policy.routing_version += 1
            if reactive_mode:
                session_policy.routing_class = CodexSessionRoutingClass.KYC
                session_policy.established_account_id = None
                session_policy.established_at = None
            session_policy.updated_at = now
            await self._session.flush()
            snapshot = _decision_snapshot(row)
            await self._session.commit()
            return snapshot
        except BaseException:
            await self._rollback()
            raise

    async def list_activities(
        self,
        *,
        tenant_scope: str | None = None,
        include_ended: bool = False,
        limit: int = 100,
        offset: int = 0,
        recent_activity_seconds: float = _DEFAULT_RECENT_ACTIVITY_SECONDS,
        observed_at: datetime | None = None,
    ) -> tuple[CodexLogicalActivitySnapshot, ...]:
        if tenant_scope is not None:
            tenant_scope = _require_opaque_key(tenant_scope, field="tenant_scope")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 500:
            raise CodexSessionInputError("Activity limit must be between 1 and 500.")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise CodexSessionInputError("Activity offset must be a non-negative integer.")
        recent_activity_seconds = _require_activity_window(recent_activity_seconds)
        now = _normalize_time(observed_at)
        recent_cutoff = now - timedelta(seconds=recent_activity_seconds)
        statement = select(CodexSessionPolicy)
        if tenant_scope is not None:
            statement = statement.where(CodexSessionPolicy.tenant_scope == tenant_scope)
        if include_ended:
            statement = statement.where(
                or_(
                    and_(
                        CodexSessionPolicy.ended_at.is_(None),
                        CodexSessionPolicy.last_seen_at >= recent_cutoff,
                    ),
                    CodexSessionPolicy.ended_at >= recent_cutoff,
                )
            )
        else:
            statement = statement.where(
                CodexSessionPolicy.ended_at.is_(None),
                CodexSessionPolicy.last_seen_at >= recent_cutoff,
            )
        activity_order_at = (
            func.coalesce(CodexSessionPolicy.ended_at, CodexSessionPolicy.last_seen_at)
            if include_ended
            else CodexSessionPolicy.last_seen_at
        )
        statement = (
            statement.order_by(
                activity_order_at.desc(),
                CodexSessionPolicy.id.desc(),
            )
            .offset(offset)
            .limit(limit)
        )
        policies = list((await self._session.execute(statement)).scalars().all())
        if not policies:
            return ()
        session_ids = [policy.id for policy in policies]
        thread_rows = list(
            (
                await self._session.execute(
                    select(CodexThreadActivity)
                    .where(CodexThreadActivity.session_policy_id.in_(session_ids))
                    .order_by(
                        CodexThreadActivity.session_policy_id,
                        CodexThreadActivity.created_at,
                        CodexThreadActivity.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        ranked_decisions = (
            select(
                CodexTurnRiskDecision.id.label("decision_id"),
                func.row_number()
                .over(
                    partition_by=CodexTurnRiskDecision.session_policy_id,
                    order_by=(
                        _session_decision_priority(),
                        CodexTurnRiskDecision.updated_at.desc(),
                        CodexTurnRiskDecision.started_at.desc(),
                        CodexTurnRiskDecision.id.desc(),
                    ),
                )
                .label("session_rank"),
            )
            .where(CodexTurnRiskDecision.session_policy_id.in_(session_ids))
            .subquery()
        )
        decision_rows = list(
            (
                await self._session.execute(
                    select(CodexTurnRiskDecision)
                    .join(
                        ranked_decisions,
                        ranked_decisions.c.decision_id == CodexTurnRiskDecision.id,
                    )
                    .where(ranked_decisions.c.session_rank == 1)
                )
            )
            .scalars()
            .all()
        )
        threads_by_session: dict[str, list[CodexThreadActivitySnapshot]] = {
            session_id: [] for session_id in session_ids
        }
        for thread in thread_rows:
            threads_by_session[thread.session_policy_id].append(
                _aged_thread_snapshot(thread, recent_cutoff=recent_cutoff)
            )
        latest_decisions: dict[str, CodexTurnDecisionSnapshot] = {}
        for decision in decision_rows:
            latest_decisions.setdefault(decision.session_policy_id, _decision_snapshot(decision))

        activities: list[CodexLogicalActivitySnapshot] = []
        for policy in policies:
            threads = tuple(threads_by_session[policy.id])
            status, status_observed_at = _derive_activity_status(policy, threads)
            session_snapshot = _session_snapshot(policy)
            activities.append(
                CodexLogicalActivitySnapshot(
                    activity_id=policy.id,
                    session=session_snapshot,
                    status=status,
                    status_observed_at=status_observed_at,
                    threads=threads,
                    latest_decision=latest_decisions.get(policy.id),
                )
            )
        return tuple(activities)

    async def _claim_turn_once(
        self,
        *,
        session_policy_id: str,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        claim_token_hash: str,
        lease_expires_at: datetime,
        classifier_policy_version: str,
        classifier_model: str,
        claimed_at: datetime,
    ) -> CodexTurnDecisionClaim | None:
        session_policy = await self._select_session_by_id(session_policy_id, for_update=True)
        if session_policy is None:
            raise CodexSessionNotFoundError("Codex session policy was not found.")
        thread = await self._session.get(CodexThreadActivity, thread_activity_id)
        if thread is None:
            raise CodexThreadActivityNotFoundError("Codex thread activity was not found.")
        if thread.session_policy_id != session_policy_id:
            raise CodexSessionIdentityConflictError("Turn and thread identities resolve to different sessions.")
        await self._ensure_aliases(
            session_policy_id=session_policy_id,
            tenant_scope=session_policy.tenant_scope,
            aliases=(CodexSessionAliasInput(kind="turn", key=turn_identity_key),),
            observed_at=claimed_at,
        )
        row = await self._select_session_decision_row(session_policy_id, for_update=True)
        decision_id = str(uuid.uuid4())
        if row is None:
            await self._insert_do_nothing(
                cast(Table, CodexTurnRiskDecision.__table__),
                values={
                    "id": decision_id,
                    "session_policy_id": session_policy_id,
                    "thread_activity_id": thread_activity_id,
                    "turn_identity_key": turn_identity_key,
                    "content_fingerprint": content_fingerprint,
                    "state": CodexTurnDecisionState.PENDING.value,
                    "classifier_policy_version": classifier_policy_version,
                    "classifier_model": classifier_model,
                    "claim_token_hash": claim_token_hash,
                    "lease_expires_at": lease_expires_at,
                    "fencing_generation": 1,
                    "started_at": claimed_at,
                    "updated_at": claimed_at,
                },
                index_elements=("session_policy_id", "turn_identity_key"),
            )
            row = await self._select_session_decision_row(session_policy_id, for_update=True)
        if row is None:
            raise CodexSessionRepositoryError("Failed to establish durable session decision state.")
        if row.state == CodexTurnDecisionState.COMPLETE:
            return CodexTurnDecisionClaim(decision=_decision_snapshot(row), owns_claim=False)
        if row.id == decision_id:
            return CodexTurnDecisionClaim(decision=_decision_snapshot(row), owns_claim=True)
        if row.lease_expires_at is not None and row.lease_expires_at > claimed_at:
            return CodexTurnDecisionClaim(
                decision=_decision_snapshot(row),
                owns_claim=row.claim_token_hash == claim_token_hash,
            )

        previous_generation = row.fencing_generation
        takeover = _cursor_result(
            await self._session.execute(
                update(CodexTurnRiskDecision)
                .where(
                    CodexTurnRiskDecision.id == row.id,
                    CodexTurnRiskDecision.state == CodexTurnDecisionState.PENDING,
                    CodexTurnRiskDecision.fencing_generation == previous_generation,
                    or_(
                        CodexTurnRiskDecision.lease_expires_at.is_(None),
                        CodexTurnRiskDecision.lease_expires_at <= claimed_at,
                    ),
                )
                .values(
                    claim_token_hash=claim_token_hash,
                    lease_expires_at=lease_expires_at,
                    fencing_generation=previous_generation + 1,
                    classifier_policy_version=classifier_policy_version,
                    classifier_model=classifier_model,
                    updated_at=claimed_at,
                )
            )
        )
        if takeover.rowcount != 1:
            return None
        refreshed = await self._session.get(CodexTurnRiskDecision, row.id, populate_existing=True)
        if refreshed is None:
            raise CodexTurnDecisionNotFoundError("Codex turn decision was not found after takeover.")
        return CodexTurnDecisionClaim(decision=_decision_snapshot(refreshed), owns_claim=True)

    async def _ensure_aliases(
        self,
        *,
        session_policy_id: str,
        tenant_scope: str,
        aliases: Sequence[CodexSessionAliasInput],
        observed_at: datetime,
    ) -> None:
        for alias in aliases:
            alias_id = str(uuid.uuid4())
            await self._insert_do_nothing(
                cast(Table, CodexSessionAlias.__table__),
                values={
                    "id": alias_id,
                    "session_policy_id": session_policy_id,
                    "tenant_scope": tenant_scope,
                    "alias_kind": alias.kind,
                    "alias_key": alias.key,
                    "created_at": observed_at,
                    "last_seen_at": observed_at,
                },
                index_elements=("tenant_scope", "alias_kind", "alias_key"),
            )
            result = await self._session.execute(
                select(CodexSessionAlias)
                .where(
                    CodexSessionAlias.tenant_scope == tenant_scope,
                    CodexSessionAlias.alias_kind == alias.kind,
                    CodexSessionAlias.alias_key == alias.key,
                )
                .with_for_update()
            )
            row = result.scalar_one_or_none()
            if row is None:
                raise CodexSessionRepositoryError("Failed to establish a durable Codex identity alias.")
            if row.session_policy_id != session_policy_id:
                raise CodexSessionAliasConflictError(
                    "A tenant-scoped identity alias already belongs to another Codex session."
                )
            if observed_at >= row.last_seen_at:
                row.last_seen_at = observed_at

    async def _insert_do_nothing(
        self,
        table: Table,
        *,
        values: dict[str, object],
        index_elements: Sequence[str],
    ) -> None:
        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            statement = pg_insert(table).values(**values).on_conflict_do_nothing(index_elements=list(index_elements))
        elif dialect == "sqlite":
            statement = (
                sqlite_insert(table).values(**values).on_conflict_do_nothing(index_elements=list(index_elements))
            )
        else:
            raise CodexSessionUnsupportedDatabaseError("Codex session persistence supports only SQLite and PostgreSQL.")
        await self._session.execute(statement)

    async def _select_session_by_id(
        self,
        session_policy_id: str,
        *,
        for_update: bool = False,
    ) -> CodexSessionPolicy | None:
        if for_update and self._session.get_bind().dialect.name == "sqlite":
            lock_result = _cursor_result(
                await self._session.execute(
                    update(CodexSessionPolicy)
                    .where(CodexSessionPolicy.id == session_policy_id)
                    .values(
                        routing_version=CodexSessionPolicy.routing_version,
                        updated_at=CodexSessionPolicy.updated_at,
                    )
                )
            )
            if lock_result.rowcount != 1:
                return None
        statement = select(CodexSessionPolicy).where(CodexSessionPolicy.id == session_policy_id)
        if for_update and self._session.get_bind().dialect.name != "sqlite":
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def _select_session_by_identity(
        self,
        *,
        tenant_scope: str,
        root_identity_key: str,
        for_update: bool = False,
    ) -> CodexSessionPolicy | None:
        statement = select(CodexSessionPolicy).where(
            CodexSessionPolicy.tenant_scope == tenant_scope,
            CodexSessionPolicy.root_identity_key == root_identity_key,
        )
        if for_update:
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def _latest_decision(self, session_policy_id: str) -> CodexTurnDecisionSnapshot | None:
        row = await self._select_session_decision_row(session_policy_id)
        return None if row is None else _decision_snapshot(row)

    async def _select_session_decision_row(
        self,
        session_policy_id: str,
        *,
        for_update: bool = False,
    ) -> CodexTurnRiskDecision | None:
        statement = (
            select(CodexTurnRiskDecision)
            .where(CodexTurnRiskDecision.session_policy_id == session_policy_id)
            .order_by(
                _session_decision_priority(),
                CodexTurnRiskDecision.updated_at.desc(),
                CodexTurnRiskDecision.started_at.desc(),
                CodexTurnRiskDecision.id.desc(),
            )
            .limit(1)
        )
        if for_update and self._session.get_bind().dialect.name != "sqlite":
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def _rollback(self) -> None:
        if self._session.in_transaction():
            await self._session.rollback()


def _normalize_aliases(aliases: Sequence[CodexSessionAliasInput]) -> tuple[CodexSessionAliasInput, ...]:
    normalized: dict[tuple[str, str], CodexSessionAliasInput] = {}
    for alias in aliases:
        try:
            kind_value = alias.kind.value  # type: ignore[union-attr]
        except AttributeError:
            kind_value = alias.kind
        kind = _require_alias_kind(str(kind_value))
        key = _require_opaque_key(alias.key, field="alias_key")
        normalized[(kind, key)] = CodexSessionAliasInput(kind=kind, key=key)
    return tuple(normalized[key] for key in sorted(normalized))


def _merge_thread_observation(
    row: CodexThreadActivity,
    *,
    status: CodexThreadActivityStatus,
    active_turn_identity_key: str | None,
    parent_thread_identity_key: str | None,
    thread_source: str | None,
    observed_at: datetime,
) -> None:
    if (
        row.parent_thread_identity_key is not None
        and parent_thread_identity_key is not None
        and row.parent_thread_identity_key != parent_thread_identity_key
    ):
        raise CodexSessionIdentityConflictError("A Codex thread cannot move between parent threads.")
    if row.parent_thread_identity_key is None and parent_thread_identity_key is not None:
        row.parent_thread_identity_key = parent_thread_identity_key
    if row.thread_source in {None, "unknown"} and thread_source is not None:
        row.thread_source = thread_source
    if observed_at < row.status_observed_at:
        return
    if status == CodexThreadActivityStatus.INFERENCE_ACTIVE:
        if (
            row.status != CodexThreadActivityStatus.INFERENCE_ACTIVE
            or row.active_turn_identity_key != active_turn_identity_key
        ):
            row.activity_generation += 1
        row.active_turn_identity_key = active_turn_identity_key
    else:
        row.active_turn_identity_key = None
    row.status = status
    row.status_observed_at = observed_at
    row.last_seen_at = max(row.last_seen_at, observed_at)
    row.updated_at = observed_at
    row.ended_at = observed_at if status == CodexThreadActivityStatus.ENDED else None


def _derive_activity_status(
    policy: CodexSessionPolicy,
    threads: tuple[CodexThreadActivitySnapshot, ...],
) -> tuple[CodexThreadActivityStatus, datetime]:
    if policy.ended_at is not None:
        return CodexThreadActivityStatus.ENDED, policy.ended_at
    priority = (
        CodexThreadActivityStatus.INFERENCE_ACTIVE,
        CodexThreadActivityStatus.RECENTLY_SEEN,
        CodexThreadActivityStatus.UNAVAILABLE,
        CodexThreadActivityStatus.IDLE,
        CodexThreadActivityStatus.ENDED,
    )
    for status in priority:
        matching = [thread for thread in threads if thread.status == status]
        if matching:
            return status, max(thread.status_observed_at for thread in matching)
    return CodexThreadActivityStatus.RECENTLY_SEEN, policy.last_seen_at


def _session_snapshot(row: CodexSessionPolicy) -> CodexSessionSnapshot:
    return CodexSessionSnapshot(
        id=row.id,
        tenant_scope=row.tenant_scope,
        root_identity_key=row.root_identity_key,
        routing_class=row.routing_class,
        routing_version=row.routing_version,
        established_account_id=row.established_account_id,
        established_at=row.established_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_seen_at=row.last_seen_at,
        ended_at=row.ended_at,
        codex_risk_routing_mode=row.codex_risk_routing_mode,
    )


def _optional_session_snapshot(row: CodexSessionPolicy | None) -> CodexSessionSnapshot | None:
    return None if row is None else _session_snapshot(row)


def _thread_snapshot(row: CodexThreadActivity) -> CodexThreadActivitySnapshot:
    return CodexThreadActivitySnapshot(
        id=row.id,
        session_policy_id=row.session_policy_id,
        thread_identity_key=row.thread_identity_key,
        parent_thread_identity_key=row.parent_thread_identity_key,
        thread_source=row.thread_source,
        status=row.status,
        activity_generation=row.activity_generation,
        active_turn_identity_key=row.active_turn_identity_key,
        status_observed_at=row.status_observed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_seen_at=row.last_seen_at,
        ended_at=row.ended_at,
    )


def _aged_thread_snapshot(
    row: CodexThreadActivity,
    *,
    recent_cutoff: datetime,
) -> CodexThreadActivitySnapshot:
    snapshot = _thread_snapshot(row)
    if snapshot.last_seen_at >= recent_cutoff or snapshot.status in {
        CodexThreadActivityStatus.ENDED,
        CodexThreadActivityStatus.IDLE,
        CodexThreadActivityStatus.UNAVAILABLE,
    }:
        return snapshot
    return replace(
        snapshot,
        status=CodexThreadActivityStatus.IDLE,
        active_turn_identity_key=None,
    )


def _decision_snapshot(row: CodexTurnRiskDecision) -> CodexTurnDecisionSnapshot:
    return CodexTurnDecisionSnapshot(
        id=row.id,
        session_policy_id=row.session_policy_id,
        thread_activity_id=row.thread_activity_id,
        turn_identity_key=row.turn_identity_key,
        content_fingerprint=row.content_fingerprint,
        state=row.state,
        verdict=row.verdict,
        classifier_policy_version=row.classifier_policy_version,
        classifier_model=row.classifier_model,
        classifier_account_id=row.classifier_account_id,
        reason_code=row.reason_code,
        lease_expires_at=row.lease_expires_at,
        fencing_generation=row.fencing_generation,
        started_at=row.started_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


def _is_idempotent_completion(
    row: CodexTurnRiskDecision,
    *,
    claim_token_hash: str,
    fencing_generation: int,
    verdict: CodexTurnRiskVerdict,
    reason_code: str,
    classifier_account_id: str | None,
) -> bool:
    return (
        row.state == CodexTurnDecisionState.COMPLETE
        and row.claim_token_hash == claim_token_hash
        and row.fencing_generation == fencing_generation
        and row.verdict == verdict
        and row.reason_code == reason_code
        and row.classifier_account_id == classifier_account_id
    )


def _session_decision_priority() -> ColumnElement[int]:
    """Order legacy decision history from safest to least authoritative."""

    return cast(
        ColumnElement[int],
        case(
            (
                and_(
                    CodexTurnRiskDecision.state == CodexTurnDecisionState.COMPLETE,
                    CodexTurnRiskDecision.reason_code == CODEX_SESSION_CYBER_POLICY_REASON,
                ),
                0,
            ),
            (
                and_(
                    CodexTurnRiskDecision.state == CodexTurnDecisionState.COMPLETE,
                    CodexTurnRiskDecision.verdict == CodexTurnRiskVerdict.RISKY,
                ),
                1,
            ),
            (
                and_(
                    CodexTurnRiskDecision.state == CodexTurnDecisionState.COMPLETE,
                    CodexTurnRiskDecision.verdict == CodexTurnRiskVerdict.INDETERMINATE,
                ),
                2,
            ),
            (
                and_(
                    CodexTurnRiskDecision.state == CodexTurnDecisionState.COMPLETE,
                    CodexTurnRiskDecision.verdict == CodexTurnRiskVerdict.ORDINARY,
                ),
                3,
            ),
            (CodexTurnRiskDecision.state == CodexTurnDecisionState.PENDING, 4),
            else_=5,
        ),
    )


def _require_opaque_key(value: str, *, field: str) -> str:
    if not isinstance(value, str) or _OPAQUE_KEY_PATTERN.fullmatch(value) is None:
        raise CodexSessionInputError(f"{field} must be a versioned opaque identity key.")
    if len(value) > 128:
        raise CodexSessionInputError(f"{field} exceeds its storage bound.")
    return value


def _normalize_optional_opaque_key(value: str | None, *, field: str) -> str | None:
    return None if value is None else _require_opaque_key(value, field=field)


def _require_alias_kind(value: str) -> str:
    if not isinstance(value, str) or _ALIAS_KIND_PATTERN.fullmatch(value) is None:
        raise CodexSessionInputError("alias_kind must be a bounded lowercase identifier.")
    return value


def _require_content_fingerprint(value: str) -> str:
    if not isinstance(value, str) or _CONTENT_FINGERPRINT_PATTERN.fullmatch(value) is None:
        raise CodexSessionInputError("content_fingerprint must be a lowercase SHA-256 digest.")
    return value


def _hash_claim_token(value: str) -> str:
    token = _require_text(value, field="claimant_token", max_length=512)
    return sha256(token.encode("utf-8")).hexdigest()


def _require_reason_code(value: str) -> str:
    if not isinstance(value, str) or _REASON_CODE_PATTERN.fullmatch(value) is None:
        raise CodexSessionInputError("reason_code must be a bounded lowercase identifier.")
    return value


def _require_text(value: str, *, field: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise CodexSessionInputError(f"{field} must be a string.")
    normalized = value.strip()
    if not normalized or len(normalized) > max_length or any(ord(character) < 32 for character in normalized):
        raise CodexSessionInputError(f"{field} is empty, unsafe, or exceeds its storage bound.")
    return normalized


def _normalize_optional_text(value: str | None, *, field: str, max_length: int) -> str | None:
    return None if value is None else _require_text(value, field=field, max_length=max_length)


def _normalize_thread_source(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = _require_text(value, field="thread_source", max_length=128).lower()
    return normalized if normalized in _SAFE_THREAD_SOURCES else "unknown"


def _require_id(value: str, *, field: str) -> str:
    if not isinstance(value, str):
        raise CodexSessionInputError(f"{field} must be an opaque UUID.")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise CodexSessionInputError(f"{field} must be an opaque UUID.") from None
    if str(parsed) != value.lower():
        raise CodexSessionInputError(f"{field} must use canonical UUID form.")
    return str(parsed)


def _require_nonnegative_int(value: int, *, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise CodexSessionInputError(f"{field} must be a non-negative integer.")
    return value


def _require_generation(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise CodexSessionInputError("fencing generation must be a positive integer.")
    return value


def _require_lease_ttl(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CodexSessionInputError("lease_ttl_seconds must be numeric.")
    ttl = float(value)
    if ttl <= 0 or ttl > _MAX_LEASE_SECONDS:
        raise CodexSessionInputError("lease_ttl_seconds must be greater than zero and at most one hour.")
    return ttl


def _require_activity_window(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CodexSessionInputError("recent_activity_seconds must be numeric.")
    seconds = float(value)
    if seconds <= 0:
        raise CodexSessionInputError("recent_activity_seconds must be greater than zero.")
    return seconds


def _normalize_time(value: datetime | None) -> datetime:
    return utcnow() if value is None else to_utc_naive(value)


def _coerce_activity_status(value: CodexThreadActivityStatus) -> CodexThreadActivityStatus:
    try:
        return CodexThreadActivityStatus(value)
    except (ValueError, TypeError):
        raise CodexSessionInputError("Unsupported Codex thread activity status.") from None


def _coerce_verdict(value: CodexTurnRiskVerdict) -> CodexTurnRiskVerdict:
    try:
        return CodexTurnRiskVerdict(value)
    except (ValueError, TypeError):
        raise CodexSessionInputError("Unsupported Codex turn risk verdict.") from None


def _coerce_routing_class(value: CodexSessionRoutingClass) -> CodexSessionRoutingClass:
    try:
        return CodexSessionRoutingClass(value)
    except (ValueError, TypeError):
        raise CodexSessionInputError("Unsupported Codex session routing class.") from None


def _coerce_risk_routing_mode(value: CodexRiskRoutingMode) -> CodexRiskRoutingMode:
    try:
        return CodexRiskRoutingMode(value)
    except (ValueError, TypeError):
        raise CodexSessionInputError("Unsupported Codex risk-routing mode.") from None


def _cursor_result(value: object) -> CursorResult[tuple[object, ...]]:
    return cast(CursorResult[tuple[object, ...]], value)
