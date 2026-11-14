from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.utils.time import utcnow
from app.db.models import Base, HttpBridgeSessionAlias, HttpBridgeSessionState
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeLookup, DurableBridgeSessionCoordinator

pytestmark = pytest.mark.unit


@pytest.fixture
async def async_session_factory() -> AsyncIterator[Callable[[], AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    def get_session() -> AsyncSession:
        return session_maker()

    yield get_session

    await engine.dispose()


@pytest.fixture
async def coordinator(async_session_factory: Callable[[], AsyncSession]) -> DurableBridgeSessionCoordinator:
    return DurableBridgeSessionCoordinator(async_session_factory)


@pytest.mark.asyncio
async def test_durable_bridge_lookup_prefers_turn_state_then_previous_response_then_session_header(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-123",
        api_key_id="key-1",
        instance_id="instance-a",
        lease_ttl_seconds=120.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )
    await coordinator.register_session_header(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        session_header="sid-123",
    )
    await coordinator.register_turn_state(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        turn_state="http_turn_1",
        lease_ttl_seconds=120.0,
    )
    await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_1",
        lease_ttl_seconds=120.0,
    )

    by_turn = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-1",
        api_key_id="key-1",
        turn_state="http_turn_1",
        session_header="sid-other",
        previous_response_id="resp_other",
    )
    assert by_turn is not None
    assert by_turn.canonical_kind == "session_header"
    assert by_turn.canonical_key == "sid-123"

    by_previous = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-1",
        api_key_id="key-1",
        turn_state=None,
        session_header="sid-other",
        previous_response_id="resp_1",
    )
    assert by_previous is not None
    assert by_previous.canonical_key == "sid-123"

    by_session = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-1",
        api_key_id="key-1",
        turn_state=None,
        session_header="sid-123",
        previous_response_id=None,
    )
    assert by_session is not None
    assert by_session.canonical_key == "sid-123"


@pytest.mark.asyncio
async def test_durable_bridge_claim_fences_previous_same_instance_owner(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-123",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_1",
        latest_response_id="resp_1",
        allow_takeover=True,
    )

    renewed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-123",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_2",
        latest_response_id="resp_2",
        allow_takeover=True,
    )

    assert renewed.session_id == claimed.session_id
    assert renewed.owner_epoch == claimed.owner_epoch + 1
    assert renewed.latest_turn_state == "http_turn_2"
    assert renewed.latest_response_id == "resp_2"

    stale_renewal = await coordinator.renew_live_session(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        lease_ttl_seconds=60.0,
        latest_turn_state="http_turn_stale",
    )
    assert stale_renewal is None

    await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_stale_owner",
        lease_ttl_seconds=60.0,
    )
    stale_alias = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-stale-owner",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id="resp_stale_owner",
    )
    assert stale_alias is None

    stale_release = await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=False,
    )
    assert stale_release is not None
    assert stale_release.owner_instance_id == "instance-a"
    assert stale_release.owner_epoch == renewed.owner_epoch


