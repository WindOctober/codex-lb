from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

import aiohttp

from app.core.clients.http import get_http_client
from app.core.config.settings import get_settings
from app.core.egress import select_upstream_egress
from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_list, is_json_mapping

logger = logging.getLogger(__name__)

CODEX_RESETS_SITE_URL = "https://codex-resets.com/zh-CN"
CODEX_RESETS_API_URL = "https://codex-resets.com/api/resets?locale=zh-CN"
RESET_GEMINI_SITE_URL = "https://resetgemini.com/"
RESET_GEMINI_ZH_URL = "https://resetgemini.com/zh/"
RESET_GEMINI_SUMMARY_URL = "https://resetgemini.com/data/summary.json"

_CACHE_TTL_SECONDS = 120.0
_HTTP_TIMEOUT_SECONDS = 10.0
_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
_BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_TCO_URL_RE = re.compile(r"\s*https?://t\.co/[A-Za-z0-9]+")
_TAG_RE = re.compile(r"<[^>]+>")

TrackerProvider = Literal["codex", "gemini"]
TrackerStatus = Literal["ok", "stale", "error"]
ResetEventKind = Literal["regular", "banked", "full"]
UpcomingEstimateKind = Literal["scheduled", "watch", "historical_cadence"]
SignalLevel = Literal["confirmed", "strong", "elevated", "reference"]


@dataclass(frozen=True, slots=True)
class ResetLastEvent:
    at: datetime
    reset_type: ResetEventKind
    label: str
    summary: str | None = None
    author: str | None = None
    source_url: str | None = None
    last_regular_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ResetUpcomingEstimate:
    kind: UpcomingEstimateKind
    is_authoritative: bool
    signal_level: SignalLevel
    label: str
    target_at: datetime | None = None
    reset_type: ResetEventKind | None = None
    window_note: str | None = None
    summary: str | None = None
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class ResetSecondaryClock:
    label: str
    schedule_rule: str
    next_reset_at: datetime


@dataclass(frozen=True, slots=True)
class ResetTrackerStats:
    total_resets: int | None = None
    avg_interval_days: float | None = None
    longest_wait_days: float | None = None
    pace_per_month: float | None = None


@dataclass(frozen=True, slots=True)
class ResetTrackerSnapshot:
    provider: TrackerProvider
    title: str
    site_url: str
    status: TrackerStatus
    fetched_at: datetime
    stats: ResetTrackerStats
    sources_checked_at: datetime | None = None
    last_reset: ResetLastEvent | None = None
    upcoming: ResetUpcomingEstimate | None = None
    secondary_clock: ResetSecondaryClock | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ResetTrackersSnapshot:
    fetched_at: datetime
    codex: ResetTrackerSnapshot
    gemini: ResetTrackerSnapshot


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clean_text(value: object, *, max_len: int = 260) -> str | None:
    if not isinstance(value, str):
        return None
    unescaped = html.unescape(_TAG_RE.sub(" ", value))
    without_tco = _TCO_URL_RE.sub("", unescaped)
    compact = re.sub(r"[ \t]+", " ", without_tco)
    lines = [line.strip() for line in compact.splitlines() if line.strip()]
    joined = " · ".join(lines).strip()
    if not joined:
        return None
    if len(joined) > max_len:
        return f"{joined[: max_len - 1].rstrip()}…"
    return joined


def _as_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = re.search(r"\d+(?:\.\d+)?", value)
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        if digits:
            try:
                return int(digits)
            except ValueError:
                return None
    return None


def next_pacific_midnight_utc(now: datetime | None = None) -> datetime:
    ref = (now or _utcnow()).astimezone(_PACIFIC_TZ)
    next_day = (ref + timedelta(days=1)).date()
    midnight_pt = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=_PACIFIC_TZ)
    return midnight_pt.astimezone(timezone.utc)


def _codex_reset_label(reset_type: ResetEventKind) -> str:
    if reset_type == "banked":
        return "备用重置额度"
    return "常规全量重置"


def _normalize_codex_reset_type(raw: object) -> ResetEventKind:
    if isinstance(raw, str) and raw.strip().lower() == "banked":
        return "banked"
    return "regular"


