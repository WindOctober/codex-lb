from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Protocol
from uuid import uuid4

import anyio

from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import Settings
from app.core.crypto import TokenEncryptor
from app.core.errors import openai_error
from app.core.openai.model_registry import get_model_registry
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_list, is_json_mapping
from app.db.models import (
    ACCOUNT_PROVIDER_API_KEY,
    Account,
    AccountStatus,
    CodexRiskRoutingMode,
    CodexSessionRoutingClass,
    CodexThreadActivityStatus,
    CodexTurnDecisionState,
    CodexTurnRiskVerdict,
)
from app.modules.api_keys.service import ApiKeyData
from app.modules.codex_sessions.classifier import (
    CLASSIFIER_POLICY_VERSION,
    ClassifierResult,
    build_classifier_request,
    collect_classifier_stream,
    indeterminate_result,
)
from app.modules.codex_sessions.identity import (
    CodexIdentityAliasKind,
    CodexIdentityError,
    CodexSessionIdentity,
    fingerprint_latest_user_turn,
    render_latest_user_turn,
    resolve_codex_native_identity_alias,
    resolve_codex_session_identity,
    resolve_codex_websocket_turn_identity,
    resolve_tenant_scope,
)
from app.modules.codex_sessions.repository import (
    CodexActivityFenceError,
    CodexSessionAliasInput,
    CodexSessionNotFoundError,
    CodexSessionRepository,
    CodexSessionRepositoryError,
    CodexSessionRoutingConflictError,
    CodexSessionSnapshot,
    CodexTurnClaimLostError,
    CodexTurnDecisionNotFoundError,
)
from app.modules.proxy._service.support import (
    _await_shielded_cleanup,
    _schedule_tracked_background_task,
)
from app.modules.proxy._service.upstream_account import (
    _account_upstream_base_url,
    _account_upstream_wire_api,
    _freeze_account_snapshot,
    _upstream_account_header_value,
    effective_scoped_account_ids,
)
from app.modules.proxy.account_concurrency import AccountModelConcurrencyLease
from app.modules.proxy.load_balancer import AccountSelection, KycRequirement, LoadBalancer
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.proxy.work_admission import WorkAdmissionController

logger = logging.getLogger("app.modules.proxy.service")

_CLASSIFIER_HEADERS = {
    "user-agent": "codex-lb/session-risk-classifier",
    "x-openai-client-user-agent": "codex-lb/session-risk-classifier",
}
_CLASSIFIER_STREAM_CLOSE_TIMEOUT_SECONDS = 1.0
_CONTINUATION_DECISION_WAIT_MAX_SECONDS = 5.0
_REACTIVE_NON_KYC_POLICY_VERSION = "codex-session-reactive-non-kyc-v1"
_KYC_ROUTING_DISABLED_POLICY_VERSION = "codex-session-kyc-routing-disabled-v1"
_LOCAL_DECISION_MODEL = "local-policy"
_REACTIVE_NON_KYC_REASON = "reactive_non_kyc_default"
_KYC_ROUTING_DISABLED_REASON = "kyc_routing_disabled"
_NO_NON_KYC_POLICY_VERSION = "codex-session-no-non-kyc-v1"
_NO_NON_KYC_REASON = "no_structural_non_kyc_account"


@dataclass(frozen=True, slots=True)
class _CodexSessionRoute:
    identity: CodexSessionIdentity
    session_policy_id: str
    tenant_id: str
    routing_class: CodexSessionRoutingClass
    routing_version: int
    turn_risk_verdict: CodexTurnRiskVerdict | None
    thread_activity_id: str
    thread_activity_generation: int
    codex_risk_routing_mode: CodexRiskRoutingMode = CodexRiskRoutingMode.CLASSIFY_ONCE


@dataclass(frozen=True, slots=True)
class _CodexEstablishedSessionRoute:
    session_policy_id: str
    tenant_id: str
    routing_class: CodexSessionRoutingClass
    routing_version: int
    turn_risk_verdict: CodexTurnRiskVerdict
    established_account_id: str | None


@dataclass(frozen=True, slots=True)
class _CodexSelectionConstraint:
    kyc_requirement: KycRequirement
    prefer_non_kyc: bool
    routing_version: int
    routing_class: CodexSessionRoutingClass
    establishment_routing_class: CodexSessionRoutingClass | None
    allow_account_class_reallocation: bool = False


