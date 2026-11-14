from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.migrate import run_upgrade
from app.db.migration_url import to_sync_database_url
from app.db.models import (
    LEGACY_STICKY_TENANT_ID,
    Account,
    Base,
    CodexRiskRoutingMode,
    CodexSessionAlias,
    CodexSessionPolicy,
    CodexSessionRoutingClass,
    CodexThreadActivityStatus,
    CodexTurnDecisionState,
    CodexTurnRiskDecision,
    CodexTurnRiskVerdict,
    StickySessionKind,
)
from app.modules.codex_sessions.repository import (
    CODEX_SESSION_ADMIN_REPAIR_REASON,
    CODEX_SESSION_CYBER_POLICY_REASON,
    CodexActivityFenceError,
    CodexSelectedAccountClassConflictError,
    CodexSessionAliasConflictError,
    CodexSessionAliasInput,
    CodexSessionInputError,
    CodexSessionRepairActiveError,
    CodexSessionRepairConflictError,
    CodexSessionRepository,
    CodexSessionRoutingConflictError,
    CodexTurnClaimLostError,
    CodexTurnDecisionSnapshot,
)
from app.modules.proxy.sticky_repository import StickySessionsRepository

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 7, 19, 8, 0, 0)


@pytest.fixture
async def session_factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    database_path = tmp_path / "codex-session-repository.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite(dbapi_connection: object, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()

    async with engine.begin() as connection:
        await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _opaque(namespace: str, value: str) -> str:
    return f"{namespace}:v1:{sha256(value.encode()).hexdigest()}"


def _fingerprint(value: str) -> str:
    return sha256(value.encode()).hexdigest()


async def _create_account(
    factory: async_sessionmaker[AsyncSession],
    *,
    account_id: str,
    kyc_enabled: bool,
) -> None:
    async with factory() as session:
        session.add(
            Account(
                id=account_id,
                email=f"{account_id}@example.test",
                plan_type="pro",
                kyc_enabled=kyc_enabled,
                access_token_encrypted=b"access",
                refresh_token_encrypted=b"refresh",
                id_token_encrypted=b"id",
                last_refresh=_NOW,
            )
        )
        await session.commit()


async def _create_session_and_thread(
    factory: async_sessionmaker[AsyncSession],
    *,
    suffix: str,
) -> tuple[str, str, str, str, str]:
    tenant = _opaque("codex-tenant", f"tenant-{suffix}")
    policy_key = _opaque("codex-policy", f"policy-{suffix}")
    root_alias = _opaque("codex-alias", f"root-{suffix}")
    thread_key = _opaque("codex-alias", f"thread-{suffix}")
    turn_key = _opaque("codex-alias", f"turn-{suffix}")
    async with factory() as db_session:
        repository = CodexSessionRepository(db_session)
        session = await repository.observe_session(
            tenant_scope=tenant,
            root_identity_key=policy_key,
            aliases=(CodexSessionAliasInput(kind="root_session", key=root_alias),),
            observed_at=_NOW,
        )
        thread = await repository.observe_thread(
            session_policy_id=session.id,
            thread_identity_key=thread_key,
            observed_at=_NOW,
        )
    return session.id, thread.id, tenant, policy_key, turn_key


async def _claim_and_complete_decision(
    repository: CodexSessionRepository,
    *,
    session_id: str,
    thread_id: str,
    turn_key: str,
    verdict: CodexTurnRiskVerdict,
    reason_code: str,
    offset_seconds: int = 0,
) -> CodexTurnDecisionSnapshot:
    claim = await repository.claim_turn_decision(
        session_policy_id=session_id,
        thread_activity_id=thread_id,
        turn_identity_key=turn_key,
        content_fingerprint=_fingerprint(turn_key),
        claimant_token=f"worker-{turn_key}",
        lease_ttl_seconds=10,
        classifier_policy_version="risk-policy-v1",
        classifier_model="gpt-test",
        claimed_at=_NOW + timedelta(seconds=offset_seconds),
    )
    completed = await repository.complete_turn_decision(
        decision_id=claim.decision.id,
        claimant_token=f"worker-{turn_key}",
        fencing_generation=claim.decision.fencing_generation,
        verdict=verdict,
        reason_code=reason_code,
        classifier_account_id=None,
        completed_at=_NOW + timedelta(seconds=offset_seconds + 1),
    )
    return completed