def parse_codex_resets_json(payload: JsonValue, *, fetched_at: datetime | None = None) -> ResetTrackerSnapshot:
    now = fetched_at or _utcnow()
    if not is_json_mapping(payload):
        raise ValueError("Malformed codex-resets JSON payload")

    raw_events = payload.get("events")
    events = [item for item in raw_events if is_json_mapping(item)] if is_json_list(raw_events) else []

    parsed_timestamps: list[tuple[datetime, ResetEventKind, dict[str, JsonValue]]] = []
    for item in events:
        ts = _parse_iso_datetime(item.get("announced_at"))
        if ts is None:
            continue
        kind = _normalize_codex_reset_type(item.get("reset_type"))
        parsed_timestamps.append((ts, kind, dict(item)))

    parsed_timestamps.sort(key=lambda entry: entry[0], reverse=True)

    last_reset: ResetLastEvent | None = None
    if parsed_timestamps:
        latest_ts, latest_kind, latest_obj = parsed_timestamps[0]
        latest_regular_ts: datetime | None = None
        if latest_kind == "banked":
            for ev_ts, ev_kind, _ in parsed_timestamps[1:]:
                if ev_kind == "regular":
                    latest_regular_ts = ev_ts
                    break
        tweet_url = latest_obj.get("tweet_url")
        last_reset = ResetLastEvent(
            at=latest_ts,
            reset_type=latest_kind,
            label=_codex_reset_label(latest_kind),
            summary=_clean_text(latest_obj.get("display_text") or latest_obj.get("text")),
            author="@thsottiaux",
            source_url=tweet_url if isinstance(tweet_url, str) and tweet_url.strip() else None,
            last_regular_at=latest_regular_ts,
        )

    stats_raw = payload.get("stats")
    stats_map = stats_raw if is_json_mapping(stats_raw) else {}
    total_resets = _as_int(stats_map.get("total")) or (len(parsed_timestamps) if parsed_timestamps else None)
    avg_interval_days = _as_float(stats_map.get("avg_interval_days"))
    longest_wait_days = _as_float(stats_map.get("longest_interval_days"))
    if longest_wait_days is None and len(parsed_timestamps) >= 2:
        gaps = [
            (parsed_timestamps[idx][0] - parsed_timestamps[idx + 1][0]).total_seconds() / 86400.0
            for idx in range(len(parsed_timestamps) - 1)
        ]
        longest_wait_days = round(max(gaps), 1) if gaps else None

    stats = ResetTrackerStats(
        total_resets=total_resets,
        avg_interval_days=round(avg_interval_days, 1) if avg_interval_days is not None else None,
        longest_wait_days=longest_wait_days,
        pace_per_month=round(30.44 / avg_interval_days, 2) if avg_interval_days and avg_interval_days > 0 else None,
    )

    upcoming: ResetUpcomingEstimate | None = None
    scheduled_raw = payload.get("scheduled")
    watch_raw = payload.get("watch")

    if is_json_mapping(scheduled_raw):
        sched_kind = _normalize_codex_reset_type(scheduled_raw.get("reset_type"))
        sched_for = _parse_iso_datetime(scheduled_raw.get("scheduled_for"))
        sched_url = scheduled_raw.get("tweet_url")
        upcoming = ResetUpcomingEstimate(
            kind="scheduled",
            is_authoritative=True,
            signal_level="confirmed",
            label="备用重置已排期" if sched_kind == "banked" else "官方已排期重置",
            target_at=sched_for,
            reset_type=sched_kind,
            window_note="官方预告排期时间上限" if sched_for is not None else "官方已预告，具体时间待定",
            summary=_clean_text(scheduled_raw.get("display_text") or scheduled_raw.get("text")),
            source_url=sched_url if isinstance(sched_url, str) and sched_url.strip() else None,
        )
    elif is_json_mapping(watch_raw):
        raw_level = str(watch_raw.get("level") or "elevated").strip().lower()
        sig_level: SignalLevel = "strong" if raw_level == "strong" else "elevated"
        expires_at = _parse_iso_datetime(watch_raw.get("expires_at"))
        forecast_window = _clean_text(watch_raw.get("forecast_window"), max_len=80)
        hint_summary = _clean_text(watch_raw.get("display_text") or watch_raw.get("text"))
        hint_url = watch_raw.get("tweet_url")
        hints = watch_raw.get("episode_hints")
        if is_json_list(hints) and hints:
            last_hint = hints[-1]
            if is_json_mapping(last_hint):
                hint_summary = _clean_text(last_hint.get("display_text") or last_hint.get("text")) or hint_summary
                if isinstance(last_hint.get("tweet_url"), str):
                    hint_url = last_hint.get("tweet_url")
        upcoming = ResetUpcomingEstimate(
            kind="watch",
            is_authoritative=False,
            signal_level=sig_level,
            label="重置预警 · 强烈信号" if sig_level == "strong" else "重置预警 · 升温信号",
            target_at=expires_at,
            reset_type="regular",
            window_note=forecast_window or ("信号有效窗口截止时间" if expires_at else None),
            summary=hint_summary,
            source_url=hint_url if isinstance(hint_url, str) and hint_url.strip() else None,
        )
    elif last_reset is not None and stats.avg_interval_days is not None:
        upcoming = ResetUpcomingEstimate(
            kind="historical_cadence",
            is_authoritative=False,
            signal_level="reference",
            label="暂无排期 · 历史均值参考",
            target_at=last_reset.at + timedelta(days=stats.avg_interval_days),
            reset_type=None,
            window_note=f"历史平均间隔 {stats.avg_interval_days:.1f} 天（非固定承诺）",
            summary="当前无 @thsottiaux 新重置排期或预警信号",
            source_url=None,
        )

    return ResetTrackerSnapshot(
        provider="codex",
        title="Codex Resets",
        site_url=CODEX_RESETS_SITE_URL,
        status="ok",
        fetched_at=now,
        sources_checked_at=now,
        last_reset=last_reset,
        upcoming=upcoming,
        secondary_clock=None,
        stats=stats,
    )