class _CodexSessionRoutingService(Protocol):
    _encryptor: TokenEncryptor
    _load_balancer: LoadBalancer
    _proxy_cleanup_tasks: set[asyncio.Task[None]]
    _repo_factory: ProxyRepoFactory

    @staticmethod
    def _proxy_runtime_settings() -> Settings: ...

    def _get_work_admission(self) -> WorkAdmissionController: ...

    def _try_acquire_account_model_concurrency(
        self,
        *,
        account: Account,
        model: str | None,
        request_id: str,
        transport: str,
    ) -> AccountModelConcurrencyLease | None: ...

    async def _select_account_with_budget_compatible(
        self,
        deadline: float,
        **kwargs: object,
    ) -> AccountSelection: ...

    async def _ensure_fresh_with_budget(
        self,
        account: Account,
        *,
        force: bool = False,
        timeout_seconds: float | None = None,
    ) -> Account: ...

    async def _load_current_codex_session_account(self, account_id: str) -> Account: ...

    def _core_stream_responses_compatible(
        self,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        access_token: str,
        account_id: str | None,
        *,
        base_url: str | None,
        wire_api: str,
        raise_for_status: bool,
        upstream_stream_transport_override: str | None = None,
    ) -> AsyncIterator[str]: ...

    async def _write_request_log(
        self,
        *,
        account_id: str | None,
        api_key: ApiKeyData | None,
        request_id: str,
        model: str | None,
        latency_ms: int,
        status: str,
        latency_first_token_ms: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        reasoning_effort: str | None = None,
        transport: str | None = None,
        service_tier: str | None = None,
        requested_service_tier: str | None = None,
        actual_service_tier: str | None = None,
        session_id: str | None = None,
    ) -> None: ...

    async def _resolve_codex_turn_decision(
        self,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        rendered_turn: str,
        request_deadline_at: float,
    ) -> CodexTurnRiskVerdict: ...

    async def _resolve_reactive_non_kyc_decision(
        self,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        request_deadline_at: float,
    ) -> CodexTurnRiskVerdict: ...

    async def _resolve_local_codex_turn_decision(
        self,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        request_deadline_at: float,
        classifier_policy_version: str,
        verdict: CodexTurnRiskVerdict,
        reason_code: str,
    ) -> CodexTurnRiskVerdict: ...

    async def _should_skip_classifier_without_non_kyc_account(
        self,
        *,
        api_key: ApiKeyData | None,
        model: str,
        required_upstream_wire_api: str | None,
    ) -> bool: ...

    async def _classify_codex_user_turn(
        self,
        rendered_turn: str,
        *,
        session_policy_id: str,
        request_deadline_at: float,
    ) -> tuple[ClassifierResult, str | None]: ...

    async def _resolve_non_user_codex_turn_decision(
        self,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        request_deadline_at: float,
        inherit_completed_decision: bool,
    ) -> CodexTurnRiskVerdict: ...

    async def _resolve_completed_codex_turn_decision(
        self,
        *,
        session: CodexSessionSnapshot,
        request_deadline_at: float,
    ) -> CodexTurnRiskVerdict: ...

    async def _persist_codex_cyber_policy_escalation(
        self,
        *,
        session_policy_id: str | None,
        error_code: str | None,
    ) -> None: ...

    async def _classify_codex_user_turn_once(
        self,
        account: Account,
        payload: ResponsesRequest,
        *,
        session_policy_id: str,
        deadline: float,
    ) -> ClassifierResult: ...

    async def _codex_selection_constraint(
        self,
        *,
        session_policy_id: str,
        turn_risk_verdict: CodexTurnRiskVerdict | str | None,
    ) -> _CodexSelectionConstraint: ...


