from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from aiohttp import web

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import ACCOUNT_PROVIDER_OPENAI_OAUTH, Account, AccountQualityMonitor, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.quality import FingerprintResult, QualityObservation, QualityState
from app.modules.accounts.quality_probe import AccountQualityProbe
from app.modules.accounts.quality_repository import QualityRepository
from app.modules.accounts.quality_scheduler import AccountQualityScheduler
from app.modules.accounts.repository import AccountsRepository

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 14, 12)


async def create_account(
    account_id="paid",
    *,
    status=AccountStatus.ACTIVE,
    plan="pro",
    provider=ACCOUNT_PROVIDER_OPENAI_OAUTH,
    last_refresh=NOW,
):
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        session.add(
            Account(
                id=account_id,
                email=f"{account_id}@example.invalid",
                plan_type=plan,
                provider_kind=provider,
                status=status,
                last_refresh=last_refresh,
                chatgpt_account_id=f"upstream-{account_id}",
                access_token_encrypted=encryptor.encrypt("test-access"),
                refresh_token_encrypted=encryptor.encrypt("test-refresh"),
                id_token_encrypted=encryptor.encrypt(""),
            )
        )
        await session.commit()


async def claim_account(account_id="paid", now=NOW):
    async with SessionLocal() as session:
        return await QualityRepository(session).claim(account_id, now, 660)


@pytest.mark.asyncio
async def test_only_one_worker_claims_and_expired_worker_cannot_commit(db_setup):
    await create_account()
    claims = await asyncio.gather(claim_account(), claim_account())
    assert sum(claim is not None for claim in claims) == 1
    old = next(claim for claim in claims if claim is not None)
    assert await claim_account(now=NOW + timedelta(minutes=5)) is None
    later = NOW + timedelta(minutes=12)
    new = await claim_account(now=later)
    assert new is not None and new.token != old.token
    observation = QualityObservation(
        checked_at=later,
        candy_answer=29,
        fingerprint=FingerprintResult(model="gpt-5.6-luna", confidence=0.99, valid_samples=3),
    )
    async with SessionLocal() as session:
        assert not await QualityRepository(session).complete(old, observation, later)
    async with SessionLocal() as session:
        assert await QualityRepository(session).complete(new, observation, later)
    async with SessionLocal() as session:
        account = await session.get(Account, "paid")
        monitor = await session.get(AccountQualityMonitor, "paid")
        assert account.status == AccountStatus.PAUSED
        assert monitor.next_check_at == later + timedelta(minutes=30)
        assert QualityState.model_validate_json(monitor.state_json).last.action == "paused"
        assert not await QualityRepository(session).complete(new, observation, later)


@pytest.mark.asyncio
@pytest.mark.parametrize("manual_status", [AccountStatus.ACTIVE, AccountStatus.PAUSED])
async def test_manual_status_invalidates_probe_even_when_status_value_is_unchanged(db_setup, manual_status):
    await create_account(status=AccountStatus.PAUSED)
    claim = await claim_account()
    assert claim is not None
    async with SessionLocal() as session:
        assert await AccountsRepository(session).update_status("paid", manual_status)
    async with SessionLocal() as session:
        assert not await QualityRepository(session).complete(
            claim, QualityObservation(checked_at=NOW, candy_answer=21), NOW
        )
        monitor = await session.get(AccountQualityMonitor, "paid")
        assert monitor.claim_token is None


@pytest.mark.asyncio
async def test_due_selection_excludes_free_provider_and_unavailable_accounts(db_setup):
    await create_account()
    await create_account("paused", status=AccountStatus.PAUSED)
    await create_account("free", plan="free")
    await create_account("provider", provider="api_key")
    await create_account("limited", status=AccountStatus.RATE_LIMITED)
    await create_account("dead", status=AccountStatus.DEACTIVATED)
    async with SessionLocal() as session:
        assert set(await QualityRepository(session).due_ids(NOW, limit=20)) == {"paid", "paused"}
    for account_id in ("free", "provider", "limited", "dead"):
        assert await claim_account(account_id) is None


@pytest.mark.asyncio
async def test_api_exposes_monitor_state_without_probe_side_effects(async_client):
    await create_account()
    claim = await claim_account()
    async with SessionLocal() as session:
        assert await QualityRepository(session).complete(
            claim, QualityObservation(checked_at=NOW, candy_answer=21), NOW
        )
    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    quality = response.json()["accounts"][0]["quality"]
    assert quality["enabled"] is False
    assert quality["eligible"] is True
    assert quality["label"] == "smart"
    assert quality["last"]["candyAnswer"] == 21
    assert quality["last"]["checkedAt"].endswith("Z")
    assert quality["nextCheckAt"] is None