def parse_codex_resets_html(raw_html: str, *, fetched_at: datetime | None = None) -> ResetTrackerSnapshot:
    now = fetched_at or _utcnow()
    hero_dt_match = re.search(
        r'class="hero-figure"[^>]*data-datetime="([^"]+)"',
        raw_html,
    )
    if hero_dt_match is None:
        raise ValueError("Unable to locate hero reset timestamp in codex-resets HTML")
    last_at = _parse_iso_datetime(hero_dt_match.group(1))
    if last_at is None:
        raise ValueError("Invalid hero reset timestamp in codex-resets HTML")

    is_banked = "hero-sub--banked" in raw_html[: hero_dt_match.end() + 1500]
    last_kind: ResetEventKind = "banked" if is_banked else "regular"

    first_log_text_match = re.search(
        r'class="log-item"[\s\S]{0,900}?data-role="tweet-display-text"[^>]*>([\s\S]*?)</p>',
        raw_html,
    )
    first_log_url_match = re.search(
        r'class="log-item"[\s\S]{0,1200}?class="log-item-link"[^>]*href="([^"]+)"',
        raw_html,
    )

    last_reset = ResetLastEvent(
        at=last_at,
        reset_type=last_kind,
        label=_codex_reset_label(last_kind),
        summary=_clean_text(first_log_text_match.group(1)) if first_log_text_match else None,
        author="@thsottiaux",
        source_url=html.unescape(first_log_url_match.group(1)) if first_log_url_match else None,
    )

    stat_dds = re.findall(r'<div class="stat-tile[^"]*"[\s\S]{0,350}?<dd[^>]*>([\s\S]*?)</dd>', raw_html)
    total_resets = _as_int(stat_dds[0]) if len(stat_dds) >= 1 else None
    avg_days = _as_float(stat_dds[1]) if len(stat_dds) >= 2 else None
    longest_days = _as_float(stat_dds[2]) if len(stat_dds) >= 3 else None
    stats = ResetTrackerStats(
        total_resets=total_resets,
        avg_interval_days=avg_days,
        longest_wait_days=longest_days,
        pace_per_month=round(30.44 / avg_days, 2) if avg_days and avg_days > 0 else None,
    )

    upcoming: ResetUpcomingEstimate | None = None
    sched_match = re.search(
        r'data-role="scheduled-reset"[^>]*data-scheduled-key="([^"]+)"[^>]*data-scheduled-for="([^"]*)"',
        raw_html,
    )
    watch_match = re.search(
        r'class="watch-card watch-card--(strong|elevated)"[^>]*data-role="reset-watch"[^>]*data-expires-at="([^"]*)"',
        raw_html,
    )
    if sched_match is not None:
        raw_key_json = html.unescape(sched_match.group(1))
        sched_for = _parse_iso_datetime(sched_match.group(2))
        sched_kind: ResetEventKind = "regular"
        sched_url: str | None = None
        sched_summary: str | None = None
        try:
            arr = json.loads(raw_key_json)
            if isinstance(arr, list) and len(arr) >= 5:
                sched_kind = _normalize_codex_reset_type(arr[2])
                if isinstance(arr[3], str) and arr[3].strip():
                    sched_url = arr[3].strip()
                sched_summary = _clean_text(arr[4])
        except ValueError:
            pass
        upcoming = ResetUpcomingEstimate(
            kind="scheduled",
            is_authoritative=True,
            signal_level="confirmed",
            label="备用重置已排期" if sched_kind == "banked" else "官方已排期重置",
            target_at=sched_for,
            reset_type=sched_kind,
            window_note="官方预告排期时间上限" if sched_for is not None else "官方已预告，具体时间待定",
            summary=sched_summary,
            source_url=sched_url,
        )
    elif watch_match is not None:
        sig_level: SignalLevel = "strong" if watch_match.group(1) == "strong" else "elevated"
        expires_at = _parse_iso_datetime(watch_match.group(2))
        watch_text_match = re.search(
            r'data-role="(?:tweet-display-text|watch-rumor)"[^>]*>([\s\S]*?)</(?:span|p)>',
            raw_html[watch_match.start() : watch_match.start() + 3000],
        )
        upcoming = ResetUpcomingEstimate(
            kind="watch",
            is_authoritative=False,
            signal_level=sig_level,
            label="重置预警 · 强烈信号" if sig_level == "strong" else "重置预警 · 升温信号",
            target_at=expires_at,
            reset_type="regular",
            window_note="信号有效窗口截止时间" if expires_at else None,
            summary=_clean_text(watch_text_match.group(1)) if watch_text_match else None,
        )
    elif avg_days is not None:
        upcoming = ResetUpcomingEstimate(
            kind="historical_cadence",
            is_authoritative=False,
            signal_level="reference",
            label="暂无排期 · 历史均值参考",
            target_at=last_at + timedelta(days=avg_days),
            window_note=f"历史平均间隔 {avg_days:.1f} 天（非固定承诺）",
            summary="当前无 @thsottiaux 新重置排期或预警信号",
        )

    return ResetTrackerSnapshot(
        provider="codex",
        title="Codex Resets",
        site_url=CODEX_RESETS_SITE_URL,
        status="ok",
        fetched_at=now,
        sources_checked_at=now,
        last_reset=last_reset,
        upcoming=upcoming,
        secondary_clock=None,
        stats=stats,
    )