class _CodexSessionRoutingMixin:
    async def _begin_codex_session_inference(
        self: _CodexSessionRoutingService,
        route: _CodexSessionRoute | None,
    ) -> _CodexSessionRoute | None:
        """Publish user-upstream activity after classification, never for the classifier itself."""

        if route is None:
            return None
        try:
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                thread = await repository.observe_thread(
                    session_policy_id=route.session_policy_id,
                    thread_identity_key=route.identity.thread_alias_key,
                    status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
                    active_turn_identity_key=route.identity.turn_alias_key,
                    parent_thread_identity_key=route.identity.parent_thread_alias_key,
                    thread_source=route.identity.thread_source,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Failed to publish Codex inference activity", exc_info=True)
            return route
        return replace(
            route,
            thread_activity_id=thread.id,
            thread_activity_generation=thread.activity_generation,
        )

    async def _complete_codex_session_inference(
        self: _CodexSessionRoutingService,
        *,
        thread_activity_id: str | None,
        turn_identity_key: str | None,
        activity_generation: int | None,
    ) -> None:
        """Best-effort fenced terminal signal shared by success, failure, and cancellation."""

        if (
            thread_activity_id is None
            or turn_identity_key is None
            or activity_generation is None
            or activity_generation < 1
        ):
            return

        async def persist_completion() -> None:
            try:
                async with self._repo_factory() as repos:
                    repository = _require_codex_session_repository(repos.codex_sessions)
                    await repository.complete_thread_activity(
                        thread_activity_id=thread_activity_id,
                        turn_identity_key=turn_identity_key,
                        expected_generation=activity_generation,
                    )
            except CodexActivityFenceError:
                logger.debug(
                    "Ignored stale Codex inference completion thread_activity_id=%s generation=%s",
                    thread_activity_id,
                    activity_generation,
                )
            except Exception:
                logger.warning(
                    "Failed to publish Codex inference completion thread_activity_id=%s generation=%s",
                    thread_activity_id,
                    activity_generation,
                    exc_info=True,
                )

        await _await_shielded_cleanup(
            persist_completion(),
            label=(
                f"Codex inference completion thread_activity_id={thread_activity_id} generation={activity_generation}"
            ),
        )

    async def _persist_codex_cyber_policy_escalation(
        self: _CodexSessionRoutingService,
        *,
        session_policy_id: str | None,
        error_code: str | None,
    ) -> None:
        """Persist only the stable structured cyber safeguard signal."""

        if (
            session_policy_id is None
            or error_code != "cyber_policy"
            or not self._proxy_runtime_settings().codex_session_kyc_routing_enabled
        ):
            return
        try:
            with anyio.CancelScope(shield=True):
                async with self._repo_factory() as repos:
                    repository = _require_codex_session_repository(repos.codex_sessions)
                    await repository.escalate_session_risk_for_cyber_policy(
                        session_policy_id=session_policy_id,
                    )
        except Exception:
            logger.exception(
                "Failed to persist Codex cyber-policy escalation session_policy_id=%s",
                session_policy_id,
            )

    async def _load_current_codex_session_account(
        self: _CodexSessionRoutingService,
        account_id: str,
    ) -> Account:
        """Reload routing-sensitive account state before resident reuse."""

        try:
            async with self._repo_factory() as repos:
                account = await repos.accounts.get_by_id(account_id)
                if account is not None:
                    account = _freeze_account_snapshot(account)
        except ProxyResponseError:
            raise
        except Exception as exc:
            logger.exception("Codex resident account policy refresh failed")
            raise _session_policy_unavailable_error() from exc
        if account is None:
            raise ProxyResponseError(
                503,
                openai_error(
                    "codex_session_account_unavailable",
                    "The Codex session continuity account is no longer available.",
                    error_type="server_error",
                ),
            )
        return account

    async def _resolve_codex_session_route(
        self: _CodexSessionRoutingService,
        payload: ResponsesRequest | ResponsesCompactRequest,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        api_key: ApiKeyData | None,
        request_deadline_at: float,
        classify_new_user_turn: bool,
        client_metadata: Mapping[str, JsonValue] | None = None,
        websocket_turn_identity: bool = False,
    ) -> _CodexSessionRoute | None:
        settings = self._proxy_runtime_settings()
        if not bool(getattr(settings, "codex_session_risk_routing_enabled", False)) or not codex_session_affinity:
            return None

        try:
            tenant_scope = resolve_tenant_scope(
                api_key_id=api_key.id if api_key is not None else None,
                anonymous_scope=(None if api_key is not None else settings.codex_session_anonymous_tenant_scope),
            )
            resolved_client_metadata = client_metadata or _payload_client_metadata(payload)
            if websocket_turn_identity:
                identity = resolve_codex_websocket_turn_identity(
                    headers,
                    tenant_scope=tenant_scope,
                    client_metadata=resolved_client_metadata,
                )
            else:
                identity = resolve_codex_session_identity(
                    headers,
                    tenant_scope=tenant_scope,
                    client_metadata=resolved_client_metadata,
                )
            aliases = tuple(CodexSessionAliasInput(kind=alias.kind.value, key=alias.key) for alias in identity.aliases)
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                session = await repository.observe_session(
                    tenant_scope=identity.tenant_scope.key,
                    root_identity_key=identity.policy_key,
                    aliases=aliases,
                    codex_risk_routing_mode=(
                        api_key.codex_risk_routing_mode if api_key is not None else CodexRiskRoutingMode.CLASSIFY_ONCE
                    ),
                )
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                thread = await repository.observe_thread(
                    session_policy_id=session.id,
                    thread_identity_key=identity.thread_alias_key,
                    status=CodexThreadActivityStatus.RECENTLY_SEEN,
                    parent_thread_identity_key=identity.parent_thread_alias_key,
                    thread_source=identity.thread_source,
                )

            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                existing_decision = await repository.get_session_risk_decision(
                    session_policy_id=session.id,
                )

            verdict: CodexTurnRiskVerdict | None = None
            if not settings.codex_session_kyc_routing_enabled:
                if existing_decision is not None and existing_decision.state == CodexTurnDecisionState.COMPLETE:
                    if existing_decision.verdict is None:
                        raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                    verdict = existing_decision.verdict
                elif classify_new_user_turn:
                    fingerprint = fingerprint_latest_user_turn(payload.input)
                    if fingerprint is None:
                        fingerprint = sha256(
                            f"codex-kyc-routing-disabled:v1\0{identity.turn_alias_key}".encode("utf-8")
                        ).hexdigest()
                    verdict = await self._resolve_local_codex_turn_decision(
                        session=session,
                        thread_activity_id=thread.id,
                        turn_identity_key=identity.turn_alias_key,
                        content_fingerprint=fingerprint,
                        request_deadline_at=request_deadline_at,
                        classifier_policy_version=_KYC_ROUTING_DISABLED_POLICY_VERSION,
                        verdict=CodexTurnRiskVerdict.ORDINARY,
                        reason_code=_KYC_ROUTING_DISABLED_REASON,
                    )
                else:
                    verdict = CodexTurnRiskVerdict.ORDINARY
            elif existing_decision is not None and existing_decision.state == CodexTurnDecisionState.COMPLETE:
                if existing_decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                verdict = existing_decision.verdict
            elif classify_new_user_turn and session.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC:
                fingerprint = fingerprint_latest_user_turn(payload.input)
                if fingerprint is None:
                    fingerprint = sha256(
                        f"codex-reactive-non-kyc:v1\0{identity.turn_alias_key}".encode("utf-8")
                    ).hexdigest()
                verdict = await self._resolve_reactive_non_kyc_decision(
                    session=session,
                    thread_activity_id=thread.id,
                    turn_identity_key=identity.turn_alias_key,
                    content_fingerprint=fingerprint,
                    request_deadline_at=request_deadline_at,
                )
            elif classify_new_user_turn:
                rendered_turn = render_latest_user_turn(payload.input)
                fingerprint = fingerprint_latest_user_turn(payload.input)
                if rendered_turn is not None and fingerprint is not None:
                    skip_classifier = bool(rendered_turn) and (
                        await self._should_skip_classifier_without_non_kyc_account(
                            api_key=api_key,
                            model=payload.model,
                            required_upstream_wire_api=("responses" if payload.uses_prompt_cache_controls() else None),
                        )
                    )
                    if skip_classifier:
                        verdict = await self._resolve_local_codex_turn_decision(
                            session=session,
                            thread_activity_id=thread.id,
                            turn_identity_key=identity.turn_alias_key,
                            content_fingerprint=fingerprint,
                            request_deadline_at=request_deadline_at,
                            classifier_policy_version=_NO_NON_KYC_POLICY_VERSION,
                            verdict=CodexTurnRiskVerdict.INDETERMINATE,
                            reason_code=_NO_NON_KYC_REASON,
                        )
                    else:
                        verdict = await self._resolve_codex_turn_decision(
                            session=session,
                            thread_activity_id=thread.id,
                            turn_identity_key=identity.turn_alias_key,
                            content_fingerprint=fingerprint,
                            rendered_turn=rendered_turn,
                            request_deadline_at=request_deadline_at,
                        )
                else:
                    verdict = await self._resolve_non_user_codex_turn_decision(
                        session=session,
                        thread_activity_id=thread.id,
                        turn_identity_key=identity.turn_alias_key,
                        request_deadline_at=request_deadline_at,
                        inherit_completed_decision=(
                            _is_supported_codex_turn_continuation(payload.input)
                            and _has_codex_continuity_evidence(payload, headers)
                        ),
                    )
            else:
                if session.routing_class == CodexSessionRoutingClass.UNESTABLISHED:
                    raise CodexSessionRepositoryError(
                        "An established Codex session policy is required for this continuation."
                    )
                verdict = await self._resolve_completed_codex_turn_decision(
                    session=session,
                    request_deadline_at=request_deadline_at,
                )

            constraint = await self._codex_selection_constraint(
                session_policy_id=session.id,
                turn_risk_verdict=verdict,
            )

            return _CodexSessionRoute(
                identity=identity,
                session_policy_id=session.id,
                tenant_id=identity.tenant_scope.key,
                routing_class=constraint.routing_class,
                routing_version=constraint.routing_version,
                turn_risk_verdict=verdict,
                thread_activity_id=thread.id,
                thread_activity_generation=thread.activity_generation,
                codex_risk_routing_mode=session.codex_risk_routing_mode,
            )
        except ProxyResponseError:
            raise
        except (CodexIdentityError, CodexSessionRepositoryError) as exc:
            raise _session_proxy_error(exc) from exc
        except Exception as exc:
            logger.exception("Codex session policy resolution failed")
            raise _session_policy_unavailable_error() from exc

    async def _resolve_established_codex_session_route(
        self: _CodexSessionRoutingService,
        native_root_session_id: str,
        *,
        api_key: ApiKeyData | None,
        request_deadline_at: float,
    ) -> _CodexEstablishedSessionRoute | None:
        """Resolve a headerless native subrequest through an existing root alias."""

        settings = self._proxy_runtime_settings()
        if not bool(getattr(settings, "codex_session_risk_routing_enabled", False)):
            return None

        try:
            tenant_scope = resolve_tenant_scope(
                api_key_id=api_key.id if api_key is not None else None,
                anonymous_scope=(None if api_key is not None else settings.codex_session_anonymous_tenant_scope),
            )
            alias = resolve_codex_native_identity_alias(
                native_root_session_id,
                tenant_scope=tenant_scope,
                kind=CodexIdentityAliasKind.ROOT_SESSION,
            )
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                session = await repository.resolve_session_alias(
                    tenant_scope=tenant_scope.key,
                    alias_kind=alias.kind.value,
                    alias_key=alias.key,
                )
            if session is None:
                raise CodexSessionNotFoundError("The alpha-search root session is not established for this tenant.")
            if session.tenant_scope != tenant_scope.key:
                raise CodexSessionNotFoundError("The alpha-search root session is not established for this tenant.")
            if session.routing_class == CodexSessionRoutingClass.UNESTABLISHED:
                raise CodexSessionRepositoryError("An established Codex session policy is required for alpha search.")

            if settings.codex_session_kyc_routing_enabled:
                verdict = await self._resolve_completed_codex_turn_decision(
                    session=session,
                    request_deadline_at=request_deadline_at,
                )
            else:
                verdict = CodexTurnRiskVerdict.ORDINARY
            constraint = await self._codex_selection_constraint(
                session_policy_id=session.id,
                turn_risk_verdict=verdict,
            )
            return _CodexEstablishedSessionRoute(
                session_policy_id=session.id,
                tenant_id=tenant_scope.key,
                routing_class=constraint.routing_class,
                routing_version=constraint.routing_version,
                turn_risk_verdict=verdict,
                established_account_id=session.established_account_id,
            )
        except ProxyResponseError:
            raise
        except (CodexIdentityError, CodexSessionRepositoryError) as exc:
            raise _session_proxy_error(exc) from exc
        except Exception as exc:
            logger.exception("Established Codex session policy resolution failed")
            raise _session_policy_unavailable_error() from exc

    async def _resolve_codex_turn_decision(
        self: _CodexSessionRoutingService,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        rendered_turn: str,
        request_deadline_at: float,
    ) -> CodexTurnRiskVerdict:
        settings = self._proxy_runtime_settings()
        claimant_token = secrets.token_urlsafe(32)
        while True:
            if request_deadline_at <= time.monotonic():
                raise _session_policy_unavailable_error(
                    "Codex turn classification did not complete within the request budget."
                )
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                claim = await repository.claim_turn_decision(
                    session_policy_id=session.id,
                    thread_activity_id=thread_activity_id,
                    turn_identity_key=turn_identity_key,
                    content_fingerprint=content_fingerprint,
                    claimant_token=claimant_token,
                    lease_ttl_seconds=settings.codex_session_risk_classifier_lease_seconds,
                    classifier_policy_version=CLASSIFIER_POLICY_VERSION,
                    classifier_model=settings.codex_session_risk_classifier_model,
                )
            if claim.decision.state == CodexTurnDecisionState.COMPLETE:
                if claim.decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex turn decision has no terminal verdict.")
                return claim.decision.verdict
            if claim.owns_claim:
                try:
                    result, classifier_account_id = await self._classify_codex_user_turn(
                        rendered_turn,
                        session_policy_id=session.id,
                        request_deadline_at=request_deadline_at,
                    )
                except asyncio.CancelledError:
                    # The user request is gone, but leaving an authoritative
                    # claim pending would stall a retry until lease expiry.
                    # Fence and persist the conservative terminal result while
                    # preserving cancellation for the transport cleanup path.
                    with anyio.CancelScope(shield=True):
                        try:
                            async with self._repo_factory() as repos:
                                repository = _require_codex_session_repository(repos.codex_sessions)
                                await repository.complete_turn_decision(
                                    decision_id=claim.decision.id,
                                    claimant_token=claimant_token,
                                    fencing_generation=claim.decision.fencing_generation,
                                    verdict=CodexTurnRiskVerdict.INDETERMINATE,
                                    reason_code="classifier_cancelled",
                                    classifier_account_id=None,
                                )
                        except CodexTurnClaimLostError:
                            pass
                        except Exception:
                            logger.exception("Failed to persist cancelled Codex classifier decision")
                    raise
                try:
                    async with self._repo_factory() as repos:
                        repository = _require_codex_session_repository(repos.codex_sessions)
                        decision = await repository.complete_turn_decision(
                            decision_id=claim.decision.id,
                            claimant_token=claimant_token,
                            fencing_generation=claim.decision.fencing_generation,
                            verdict=CodexTurnRiskVerdict(result.verdict.value),
                            reason_code=result.reason_code,
                            classifier_account_id=classifier_account_id,
                        )
                except CodexTurnClaimLostError:
                    # Another fenced owner won while this classifier was in
                    # flight. Re-read the durable winner instead of surfacing a
                    # transient policy failure or trusting this stale result.
                    continue
                if decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex turn decision has no terminal verdict.")
                return decision.verdict

            await asyncio.sleep(
                min(
                    settings.codex_session_risk_classifier_poll_seconds,
                    max(0.0, request_deadline_at - time.monotonic()),
                )
            )

    async def _resolve_reactive_non_kyc_decision(
        self: _CodexSessionRoutingService,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        request_deadline_at: float,
    ) -> CodexTurnRiskVerdict:
        """Complete the session's authoritative decision locally without model traffic."""

        return await self._resolve_local_codex_turn_decision(
            session=session,
            thread_activity_id=thread_activity_id,
            turn_identity_key=turn_identity_key,
            content_fingerprint=content_fingerprint,
            request_deadline_at=request_deadline_at,
            classifier_policy_version=_REACTIVE_NON_KYC_POLICY_VERSION,
            verdict=CodexTurnRiskVerdict.ORDINARY,
            reason_code=_REACTIVE_NON_KYC_REASON,
        )

    async def _resolve_local_codex_turn_decision(
        self: _CodexSessionRoutingService,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        content_fingerprint: str,
        request_deadline_at: float,
        classifier_policy_version: str,
        verdict: CodexTurnRiskVerdict,
        reason_code: str,
    ) -> CodexTurnRiskVerdict:
        """Complete a durable local session decision through the standard singleflight."""

        settings = self._proxy_runtime_settings()
        claimant_token = secrets.token_urlsafe(32)
        while True:
            if request_deadline_at <= time.monotonic():
                raise _session_policy_unavailable_error(
                    "Codex local routing decision did not complete within the request budget."
                )
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                claim = await repository.claim_turn_decision(
                    session_policy_id=session.id,
                    thread_activity_id=thread_activity_id,
                    turn_identity_key=turn_identity_key,
                    content_fingerprint=content_fingerprint,
                    claimant_token=claimant_token,
                    lease_ttl_seconds=settings.codex_session_risk_classifier_lease_seconds,
                    classifier_policy_version=classifier_policy_version,
                    classifier_model=_LOCAL_DECISION_MODEL,
                )
            if claim.decision.state == CodexTurnDecisionState.COMPLETE:
                if claim.decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                return claim.decision.verdict
            if claim.owns_claim:
                try:
                    async with self._repo_factory() as repos:
                        repository = _require_codex_session_repository(repos.codex_sessions)
                        decision = await repository.complete_turn_decision(
                            decision_id=claim.decision.id,
                            claimant_token=claimant_token,
                            fencing_generation=claim.decision.fencing_generation,
                            verdict=verdict,
                            reason_code=reason_code,
                            classifier_account_id=None,
                        )
                except CodexTurnClaimLostError:
                    continue
                if decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                return decision.verdict
            await asyncio.sleep(
                min(
                    settings.codex_session_risk_classifier_poll_seconds,
                    max(0.0, request_deadline_at - time.monotonic()),
                )
            )

    async def _should_skip_classifier_without_non_kyc_account(
        self: _CodexSessionRoutingService,
        *,
        api_key: ApiKeyData | None,
        model: str,
        required_upstream_wire_api: str | None,
    ) -> bool:
        scoped_account_ids = effective_scoped_account_ids(api_key)
        allowed_groups = set(api_key.allowed_groups) if api_key is not None and api_key.allowed_groups else None
        try:
            return not await self._load_balancer.has_structurally_eligible_non_kyc_account(
                model=model,
                account_ids=scoped_account_ids,
                allowed_groups=allowed_groups,
                required_upstream_wire_api=required_upstream_wire_api,
            )
        except Exception:
            logger.exception("Structural non-KYC account eligibility lookup failed; retaining classifier path")
            return False

    async def _resolve_non_user_codex_turn_decision(
        self: _CodexSessionRoutingService,
        *,
        session: CodexSessionSnapshot,
        thread_activity_id: str,
        turn_identity_key: str,
        request_deadline_at: float,
        inherit_completed_decision: bool,
    ) -> CodexTurnRiskVerdict:
        settings = self._proxy_runtime_settings()
        claimant_token = secrets.token_urlsafe(32)
        sentinel_fingerprint = sha256(f"codex-non-user-turn:v1\0{turn_identity_key}".encode("utf-8")).hexdigest()
        while True:
            if request_deadline_at <= time.monotonic():
                raise _session_policy_unavailable_error(
                    "Codex turn classification did not complete within the request budget."
                )
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                existing = await repository.get_session_risk_decision(
                    session_policy_id=session.id,
                )
            if existing is not None:
                if existing.state == CodexTurnDecisionState.COMPLETE:
                    if existing.verdict is None:
                        raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                    return existing.verdict
                if inherit_completed_decision:
                    await asyncio.sleep(
                        min(
                            settings.codex_session_risk_classifier_poll_seconds,
                            max(0.0, request_deadline_at - time.monotonic()),
                        )
                    )
                    continue
            elif inherit_completed_decision:
                raise CodexTurnDecisionNotFoundError(
                    "The authoritative Codex session decision is required for this continuation."
                )

            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                claim = await repository.claim_turn_decision(
                    session_policy_id=session.id,
                    thread_activity_id=thread_activity_id,
                    turn_identity_key=turn_identity_key,
                    content_fingerprint=sentinel_fingerprint,
                    claimant_token=claimant_token,
                    lease_ttl_seconds=settings.codex_session_risk_classifier_lease_seconds,
                    classifier_policy_version=CLASSIFIER_POLICY_VERSION,
                    classifier_model=settings.codex_session_risk_classifier_model,
                )
            if claim.decision.state == CodexTurnDecisionState.COMPLETE:
                if claim.decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                return claim.decision.verdict
            if not claim.owns_claim:
                await asyncio.sleep(
                    min(
                        settings.codex_session_risk_classifier_poll_seconds,
                        max(0.0, request_deadline_at - time.monotonic()),
                    )
                )
                continue
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                decision = await repository.complete_turn_decision(
                    decision_id=claim.decision.id,
                    claimant_token=claimant_token,
                    fencing_generation=claim.decision.fencing_generation,
                    verdict=CodexTurnRiskVerdict.INDETERMINATE,
                    reason_code="unsupported_user_content",
                    classifier_account_id=None,
                )
            if decision.verdict is None:
                raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
            return decision.verdict

    async def _resolve_completed_codex_turn_decision(
        self: _CodexSessionRoutingService,
        *,
        session: CodexSessionSnapshot,
        request_deadline_at: float,
    ) -> CodexTurnRiskVerdict:
        """Load the durable root-session verdict without creating a new claim."""

        settings = self._proxy_runtime_settings()
        continuation_wait_deadline = min(
            request_deadline_at,
            time.monotonic() + _CONTINUATION_DECISION_WAIT_MAX_SECONDS,
        )
        while True:
            if continuation_wait_deadline <= time.monotonic():
                raise CodexSessionRepositoryError(
                    "The parent Codex turn decision did not complete within the continuation wait budget."
                )
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                decision = await repository.get_session_risk_decision(
                    session_policy_id=session.id,
                )
            if decision is None:
                raise CodexTurnDecisionNotFoundError(
                    "The authoritative Codex session decision is required for this continuation."
                )
            if decision.state == CodexTurnDecisionState.COMPLETE:
                if decision.verdict is None:
                    raise CodexSessionRepositoryError("A completed Codex session decision has no terminal verdict.")
                return decision.verdict
            await asyncio.sleep(
                min(
                    settings.codex_session_risk_classifier_poll_seconds,
                    max(0.0, continuation_wait_deadline - time.monotonic()),
                )
            )

    async def _classify_codex_user_turn(
        self: _CodexSessionRoutingService,
        rendered_turn: str,
        *,
        session_policy_id: str,
        request_deadline_at: float,
    ) -> tuple[ClassifierResult, str | None]:
        settings = self._proxy_runtime_settings()
        if not settings.codex_session_risk_classifier_enabled:
            return indeterminate_result("classifier_disabled"), None
        classifier_payload = build_classifier_request(
            rendered_turn,
            model=settings.codex_session_risk_classifier_model,
            max_input_chars=settings.codex_session_risk_classifier_max_input_chars,
        )
        if classifier_payload is None:
            return indeterminate_result("classifier_input_unsupported"), None

        classifier_deadline = min(
            request_deadline_at,
            time.monotonic() + settings.codex_session_risk_classifier_timeout_seconds,
        )
        excluded_account_ids: set[str] = set()
        last_result = indeterminate_result("classifier_unavailable")
        last_account_id: str | None = None
        for _attempt in range(settings.codex_session_risk_classifier_max_attempts):
            remaining = classifier_deadline - time.monotonic()
            if remaining <= 0:
                return indeterminate_result("classifier_timeout"), last_account_id
            try:
                selection = await self._select_account_with_budget_compatible(
                    classifier_deadline,
                    request_id=f"session_classifier_select_{uuid4().hex}",
                    kind="session_classifier",
                    request_stage="classifier",
                    model=settings.codex_session_risk_classifier_model,
                    exclude_account_ids=excluded_account_ids,
                    kyc_requirement="required",
                    prefer_non_kyc=False,
                )
            except (ProxyResponseError, TimeoutError):
                return indeterminate_result("classifier_account_unavailable"), last_account_id
            account = selection.account
            if account is None:
                return indeterminate_result("classifier_account_unavailable"), last_account_id
            selected_account_id = account.id
            last_account_id = selected_account_id
            excluded_account_ids.add(selected_account_id)
            result = await self._classify_codex_user_turn_once(
                account,
                classifier_payload,
                session_policy_id=session_policy_id,
                deadline=classifier_deadline,
            )
            last_result = result
            if result.authoritative:
                return result, selected_account_id
        return last_result, last_account_id

    async def _classify_codex_user_turn_once(
        self: _CodexSessionRoutingService,
        account: Account,
        payload: ResponsesRequest,
        *,
        session_policy_id: str,
        deadline: float,
    ) -> ClassifierResult:
        started_at = time.monotonic()
        request_id = f"session_classifier_{uuid4().hex}"
        account_id = account.id
        result = indeterminate_result("classifier_failed")
        stream: AsyncIterator[str] | None = None
        work_admission_lease = None
        account_model_lease = self._try_acquire_account_model_concurrency(
            account=account,
            model=payload.model,
            request_id=request_id,
            transport="session_classifier",
        )
        upstream_started = False
        try:
            if account_model_lease is None:
                result = indeterminate_result("classifier_capacity_unavailable")
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result = indeterminate_result("classifier_timeout")
                return result
            async with asyncio.timeout(remaining):
                account = await self._ensure_fresh_with_budget(
                    account,
                    timeout_seconds=max(0.001, deadline - time.monotonic()),
                )
                work_admission_lease = await self._get_work_admission().acquire_response_create()
                account = await self._load_current_codex_session_account(account.id)
                if not _classifier_account_is_currently_eligible(account, payload.model):
                    result = indeterminate_result("classifier_account_ineligible")
                    return result
                access_token = self._encryptor.decrypt(account.access_token_encrypted)
                stream = self._core_stream_responses_compatible(
                    payload,
                    _CLASSIFIER_HEADERS,
                    access_token,
                    _upstream_account_header_value(account),
                    base_url=_account_upstream_base_url(account),
                    wire_api=_account_upstream_wire_api(account),
                    raise_for_status=True,
                    upstream_stream_transport_override="http",
                )
                upstream_started = True
                result = await collect_classifier_stream(stream)
                return result
        except TimeoutError:
            result = indeterminate_result("classifier_timeout")
            return result
        except asyncio.CancelledError:
            raise
        except Exception:
            result = indeterminate_result("classifier_upstream_failed")
            return result
        finally:
            try:
                if stream is not None:
                    await _await_shielded_cleanup(
                        _close_classifier_stream(stream),
                        label=f"session classifier stream close request_id={request_id}",
                    )
            finally:
                if work_admission_lease is not None:
                    work_admission_lease.release()
                if account_model_lease is not None:
                    account_model_lease.release()
            if upstream_started:
                health_operation = (
                    self._load_balancer.record_success(account)
                    if result.authoritative
                    else self._load_balancer.record_error(account)
                )
                _schedule_tracked_background_task(
                    self._proxy_cleanup_tasks,
                    health_operation,
                    name=f"session-classifier-health-{request_id}",
                    label=f"session classifier health bookkeeping request_id={request_id}",
                )
            usage = result.usage
            _schedule_tracked_background_task(
                self._proxy_cleanup_tasks,
                self._write_request_log(
                    account_id=account_id,
                    api_key=None,
                    request_id=request_id,
                    model=payload.model,
                    latency_ms=int((time.monotonic() - started_at) * 1000),
                    status="success" if result.authoritative else "error",
                    error_code=None if result.authoritative else result.reason_code,
                    error_message=(None if result.authoritative else "Internal session classifier failed closed."),
                    input_tokens=usage.input_tokens if usage is not None else None,
                    output_tokens=usage.output_tokens if usage is not None else None,
                    cached_input_tokens=usage.cached_input_tokens if usage is not None else None,
                    cache_write_tokens=usage.cache_write_tokens if usage is not None else None,
                    reasoning_effort="low",
                    transport="session_classifier",
                    service_tier="default",
                    requested_service_tier="default",
                    session_id=session_policy_id,
                ),
                name=f"session-classifier-request-log-{request_id}",
                label=f"session classifier request log request_id={request_id}",
            )

    async def _codex_selection_constraint(
        self: _CodexSessionRoutingService,
        *,
        session_policy_id: str,
        turn_risk_verdict: CodexTurnRiskVerdict | str | None,
    ) -> _CodexSelectionConstraint:
        try:
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                state = await repository.get_routing_state(session_policy_id=session_policy_id)
            if not self._proxy_runtime_settings().codex_session_kyc_routing_enabled:
                return _CodexSelectionConstraint(
                    kyc_requirement="forbidden",
                    prefer_non_kyc=False,
                    routing_version=state.session.routing_version,
                    routing_class=CodexSessionRoutingClass.NON_KYC,
                    establishment_routing_class=(
                        CodexSessionRoutingClass.NON_KYC
                        if state.session.routing_class == CodexSessionRoutingClass.UNESTABLISHED
                        else None
                    ),
                )
            verdict = _coerce_optional_verdict(turn_risk_verdict)
            if state.latest_decision is not None:
                if (
                    state.latest_decision.state != CodexTurnDecisionState.COMPLETE
                    or state.latest_decision.verdict is None
                ):
                    raise CodexSessionRepositoryError("The authoritative Codex session decision is not complete.")
                verdict = state.latest_decision.verdict
            if state.session.routing_class == CodexSessionRoutingClass.KYC:
                return _CodexSelectionConstraint(
                    kyc_requirement="required",
                    prefer_non_kyc=False,
                    routing_version=state.session.routing_version,
                    routing_class=state.session.routing_class,
                    establishment_routing_class=CodexSessionRoutingClass.KYC,
                    allow_account_class_reallocation=(
                        state.session.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC
                        and state.session.established_account_id is None
                    ),
                )
            if state.session.routing_class == CodexSessionRoutingClass.NON_KYC:
                if verdict in {CodexTurnRiskVerdict.RISKY, CodexTurnRiskVerdict.INDETERMINATE}:
                    raise CodexSessionRoutingConflictError(
                        "This Codex session now requires KYC routing; start a new session."
                    )
                if state.session.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC:
                    return _CodexSelectionConstraint(
                        kyc_requirement="forbidden",
                        prefer_non_kyc=False,
                        routing_version=state.session.routing_version,
                        routing_class=state.session.routing_class,
                        establishment_routing_class=CodexSessionRoutingClass.NON_KYC,
                    )
                return _CodexSelectionConstraint(
                    kyc_requirement="any",
                    prefer_non_kyc=True,
                    routing_version=state.session.routing_version,
                    routing_class=state.session.routing_class,
                    establishment_routing_class=CodexSessionRoutingClass.NON_KYC,
                )
            if verdict == CodexTurnRiskVerdict.ORDINARY:
                if state.session.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC:
                    return _CodexSelectionConstraint(
                        kyc_requirement="forbidden",
                        prefer_non_kyc=False,
                        routing_version=state.session.routing_version,
                        routing_class=state.session.routing_class,
                        establishment_routing_class=CodexSessionRoutingClass.NON_KYC,
                    )
                return _CodexSelectionConstraint(
                    kyc_requirement="any",
                    prefer_non_kyc=True,
                    routing_version=state.session.routing_version,
                    routing_class=state.session.routing_class,
                    establishment_routing_class=CodexSessionRoutingClass.NON_KYC,
                )
            if verdict in {CodexTurnRiskVerdict.RISKY, CodexTurnRiskVerdict.INDETERMINATE}:
                return _CodexSelectionConstraint(
                    kyc_requirement="required",
                    prefer_non_kyc=False,
                    routing_version=state.session.routing_version,
                    routing_class=state.session.routing_class,
                    establishment_routing_class=CodexSessionRoutingClass.KYC,
                )
            raise CodexSessionRepositoryError("An unestablished Codex session requires a terminal turn decision.")
        except ProxyResponseError:
            raise
        except CodexSessionRepositoryError as exc:
            raise _session_proxy_error(exc) from exc
        except Exception as exc:
            logger.exception("Codex session selection policy lookup failed")
            raise _session_policy_unavailable_error() from exc

    async def _establish_codex_session_selection(
        self: _CodexSessionRoutingService,
        *,
        session_policy_id: str,
        routing_version: int,
        routing_class: CodexSessionRoutingClass,
        account: Account,
    ) -> CodexSessionSnapshot:
        try:
            async with self._repo_factory() as repos:
                repository = _require_codex_session_repository(repos.codex_sessions)
                return await repository.establish_routing_class(
                    session_policy_id=session_policy_id,
                    expected_version=routing_version,
                    routing_class=routing_class,
                    selected_account_id=account.id,
                )
        except CodexSessionRepositoryError as exc:
            raise _session_proxy_error(exc) from exc
        except Exception as exc:
            logger.exception("Codex session routing-class establishment failed")
            raise _session_policy_unavailable_error() from exc


async def _close_classifier_stream(stream: AsyncIterator[str]) -> None:
    close = getattr(stream, "aclose", None)
    if not callable(close):
        return
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_CLASSIFIER_STREAM_CLOSE_TIMEOUT_SECONDS):
            await close()


