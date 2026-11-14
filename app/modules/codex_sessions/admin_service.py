from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.modules.codex_sessions.identity import CodexSessionIdentity, CodexTenantKind, CodexTenantScope
from app.modules.codex_sessions.repository import (
    CodexSessionRepairResult,
    CodexSessionRepository,
)
from app.modules.proxy._service.http_bridge.lifecycle import CodexSessionContinuityRetirement


class CodexSessionAdminInputError(ValueError):
    """The selected Process activity is not a canonical session policy."""


class CodexSessionAdminIdentityConflictError(RuntimeError):
    """The supplied raw root identity does not belong to the selected policy."""


class CodexSessionContinuityRetirer(Protocol):
    async def retire_codex_session_continuity(
        self,
        *,
        session_policy_id: str,
        tenant_id: str,
        affinity_key: str,
        raw_root_session_id: str,
        apply_policy_repair: Callable[[], Awaitable[CodexSessionRepairResult]],
    ) -> tuple[CodexSessionRepairResult, CodexSessionContinuityRetirement]: ...


@dataclass(frozen=True, slots=True)
class CodexSessionNonKycRepairResult:
    activity_id: str
    policy: CodexSessionRepairResult
    continuity: CodexSessionContinuityRetirement


class CodexSessionAdminService:
    def __init__(
        self,
        repository: CodexSessionRepository,
        continuity_retirer: CodexSessionContinuityRetirer,
    ) -> None:
        self._repository = repository
        self._continuity_retirer = continuity_retirer

    async def repair_false_indeterminate_to_non_kyc(
        self,
        *,
        activity_id: str,
        root_session_id: UUID,
    ) -> CodexSessionNonKycRepairResult:
        session_policy_id = canonical_session_policy_id(activity_id)
        state = await self._repository.get_routing_state(session_policy_id=session_policy_id)
        identity = CodexSessionIdentity(
            tenant_scope=CodexTenantScope(
                kind=CodexTenantKind.ANONYMOUS,
                key=state.session.tenant_scope,
            ),
            root_session_id=root_session_id,
            thread_id=root_session_id,
            turn_id=root_session_id,
        )
        if identity.policy_key != state.session.root_identity_key:
            raise CodexSessionAdminIdentityConflictError(
                "The supplied root session does not match the selected tenant-scoped policy."
            )

        policy, continuity = await self._continuity_retirer.retire_codex_session_continuity(
            session_policy_id=session_policy_id,
            tenant_id=state.session.tenant_scope,
            affinity_key=identity.affinity_key,
            raw_root_session_id=str(root_session_id),
            apply_policy_repair=lambda: self._repository.repair_false_indeterminate_to_non_kyc(
                session_policy_id=session_policy_id,
            ),
        )
        return CodexSessionNonKycRepairResult(
            activity_id=activity_id,
            policy=policy,
            continuity=continuity,
        )


def canonical_session_policy_id(activity_id: str) -> str:
    prefix = "session_"
    if not isinstance(activity_id, str) or not activity_id.startswith(prefix):
        raise CodexSessionAdminInputError("Only canonical Codex session activities can be repaired.")
    raw_policy_id = activity_id.removeprefix(prefix)
    try:
        policy_id = UUID(raw_policy_id)
    except (ValueError, TypeError) as exc:
        raise CodexSessionAdminInputError("The activity does not contain a canonical session policy ID.") from exc
    if str(policy_id) != raw_policy_id.lower():
        raise CodexSessionAdminInputError("The activity contains a non-canonical session policy ID.")
    return str(policy_id)