def parse_reset_gemini_payloads(
    summary_payload: JsonValue | None,
    raw_html: str | None,
    *,
    fetched_at: datetime | None = None,
) -> ResetTrackerSnapshot:
    now = fetched_at or _utcnow()
    summary_map = summary_payload if is_json_mapping(summary_payload) else {}

    last_at = _parse_iso_datetime(summary_map.get("last_reset_at"))
    if last_at is None and raw_html:
        tracker_ts_match = re.search(r'data-last-ts="([^"]+)"', raw_html) or re.search(
            r'id="last-reset-heading"[\s\S]{0,400}?<time[^>]*datetime="([^"]+)"',
            raw_html,
        )
        if tracker_ts_match:
            last_at = _parse_iso_datetime(tracker_ts_match.group(1))
    if last_at is None:
        raise ValueError("Unable to parse last_reset_at from resetgemini.com")

    source_url_raw = summary_map.get("last_reset_source") or summary_map.get("last_reset_url")
    source_url = source_url_raw.strip() if isinstance(source_url_raw, str) and source_url_raw.strip() else None

    tweet_quote: str | None = None
    tweet_author: str | None = None
    sources_checked_at = _parse_iso_datetime(summary_map.get("generated_at"))

    if raw_html:
        checked_match = re.search(r'<time[^>]*datetime="([^"]+)"[^>]*data-sources-checked', raw_html) or re.search(
            r'data-sources-checked[^>]*datetime="([^"]+)"',
            raw_html,
        )
        if checked_match:
            parsed_checked = _parse_iso_datetime(checked_match.group(1))
            if parsed_checked is not None:
                sources_checked_at = parsed_checked

        tweet_block_match = re.search(
            r'<blockquote[^>]*class="[^"]*rg-tweet-card[^"]*"[^>]*>([\s\S]*?)</blockquote>',
            raw_html,
        )
        if tweet_block_match:
            block = tweet_block_match.group(1)
            handle_match = re.search(r"(@[A-Za-z0-9_]{2,32})", block)
            if handle_match:
                tweet_author = handle_match.group(1)
            para_match = re.search(r"<p[^>]*>([\s\S]*?)</p>", block)
            if para_match:
                tweet_quote = _clean_text(para_match.group(1))
            if source_url is None:
                cite_match = re.search(r'href="(https://(?:x|twitter)\.com/[^"]+)"', block)
                if cite_match:
                    source_url = html.unescape(cite_match.group(1))

    scope_raw = str(summary_map.get("last_reset_scope") or "all").strip().lower()
    scope_label = "全量重置 · 全套餐" if scope_raw == "all" else f"额度重置 · {scope_raw}"

    last_reset = ResetLastEvent(
        at=last_at,
        reset_type="full",
        label=scope_label,
        summary=tweet_quote,
        author=tweet_author or "@_mohansolo",
        source_url=source_url,
    )

    total_resets = _as_int(summary_map.get("resets_tracked"))
    avg_gap = _as_float(summary_map.get("average_gap_days"))
    longest_gap = _as_float(summary_map.get("longest_gap_days"))
    pace = _as_float(summary_map.get("resets_per_month"))

    if raw_html and (total_resets is None or avg_gap is None):
        dds = re.findall(r'<div class="well[^"]*"[\s\S]{0,250}?<dd[^>]*>([\s\S]*?)</dd>', raw_html)
        if total_resets is None and len(dds) >= 1:
            total_resets = _as_int(dds[0])
        if avg_gap is None and len(dds) >= 2:
            avg_gap = _as_float(dds[1])
        if longest_gap is None and len(dds) >= 3:
            longest_gap = _as_float(dds[2])
        if pace is None and len(dds) >= 4:
            pace = _as_float(dds[3])

    stats = ResetTrackerStats(
        total_resets=total_resets,
        avg_interval_days=round(avg_gap, 1) if avg_gap is not None else None,
        longest_wait_days=round(longest_gap, 1) if longest_gap is not None else None,
        pace_per_month=round(pace, 2) if pace is not None else None,
    )

    upcoming: ResetUpcomingEstimate | None = None
    if stats.avg_interval_days is not None:
        pace_note = f"，月均 {stats.pace_per_month:.1f} 次" if stats.pace_per_month is not None else ""
        upcoming = ResetUpcomingEstimate(
            kind="historical_cadence",
            is_authoritative=False,
            signal_level="reference",
            label="无固定排期 · 历史均值推算",
            target_at=last_at + timedelta(days=stats.avg_interval_days),
            reset_type="full",
            window_note=f"历史平均间隔 {stats.avg_interval_days:.1f} 天{pace_note}",
            summary="Antigravity 全量重置由 Google 团队在模型发布、扩容或异常恢复时于 X 临时公告",
            source_url=None,
        )

    secondary_clock = ResetSecondaryClock(
        label="AI Studio / Gemini API 每日 RPD 重置",
        schedule_rule="每日 00:00 PT (America/Los_Angeles)",
        next_reset_at=next_pacific_midnight_utc(now),
    )

    return ResetTrackerSnapshot(
        provider="gemini",
        title="Gemini & Antigravity Resets",
        site_url=RESET_GEMINI_SITE_URL,
        status="ok",
        fetched_at=now,
        sources_checked_at=sources_checked_at or now,
        last_reset=last_reset,
        upcoming=upcoming,
        secondary_clock=secondary_clock,
        stats=stats,
    )