async def _insert_legacy_complete_decision(
    db_session: AsyncSession,
    *,
    session_id: str,
    thread_id: str,
    turn_key: str,
    verdict: CodexTurnRiskVerdict,
    reason_code: str,
    offset_seconds: int,
) -> None:
    completed_at = _NOW + timedelta(seconds=offset_seconds)
    db_session.add(
        CodexTurnRiskDecision(
            id=str(uuid.uuid4()),
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint(turn_key),
            state=CodexTurnDecisionState.COMPLETE,
            verdict=verdict,
            classifier_policy_version="legacy-risk-policy",
            classifier_model="gpt-test",
            classifier_account_id=None,
            reason_code=reason_code,
            claim_token_hash=_fingerprint(f"legacy-{turn_key}"),
            lease_expires_at=None,
            fencing_generation=1,
            started_at=completed_at - timedelta(seconds=1),
            updated_at=completed_at,
            completed_at=completed_at,
        )
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_observe_session_is_tenant_scoped_and_alias_conflicts_fail_closed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_a = _opaque("codex-tenant", "tenant-a")
    tenant_b = _opaque("codex-tenant", "tenant-b")
    policy_key = _opaque("codex-policy", "same-policy-key")
    alias_key = _opaque("codex-alias", "same-root-alias")
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        first = await repository.observe_session(
            tenant_scope=tenant_a,
            root_identity_key=policy_key,
            aliases=(CodexSessionAliasInput(kind="root_session", key=alias_key),),
            observed_at=_NOW,
        )
        repeated = await repository.observe_session(
            tenant_scope=tenant_a,
            root_identity_key=policy_key,
            aliases=(CodexSessionAliasInput(kind="root_session", key=alias_key),),
            observed_at=_NOW + timedelta(seconds=1),
        )
        other_tenant = await repository.observe_session(
            tenant_scope=tenant_b,
            root_identity_key=policy_key,
            aliases=(CodexSessionAliasInput(kind="root_session", key=alias_key),),
            observed_at=_NOW,
        )

        assert repeated.id == first.id
        assert other_tenant.id != first.id
        assert repeated.last_seen_at == _NOW + timedelta(seconds=1)

        with pytest.raises(CodexSessionAliasConflictError) as conflict:
            await repository.observe_session(
                tenant_scope=tenant_a,
                root_identity_key=_opaque("codex-policy", "different-root"),
                aliases=(CodexSessionAliasInput(kind="root_session", key=alias_key),),
                observed_at=_NOW + timedelta(seconds=2),
            )
        assert conflict.value.code == "codex_session_identity_conflict"

        resolved_a = await repository.resolve_session_alias(
            tenant_scope=tenant_a,
            alias_kind="root_session",
            alias_key=alias_key,
        )
        resolved_b = await repository.resolve_session_alias(
            tenant_scope=tenant_b,
            alias_kind="root_session",
            alias_key=alias_key,
        )
        assert resolved_a is not None and resolved_a.id == first.id
        assert resolved_b is not None and resolved_b.id == other_tenant.id


def test_persistence_schema_has_no_raw_identity_or_prompt_columns() -> None:
    alias_columns = set(CodexSessionAlias.__table__.columns.keys())
    decision_columns = set(CodexTurnRiskDecision.__table__.columns.keys())

    assert alias_columns == {
        "id",
        "session_policy_id",
        "tenant_scope",
        "alias_kind",
        "alias_key",
        "created_at",
        "last_seen_at",
    }
    assert not ({"alias_value", "prompt", "content", "reasoning", "raw_output"} & decision_columns)


def test_migration_preserves_existing_sticky_rows_in_explicit_legacy_tenant(tmp_path: Path) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'sticky-tenant-migration.db'}"
    run_upgrade(
        database_url,
        "20260714_000000_add_request_log_cache_write_tokens",
        bootstrap_legacy=False,
    )
    engine = create_engine(to_sync_database_url(database_url), future=True)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, email, plan_type, access_token_encrypted,
                        refresh_token_encrypted, id_token_encrypted,
                        last_refresh, status
                    ) VALUES (
                        'sticky-migration-account', 'migration@example.test', 'pro',
                        :access_token, :refresh_token, :id_token,
                        :last_refresh, 'active'
                    )
                    """
                ),
                {
                    "access_token": b"access",
                    "refresh_token": b"refresh",
                    "id_token": b"id",
                    "last_refresh": _NOW,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO sticky_sessions (key, kind, account_id, created_at, updated_at)
                    VALUES ('same-key', 'codex_session', 'sticky-migration-account', :now, :now)
                    """
                ),
                {"now": _NOW},
            )
    finally:
        engine.dispose()

    run_upgrade(database_url, "head", bootstrap_legacy=False)
    engine = create_engine(to_sync_database_url(database_url), future=True)
    try:
        assert inspect(engine).get_pk_constraint("sticky_sessions")["constrained_columns"] == [
            "tenant_id",
            "key",
            "kind",
        ]
        assert "idx_codex_session_policy_active_inventory" in {
            index["name"] for index in inspect(engine).get_indexes("codex_session_policies")
        }
        assert "idx_codex_turn_decision_session_latest" in {
            index["name"] for index in inspect(engine).get_indexes("codex_turn_risk_decisions")
        }
        with engine.begin() as connection:
            migrated_tenant = connection.scalar(text("SELECT tenant_id FROM sticky_sessions WHERE key = 'same-key'"))
            assert migrated_tenant == LEGACY_STICKY_TENANT_ID
            connection.execute(
                text(
                    """
                    INSERT INTO sticky_sessions (tenant_id, key, kind, account_id)
                    VALUES ('codex-tenant:v1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                            'same-key', 'codex_session', 'sticky-migration-account')
                    """
                )
            )
            assert connection.scalar(text("SELECT COUNT(*) FROM sticky_sessions WHERE key = 'same-key'")) == 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_migration_rollout_cold_adopts_legacy_raw_key_to_scoped_hashed_key(tmp_path: Path) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'sticky-rollout-adoption.db'}"
    run_upgrade(
        database_url,
        "20260714_000000_add_request_log_cache_write_tokens",
        bootstrap_legacy=False,
    )
    engine = create_engine(to_sync_database_url(database_url), future=True)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, email, plan_type, access_token_encrypted,
                        refresh_token_encrypted, id_token_encrypted,
                        last_refresh, status
                    ) VALUES (
                        'rollout-account', 'rollout@example.test', 'pro',
                        :access_token, :refresh_token, :id_token,
                        :last_refresh, 'active'
                    )
                    """
                ),
                {
                    "access_token": b"access",
                    "refresh_token": b"refresh",
                    "id_token": b"id",
                    "last_refresh": _NOW,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO sticky_sessions (key, kind, account_id, created_at, updated_at)
                    VALUES ('legacy-raw-turn-state', 'codex_session', 'rollout-account', :now, :now)
                    """
                ),
                {"now": _NOW},
            )
    finally:
        engine.dispose()

    run_upgrade(database_url, "head", bootstrap_legacy=False)
    async_engine = create_async_engine(database_url)
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    target_key = _opaque("codex-affinity", "tenant-scoped-root")
    tenant_id = _opaque("codex-tenant", "rollout-tenant")
    try:
        async with factory() as db_session:
            repository = StickySessionsRepository(db_session)
            candidate = await repository.get_adoptable_legacy_account_id(
                target_key,
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id=tenant_id,
                legacy_key="legacy-raw-turn-state",
            )
            assert candidate == "rollout-account"
            adopted = await repository.adopt_validated_legacy_binding(
                target_key,
                candidate,
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id=tenant_id,
                legacy_key="legacy-raw-turn-state",
            )
            assert adopted is not None
            assert adopted.account_id == "rollout-account"
            assert (
                await repository.get_account_id(
                    "legacy-raw-turn-state",
                    kind=StickySessionKind.CODEX_SESSION,
                )
                == "rollout-account"
            )
            assert (
                await repository.get_adoptable_legacy_account_id(
                    target_key,
                    kind=StickySessionKind.CODEX_SESSION,
                    tenant_id=tenant_id,
                    legacy_key="legacy-raw-turn-state",
                )
                is None
            )
    finally:
        await async_engine.dispose()


