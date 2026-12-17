from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.modules.dashboard.reset_trackers import (
    ResetTrackersService,
    next_pacific_midnight_utc,
    parse_codex_resets_html,
    parse_codex_resets_json,
    parse_reset_gemini_payloads,
)
from app.modules.dashboard.schemas import DashboardResetTrackersResponse

FIXED_NOW = datetime(2026, 12, 1, 9, 25, 0, tzinfo=timezone.utc)


def test_parse_codex_resets_json_scheduled_and_banked_last_reset() -> None:
    payload = {
        "scheduled": {
            "tweet_id": "2127647342405054646",
            "text": "Global reset tomorrow around 4pm PST.",
            "display_text": "全球重置明天大约 4pm PST。我们又回来了",
            "scheduled_for": "2026-12-02T00:00:00.000Z",
            "reset_type": "regular",
            "tweet_url": "https://x.com/thsottiaux/status/2127647342405054646",
        },
        "events": [
            {
                "tweet_id": "1",
                "tweet_url": "https://x.com/thsottiaux/status/1",
                "announced_at": "2026-11-26T07:26:16.000Z",
                "reset_type": "banked",
                "display_text": "可自行兑换的预存重置已上线",
            },
            {
                "tweet_id": "2",
                "tweet_url": "https://x.com/thsottiaux/status/2",
                "announced_at": "2026-10-28T06:29:38.000Z",
                "reset_type": "regular",
                "display_text": "而且已经完成了 https://t.co/abc123",
            },
        ],
        "watch": None,
        "stats": {"total": 74, "avg_interval_days": 6.0},
    }
    snap = parse_codex_resets_json(payload, fetched_at=FIXED_NOW)
    assert snap.status == "ok"
    assert snap.last_reset is not None
    assert snap.last_reset.reset_type == "banked"
    assert snap.last_reset.at == datetime(2026, 11, 26, 7, 26, 16, tzinfo=timezone.utc)
    assert snap.last_reset.last_regular_at == datetime(2026, 10, 28, 6, 29, 38, tzinfo=timezone.utc)
    assert snap.upcoming is not None
    assert snap.upcoming.kind == "scheduled"
    assert snap.upcoming.is_authoritative is True
    assert snap.upcoming.target_at == datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc)
    assert snap.upcoming.summary == "全球重置明天大约 4pm PST。我们又回来了"
    assert snap.stats.total_resets == 74
    assert snap.stats.avg_interval_days == 6.0
    assert snap.stats.longest_wait_days == 29.0


def test_parse_codex_resets_json_watch_and_unscheduled_fallback() -> None:
    watch_payload = {
        "scheduled": None,
        "watch": {
            "level": "strong",
            "expires_at": "2026-12-01T18:00:00.000Z",
            "forecast_window": "within 8h",
            "episode_hints": [
                {
                    "tweet_url": "https://x.com/thsottiaux/status/55",
                    "display_text": "Cooking something fun tonight",
                }
            ],
        },
        "events": [
            {
                "announced_at": "2026-11-26T07:26:16.000Z",
                "reset_type": "regular",
                "display_text": "限额已重置",
            }
        ],
        "stats": {"total": 10, "avg_interval_days": 5.5},
    }
    watch_snap = parse_codex_resets_json(watch_payload, fetched_at=FIXED_NOW)
    assert watch_snap.upcoming is not None
    assert watch_snap.upcoming.kind == "watch"
    assert watch_snap.upcoming.signal_level == "strong"
    assert watch_snap.upcoming.summary == "Cooking something fun tonight"

    idle_payload = {**watch_payload, "watch": None}
    idle_snap = parse_codex_resets_json(idle_payload, fetched_at=FIXED_NOW)
    assert idle_snap.upcoming is not None
    assert idle_snap.upcoming.kind == "historical_cadence"
    assert idle_snap.upcoming.is_authoritative is False