@pytest.mark.asyncio
async def test_stored_format_failure_is_degraded_without_rewriting_history_or_account(async_client):
    await create_account(status=AccountStatus.PAUSED)
    observation = {
        "checked_at": NOW.isoformat(),
        "candy_answer": None,
        "error": "Candy answer was not an unambiguous 21 or 29",
    }
    stored = json.dumps({"label": "smart", "last": observation, "history": [observation]})
    due = NOW + timedelta(hours=2)
    async with SessionLocal() as session:
        session.add(AccountQualityMonitor(account_id="paid", state_json=stored, next_check_at=due))
        await session.commit()
    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    account = response.json()["accounts"][0]
    assert account["status"] == "paused"
    quality = account["quality"]
    assert quality["label"] == "degraded"
    for entry in [quality["last"], *quality["history"]]:
        assert entry["candyAnswer"] == "invalid"
        assert entry["error"] is None
        assert entry["fingerprint"] is None
        assert entry["action"] is None
    async with SessionLocal() as session:
        record = await session.get(AccountQualityMonitor, "paid")
        assert record.state_json == stored
        assert record.next_check_at == due
        assert record.claim_token is None


@pytest.mark.asyncio
async def test_persisted_recovery_schedule_survives_new_sessions_and_reactivates_only_at_thirty_minutes(db_setup):
    await create_account(status=AccountStatus.PAUSED)
    for minutes in (0, 10, 20, 30):
        now = NOW + timedelta(minutes=minutes)
        if minutes:
            assert await claim_account(now=now - timedelta(seconds=1)) is None
        claim = await claim_account(now=now)
        assert claim is not None
        observation = QualityObservation(
            checked_at=now,
            candy_answer=21,
            fingerprint=FingerprintResult(model="gpt-6-astra", confidence=0.99, valid_samples=3)
            if minutes == 30
            else None,
        )
        async with SessionLocal() as session:
            assert await QualityRepository(session).complete(claim, observation, now)
        async with SessionLocal() as session:
            account = await session.get(Account, "paid")
            record = await session.get(AccountQualityMonitor, "paid")
            assert account.status == (AccountStatus.ACTIVE if minutes == 30 else AccountStatus.PAUSED)
            assert record.next_check_at == now + timedelta(minutes=60 if minutes == 30 else 10)
    async with SessionLocal() as session:
        state = QualityState.model_validate_json((await session.get(AccountQualityMonitor, "paid")).state_json)
        assert [item.action for item in state.history] == [None, None, None, "activated"]


