# External Reset Trackers Context

## Purpose

Operators managing Codex and Gemini/Antigravity quota pools on the Dashboard need immediate visibility into:
1. When the most recent global or banked quota reset occurred (`codex-resets.com/zh-CN` and `resetgemini.com`).
2. Whether an upcoming reset is officially scheduled, hinted via watch signals, or only estimable via historical cadence (plus deterministic daily clocks like `00:00 PT` for Gemini API / AI Studio).

## Upstream Sources & Parsing Strategy

- **OpenAI Codex (`codex-resets.com`)**:
  - Primary JSON endpoint: `https://codex-resets.com/api/resets?locale=zh-CN` (`scheduled`, `watch`, `events`, `stats`).
  - Fallback SSR HTML parser: `https://codex-resets.com/zh-CN` (`[data-role="scheduled-reset"]` `data-scheduled-key` / `data-scheduled-for`, `[data-role="reset-watch"]` `data-expires-at`, `.hero-figure[data-datetime]`, `.stat-row`, `.log-item`).
- **Google Gemini & Antigravity (`resetgemini.com`)**:
  - Primary JSON summary: `https://resetgemini.com/data/summary.json` (`last_reset_at`, `last_reset_scope`, `last_reset_source`, `resets_tracked`, `average_gap_days`, `longest_gap_days`, `resets_per_month`).
  - Companion SSR HTML (`https://resetgemini.com/zh/` with fallback to `/`): extracts the embedded announcement author/quote (`blockquote.twitter-tweet`) and `data-sources-checked` timestamp.
  - Deterministic secondary clock: computes the next `00:00` in `America/Los_Angeles` (PST/PDT DST-aware) for Gemini API / AI Studio daily RPD recovery.

## Failure Modes & Caching

- Responses are cached in memory for 120 seconds (`?refresh=true` bypasses fresh TTL).
- Outbound HTTP requests try the active `codex-lb` egress route first and fall back to the alternate direct/proxy route if configured.
- If an upstream site times out or returns HTTP 5xx, the service serves the last known cached entry (`stale=True`) or populates `error` on that single provider without failing `/api/dashboard/reset-trackers` or blocking Dashboard load.

## Example Response Snippet

```json
{
  "fetchedAt": "2026-12-01T09:20:00Z",
  "codex": {
    "provider": "codex",
    "siteUrl": "https://codex-resets.com/zh-CN",
    "status": "ok",
    "lastReset": {
      "at": "2026-11-26T07:26:16Z",
      "resetType": "banked",
      "label": "备用重置额度",
      "summary": "可自行兑换的预存重置已上线"
    },
    "upcoming": {
      "kind": "scheduled",
      "targetAt": "2026-12-02T00:00:00Z",
      "isAuthoritative": true,
      "label": "官方已排期重置",
      "summary": "全球重置明天大约 4pm PST。我们又回来了"
    }
  }
}
```

## Dashboard rendering

The account cards own per-account quota display. Summary statistics use only
the overview metrics and trends. Paging request logs leaves these projections
unchanged. The overview API continues to expose quota windows for other clients.