def test_parse_codex_resets_html_fallback() -> None:
    sample_html = """
    <section class="watch-card scheduled-card" data-role="scheduled-reset"
      data-scheduled-key="[&quot;1&quot;,&quot;2026-12-02T00:00:00.000Z&quot;,&quot;regular&quot;,&quot;https://x.com/thsottiaux/status/1&quot;,&quot;明天下午重置&quot;]"
      data-scheduled-for="2026-12-02T00:00:00.000Z"></section>
    <div class="hero-card">
      <span class="hero-figure" data-role="relative-time" data-datetime="2026-11-26T07:26:16.000Z">5天前</span>
      <p class="hero-sub hero-sub--banked"></p>
    </div>
    <dl class="stat-row">
      <div class="stat-tile"><dt>重置次数</dt><dd>74</dd></div>
      <div class="stat-tile"><dt>平均等待</dt><dd>6.0天</dd></div>
      <div class="stat-tile"><dt>最长等待</dt><dd>67.7天</dd></div>
    </dl>
    <ol class="log-list">
      <li class="log-item">
        <p class="log-item-text" data-role="tweet-display-text">预存重置已上线</p>
        <a class="log-item-link" href="https://x.com/thsottiaux/status/9">查看</a>
      </li>
    </ol>
    """
    snap = parse_codex_resets_html(sample_html, fetched_at=FIXED_NOW)
    assert snap.last_reset is not None
    assert snap.last_reset.reset_type == "banked"
    assert snap.last_reset.summary == "预存重置已上线"
    assert snap.upcoming is not None
    assert snap.upcoming.kind == "scheduled"
    assert snap.upcoming.summary == "明天下午重置"
    assert snap.stats.longest_wait_days == 67.7


def test_parse_reset_gemini_and_pacific_midnight_dst() -> None:
    summary = {
        "last_reset_at": "2026-12-01T06:19:52Z",
        "last_reset_scope": "all",
        "last_reset_source": "https://x.com/_mohansolo/status/2127",
        "resets_tracked": 18,
        "average_gap_days": 11.4,
        "longest_gap_days": 44,
        "resets_per_month": 2.82,
        "generated_at": "2026-12-01T07:00:49Z",
    }
    html = """
    <time datetime="2026-12-01T09:18:00Z" data-sources-checked>数据源核验</time>
    <blockquote class="twitter-tweet rg-tweet-card">
      <div>@_mohansolo</div>
      <p>Resetting Gemini quota on AGY for all users</p>
    </blockquote>
    """
    snap = parse_reset_gemini_payloads(summary, html, fetched_at=FIXED_NOW)
    assert snap.last_reset is not None
    assert snap.last_reset.author == "@_mohansolo"
    assert snap.last_reset.summary == "Resetting Gemini quota on AGY for all users"
    assert snap.upcoming is not None
    assert snap.upcoming.kind == "historical_cadence"
    assert snap.secondary_clock is not None
    # Dec 1 PST is UTC-8, so next 00:00 PT is Dec 2 08:00 UTC
    assert snap.secondary_clock.next_reset_at == datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    # Jul 10 PDT is UTC-7, so next 00:00 PT is Jul 11 07:00 UTC
    pdt_now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=timezone.utc)
    assert next_pacific_midnight_utc(pdt_now) == datetime(2026, 7, 11, 7, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_reset_trackers_service_caches_and_validates_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_codex(now: datetime):
        nonlocal calls
        calls += 1
        return parse_codex_resets_json(
            {
                "scheduled": None,
                "watch": None,
                "events": [{"announced_at": "2026-11-26T07:26:16Z", "reset_type": "regular", "text": "ok"}],
                "stats": {"total": 1, "avg_interval_days": 6.0},
            },
            fetched_at=now,
        )

    async def fake_gemini(now: datetime):
        return parse_reset_gemini_payloads(
            {"last_reset_at": "2026-12-01T06:19:52Z", "resets_tracked": 18, "average_gap_days": 11.4},
            None,
            fetched_at=now,
        )

    monkeypatch.setattr("app.modules.dashboard.reset_trackers._fetch_codex_tracker", fake_codex)
    monkeypatch.setattr("app.modules.dashboard.reset_trackers._fetch_gemini_tracker", fake_gemini)

    svc = ResetTrackersService(ttl_seconds=300.0)
    first = await svc.get_trackers(refresh=False)
    second = await svc.get_trackers(refresh=False)
    assert calls == 1
    assert second is first

    refreshed = await svc.get_trackers(refresh=True)
    assert calls == 2
    serialized = DashboardResetTrackersResponse.model_validate(refreshed, from_attributes=True).model_dump(
        mode="json", by_alias=True
    )
    assert serialized["codex"]["provider"] == "codex"
    assert serialized["gemini"]["secondaryClock"]["nextResetAt"].endswith("Z")
