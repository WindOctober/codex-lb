# Frontend Architecture Context

## Purpose

The dashboard exposes server-authoritative Codex session policy without asking operators to infer routing from API-key names, account groups, or transient selected accounts. Normative UI requirements remain in `spec.md`.

## Decisions

- Mail is removed from the frontend, including its client/query/schema layer and
  dedicated mocks. `/mail` is no longer a valid route; there is no compatibility
  redirect or catch-all Dashboard fallback. Backend mail APIs, synchronization, credentials, and messages are retained;
  ordinary account email labels and OAuth functionality are unrelated and unchanged.

- Accounts omits the Windows port-forward help panel and its dedicated frontend
  address query. For example, OAuth still opens the login dialog and failed browser
  callbacks can still be submitted manually there. Backend OAuth/callback routes
  and runtime-address API compatibility are unchanged; this is presentation cleanup.

- Pro Max uses a champagne-gold card, crown badge, and matching detail banner in both themes.
  `promax` is the raw upstream plan; the label does not assert a numeric allowance multiplier.
  Unknown plan labels remain visible instead of falling back to Free. Existing account privacy,
  KYC, status, reset counts, and quota bars are preserved.

- API-key create and edit dialogs use a typed selector for `classify_once` and `reactive_non_kyc`.
- The list shows the persisted API-key mode, while Process cards show the effective session policy.
- The label `Non-KYC until warning` is used for reactive sessions because `Non-KYC preferred` would imply capacity fallback and `Non-KYC only` would hide the supported warning-triggered transition.
- Promoted sessions use the existing `KYC required` and risky badges rather than combining them with a stale reactive badge.
- Routing settings expose a default-off ordinary-session starred override and warn that existing
  compatible sessions move at their next selection boundary with a possible one-request cache miss.
- The Reset Odds prediction surface is retired. Primary navigation and SPA routing do not expose a
  reset forecast, and the backend does not run a forecast-specific Codex/X collector.

## Constraints and Failure Modes

- UI schemas reject unknown enum values instead of silently choosing a mode.
- Accessibility does not rely on color: every mode and risk state has explicit text.
- Editing an API key does not promise that already-created Process cards will change, because those sessions retain their pinned mode.

## Example

### Recorded subscription dates

The subscription card sits directly above rate-limit resets. It reuses `subscriptionRenewsAt`,
whose UTC calendar date is the operator-entered date, not a verified expiry instant. Remaining
days compare that date with the viewer's local calendar day and refresh every minute. This avoids
inventing an hourly deadline or shifting the stored date across timezones.

For example, a recorded 2026-11-21 date viewed on November 1 shows `20 days left`. The card uses
emerald for more than seven days, amber for the next seven days, and rose for today or a past date.
The textual countdown remains readable independently of color. A past date asks the operator to
check for renewal rather than declaring the account inactive. Payment screenshots may only
support a month-forward estimate; the card labels dates as manually recorded.

Update opens the existing accessible dialog primitive, with date input, save, clear, and cancel.
Failure retains the draft, and successful save/clear refreshes through the existing account API.
No billing request, token refresh, or subscription change is performed by this editor.

After an operator changes `Pro-Only (Spread)` to `Non-KYC until warning`, the API-key row immediately shows the new configured mode. Existing Process cards keep their established policy; a new reactive card shows the reactive badge, then changes to KYC required only after the backend persists exact warning evidence.

## Verification environment

The November 2026 account-UI verification succeeded with Node 22 after Node 20 and Bun runner
incompatibilities. If Vitest cannot load jsdom or collect tests, check the runtime before treating
the failure as a component regression. This is historical verification evidence, not a claim that
Node 22 is currently installed or that every newer runtime has been tested.

Browser smoke checks should block real account mutations and stub reset-credit reads. Exercise
save/clear with intercepted requests; a visual or dialog check should not consume a reset or
change production subscription dates. Historical OAuth-dialog accessibility and Vite chunk
warnings were outside those UI changes, not silently resolved by successful focused tests.
