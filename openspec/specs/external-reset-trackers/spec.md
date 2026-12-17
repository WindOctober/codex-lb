# external-reset-trackers Specification

## Purpose

Define the backend parsing, caching, and Dashboard presentation contract for external OpenAI Codex (`codex-resets.com`) and Google Gemini / Antigravity (`resetgemini.com`) quota reset trackers.

## Requirements

### Requirement: Dashboard replaces remaining-quota donut cards with external reset tracker cards

The Dashboard overview page SHALL NOT render the `5h Remaining` and `Weekly Remaining` donut cards on the main Dashboard layout. In their two-column slot immediately below the summary stats grid, the Dashboard SHALL render side-by-side external quota reset tracker cards for OpenAI Codex (`codex-resets.com`) and Google Gemini / Antigravity (`resetgemini.com`).

#### Scenario: Operator opens the Dashboard
- **WHEN** the operator loads `/dashboard`
- **THEN** `5h Remaining` and `Weekly Remaining` donut charts are not rendered
- **AND** two tracker cards for Codex and Gemini / Antigravity are rendered showing each service's previous reset time and upcoming/estimated reset status

### Requirement: Backend parses last reset and upcoming/estimated reset state from both sources

`GET /api/dashboard/reset-trackers` SHALL return typed ISO 8601 timestamps and structured metadata for both `codex` and `gemini` trackers, cached in memory to avoid redundant external fetches on every page load while supporting `refresh=true` to force a fresh fetch.

#### Scenario: Codex tracker has an announced scheduled reset or watch signal
- **WHEN** `codex-resets.com` reports a `scheduled` reset (with `scheduled_for` or TBA) or a `watch` forecast (`elevated` / `strong` with `expires_at`)
- **THEN** the `codex` tracker payload exposes the latest completed reset (`at`, `resetType`, announcement summary, source URL, and latest regular reset time if the latest reset was `banked`) alongside `upcoming` with `kind: "scheduled"` or `kind: "watch"`, target timestamp, headline, announcement/hint summary, and source URL

#### Scenario: Tracker has no active scheduled announcement
- **WHEN** a tracker has no active official schedule or watch signal
- **THEN** `upcoming` reports `kind: "historical_cadence"` with a reference timestamp derived from `lastReset.at + stats.avgIntervalDays` clearly marked as a non-authoritative historical estimate
- **AND** the `gemini` tracker additionally exposes `secondaryClock` with the exact next `00:00 America/Los_Angeles` daily AI Studio / Gemini API RPD reset timestamp

#### Scenario: One external tracker is temporarily unreachable
- **WHEN** fetching one tracker fails
- **THEN** `GET /api/dashboard/reset-trackers` still returns HTTP 200 using any cached snapshot or an explicit per-provider `error` field while keeping the other provider's live data intact
