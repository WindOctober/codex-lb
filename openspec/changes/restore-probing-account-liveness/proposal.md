## Why

The soft-drain state machine requires successful PROBING requests before an account can return to HEALTHY, but normal selection excludes every PROBING account whenever any HEALTHY account exists. This can permanently strand a recovered account without traffic, as observed for `2961087056@qq.com`.

## What Changes

- Give otherwise eligible PROBING accounts bounded recovery selections even while HEALTHY accounts exist.
- Admit at most one active recovery selection per account during each configurable probe interval, with deterministic oldest-first fairness across multiple PROBING accounts.
- Preserve normal health-tier and routing-strategy behavior between probe opportunities.
- Restrict active recovery selection to traffic without an existing binding: non-affinity requests and unbound prompt-cache affinity may probe, while existing bindings and continuity-bearing session kinds are never displaced.
- Mark recovery selections across transport layers so a long-lived WebSocket or reusable HTTP bridge cannot turn one probe slot into unbounded soft-affinity traffic.
- Add regression coverage for cadence boundaries, hard eligibility, routing-strategy precedence, fairness, and concurrent selection.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: Define bounded recovery routing for PROBING upstream accounts.

## Impact

- Affects account selection, proxy selection metadata, and HTTP bridge lifecycle handling.
- Adds one environment-backed soft-drain setting for the recovery probe interval.
- Does not change public request or response schemas, database state, sticky-session persistence, or the Caddy gateway.
