from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.modules.dashboard.reset_trackers import (
    ResetTrackersService,
    get_reset_trackers_service,
    parse_codex_resets_json,
    parse_reset_gemini_payloads,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_dashboard_reset_trackers_endpoint_returns_camel_case_and_partial_errors(
    async_client,
    db_setup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []

    async def fake_codex(now: datetime):
        calls.append(True)
        return parse_codex_resets_json(
            {
                "scheduled": {
                    "tweet_id": "101",
                    "display_text": "全球重置明天大约 4pm PST",
                    "scheduled_for": "2026-12-02T00:00:00Z",
                    "reset_type": "regular",
                    "tweet_url": "https://x.com/thsottiaux/status/101",
                },
                "watch": None,
                "events": [
                    {
                        "announced_at": "2026-11-26T07:26:16Z",
                        "reset_type": "banked",
                        "display_text": "预存重置已上线",
                    }
                ],
                "stats": {"total": 74, "avg_interval_days": 6.0},
            },
            fetched_at=datetime(2026, 12, 1, 9, 30, 0, tzinfo=timezone.utc),
        )

    async def fake_gemini_ok(now: datetime):
        return parse_reset_gemini_payloads(
            {
                "last_reset_at": "2026-12-01T06:19:52Z",
                "last_reset_scope": "all",
                "resets_tracked": 18,
                "average_gap_days": 11.4,
            },
            None,
            fetched_at=datetime(2026, 12, 1, 9, 30, 0, tzinfo=timezone.utc),
        )

    isolated_service = ResetTrackersService(ttl_seconds=300.0)
    monkeypatch.setattr("app.modules.dashboard.reset_trackers._fetch_codex_tracker", fake_codex)
    monkeypatch.setattr("app.modules.dashboard.reset_trackers._fetch_gemini_tracker", fake_gemini_ok)
    async_client._transport.app.dependency_overrides[get_reset_trackers_service] = lambda: isolated_service
    try:
        resp = await async_client.get("/api/dashboard/reset-trackers")
        assert resp.status_code == 200
        body = resp.json()
        assert body["codex"]["status"] == "ok"
        assert body["codex"]["lastReset"]["resetType"] == "banked"
        assert body["codex"]["upcoming"]["kind"] == "scheduled"
        assert body["codex"]["upcoming"]["targetAt"] == "2026-12-02T00:00:00Z"
        assert body["gemini"]["status"] == "ok"
        assert body["gemini"]["secondaryClock"]["nextResetAt"].endswith("Z")
        assert len(calls) == 1

        # Cached second call
        resp_cached = await async_client.get("/api/dashboard/reset-trackers")
        assert resp_cached.status_code == 200
        assert len(calls) == 1

        # Force refresh when gemini fails -> serves stale gemini snapshot without failing 200
        async def fake_gemini_fail(now: datetime):
            raise RuntimeError("upstream timeout")

        monkeypatch.setattr("app.modules.dashboard.reset_trackers._fetch_gemini_tracker", fake_gemini_fail)
        resp_refresh = await async_client.get("/api/dashboard/reset-trackers?refresh=true")
        assert resp_refresh.status_code == 200
        refreshed_body = resp_refresh.json()
        assert len(calls) == 2
        assert refreshed_body["codex"]["status"] == "ok"
        assert refreshed_body["gemini"]["status"] == "stale"
        assert "upstream timeout" in refreshed_body["gemini"]["error"]
        assert refreshed_body["gemini"]["lastReset"]["at"] == "2026-12-01T06:19:52Z"
    finally:
        async_client._transport.app.dependency_overrides.pop(get_reset_trackers_service, None)