def test_migration_enforces_tenant_and_thread_session_fencing(tmp_path: Path) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'session-fencing-migration.db'}"
    run_upgrade(database_url, "head", bootstrap_legacy=False)
    engine = create_engine(to_sync_database_url(database_url), future=True)
    tenant_a = _opaque("codex-tenant", "constraint-tenant-a")
    tenant_b = _opaque("codex-tenant", "constraint-tenant-b")
    try:
        with engine.begin() as connection:
            connection.execute(text("PRAGMA foreign_keys=ON"))
            connection.execute(
                text(
                    """
                    INSERT INTO codex_session_policies
                        (id, tenant_scope, root_identity_key)
                    VALUES
                        ('00000000-0000-0000-0000-000000000001', :tenant_a, :root_a),
                        ('00000000-0000-0000-0000-000000000002', :tenant_b, :root_b)
                    """
                ),
                {
                    "tenant_a": tenant_a,
                    "tenant_b": tenant_b,
                    "root_a": _opaque("codex-policy", "constraint-root-a"),
                    "root_b": _opaque("codex-policy", "constraint-root-b"),
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO codex_thread_activities
                        (id, session_policy_id, thread_identity_key)
                    VALUES
                        ('00000000-0000-0000-0000-000000000012',
                         '00000000-0000-0000-0000-000000000002', :thread_b)
                    """
                ),
                {"thread_b": _opaque("codex-alias", "constraint-thread-b")},
            )

        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(text("PRAGMA foreign_keys=ON"))
                connection.execute(
                    text(
                        """
                        INSERT INTO codex_session_aliases
                            (id, session_policy_id, tenant_scope, alias_kind, alias_key)
                        VALUES
                            ('00000000-0000-0000-0000-000000000021',
                             '00000000-0000-0000-0000-000000000001',
                             :tenant_b, 'root_session', :alias_b)
                        """
                    ),
                    {
                        "tenant_b": tenant_b,
                        "alias_b": _opaque("codex-alias", "constraint-alias-b"),
                    },
                )

        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(text("PRAGMA foreign_keys=ON"))
                connection.execute(
                    text(
                        """
                        INSERT INTO codex_turn_risk_decisions (
                            id, session_policy_id, thread_activity_id, turn_identity_key,
                            content_fingerprint, classifier_policy_version,
                            classifier_model, claim_token_hash
                        ) VALUES (
                            '00000000-0000-0000-0000-000000000031',
                            '00000000-0000-0000-0000-000000000001',
                            '00000000-0000-0000-0000-000000000012',
                            :turn_a, :fingerprint, 'v1', 'gpt-5.6-sol', :claim_hash
                        )
                        """
                    ),
                    {
                        "turn_a": _opaque("codex-alias", "constraint-turn-a"),
                        "fingerprint": _fingerprint("constraint-content-a"),
                        "claim_hash": _fingerprint("constraint-claim-a"),
                    },
                )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_repository_rejects_raw_wire_identity_values(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as db_session:
        with pytest.raises(CodexSessionInputError):
            await CodexSessionRepository(db_session).observe_session(
                tenant_scope="5e0219dc-d304-4782-9f06-2c1395e8a0cf",
                root_identity_key="4db828b8-180d-4801-9bf8-ab663f7c2356",
            )


@pytest.mark.asyncio
async def test_unrecognized_thread_source_is_not_persisted_as_free_form_text(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, _, _, _, _ = await _create_session_and_thread(session_factory, suffix="safe-source")
    async with session_factory() as db_session:
        activity = await CodexSessionRepository(db_session).observe_thread(
            session_policy_id=session_id,
            thread_identity_key=_opaque("codex-alias", "unsafe-source-thread"),
            thread_source="copy of a user prompt or secret",
            observed_at=_NOW + timedelta(seconds=1),
        )
        assert activity.thread_source == "unknown"


@pytest.mark.asyncio
async def test_concurrent_distinct_turn_claims_share_one_session_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="classifier-kyc", kyc_enabled=True)
    session_id, thread_id, _, _, _ = await _create_session_and_thread(session_factory, suffix="singleflight")

    async def _claim(token: str, turn_suffix: str):
        async with session_factory() as db_session:
            return await CodexSessionRepository(db_session).claim_turn_decision(
                session_policy_id=session_id,
                thread_activity_id=thread_id,
                turn_identity_key=_opaque("codex-alias", f"singleflight-{turn_suffix}"),
                content_fingerprint=_fingerprint(f"content-{turn_suffix}"),
                claimant_token=token,
                lease_ttl_seconds=30,
                classifier_policy_version="risk-policy-v1",
                classifier_model="gpt-test",
                claimed_at=_NOW + timedelta(seconds=1),
            )

    claims = await asyncio.gather(
        _claim("worker-a", "turn-a"),
        _claim("worker-b", "turn-b"),
    )
    assert sum(claim.owns_claim for claim in claims) == 1
    assert len({claim.decision.id for claim in claims}) == 1
    owner = next(claim for claim in claims if claim.owns_claim)
    owner_token = "worker-a" if claims[0].owns_claim else "worker-b"

    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        pending = await repository.get_session_risk_decision(session_policy_id=session_id)
        assert pending is not None and pending.state == CodexTurnDecisionState.PENDING
        assert pending.id == owner.decision.id

        completed = await repository.complete_turn_decision(
            decision_id=owner.decision.id,
            claimant_token=owner_token,
            fencing_generation=owner.decision.fencing_generation,
            verdict=CodexTurnRiskVerdict.ORDINARY,
            reason_code="ordinary_request",
            classifier_account_id="classifier-kyc",
            completed_at=_NOW + timedelta(seconds=2),
        )
        assert completed.state == CodexTurnDecisionState.COMPLETE

    async with session_factory() as db_session:
        persisted = await CodexSessionRepository(db_session).get_session_risk_decision(session_policy_id=session_id)
        assert persisted is not None
        assert persisted.verdict == CodexTurnRiskVerdict.ORDINARY
        token_hash = await db_session.scalar(
            select(CodexTurnRiskDecision.claim_token_hash).where(CodexTurnRiskDecision.id == owner.decision.id)
        )
        assert token_hash not in {"worker-a", "worker-b"}


@pytest.mark.asyncio
async def test_changed_content_and_distinct_turn_reuse_one_session_claim(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, thread_id, _, _, turn_key = await _create_session_and_thread(session_factory, suffix="fingerprint")
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        owner = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("first-content"),
            claimant_token="worker-a",
            lease_ttl_seconds=30,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW,
        )
        changed_content = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("changed-content"),
            claimant_token="worker-b",
            lease_ttl_seconds=30,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW + timedelta(seconds=1),
        )
        second_thread = await repository.observe_thread(
            session_policy_id=session_id,
            thread_identity_key=_opaque("codex-alias", "fingerprint-child-thread"),
            observed_at=_NOW + timedelta(seconds=2),
        )
        distinct_turn = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=second_thread.id,
            turn_identity_key=_opaque("codex-alias", "fingerprint-distinct-turn"),
            content_fingerprint=_fingerprint("distinct-turn-content"),
            claimant_token="worker-c",
            lease_ttl_seconds=30,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW + timedelta(seconds=3),
        )

        assert owner.owns_claim is True
        assert changed_content.owns_claim is False
        assert distinct_turn.owns_claim is False
        assert changed_content.decision.id == owner.decision.id
        assert distinct_turn.decision.id == owner.decision.id
        assert distinct_turn.decision.content_fingerprint == _fingerprint("first-content")


@pytest.mark.asyncio
async def test_expired_claim_takeover_fences_stale_classifier_completion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, thread_id, _, _, turn_key = await _create_session_and_thread(session_factory, suffix="fencing")
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        original = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("fenced-content"),
            claimant_token="original-worker",
            lease_ttl_seconds=10,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW,
        )
        waiter = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("fenced-content"),
            claimant_token="takeover-worker",
            lease_ttl_seconds=10,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW + timedelta(seconds=9),
        )
        takeover = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("fenced-content"),
            claimant_token="takeover-worker",
            lease_ttl_seconds=10,
            classifier_policy_version="risk-policy-v2",
            classifier_model="gpt-test-2",
            claimed_at=_NOW + timedelta(seconds=11),
        )

        assert original.owns_claim is True
        assert waiter.owns_claim is False
        assert takeover.owns_claim is True
        assert takeover.decision.fencing_generation == original.decision.fencing_generation + 1
        assert takeover.decision.classifier_policy_version == "risk-policy-v2"

        with pytest.raises(CodexTurnClaimLostError):
            await repository.complete_turn_decision(
                decision_id=original.decision.id,
                claimant_token="original-worker",
                fencing_generation=original.decision.fencing_generation,
                verdict=CodexTurnRiskVerdict.ORDINARY,
                reason_code="stale_result",
                classifier_account_id=None,
                completed_at=_NOW + timedelta(seconds=12),
            )

        completed = await repository.complete_turn_decision(
            decision_id=takeover.decision.id,
            claimant_token="takeover-worker",
            fencing_generation=takeover.decision.fencing_generation,
            verdict=CodexTurnRiskVerdict.INDETERMINATE,
            reason_code="classifier_timeout",
            classifier_account_id=None,
            completed_at=_NOW + timedelta(seconds=13),
        )
        assert completed.verdict == CodexTurnRiskVerdict.INDETERMINATE

        retry = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("fenced-content"),
            claimant_token="retry-worker",
            lease_ttl_seconds=10,
            classifier_policy_version="risk-policy-v3",
            classifier_model="gpt-test-3",
            claimed_at=_NOW + timedelta(seconds=14),
        )
        assert retry.owns_claim is False
        assert retry.decision == completed


@pytest.mark.asyncio
async def test_cyber_policy_escalation_is_idempotent_and_fences_pending_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, thread_id, _, _, turn_key = await _create_session_and_thread(
        session_factory,
        suffix="cyber-escalation",
    )
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        pending = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint("initial-ordinary-content"),
            claimant_token="classifier-owner",
            lease_ttl_seconds=30,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW,
        )

        escalated = await repository.escalate_session_risk_for_cyber_policy(
            session_policy_id=session_id,
            escalated_at=_NOW + timedelta(seconds=1),
        )
        repeated = await repository.escalate_session_risk_for_cyber_policy(
            session_policy_id=session_id,
            escalated_at=_NOW + timedelta(seconds=2),
        )

        assert escalated.state == CodexTurnDecisionState.COMPLETE
        assert escalated.verdict == CodexTurnRiskVerdict.RISKY
        assert escalated.reason_code == CODEX_SESSION_CYBER_POLICY_REASON
        assert escalated.lease_expires_at is None
        assert escalated.fencing_generation == pending.decision.fencing_generation + 1
        assert repeated == escalated

        with pytest.raises(CodexTurnClaimLostError):
            await repository.complete_turn_decision(
                decision_id=pending.decision.id,
                claimant_token="classifier-owner",
                fencing_generation=pending.decision.fencing_generation,
                verdict=CodexTurnRiskVerdict.ORDINARY,
                reason_code="stale_ordinary",
                classifier_account_id=None,
                completed_at=_NOW + timedelta(seconds=3),
            )

        state = await repository.get_routing_state(session_policy_id=session_id)
        assert state.session.routing_version == 1
        assert state.latest_decision == escalated


@pytest.mark.asyncio
async def test_reactive_mode_is_pinned_and_cyber_warning_promotes_to_kyc(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="reactive-non-kyc", kyc_enabled=False)
    tenant = _opaque("codex-tenant", "reactive-mode")
    policy_key = _opaque("codex-policy", "reactive-mode")
    thread_key = _opaque("codex-alias", "reactive-mode-thread")
    turn_key = _opaque("codex-alias", "reactive-mode-turn")

    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        session = await repository.observe_session(
            tenant_scope=tenant,
            root_identity_key=policy_key,
            codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC,
            observed_at=_NOW,
        )
        observed_again = await repository.observe_session(
            tenant_scope=tenant,
            root_identity_key=policy_key,
            codex_risk_routing_mode=CodexRiskRoutingMode.CLASSIFY_ONCE,
            observed_at=_NOW + timedelta(seconds=1),
        )
        assert observed_again.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC

        thread = await repository.observe_thread(
            session_policy_id=session.id,
            thread_identity_key=thread_key,
            observed_at=_NOW,
        )
        await _claim_and_complete_decision(
            repository,
            session_id=session.id,
            thread_id=thread.id,
            turn_key=turn_key,
            verdict=CodexTurnRiskVerdict.ORDINARY,
            reason_code="reactive_non_kyc_default",
        )
        established = await repository.establish_routing_class(
            session_policy_id=session.id,
            expected_version=0,
            routing_class=CodexSessionRoutingClass.NON_KYC,
            selected_account_id="reactive-non-kyc",
            established_at=_NOW + timedelta(seconds=2),
        )
        assert established.routing_version == 1

        await repository.escalate_session_risk_for_cyber_policy(
            session_policy_id=session.id,
            escalated_at=_NOW + timedelta(seconds=3),
        )
        promoted = await repository.get_routing_state(session_policy_id=session.id)
        assert promoted.session.routing_class == CodexSessionRoutingClass.KYC
        assert promoted.session.established_account_id is None
        assert promoted.session.established_at is None
        assert promoted.session.routing_version == 2
        assert promoted.latest_decision is not None
        assert promoted.latest_decision.verdict == CodexTurnRiskVerdict.RISKY
        assert promoted.latest_decision.reason_code == CODEX_SESSION_CYBER_POLICY_REASON

        await repository.escalate_session_risk_for_cyber_policy(
            session_policy_id=session.id,
            escalated_at=_NOW + timedelta(seconds=4),
        )
        repeated = await repository.get_routing_state(session_policy_id=session.id)
        assert repeated.session.routing_version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "reason_code"),
    [
        (CodexTurnRiskVerdict.ORDINARY, "ordinary_request"),
        (CodexTurnRiskVerdict.RISKY, "cybersecurity_risk"),
        (CodexTurnRiskVerdict.INDETERMINATE, "classifier_unavailable"),
    ],
)
async def test_all_bounded_verdicts_complete_durably(
    session_factory: async_sessionmaker[AsyncSession],
    verdict: CodexTurnRiskVerdict,
    reason_code: str,
) -> None:
    suffix = verdict.value
    session_id, thread_id, _, _, turn_key = await _create_session_and_thread(session_factory, suffix=suffix)
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        claim = await repository.claim_turn_decision(
            session_policy_id=session_id,
            thread_activity_id=thread_id,
            turn_identity_key=turn_key,
            content_fingerprint=_fingerprint(suffix),
            claimant_token=f"worker-{suffix}",
            lease_ttl_seconds=10,
            classifier_policy_version="risk-policy-v1",
            classifier_model="gpt-test",
            claimed_at=_NOW,
        )
        completed = await repository.complete_turn_decision(
            decision_id=claim.decision.id,
            claimant_token=f"worker-{suffix}",
            fencing_generation=claim.decision.fencing_generation,
            verdict=verdict,
            reason_code=reason_code,
            classifier_account_id=None,
            completed_at=_NOW + timedelta(seconds=1),
        )
        assert completed.state == CodexTurnDecisionState.COMPLETE
        assert completed.verdict == verdict
        assert completed.reason_code == reason_code


@pytest.mark.asyncio
async def test_routing_class_cas_is_concurrent_and_immutable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="normal-non-kyc", kyc_enabled=False)
    await _create_account(session_factory, account_id="normal-kyc", kyc_enabled=True)
    session_id, _, _, _, _ = await _create_session_and_thread(session_factory, suffix="routing-cas")

    async def _establish(routing_class: CodexSessionRoutingClass, account_id: str):
        async with session_factory() as db_session:
            return await CodexSessionRepository(db_session).establish_routing_class(
                session_policy_id=session_id,
                expected_version=0,
                routing_class=routing_class,
                selected_account_id=account_id,
                established_at=_NOW + timedelta(seconds=1),
            )

    outcomes = await asyncio.gather(
        _establish(CodexSessionRoutingClass.NON_KYC, "normal-non-kyc"),
        _establish(CodexSessionRoutingClass.KYC, "normal-kyc"),
        return_exceptions=True,
    )
    successful = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
    conflicts = [outcome for outcome in outcomes if isinstance(outcome, CodexSessionRoutingConflictError)]
    assert len(successful) == 1
    assert len(conflicts) == 1
    winner = successful[0]
    assert winner.routing_version == 1
    assert winner.routing_class in {CodexSessionRoutingClass.NON_KYC, CodexSessionRoutingClass.KYC}

    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        state = await repository.get_routing_state(session_policy_id=session_id)
        assert state.session.routing_class == winner.routing_class
        assert state.session.established_account_id == winner.established_account_id

        idempotent = await repository.establish_routing_class(
            session_policy_id=session_id,
            expected_version=0,
            routing_class=winner.routing_class,
            selected_account_id=winner.established_account_id or "unexpected",
            established_at=_NOW + timedelta(seconds=2),
        )
        assert idempotent == state.session

        if winner.routing_class == CodexSessionRoutingClass.NON_KYC:
            compatible_fallback = await repository.establish_routing_class(
                session_policy_id=session_id,
                expected_version=0,
                routing_class=winner.routing_class,
                selected_account_id="normal-kyc",
                established_at=_NOW + timedelta(seconds=3),
            )
            assert compatible_fallback == state.session
        else:
            with pytest.raises(CodexSelectedAccountClassConflictError):
                await repository.establish_routing_class(
                    session_policy_id=session_id,
                    expected_version=0,
                    routing_class=winner.routing_class,
                    selected_account_id="normal-non-kyc",
                    established_at=_NOW + timedelta(seconds=3),
                )


@pytest.mark.asyncio
async def test_kyc_routing_establishment_rejects_non_kyc_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="only-non-kyc", kyc_enabled=False)
    session_id, _, _, _, _ = await _create_session_and_thread(session_factory, suffix="account-class")
    async with session_factory() as db_session:
        with pytest.raises(CodexSelectedAccountClassConflictError):
            await CodexSessionRepository(db_session).establish_routing_class(
                session_policy_id=session_id,
                expected_version=0,
                routing_class=CodexSessionRoutingClass.KYC,
                selected_account_id="only-non-kyc",
                established_at=_NOW,
            )


@pytest.mark.asyncio
async def test_non_kyc_routing_establishment_accepts_kyc_fallback_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="kyc-fallback", kyc_enabled=True)
    session_id, _, _, _, _ = await _create_session_and_thread(session_factory, suffix="kyc-fallback")
    async with session_factory() as db_session:
        established = await CodexSessionRepository(db_session).establish_routing_class(
            session_policy_id=session_id,
            expected_version=0,
            routing_class=CodexSessionRoutingClass.NON_KYC,
            selected_account_id="kyc-fallback",
            established_at=_NOW,
        )

    assert established.routing_class == CodexSessionRoutingClass.NON_KYC
    assert established.established_account_id == "kyc-fallback"


@pytest.mark.asyncio
async def test_false_indeterminate_repair_is_idempotent_and_forces_non_kyc_establishment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="repair-kyc", kyc_enabled=True)
    await _create_account(session_factory, account_id="repair-non-kyc", kyc_enabled=False)
    session_id, thread_id, _, _, first_turn = await _create_session_and_thread(
        session_factory,
        suffix="admin-repair",
    )
    second_turn = _opaque("codex-alias", "admin-repair-second-turn")

    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        await _claim_and_complete_decision(
            repository,
            session_id=session_id,
            thread_id=thread_id,
            turn_key=first_turn,
            verdict=CodexTurnRiskVerdict.INDETERMINATE,
            reason_code="classifier_input_unsupported",
        )
        await _insert_legacy_complete_decision(
            db_session,
            session_id=session_id,
            thread_id=thread_id,
            turn_key=second_turn,
            verdict=CodexTurnRiskVerdict.INDETERMINATE,
            reason_code="classifier_input_unsupported",
            offset_seconds=3,
        )
        established = await repository.establish_routing_class(
            session_policy_id=session_id,
            expected_version=0,
            routing_class=CodexSessionRoutingClass.KYC,
            selected_account_id="repair-kyc",
            established_at=_NOW + timedelta(seconds=4),
        )

        repaired = await repository.repair_false_indeterminate_to_non_kyc(
            session_policy_id=session_id,
            repaired_at=_NOW + timedelta(seconds=5),
        )

        assert established.routing_version == 1
        assert repaired.repaired_decision_count == 2
        assert repaired.idempotent is False
        assert repaired.session.routing_class == CodexSessionRoutingClass.NON_KYC
        assert repaired.session.routing_version == 2
        assert repaired.session.established_account_id is None
        assert repaired.session.established_at is None
        assert repaired.session.last_seen_at == _NOW + timedelta(seconds=5)
        decisions = list(
            (
                await db_session.execute(
                    select(CodexTurnRiskDecision).where(CodexTurnRiskDecision.session_policy_id == session_id)
                )
            )
            .scalars()
            .all()
        )
        assert {row.verdict for row in decisions} == {CodexTurnRiskVerdict.ORDINARY}
        assert {row.reason_code for row in decisions} == {CODEX_SESSION_ADMIN_REPAIR_REASON}

        repeated = await repository.repair_false_indeterminate_to_non_kyc(
            session_policy_id=session_id,
            repaired_at=_NOW + timedelta(seconds=6),
        )
        assert repeated.idempotent is True
        assert repeated.repaired_decision_count == 0
        assert repeated.session.routing_version == 2
        assert repeated.session.last_seen_at == _NOW + timedelta(seconds=6)

        rebound = await repository.establish_routing_class(
            session_policy_id=session_id,
            expected_version=2,
            routing_class=CodexSessionRoutingClass.NON_KYC,
            selected_account_id="repair-non-kyc",
            established_at=_NOW + timedelta(seconds=7),
        )
        assert rebound.routing_version == 3
        assert rebound.established_account_id == "repair-non-kyc"
        assert rebound.established_at == _NOW + timedelta(seconds=7)


@pytest.mark.asyncio
async def test_false_indeterminate_repair_rejects_unrepairable_decisions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_account(session_factory, account_id="rejected-repair-kyc", kyc_enabled=True)
    cases = (
        ("risky", CodexTurnRiskVerdict.RISKY, "cybersecurity_risk", True),
        ("cyber-policy", CodexTurnRiskVerdict.RISKY, CODEX_SESSION_CYBER_POLICY_REASON, True),
        ("other-indeterminate", CodexTurnRiskVerdict.INDETERMINATE, "classifier_unavailable", True),
        ("pending", CodexTurnRiskVerdict.INDETERMINATE, "unused", False),
    )
    for suffix, verdict, reason_code, complete in cases:
        session_id, thread_id, _, _, turn_key = await _create_session_and_thread(
            session_factory,
            suffix=f"repair-reject-{suffix}",
        )
        async with session_factory() as db_session:
            repository = CodexSessionRepository(db_session)
            if complete:
                await _claim_and_complete_decision(
                    repository,
                    session_id=session_id,
                    thread_id=thread_id,
                    turn_key=turn_key,
                    verdict=verdict,
                    reason_code=reason_code,
                )
            else:
                await repository.claim_turn_decision(
                    session_policy_id=session_id,
                    thread_activity_id=thread_id,
                    turn_identity_key=turn_key,
                    content_fingerprint=_fingerprint(suffix),
                    claimant_token=f"pending-{suffix}",
                    lease_ttl_seconds=10,
                    classifier_policy_version="risk-policy-v1",
                    classifier_model="gpt-test",
                    claimed_at=_NOW,
                )
            before = await repository.establish_routing_class(
                session_policy_id=session_id,
                expected_version=0,
                routing_class=CodexSessionRoutingClass.KYC,
                selected_account_id="rejected-repair-kyc",
                established_at=_NOW + timedelta(seconds=2),
            )

            with pytest.raises(CodexSessionRepairConflictError):
                await repository.repair_false_indeterminate_to_non_kyc(
                    session_policy_id=session_id,
                    repaired_at=_NOW + timedelta(seconds=3),
                )

            after = await repository.get_routing_state(session_policy_id=session_id)
            assert after.session.routing_class == before.routing_class
            assert after.session.routing_version == before.routing_version
            assert after.session.established_account_id == before.established_account_id


@pytest.mark.asyncio
async def test_false_indeterminate_repair_rejects_active_inference(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, thread_id, _, _, turn_key = await _create_session_and_thread(
        session_factory,
        suffix="repair-active",
    )
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        await _claim_and_complete_decision(
            repository,
            session_id=session_id,
            thread_id=thread_id,
            turn_key=turn_key,
            verdict=CodexTurnRiskVerdict.INDETERMINATE,
            reason_code="classifier_input_unsupported",
        )
        await repository.observe_thread(
            session_policy_id=session_id,
            thread_identity_key=_opaque("codex-alias", "thread-repair-active"),
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=_opaque("codex-alias", "turn-repair-active"),
            observed_at=_NOW + timedelta(seconds=2),
        )

        with pytest.raises(CodexSessionRepairActiveError):
            await repository.repair_false_indeterminate_to_non_kyc(
                session_policy_id=session_id,
                repaired_at=_NOW + timedelta(seconds=3),
            )

        state = await repository.get_routing_state(session_policy_id=session_id)
        assert state.session.routing_class == CodexSessionRoutingClass.UNESTABLISHED
        assert state.latest_decision is not None
        assert state.latest_decision.verdict == CodexTurnRiskVerdict.INDETERMINATE


@pytest.mark.asyncio
async def test_activity_lifecycle_is_grouped_and_turn_generation_fenced(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, thread_id, tenant, policy_key, _ = await _create_session_and_thread(
        session_factory,
        suffix="activity",
    )
    thread_key = _opaque("codex-alias", "thread-activity")
    first_turn = _opaque("codex-alias", "active-turn-1")
    second_turn = _opaque("codex-alias", "active-turn-2")
    child_thread = _opaque("codex-alias", "child-thread")
    child_turn = _opaque("codex-alias", "child-turn")
    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        active_first = await repository.observe_thread(
            session_policy_id=session_id,
            thread_identity_key=thread_key,
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=first_turn,
            observed_at=_NOW + timedelta(seconds=1),
        )
        repeated = await repository.observe_thread(
            session_policy_id=session_id,
            thread_identity_key=thread_key,
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=first_turn,
            observed_at=_NOW + timedelta(seconds=2),
        )
        active_second = await repository.observe_thread(
            session_policy_id=session_id,
            thread_identity_key=thread_key,
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=second_turn,
            observed_at=_NOW + timedelta(seconds=3),
        )
        assert active_first.id == thread_id
        assert active_first.activity_generation == 1
        assert repeated.activity_generation == 1
        assert active_second.activity_generation == 2

        with pytest.raises(CodexActivityFenceError):
            await repository.complete_thread_activity(
                thread_activity_id=active_second.id,
                turn_identity_key=first_turn,
                expected_generation=active_first.activity_generation,
                completed_at=_NOW + timedelta(seconds=4),
            )

        completed_thread = await repository.complete_thread_activity(
            thread_activity_id=active_second.id,
            turn_identity_key=second_turn,
            expected_generation=active_second.activity_generation,
            completed_at=_NOW + timedelta(seconds=5),
        )
        assert completed_thread.status == CodexThreadActivityStatus.RECENTLY_SEEN
        assert await db_session.scalar(
            select(CodexSessionPolicy.last_seen_at).where(CodexSessionPolicy.id == session_id)
        ) == _NOW + timedelta(seconds=5)

        await repository.observe_thread(
            session_policy_id=session_id,
            thread_identity_key=child_thread,
            parent_thread_identity_key=thread_key,
            thread_source="subagent",
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=child_turn,
            observed_at=_NOW + timedelta(seconds=6),
        )
        activities = await repository.list_activities(
            tenant_scope=tenant,
            observed_at=_NOW + timedelta(seconds=6),
        )
        assert len(activities) == 1
        activity = activities[0]
        assert activity.activity_id == session_id
        assert activity.session.root_identity_key == policy_key
        assert activity.status == CodexThreadActivityStatus.INFERENCE_ACTIVE
        assert len(activity.threads) == 2
        assert any(thread.thread_source == "subagent" for thread in activity.threads)

        ended = await repository.complete_session_activity(
            session_policy_id=session_id,
            expected_last_seen_at=activity.session.last_seen_at,
            completed_at=_NOW + timedelta(seconds=7),
        )
        assert ended.ended_at == _NOW + timedelta(seconds=7)
        assert (
            await repository.list_activities(
                tenant_scope=tenant,
                observed_at=_NOW + timedelta(seconds=7),
            )
            == ()
        )
        ended_activities = await repository.list_activities(
            tenant_scope=tenant,
            include_ended=True,
            observed_at=_NOW + timedelta(seconds=7),
        )
        assert len(ended_activities) == 1
        assert ended_activities[0].status == CodexThreadActivityStatus.ENDED
        assert (
            await repository.list_activities(
                tenant_scope=tenant,
                include_ended=True,
                recent_activity_seconds=60,
                observed_at=_NOW + timedelta(seconds=68),
            )
            == ()
        )

        resumed = await repository.observe_session(
            tenant_scope=tenant,
            root_identity_key=policy_key,
            observed_at=_NOW + timedelta(seconds=8),
        )
        assert resumed.id == session_id
        assert resumed.ended_at is None
        with pytest.raises(CodexActivityFenceError):
            await repository.complete_session_activity(
                session_policy_id=session_id,
                expected_last_seen_at=activity.session.last_seen_at,
                completed_at=_NOW + timedelta(seconds=9),
            )


@pytest.mark.asyncio
async def test_activity_inventory_ages_stale_threads_and_excludes_stale_sessions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stale_session_id, _, _, stale_policy_key, _ = await _create_session_and_thread(
        session_factory,
        suffix="stale-inventory",
    )
    kept_session_id, _, kept_tenant, kept_policy_key, _ = await _create_session_and_thread(
        session_factory,
        suffix="stale-thread",
    )
    fresh_session_id, _, _, _, _ = await _create_session_and_thread(
        session_factory,
        suffix="fresh-inventory",
    )
    active_turn = _opaque("codex-alias", "stale-active-turn")
    now = _NOW + timedelta(minutes=20)

    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        await repository.observe_thread(
            session_policy_id=stale_session_id,
            thread_identity_key=_opaque("codex-alias", "thread-stale-inventory"),
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=active_turn,
            observed_at=_NOW + timedelta(seconds=1),
        )
        await repository.observe_thread(
            session_policy_id=kept_session_id,
            thread_identity_key=_opaque("codex-alias", "thread-stale-thread"),
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            active_turn_identity_key=active_turn,
            observed_at=_NOW + timedelta(seconds=1),
        )
        await repository.observe_session(
            tenant_scope=kept_tenant,
            root_identity_key=kept_policy_key,
            observed_at=now - timedelta(seconds=30),
        )
        fresh_policy = await db_session.get(CodexSessionPolicy, fresh_session_id)
        assert fresh_policy is not None
        fresh_policy.last_seen_at = now - timedelta(seconds=10)
        fresh_policy.updated_at = now - timedelta(seconds=10)
        await db_session.commit()

        activities = await repository.list_activities(
            limit=10,
            recent_activity_seconds=60,
            observed_at=now,
        )

    assert {activity.session.id for activity in activities} == {kept_session_id, fresh_session_id}
    kept = next(activity for activity in activities if activity.session.id == kept_session_id)
    assert kept.status == CodexThreadActivityStatus.IDLE
    assert all(thread.status != CodexThreadActivityStatus.INFERENCE_ACTIVE for thread in kept.threads)
    assert stale_session_id not in {activity.session.id for activity in activities}
    assert stale_policy_key != kept_policy_key


@pytest.mark.asyncio
async def test_activity_inventory_materializes_only_latest_decision_per_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    sessions: list[tuple[str, str]] = []
    for session_index in range(3):
        session_id, thread_id, _, _, _ = await _create_session_and_thread(
            session_factory,
            suffix=f"decision-scale-{session_index}",
        )
        sessions.append((session_id, thread_id))

    expected_latest: dict[str, str] = {}
    async with session_factory() as db_session:
        rows: list[CodexTurnRiskDecision] = []
        for session_index, (session_id, thread_id) in enumerate(sessions):
            for decision_index in range(40):
                decision_id = str(uuid.uuid4())
                rows.append(
                    CodexTurnRiskDecision(
                        id=decision_id,
                        session_policy_id=session_id,
                        thread_activity_id=thread_id,
                        turn_identity_key=_opaque(
                            "codex-alias",
                            f"scale-turn-{session_index}-{decision_index}",
                        ),
                        content_fingerprint=_fingerprint(f"scale-content-{session_index}-{decision_index}"),
                        state=CodexTurnDecisionState.COMPLETE,
                        verdict=CodexTurnRiskVerdict.ORDINARY,
                        classifier_policy_version="scale-policy",
                        classifier_model="scale-model",
                        claim_token_hash=_fingerprint(f"scale-claim-{session_index}-{decision_index}"),
                        fencing_generation=1,
                        started_at=_NOW + timedelta(seconds=decision_index),
                        updated_at=_NOW + timedelta(seconds=decision_index),
                        completed_at=_NOW + timedelta(seconds=decision_index),
                    )
                )
                if decision_index == 39:
                    expected_latest[session_id] = decision_id
        db_session.add_all(rows)
        await db_session.commit()

    loaded_decisions: list[str] = []

    def record_decision_load(target: CodexTurnRiskDecision, _context: object) -> None:
        loaded_decisions.append(target.id)

    event.listen(CodexTurnRiskDecision, "load", record_decision_load)
    try:
        async with session_factory() as db_session:
            activities = await CodexSessionRepository(db_session).list_activities(
                limit=10,
                observed_at=_NOW + timedelta(seconds=40),
            )
    finally:
        event.remove(CodexTurnRiskDecision, "load", record_decision_load)

    assert len(activities) == 3
    assert len(loaded_decisions) == 3
    assert {
        activity.session.id: activity.latest_decision.id
        for activity in activities
        if activity.latest_decision is not None
    } == expected_latest


@pytest.mark.asyncio
async def test_legacy_decision_history_uses_conservative_session_precedence(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    session_id, thread_id, _, _, _ = await _create_session_and_thread(
        session_factory,
        suffix="legacy-precedence",
    )
    ordinary_id = str(uuid.uuid4())
    risky_id = str(uuid.uuid4())
    async with session_factory() as db_session:
        db_session.add_all(
            [
                CodexTurnRiskDecision(
                    id=risky_id,
                    session_policy_id=session_id,
                    thread_activity_id=thread_id,
                    turn_identity_key=_opaque("codex-alias", "legacy-risky-turn"),
                    content_fingerprint=_fingerprint("legacy-risky-content"),
                    state=CodexTurnDecisionState.COMPLETE,
                    verdict=CodexTurnRiskVerdict.RISKY,
                    classifier_policy_version="legacy-policy",
                    classifier_model="legacy-model",
                    reason_code="cybersecurity_risk",
                    claim_token_hash=_fingerprint("legacy-risky-claim"),
                    fencing_generation=1,
                    started_at=_NOW,
                    updated_at=_NOW,
                    completed_at=_NOW,
                ),
                CodexTurnRiskDecision(
                    id=ordinary_id,
                    session_policy_id=session_id,
                    thread_activity_id=thread_id,
                    turn_identity_key=_opaque("codex-alias", "legacy-newer-ordinary-turn"),
                    content_fingerprint=_fingerprint("legacy-newer-ordinary-content"),
                    state=CodexTurnDecisionState.COMPLETE,
                    verdict=CodexTurnRiskVerdict.ORDINARY,
                    classifier_policy_version="legacy-policy",
                    classifier_model="legacy-model",
                    reason_code="ordinary_request",
                    claim_token_hash=_fingerprint("legacy-newer-ordinary-claim"),
                    fencing_generation=1,
                    started_at=_NOW + timedelta(seconds=10),
                    updated_at=_NOW + timedelta(seconds=10),
                    completed_at=_NOW + timedelta(seconds=10),
                ),
            ]
        )
        await db_session.commit()

    async with session_factory() as db_session:
        repository = CodexSessionRepository(db_session)
        authoritative = await repository.get_session_risk_decision(
            session_policy_id=session_id,
        )
        activities = await repository.list_activities(
            limit=10,
            observed_at=_NOW + timedelta(seconds=20),
        )

    assert authoritative is not None
    assert authoritative.id == risky_id
    activity = next(item for item in activities if item.session.id == session_id)
    assert activity.latest_decision is not None
    assert activity.latest_decision.id == risky_id