def _candidate_proxies() -> list[str | None]:
    egress = select_upstream_egress()
    configured_proxy = get_settings().upstream_proxy_url
    primary = egress.proxy_url
    candidates: list[str | None] = [primary]
    if primary is not None:
        candidates.append(None)
    elif configured_proxy:
        candidates.append(configured_proxy)
    return candidates


async def _fetch_text(url: str, *, accept: str) -> str:
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SECONDS)
    headers = {
        "User-Agent": _BROWSER_UA,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    last_exc: Exception | None = None
    for proxy_url in _candidate_proxies():
        try:
            try:
                session = get_http_client().session
                owns_session = False
            except RuntimeError:
                session = aiohttp.ClientSession(trust_env=False)
                owns_session = True
            try:
                async with session.get(url, headers=headers, timeout=timeout, proxy=proxy_url) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"HTTP {resp.status} from {url}")
                    return await resp.text()
            finally:
                if owns_session:
                    await session.close()
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"Failed fetching {url}: {last_exc}") from last_exc


async def _fetch_codex_tracker(now: datetime) -> ResetTrackerSnapshot:
    try:
        raw_json = await _fetch_text(CODEX_RESETS_API_URL, accept="application/json")
        payload = json.loads(raw_json)
        return parse_codex_resets_json(payload, fetched_at=now)
    except Exception as json_exc:
        logger.info("Falling back to codex-resets SSR HTML parser after API error: %s", json_exc)
        raw_html = await _fetch_text(CODEX_RESETS_SITE_URL, accept="text/html,application/xhtml+xml")
        return parse_codex_resets_html(raw_html, fetched_at=now)