def _classifier_account_is_currently_eligible(account: Account, model: str) -> bool:
    if account.status != AccountStatus.ACTIVE or account.kyc_enabled is not True:
        return False
    if account.provider_kind == ACCOUNT_PROVIDER_API_KEY:
        raw_supported_models = account.supported_models_json
        if not raw_supported_models:
            return False
        try:
            supported_models = json.loads(raw_supported_models)
        except json.JSONDecodeError:
            return False
        if not is_json_list(supported_models):
            return False
        return any(isinstance(candidate, str) and candidate.strip() == model for candidate in supported_models)
    registry = get_model_registry()
    if registry.get_account_models(account.id) is not None:
        return bool(registry.account_supports_model(account.id, account.plan_type, model))
    allowed_plans = registry.plan_types_for_model(model)
    return allowed_plans is not None and account.plan_type in allowed_plans


def _payload_client_metadata(
    payload: ResponsesRequest | ResponsesCompactRequest,
) -> Mapping[str, JsonValue] | None:
    extras = payload.model_extra
    if not isinstance(extras, Mapping):
        return None
    value = extras.get("client_metadata")
    if not isinstance(value, Mapping):
        return None
    return {str(key): item for key, item in value.items() if isinstance(key, str)}


_CODEX_CONTINUATION_ITEM_TYPES = frozenset(
    {
        "computer_call_output",
        "custom_tool_call_output",
        "function_call_output",
        "mcp_tool_call_output",
        "tool_search_output",
    }
)


