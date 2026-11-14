## Context

The local `candy-eval-run` environment already contains the Candy question and a statistical fingerprint implementation with offline reference assets. Account status changes currently invalidate selection caches; they must remain independent from quota reset operations.

## Goals / Non-Goals

Provide restart-safe periodic observations and guarded automatic pause/recovery, with readable account-level evidence. Do not claim statistical fingerprints prove provider identity, reset quotas, test free/API-key accounts, or remove additional-quota routing data.

## Decisions

- Probe the exact OAuth account through the existing direct HTTP client; never route through the load balancer or temporarily activate a paused account. Candy uses `gpt-6-astra/high`, fingerprints use the same requested model with `low` and three independent challenges.
- Reuse the operator-configured, trusted local fingerprint module and its adjacent data files through a narrow adapter. Require all assets locally and never call its downloader/CLI. Keep implementation and data out of the application repository rather than copy an unversioned third-party detector and binary bank.
- Use a per-account persisted state plus due time and expiring claim token. Network calls occur outside database transactions; completion is conditional on the claim and account eligibility. Manual pause/reactivate invalidates in-flight claims and recovery progress.
- Candy alone determines quality labels: 21 normal, 29 degraded. Fingerprints run only to authorize an actual status switch: active 29 before pause, or the final paused recovery sample before activation. Detector errors retain diagnostic details but never replace a valid Candy label/value with an error indicator. The persisted `smart` value means the displayed label 正常; no storage migration is needed.
- A first 21 on a paused account starts observation at t0; three additional checks are due no earlier than t+10, +20, +30 minutes. Only the final check requires Astra >=0.90. Candy errors, 29, or a failed final fingerprint cancel progress, not the last valid Candy verdict. Long downtime cannot turn one late check into three samples. Already-active 21 remains on the hourly schedule, even if the preceding result was 29.
- Paid paused accounts participate regardless of why they were paused, as requested by the unified recovery rule; a new manual status operation invalidates existing samples. A global enable switch lets operators stop all probing and automatic transitions.
- Default monitoring off until offline assets/configuration are available; configuration and disabled/pending/error states are explicit in the UI. Account detail defaults to monitoring, with a user-controlled quota-history toggle rather than disruptive timer-driven view changes.
- Derive history spans in the existing frontend component from a sorted copy of received observations. Merge adjacent equal valid Candy answers, regardless of fingerprints; each missing/failed Candy observation breaks the run. Display newest spans first, first/last observed times and sample counts, with fingerprint/action events in expandable timestamped details. Do not persist duplicate grouped state or extend sampled intervals beyond their observed endpoints.

## Risks / Trade-offs

- Statistical misclassification → expose evidence/confidence; three valid challenges and a conservative confidence floor; ambiguous results never authorize actions.
- Upstream latency or throttling → bounded request and whole-probe timeouts, bounded concurrency, no implicit retries, normal next-interval scheduling after errors.
- Multi-instance/restart races → atomic claims and fenced completion; short transactions and retained due times.
- Local detector deployment dependency → validate at scheduler startup and surface disabled/error status; never download code or send credentials to third-party detectors.

## Migration Plan

Add one forward-only table. Validate on an isolated backend/database and mocked upstream before enabling on the primary backend; leave Caddy unchanged. Disabling the monitor stops future actions without changing account status or discarding history.

## Example

At 12:00 an active account returns 29 and a complete Luna fingerprint: pause and schedule 14:00. At 14:00 it returns 21: begin observation; 14:10 and 14:20 return 21; 14:30 returns 21 and Astra: activate and schedule 15:30. A timeout at 14:20 instead cancels recovery and keeps it paused.