async def _fetch_gemini_tracker(now: datetime) -> ResetTrackerSnapshot:
    summary_task = asyncio.create_task(_fetch_text(RESET_GEMINI_SUMMARY_URL, accept="application/json"))
    html_task = asyncio.create_task(_fetch_text(RESET_GEMINI_ZH_URL, accept="text/html,application/xhtml+xml"))
    summary_res, html_res = await asyncio.gather(summary_task, html_task, return_exceptions=True)

    summary_payload: JsonValue | None = None
    if isinstance(summary_res, str):
        try:
            summary_payload = json.loads(summary_res)
        except ValueError:
            summary_payload = None

    raw_html: str | None = html_res if isinstance(html_res, str) else None
    if raw_html is None:
        try:
            raw_html = await _fetch_text(RESET_GEMINI_SITE_URL, accept="text/html,application/xhtml+xml")
        except Exception:
            raw_html = None

    if summary_payload is None and raw_html is None:
        first_err = summary_res if isinstance(summary_res, Exception) else html_res
        raise RuntimeError(f"Failed fetching resetgemini.com: {first_err}")

    return parse_reset_gemini_payloads(summary_payload, raw_html, fetched_at=now)


def _error_snapshot(
    provider: TrackerProvider,
    *,
    title: str,
    site_url: str,
    now: datetime,
    error: str,
    cached: ResetTrackerSnapshot | None,
) -> ResetTrackerSnapshot:
    if cached is not None:
        return replace(cached, status="stale", error=error)
    secondary = (
        ResetSecondaryClock(
            label="AI Studio / Gemini API 每日 RPD 重置",
            schedule_rule="每日 00:00 PT (America/Los_Angeles)",
            next_reset_at=next_pacific_midnight_utc(now),
        )
        if provider == "gemini"
        else None
    )
    return ResetTrackerSnapshot(
        provider=provider,
        title=title,
        site_url=site_url,
        status="error",
        fetched_at=now,
        stats=ResetTrackerStats(),
        secondary_clock=secondary,
        error=error,
    )


class ResetTrackersService:
    def __init__(self, *, ttl_seconds: float = _CACHE_TTL_SECONDS) -> None:
        self._ttl_seconds = ttl_seconds
        self._lock = asyncio.Lock()
        self._cached: ResetTrackersSnapshot | None = None
        self._cached_monotonic: float = 0.0

    async def get_trackers(self, *, refresh: bool = False) -> ResetTrackersSnapshot:
        now_mono = time.monotonic()
        if not refresh and self._cached is not None and (now_mono - self._cached_monotonic) < self._ttl_seconds:
            return self._cached

        async with self._lock:
            now_mono = time.monotonic()
            if not refresh and self._cached is not None and (now_mono - self._cached_monotonic) < self._ttl_seconds:
                return self._cached

            now = _utcnow()
            prev = self._cached
            codex_res, gemini_res = await asyncio.gather(
                _fetch_codex_tracker(now),
                _fetch_gemini_tracker(now),
                return_exceptions=True,
            )

            if isinstance(codex_res, Exception):
                logger.warning("Failed to refresh codex-resets tracker: %s", codex_res)
                codex_snap = _error_snapshot(
                    "codex",
                    title="Codex Resets",
                    site_url=CODEX_RESETS_SITE_URL,
                    now=now,
                    error=str(codex_res),
                    cached=prev.codex if prev is not None else None,
                )
            else:
                codex_snap = codex_res

            if isinstance(gemini_res, Exception):
                logger.warning("Failed to refresh resetgemini tracker: %s", gemini_res)
                gemini_snap = _error_snapshot(
                    "gemini",
                    title="Gemini & Antigravity Resets",
                    site_url=RESET_GEMINI_SITE_URL,
                    now=now,
                    error=str(gemini_res),
                    cached=prev.gemini if prev is not None else None,
                )
            else:
                gemini_snap = gemini_res

            snapshot = ResetTrackersSnapshot(
                fetched_at=now,
                codex=codex_snap,
                gemini=gemini_snap,
            )
            self._cached = snapshot
            self._cached_monotonic = time.monotonic()
            return snapshot


_reset_trackers_service = ResetTrackersService()


def get_reset_trackers_service() -> ResetTrackersService:
    return _reset_trackers_service
