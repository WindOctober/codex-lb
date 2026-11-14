from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text, update

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import (
    LEGACY_STICKY_TENANT_ID,
    Account,
    AccountStatus,
    CodexSessionPolicy,
    StickySession,
    StickySessionKind,
)
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.sticky_repository import StickySessionsRepository

pytestmark = pytest.mark.integration


def _account(account_id: str) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=account_id,
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt(f"access-{account_id}"),
        refresh_token_encrypted=encryptor.encrypt(f"refresh-{account_id}"),
        id_token_encrypted=encryptor.encrypt(f"id-{account_id}"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


async def _create_accounts(*account_ids: str) -> None:
    async with SessionLocal() as session:
        repository = AccountsRepository(session)
        for account_id in account_ids:
            await repository.upsert(_account(account_id))


@pytest.mark.asyncio
async def test_repository_keys_get_upsert_list_and_delete_by_tenant(db_setup) -> None:
    del db_setup
    await _create_accounts("tenant-account-a", "tenant-account-b")

    async with SessionLocal() as session:
        repository = StickySessionsRepository(session)
        await repository.upsert(
            "shared-key",
            "tenant-account-a",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:a",
        )
        await repository.upsert(
            "shared-key",
            "tenant-account-b",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:b",
        )

        assert (
            await repository.get_account_id(
                "shared-key",
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id="tenant:a",
            )
            == "tenant-account-a"
        )
        assert (
            await repository.get_account_id(
                "shared-key",
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id="tenant:b",
            )
            == "tenant-account-b"
        )
        assert await repository.get_account_id("shared-key", kind=StickySessionKind.CODEX_SESSION) is None

        tenant_a_rows = await repository.list_entries(tenant_id="tenant:a")
        all_rows = await repository.list_entries(tenant_id=None)
        assert [(row.sticky_session.tenant_id, row.sticky_session.account_id) for row in tenant_a_rows] == [
            ("tenant:a", "tenant-account-a")
        ]
        assert {(row.sticky_session.tenant_id, row.sticky_session.account_id) for row in all_rows} == {
            ("tenant:a", "tenant-account-a"),
            ("tenant:b", "tenant-account-b"),
        }

        assert await repository.delete(
            "shared-key",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:a",
        )
        assert (
            await repository.get_account_id(
                "shared-key",
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id="tenant:b",
            )
            == "tenant-account-b"
        )


@pytest.mark.asyncio
async def test_repository_defaults_legacy_callers_to_legacy_namespace(db_setup) -> None:
    del db_setup
    await _create_accounts("legacy-account")

    async with SessionLocal() as session:
        repository = StickySessionsRepository(session)
        row = await repository.upsert(
            "legacy-key",
            "legacy-account",
            kind=StickySessionKind.PROMPT_CACHE,
        )

        assert row.tenant_id == LEGACY_STICKY_TENANT_ID
        assert await repository.get_account_id("legacy-key", kind=StickySessionKind.PROMPT_CACHE) == "legacy-account"
        assert await repository.list_scoped_entry_identifiers(tenant_id=LEGACY_STICKY_TENANT_ID) == [
            (LEGACY_STICKY_TENANT_ID, "legacy-key", StickySessionKind.PROMPT_CACHE)
        ]


@pytest.mark.asyncio
async def test_bulk_delete_uses_tenant_key_kind_tuple(db_setup) -> None:
    del db_setup
    await _create_accounts("bulk-account")

    async with SessionLocal() as session:
        repository = StickySessionsRepository(session)
        for tenant_id in ("tenant:a", "tenant:b"):
            await repository.upsert(
                "bulk-key",
                "bulk-account",
                kind=StickySessionKind.STICKY_THREAD,
                tenant_id=tenant_id,
            )

        deleted = await repository.delete_scoped_entries(
            [("tenant:a", "bulk-key", StickySessionKind.STICKY_THREAD)],
        )

        assert deleted == [("tenant:a", "bulk-key", StickySessionKind.STICKY_THREAD)]
        assert (
            await repository.get_entry(
                "bulk-key",
                kind=StickySessionKind.STICKY_THREAD,
                tenant_id="tenant:a",
            )
            is None
        )
        assert (
            await repository.get_entry(
                "bulk-key",
                kind=StickySessionKind.STICKY_THREAD,
                tenant_id="tenant:b",
            )
            is not None
        )


@pytest.mark.asyncio
async def test_legacy_adoption_requires_exact_validated_binding_and_never_overwrites(db_setup) -> None:
    del db_setup
    await _create_accounts("adopt-account-a", "adopt-account-b")

    async with SessionLocal() as session:
        repository = StickySessionsRepository(session)
        await repository.upsert(
            "legacy-raw-key",
            "adopt-account-a",
            kind=StickySessionKind.CODEX_SESSION,
        )

        assert (
            await repository.get_adoptable_legacy_account_id(
                "canonical-key",
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id="tenant:adopted",
                legacy_key="legacy-raw-key",
            )
            == "adopt-account-a"
        )

        rejected = await repository.adopt_validated_legacy_binding(
            "canonical-key",
            "adopt-account-b",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:adopted",
            legacy_key="legacy-raw-key",
        )
        assert rejected is None
        assert (
            await repository.get_entry(
                "canonical-key",
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id="tenant:adopted",
            )
            is None
        )

        adopted = await repository.adopt_validated_legacy_binding(
            "canonical-key",
            "adopt-account-a",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:adopted",
            legacy_key="legacy-raw-key",
        )
        assert adopted is not None
        assert adopted.tenant_id == "tenant:adopted"
        assert adopted.account_id == "adopt-account-a"
        assert (
            await repository.get_account_id(
                "legacy-raw-key",
                kind=StickySessionKind.CODEX_SESSION,
            )
            == "adopt-account-a"
        )

        await repository.upsert(
            "conflict-key",
            "adopt-account-a",
            kind=StickySessionKind.CODEX_SESSION,
        )
        await repository.upsert(
            "conflict-key",
            "adopt-account-b",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:occupied",
        )
        conflict = await repository.adopt_validated_legacy_binding(
            "conflict-key",
            "adopt-account-a",
            kind=StickySessionKind.CODEX_SESSION,
            tenant_id="tenant:occupied",
        )
        assert conflict is None
        assert (
            await repository.get_account_id(
                "conflict-key",
                kind=StickySessionKind.CODEX_SESSION,
                tenant_id="tenant:occupied",
            )
            == "adopt-account-b"
        )

        policy_count = await session.scalar(select(func.count()).select_from(CodexSessionPolicy))
        assert policy_count == 0
        sticky_rows = await session.execute(
            select(StickySession.tenant_id, StickySession.key).where(
                StickySession.key.in_({"legacy-raw-key", "canonical-key"})
            )
        )
        assert set(sticky_rows.all()) == {
            (LEGACY_STICKY_TENANT_ID, "legacy-raw-key"),
            ("tenant:adopted", "canonical-key"),
        }


@pytest.mark.asyncio
async def test_legacy_adoption_is_bounded_to_supported_kinds_and_prompt_cache_ttl(db_setup) -> None:
    del db_setup
    await _create_accounts("bounded-legacy-account")

    async with SessionLocal() as session:
        repository = StickySessionsRepository(session)
        await repository.upsert(
            "stale-prompt-cache",
            "bounded-legacy-account",
            kind=StickySessionKind.PROMPT_CACHE,
        )
        await session.execute(
            update(StickySession)
            .where(
                StickySession.tenant_id == LEGACY_STICKY_TENANT_ID,
                StickySession.key == "stale-prompt-cache",
                StickySession.kind == StickySessionKind.PROMPT_CACHE,
            )
            .values(updated_at=utcnow() - timedelta(minutes=31))
        )
        await session.commit()

        assert (
            await repository.get_adoptable_legacy_account_id(
                "stale-prompt-cache",
                kind=StickySessionKind.PROMPT_CACHE,
                tenant_id="tenant:bounded",
                max_age_seconds=30 * 60,
            )
            is None
        )
        assert (
            await repository.adopt_validated_legacy_binding(
                "stale-prompt-cache",
                "bounded-legacy-account",
                kind=StickySessionKind.PROMPT_CACHE,
                tenant_id="tenant:bounded",
                max_age_seconds=30 * 60,
            )
            is None
        )
        assert (
            await repository.get_adoptable_legacy_account_id(
                "sticky-thread-key",
                kind=StickySessionKind.STICKY_THREAD,
                tenant_id="tenant:bounded",
            )
            is None
        )
        with pytest.raises(ValueError, match="not supported"):
            await repository.adopt_validated_legacy_binding(
                "sticky-thread-key",
                "bounded-legacy-account",
                kind=StickySessionKind.STICKY_THREAD,
                tenant_id="tenant:bounded",
            )
        with pytest.raises(ValueError, match="non-negative integer"):
            await repository.get_adoptable_legacy_account_id(
                "stale-prompt-cache",
                kind=StickySessionKind.PROMPT_CACHE,
                tenant_id="tenant:bounded",
                max_age_seconds=-1,
            )
        with pytest.raises(ValueError, match="non-negative integer"):
            await repository.adopt_validated_legacy_binding(
                "stale-prompt-cache",
                "bounded-legacy-account",
                kind=StickySessionKind.PROMPT_CACHE,
                tenant_id="tenant:bounded",
                max_age_seconds=True,
            )


@pytest.mark.asyncio
async def test_postgresql_legacy_adoption_uses_non_utc_database_clock(db_setup) -> None:
    del db_setup
    async with SessionLocal() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL timezone contract")

    await _create_accounts("postgres-clock-account")
    async with SessionLocal() as session:
        repository = StickySessionsRepository(session)
        await session.execute(text("SET LOCAL TIME ZONE 'Asia/Taipei'"))
        await session.execute(
            text(
                """
                INSERT INTO sticky_sessions
                    (tenant_id, key, kind, account_id, created_at, updated_at)
                VALUES
                    (:tenant_id, 'pg-stale-cache', 'prompt_cache', :account_id,
                     CURRENT_TIMESTAMP, CURRENT_TIMESTAMP - INTERVAL '31 minutes')
                """
            ),
            {
                "tenant_id": LEGACY_STICKY_TENANT_ID,
                "account_id": "postgres-clock-account",
            },
        )
        assert await session.scalar(text("SHOW TIME ZONE")) == "Asia/Taipei"
        assert (
            await repository.get_adoptable_legacy_account_id(
                "pg-stale-cache",
                kind=StickySessionKind.PROMPT_CACHE,
                tenant_id="tenant:postgres-clock",
                max_age_seconds=30 * 60,
            )
            is None
        )
        assert (
            await repository.adopt_validated_legacy_binding(
                "pg-stale-cache",
                "postgres-clock-account",
                kind=StickySessionKind.PROMPT_CACHE,
                tenant_id="tenant:postgres-clock",
                max_age_seconds=30 * 60,
            )
            is None
        )