@pytest.mark.asyncio
async def test_durable_bridge_claim_cas_survives_release_after_owner_read(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'claim-release-race.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    owner_read = asyncio.Event()
    continue_claim = asyncio.Event()

    class PausingClaimSession(AsyncSession):
        _owner_read_paused = False

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            result = await super().execute(*args, **kwargs)
            if not self._owner_read_paused:
                self._owner_read_paused = True
                # SQLite does not honor SELECT ... FOR UPDATE. End the read
                # transaction while preserving the loaded ORM snapshot, then
                # let the retiring owner commit before claim resumes.
                await self.commit()
                owner_read.set()
                await continue_claim.wait()
            return result

    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    pausing_session_maker = async_sessionmaker(
        engine,
        class_=PausingClaimSession,
        expire_on_commit=False,
    )
    coordinator = DurableBridgeSessionCoordinator(session_maker)
    pausing_coordinator = DurableBridgeSessionCoordinator(pausing_session_maker)
    replacement_task: asyncio.Task[DurableBridgeLookup] | None = None
    try:
        claimed = await coordinator.claim_live_session(
            session_key_kind="prompt_cache",
            session_key_value="claim-release-race",
            api_key_id=None,
            instance_id="instance-a",
            lease_ttl_seconds=60.0,
            account_id="acc-1",
            model="gpt-5.4",
            service_tier=None,
            latest_turn_state=None,
            latest_response_id=None,
            allow_takeover=True,
        )

        replacement_task = asyncio.create_task(
            pausing_coordinator.claim_live_session(
                session_key_kind="prompt_cache",
                session_key_value="claim-release-race",
                api_key_id=None,
                instance_id="instance-a",
                lease_ttl_seconds=60.0,
                account_id="acc-1",
                model="gpt-5.4",
                service_tier=None,
                latest_turn_state=None,
                latest_response_id=None,
                allow_takeover=True,
            )
        )
        await asyncio.wait_for(owner_read.wait(), timeout=1.0)

        released = await coordinator.release_live_session(
            session_id=claimed.session_id,
            instance_id="instance-a",
            owner_epoch=claimed.owner_epoch,
            draining=False,
        )
        assert released is not None
        assert released.owner_instance_id is None
        assert released.owner_epoch == claimed.owner_epoch

        continue_claim.set()
        replacement = await asyncio.wait_for(replacement_task, timeout=1.0)

        assert replacement.session_id == claimed.session_id
        assert replacement.owner_instance_id == "instance-a"
        assert replacement.owner_epoch == claimed.owner_epoch + 1
        assert replacement.state == HttpBridgeSessionState.ACTIVE
    finally:
        continue_claim.set()
        if replacement_task is not None and not replacement_task.done():
            replacement_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await replacement_task
        await engine.dispose()


@pytest.mark.asyncio
async def test_durable_bridge_registers_latest_input_metadata(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-input-metadata",
        api_key_id="key-1",
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_1",
        latest_response_id=None,
        allow_takeover=True,
    )

    await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_input_metadata",
        lease_ttl_seconds=60.0,
        input_item_count=3,
        input_full_fingerprint="a" * 64,
    )

    lookup = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="sid-input-metadata",
        api_key_id="key-1",
        turn_state=None,
        session_header=None,
        previous_response_id="resp_input_metadata",
    )

    assert lookup is not None
    assert lookup.latest_response_id == "resp_input_metadata"
    assert lookup.latest_input_item_count == 3
    assert lookup.latest_input_full_fingerprint == "a" * 64

    await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_without_input_metadata",
        lease_ttl_seconds=60.0,
    )

    lookup_without_metadata = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="sid-input-metadata",
        api_key_id="key-1",
        turn_state=None,
        session_header=None,
        previous_response_id="resp_without_input_metadata",
    )

    assert lookup_without_metadata is not None
    assert lookup_without_metadata.latest_response_id == "resp_without_input_metadata"
    assert lookup_without_metadata.latest_input_item_count is None
    assert lookup_without_metadata.latest_input_full_fingerprint is None


@pytest.mark.asyncio
async def test_durable_bridge_claim_takes_over_after_release(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-123",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id="resp_1",
        allow_takeover=True,
    )
    await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=True,
    )

    taken_over = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-123",
        api_key_id=None,
        instance_id="instance-b",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_2",
        latest_response_id="resp_2",
        allow_takeover=True,
    )

    assert taken_over.session_id == claimed.session_id
    assert taken_over.owner_instance_id == "instance-b"
    assert taken_over.owner_epoch == claimed.owner_epoch + 1
    assert taken_over.latest_response_id == "resp_2"


@pytest.mark.asyncio
async def test_durable_bridge_release_without_draining_marks_session_closed(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-closed",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_1",
        latest_response_id="resp_1",
        allow_takeover=True,
    )

    released = await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=False,
    )

    assert released is not None
    assert released.state == "closed"
    assert released.owner_instance_id is None

    reclaimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-closed",
        api_key_id=None,
        instance_id="instance-b",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_2",
        latest_response_id="resp_2",
        allow_takeover=True,
    )

    assert reclaimed.owner_instance_id == "instance-b"
    assert reclaimed.latest_response_id == "resp_2"


@pytest.mark.asyncio
async def test_durable_bridge_takeover_clears_stale_recovery_anchor_for_fresh_session(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-reset",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_old",
        latest_response_id="resp_old",
        allow_takeover=True,
    )
    await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=False,
    )

    reclaimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-reset",
        api_key_id=None,
        instance_id="instance-b",
        lease_ttl_seconds=60.0,
        account_id="acc-2",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )

    assert reclaimed.owner_instance_id == "instance-b"
    assert reclaimed.latest_turn_state is None
    assert reclaimed.latest_response_id is None


@pytest.mark.asyncio
async def test_durable_bridge_takeover_preserves_existing_anchor_when_replacement_has_none(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-preserve",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_old",
        latest_response_id="resp_old",
        allow_takeover=True,
    )
    await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=True,
    )

    reclaimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-preserve",
        api_key_id=None,
        instance_id="instance-b",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )

    assert reclaimed.owner_instance_id == "instance-b"
    assert reclaimed.latest_turn_state == "http_turn_old"
    assert reclaimed.latest_response_id == "resp_old"


@pytest.mark.asyncio
async def test_durable_bridge_takeover_with_account_change_clears_stale_aliases(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-alias-reset",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_old",
        latest_response_id="resp_old",
        allow_takeover=True,
    )
    await coordinator.register_turn_state(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        turn_state="http_turn_old",
        lease_ttl_seconds=60.0,
    )
    await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_old",
        lease_ttl_seconds=60.0,
    )
    await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=True,
    )

    reclaimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-alias-reset",
        api_key_id=None,
        instance_id="instance-b",
        lease_ttl_seconds=60.0,
        account_id="acc-2",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )

    assert reclaimed.owner_instance_id == "instance-b"
    assert reclaimed.latest_turn_state is None
    assert reclaimed.latest_response_id is None

    stale_by_turn_state = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-1",
        api_key_id=None,
        turn_state="http_turn_old",
        session_header=None,
        previous_response_id=None,
    )
    stale_by_previous_response = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-1",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id="resp_old",
    )
    by_canonical_key = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="sid-alias-reset",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=None,
    )

    assert stale_by_turn_state is None
    assert stale_by_previous_response is None
    assert by_canonical_key is not None
    assert by_canonical_key.account_id == "acc-2"


