from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.db.models import CodexSessionRoutingClass
from app.modules.codex_sessions.admin_service import (
    CodexSessionAdminIdentityConflictError,
    CodexSessionAdminInputError,
    CodexSessionAdminService,
    canonical_session_policy_id,
)
from app.modules.codex_sessions.identity import CodexSessionIdentity, CodexTenantKind, CodexTenantScope
from app.modules.codex_sessions.repository import (
    CodexSessionRepairResult,
    CodexSessionRoutingState,
    CodexSessionSnapshot,
)
from app.modules.proxy._service.http_bridge.lifecycle import CodexSessionContinuityRetirement

pytestmark = pytest.mark.unit

_ROOT_SESSION_ID = UUID("22222222-2222-4222-8222-222222222222")
_POLICY_ID = "11111111-1111-4111-8111-111111111111"
_NOW = datetime(2026, 7, 21, 12, 0, 0)


def _session_snapshot(*, root_identity_key: str) -> CodexSessionSnapshot:
    return CodexSessionSnapshot(
        id=_POLICY_ID,
        tenant_scope="codex-tenant:v1:" + "1" * 64,
        root_identity_key=root_identity_key,
        routing_class=CodexSessionRoutingClass.KYC,
        routing_version=4,
        established_account_id="kyc-account",
        established_at=_NOW,
        created_at=_NOW,
        updated_at=_NOW,
        last_seen_at=_NOW,
        ended_at=None,
    )


def _identity() -> CodexSessionIdentity:
    scope = CodexTenantScope(
        kind=CodexTenantKind.ANONYMOUS,
        key="codex-tenant:v1:" + "1" * 64,
    )
    return CodexSessionIdentity(
        tenant_scope=scope,
        root_session_id=_ROOT_SESSION_ID,
        thread_id=_ROOT_SESSION_ID,
        turn_id=_ROOT_SESSION_ID,
    )


@pytest.mark.asyncio
async def test_admin_service_verifies_root_and_repairs_inside_continuity_gate() -> None:
    identity = _identity()
    initial = _session_snapshot(root_identity_key=identity.policy_key)
    repaired = replace(
        initial,
        routing_class=CodexSessionRoutingClass.NON_KYC,
        routing_version=5,
        established_account_id=None,
        established_at=None,
    )
    repository = SimpleNamespace(
        get_routing_state=AsyncMock(return_value=CodexSessionRoutingState(initial, None)),
        repair_false_indeterminate_to_non_kyc=AsyncMock(
            return_value=CodexSessionRepairResult(
                session=repaired,
                repaired_decision_count=2,
                idempotent=False,
            )
        ),
    )
    captured: dict[str, object] = {}

    class ContinuityRetirer:
        async def retire_codex_session_continuity(self, **kwargs: Any):
            captured.update(kwargs)
            policy = await kwargs["apply_policy_repair"]()
            return policy, CodexSessionContinuityRetirement(1, 3)

    service = CodexSessionAdminService(
        cast(Any, repository),
        cast(Any, ContinuityRetirer()),
    )
    result = await service.repair_false_indeterminate_to_non_kyc(
        activity_id=f"session_{_POLICY_ID}",
        root_session_id=_ROOT_SESSION_ID,
    )

    assert result.activity_id == f"session_{_POLICY_ID}"
    assert result.policy.session == repaired
    assert result.continuity == CodexSessionContinuityRetirement(1, 3)
    assert captured["session_policy_id"] == _POLICY_ID
    assert captured["tenant_id"] == initial.tenant_scope
    assert captured["affinity_key"] == identity.affinity_key
    assert captured["raw_root_session_id"] == str(_ROOT_SESSION_ID)
    repository.repair_false_indeterminate_to_non_kyc.assert_awaited_once_with(session_policy_id=_POLICY_ID)


@pytest.mark.asyncio
async def test_admin_service_rejects_root_identity_mismatch_before_continuity_cleanup() -> None:
    repository = SimpleNamespace(
        get_routing_state=AsyncMock(
            return_value=CodexSessionRoutingState(
                _session_snapshot(root_identity_key="codex-policy:v1:" + "f" * 64),
                None,
            )
        ),
        repair_false_indeterminate_to_non_kyc=AsyncMock(),
    )
    continuity_retirer = SimpleNamespace(retire_codex_session_continuity=AsyncMock())
    service = CodexSessionAdminService(
        cast(Any, repository),
        cast(Any, continuity_retirer),
    )

    with pytest.raises(CodexSessionAdminIdentityConflictError):
        await service.repair_false_indeterminate_to_non_kyc(
            activity_id=f"session_{_POLICY_ID}",
            root_session_id=_ROOT_SESSION_ID,
        )

    continuity_retirer.retire_codex_session_continuity.assert_not_awaited()
    repository.repair_false_indeterminate_to_non_kyc.assert_not_awaited()


@pytest.mark.parametrize(
    "activity_id",
    (
        "process_11111111-1111-4111-8111-111111111111",
        "session_not-a-uuid",
        "session_11111111111141118111111111111111",
    ),
)
def test_canonical_session_policy_id_rejects_noncanonical_activity(activity_id: str) -> None:
    with pytest.raises(CodexSessionAdminInputError):
        canonical_session_policy_id(activity_id)