def _is_supported_codex_turn_continuation(input_value: JsonValue) -> bool:
    """Recognize output-only follow-ups that may inherit a turn verdict.

    Arbitrary assistant, system, or developer content must not reuse a prior
    ordinary decision merely because the caller repeats the turn identifier.
    """

    if not is_json_list(input_value) or not input_value:
        return False
    for item in input_value:
        if not is_json_mapping(item):
            return False
        item_type = item.get("type")
        if not isinstance(item_type, str) or item_type not in _CODEX_CONTINUATION_ITEM_TYPES:
            return False
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            return False
    return True


def _has_codex_continuity_evidence(
    payload: ResponsesRequest | ResponsesCompactRequest,
    headers: Mapping[str, str],
) -> bool:
    previous_response_id = getattr(payload, "previous_response_id", None)
    if isinstance(previous_response_id, str) and previous_response_id.strip():
        return True
    return any(
        isinstance(key, str) and key.lower() == "x-codex-turn-state" and isinstance(value, str) and bool(value.strip())
        for key, value in headers.items()
    )


def _require_codex_session_repository(repository: CodexSessionRepository | None) -> CodexSessionRepository:
    if repository is None:
        raise CodexSessionRepositoryError("Codex session policy persistence is unavailable.")
    return repository


def _coerce_optional_verdict(
    verdict: CodexTurnRiskVerdict | str | None,
) -> CodexTurnRiskVerdict | None:
    if verdict is None or isinstance(verdict, CodexTurnRiskVerdict):
        return verdict
    try:
        return CodexTurnRiskVerdict(verdict)
    except ValueError as exc:
        raise CodexSessionRepositoryError("Codex turn risk verdict is invalid.") from exc


def _session_proxy_error(exc: CodexIdentityError | CodexSessionRepositoryError) -> ProxyResponseError:
    code = exc.code.value if isinstance(exc, CodexIdentityError) else exc.code
    if code == "codex_session_new_required":
        status_code = 409
        error_type = "invalid_request_error"
    elif isinstance(exc, CodexIdentityError) or code in {
        "codex_session_identity_conflict",
        "codex_session_repository_input_invalid",
    }:
        status_code = 400
        error_type = "invalid_request_error"
    else:
        status_code = 503
        error_type = "server_error"
    return ProxyResponseError(
        status_code,
        openai_error(code, str(exc), error_type=error_type),
    )


def _session_policy_unavailable_error(
    message: str = "Codex session policy is temporarily unavailable.",
) -> ProxyResponseError:
    return ProxyResponseError(
        503,
        openai_error("codex_session_policy_unavailable", message, error_type="server_error"),
    )