@pytest.mark.asyncio
async def test_eligibility_change_and_expiry_fence_results_without_replacement_worker(db_setup):
    await create_account()
    claim = await claim_account()
    observation = QualityObservation(
        checked_at=NOW,
        candy_answer=29,
        fingerprint=FingerprintResult(model="gpt-5.6-luna", confidence=1, valid_samples=3),
    )
    async with SessionLocal() as session:
        assert not await QualityRepository(session).complete(claim, observation, NOW + timedelta(minutes=12))
    claim = await claim_account(now=NOW + timedelta(minutes=12))
    async with SessionLocal() as session:
        account = await session.get(Account, "paid")
        account.plan_type = "free"
        await session.commit()
    async with SessionLocal() as session:
        assert not await QualityRepository(session).complete(claim, observation, NOW + timedelta(minutes=12))
        assert (await session.get(Account, "paid")).status == AccountStatus.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "answer", "detector_result"),
    [
        (AccountStatus.ACTIVE, 21, "unused"),
        (AccountStatus.PAUSED, 29, "unused"),
        (AccountStatus.ACTIVE, 29, "luna"),
        (AccountStatus.ACTIVE, 29, "incomplete"),
        (AccountStatus.ACTIVE, 29, "error"),
        (AccountStatus.PAUSED, 21, "astra"),
        (AccountStatus.PAUSED, 21, "error"),
        (AccountStatus.PAUSED, "29。", "unused"),
        (AccountStatus.PAUSED, "21。", "unused"),
        (AccountStatus.ACTIVE, "答案是29", "luna"),
        (AccountStatus.ACTIVE, "", "incomplete"),
        (AccountStatus.ACTIVE, r"\boxed{29}", "error"),
    ],
)
async def test_isolated_backend_probes_only_before_status_switch(
    app_instance, monkeypatch, status, answer, detector_result
):
    requests = []

    async def respond(request):
        payload = await request.json()
        assert request.headers["chatgpt-account-id"] == "upstream-paid"
        assert request.headers["authorization"] == "Bearer test-access"
        assert payload["model"] == "gpt-6-astra"
        requests.append(payload["reasoning"]["effort"])
        output = str(answer) if payload["reasoning"]["effort"] == "high" else "123 45 67"
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_probe",
                "status": "completed",
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": output}]}
                ],
            },
        }
        return web.Response(text="data: " + json.dumps(event) + "\n\n", content_type="text/event-stream")

    upstream = web.Application()
    upstream.router.add_post("/backend-api/codex/responses", respond)
    runner = web.AppRunner(upstream)
    await runner.setup()
    upstream_socket = socket.socket()
    upstream_socket.bind(("127.0.0.1", 0))
    upstream_port = upstream_socket.getsockname()[1]
    await web.SockSite(runner, upstream_socket).start()
    monkeypatch.setenv("CODEX_LB_UPSTREAM_BASE_URL", f"http://127.0.0.1:{upstream_port}/backend-api")
    monkeypatch.setenv("CODEX_LB_UPSTREAM_EGRESS_MODE", "direct")
    monkeypatch.setenv("CODEX_LB_ACCOUNT_QUALITY_MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    await create_account(status=status, last_refresh=utcnow())
    if status == AccountStatus.PAUSED and answer == 21:
        now = utcnow()
        state = QualityState(
            label="smart",
            recovery_started_at=now - timedelta(minutes=30),
            recovery_passes=2,
            last=QualityObservation(checked_at=now - timedelta(minutes=10), candy_answer=21),
        )
        async with SessionLocal() as session:
            session.add(AccountQualityMonitor(account_id="paid", state_json=state.model_dump_json(), next_check_at=now))
            await session.commit()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {2455, 2456} and upstream_port not in {2455, 2456}
    server = uvicorn.Server(uvicorn.Config(app_instance, host="127.0.0.1", port=port, log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if serving.done():
                    await serving
                    pytest.fail("isolated backend failed to start")
                await asyncio.sleep(0.01)
        monkeypatch.setenv("CODEX_LB_ACCOUNT_QUALITY_MONITOR_ENABLED", "true")
        get_settings.cache_clear()

        def classify(challenges, texts):
            assert detector_result != "unused", "Routine checks must not fingerprint"
            if detector_result == "error":
                raise RuntimeError("test detector unavailable")
            return FingerprintResult(
                model="gpt-6-astra" if detector_result == "astra" else "gpt-5.6-luna",
                confidence=0.99,
                valid_samples=2 if detector_result == "incomplete" else 3,
            )

        detector = SimpleNamespace(
            templates=[],
            library=SimpleNamespace(generate_challenges=lambda _: [{"prompt": "numbers", "expected_count": 300}] * 3),
            classify=classify,
        )
        scheduler = AccountQualityScheduler()
        scheduler._probe = AccountQualityProbe(detector)
        await scheduler.run_once()
        await scheduler.run_once()
        assert requests == (["high"] if detector_result == "unused" else ["high", "low", "low", "low"])
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            assert (await client.get("/health/live")).status_code == 200
            assert (await client.get("/api/dashboard/bridge-runtime")).status_code == 200
            response = await client.get("/api/accounts")
            assert response.status_code == 200
            account = response.json()["accounts"][0]
            expected_status = {"luna": "paused", "astra": "active"}.get(detector_result, status.value)
            assert account["status"] == expected_status
            assert account["quality"]["label"] == ("smart" if answer == 21 else "degraded")
            last = account["quality"]["last"]
            assert last["candyAnswer"] == (answer if answer in (21, 29) else "invalid")
            assert last["action"] == {"luna": "paused", "astra": "activated"}.get(detector_result)
            assert bool(last["error"]) is (detector_result in {"incomplete", "error"})
            if detector_result == "unused":
                assert last["fingerprint"] is None
        print(
            f"quality preflight backend={port} upstream={upstream_port}: "
            f"{status.value}/{answer}/{detector_result} passed"
        )
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        listener.close()
        await runner.cleanup()
