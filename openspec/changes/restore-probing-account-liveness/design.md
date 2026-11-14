## Context

Soft drain stores account health only in each load-balancer runtime. An account moves from DRAINING to PROBING after a quiet period and returns to HEALTHY only after three successful requests. The current mutually exclusive pool ladder (`healthy or probing or draining`) makes that recovery condition unreachable whenever any HEALTHY account remains. The fix must preserve hard eligibility, sticky continuity, all four routing strategies, and the existing runtime-only state model.

## Goals / Non-Goals

**Goals:**

- Guarantee a traffic-driven recovery opportunity for an eligible PROBING account under sustained rebindable load.
- Bound recovery admission per account and prevent concurrent request bursts from claiming the same interval.
- Rotate deterministically across multiple PROBING accounts.
- Leave ordinary selection unchanged when no probe is due.

**Non-Goals:**

- Generate synthetic model requests or return cached responses as health probes.
- Override existing sticky affinity, caller account scope, model/group eligibility, quota state, cooldown, backoff, or local concurrency exclusions.
- Persist soft-drain state or coordinate probe cadence across replicas.
- Change the health transition thresholds or the three-success recovery requirement.

## Decisions

### Use a dedicated 30-second probe interval

Add `probe_interval_seconds`, defaulting to 30 seconds, independently of the existing 60-second DRAINING quiet period. The quiet period controls when recovery may begin; the interval controls how frequently a PROBING account may receive recovery traffic. Three successful selections can therefore restore an account in roughly 60 seconds under sufficient traffic, while a failing account receives at most two recovery selections per minute per runtime.

An interval is preferred to random sampling because random percentages can starve under low traffic and create bursts under high concurrency.

### Atomically claim a due account with its existing per-account lock

For rebindable selection, order PROBING candidates by `(last_selected_at or 0, account_id)`. For each candidate, acquire its existing account lock, re-check the live runtime tier and interval, read the current persisted account status, validate the merged state through normal availability filtering, and immediately advance `last_selected_at` when claimed. The persisted-status read closes the narrow race where a cached ACTIVE snapshot outlives a completed permanent deactivation. The selected account identifier is then passed as an explicit recovery override to the pure selector.

The per-account lock covers the check, one persisted-status read for a due candidate, and the in-memory claim; it never covers upstream work. Repository failures fail closed for active probing and ordinary HEALTHY routing continues. This prevents a high-concurrency burst from claiming one account repeatedly without serializing unrelated accounts behind a global lock.

### Apply the claimed override after hard filtering and before soft preferences

The pure selector honors a claimed PROBING identifier only if that state survives normal status, quota, cooldown, and transient-backoff filtering. A valid claim precedes starred-account, reset-primer, health-pool, and routing-strategy preferences because placing it below any continuously preferred account would recreate the liveness bug.

Scope, group, model, explicit exclusion, and local concurrency filtering occur before states reach the load balancer, so a claim cannot reintroduce a filtered account.

### Restrict active recovery admission to requests without an existing binding

Requests without affinity are rebindable. Because Responses traffic commonly carries a derived prompt-cache key, a prompt-cache request is also rebindable when its key has no stored binding; if it claims a probe, the request is sent once without persisting a binding to the PROBING account. Existing bindings are resolved first and never displaced. New Codex-session and sticky-thread keys are excluded because their first selection establishes response continuity, not merely a cache optimization.

Existing sticky traffic or fallback traffic that legitimately selects the account still updates `last_selected_at` and naturally postpones an extra active probe.

No synthetic request is scheduled: if there is no eligible non-sticky traffic, recovery waits.

### Carry recovery metadata across reusable transports

`SelectionResult` and `AccountSelection` carry a recovery marker. Native WebSocket connection selection and non-first-turn recovery paths disable active probe claims because one selection can carry many turns.

An HTTP bridge created from an unbound prompt-cache probe starts as a transient session: it does not claim durable ownership or publish itself under the soft prompt-cache key, and concurrent creation waiters re-run selection. If the HTTP response has a generated turn-state key, the transient session is promoted before request submission to a durable hard `turn_state_header` session. Promotion is guarded by the session lifecycle lock, and a failed durable claim or registry publication restores every soft-session field before the transient session continues or closes. This preserves explicit conversation continuity while ensuring requests carrying only the original prompt-cache key cannot reuse the probe bridge. Without a turn-state, on failed promotion, on abandoned acquisition, or after the one-shot terminal event, the transient bridge is closed and its account-session lease is released.

## Risks / Trade-offs

- **[Risk] A deployment whose traffic consists entirely of already-bound or continuity-bearing sessions can still leave a PROBING account waiting.** → Preserve continuity and avoid paid synthetic requests; rely on new prompt-cache or non-affinity traffic, or an operator availability check.
- **[Risk] Runtime-only cadence permits one claim per replica.** → This matches the existing runtime-local soft-drain model; distributed coordination would require durable state and is outside this correction.
- **[Risk] A long-running probe may overlap the next interval.** → Admission remains frequency-bounded; success/error accounting continues on request completion, and failures reset the recovery streak.
- **[Risk] Claiming before repository persistence can consume an interval if optimistic persistence retries.** → Prefer a missed probe over a duplicate burst; the next interval retries automatically.
- **[Risk] Reusable transports can bypass the selector cadence.** → Exclude native WebSocket probes and publish recovery HTTP bridges only after rekeying them to explicit hard continuity.

## Migration Plan

1. Add the setting and selector/claim logic behind the existing `soft_drain_enabled` flag.
2. Run focused unit and concurrency tests, then the relevant proxy test suites.
3. Validate an isolated backend on a non-primary port.
4. Restart only the primary backend on port 2456 after preflight succeeds and verify ports 2455 and 2456 remain live.

Rollback consists of reverting the change or disabling `soft_drain_enabled`; no database or gateway migration is required.

## Open Questions

None.