@pytest.mark.asyncio
async def test_durable_bridge_lookup_active_lease_survives_request_lookup(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="turn_state_header",
        session_key_value="http_turn_1",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_1",
        latest_response_id="resp_1",
        allow_takeover=True,
    )
    assert claimed.lease_expires_at is not None
    assert claimed.lease_expires_at > utcnow() - timedelta(seconds=1)

    lookup = await coordinator.lookup_request_targets(
        session_key_kind="turn_state_header",
        session_key_value="http_turn_1",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=None,
    )

    assert lookup is not None
    assert lookup.owner_instance_id == "instance-a"
    assert lookup.latest_response_id == "resp_1"
    assert lookup.lease_is_active(now=utcnow()) is True


def test_durable_bridge_lookup_compares_aware_lease_with_naive_utc_now() -> None:
    lookup = DurableBridgeLookup(
        session_id="timezone-lookup",
        canonical_kind="session_header",
        canonical_key="timezone-key",
        api_key_scope="__anonymous__",
        account_id=None,
        owner_instance_id="instance-a",
        owner_epoch=1,
        lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        state=HttpBridgeSessionState.ACTIVE,
        latest_turn_state=None,
        latest_response_id=None,
    )

    assert lookup.lease_is_active(now=utcnow()) is True


@pytest.mark.asyncio
async def test_durable_bridge_lookup_falls_back_to_latest_turn_state_when_alias_missing(
    coordinator: DurableBridgeSessionCoordinator,
    async_session_factory: Callable[[], AsyncSession],
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value="thread-123",
        api_key_id="key-1",
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )
    await coordinator.register_turn_state(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        turn_state="http_turn_restart",
        lease_ttl_seconds=60.0,
    )
    await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=True,
    )
    async with async_session_factory() as session:
        await session.execute(
            delete(HttpBridgeSessionAlias).where(
                HttpBridgeSessionAlias.session_id == claimed.session_id,
                HttpBridgeSessionAlias.alias_kind == "turn_state",
            )
        )
        await session.commit()

    lookup = await coordinator.lookup_request_targets(
        session_key_kind="turn_state_header",
        session_key_value="http_turn_restart",
        api_key_id="key-1",
        turn_state="http_turn_restart",
        session_header=None,
        previous_response_id=None,
    )

    assert lookup is not None
    assert lookup.canonical_kind == "prompt_cache"
    assert lookup.canonical_key == "thread-123"
    assert lookup.state == "draining"


@pytest.mark.asyncio
async def test_durable_bridge_lookup_falls_back_to_latest_response_id_when_alias_missing(
    coordinator: DurableBridgeSessionCoordinator,
    async_session_factory: Callable[[], AsyncSession],
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value="thread-123",
        api_key_id="key-1",
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )
    await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_restart",
        lease_ttl_seconds=60.0,
    )
    await coordinator.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=True,
    )
    async with async_session_factory() as session:
        await session.execute(
            delete(HttpBridgeSessionAlias).where(
                HttpBridgeSessionAlias.session_id == claimed.session_id,
                HttpBridgeSessionAlias.alias_kind == "previous_response_id",
            )
        )
        await session.commit()

    lookup = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-123",
        api_key_id="key-1",
        turn_state=None,
        session_header=None,
        previous_response_id="resp_restart",
    )

    assert lookup is not None
    assert lookup.canonical_kind == "prompt_cache"
    assert lookup.canonical_key == "thread-123"
    assert lookup.state == "draining"


@pytest.mark.asyncio
async def test_mark_instance_draining_keeps_current_owner_lease_active(
    coordinator: DurableBridgeSessionCoordinator,
) -> None:
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-draining",
        api_key_id=None,
        instance_id="instance-a",
        lease_ttl_seconds=60.0,
        account_id="acc-1",
        model="gpt-5.4",
        service_tier=None,
        latest_turn_state="http_turn_1",
        latest_response_id="resp_1",
        allow_takeover=True,
    )

    updated = await coordinator.mark_instance_draining(instance_id="instance-a")
    assert updated == 1

    lookup = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="sid-draining",
        api_key_id=None,
        turn_state=None,
        session_header="sid-draining",
        previous_response_id=None,
    )

    assert lookup is not None
    assert lookup.state == "draining"
    assert lookup.owner_instance_id == "instance-a"
    assert lookup.lease_expires_at == claimed.lease_expires_at
    assert lookup.lease_is_active(now=utcnow()) is True
