# Proxy Admission Control Context

## Purpose and Scope

This capability covers local admission lanes, account/model capacity, and bounded waits that keep
recoverable upstream-account state from becoming a false terminal outage. See `spec.md` for the
normative requirements.

## Decisions and Constraints

- Account selection exposes a known future recovery as retry-after metadata; callers own waiting
  because they have the authoritative request deadline and streaming contract.
- A transient account-error backoff is recoverable only while its deterministic bounded expiry is
  known. Paused, deactivated, unsupported, or unknown-duration states still fail fast.
- KYC policy, API-key scope, model support, and group eligibility are applied before recovery is
  evaluated. A `kyc` policy is KYC-only; an ordinary `non_kyc` policy includes both account classes
  and applies non-KYC as a soft preference. Waiting never widens tenant or API-key scope.
- The proxy does not replay an upstream request merely because account selection later recovers.
- The operator may temporarily enable the starred-account override for ordinary sessions. It
  suppresses non-KYC preference (including pre-warning reactive exclusion) but does not weaken a
  KYC-required policy or any API-key/capability eligibility rule. Compatible existing affinity is
  rebound on its next selection boundary, which can make that first request cache-cold.
- Secondary/weekly usage remains a capacity and routing-weight signal until hard quota exhaustion;
  it does not demote health tiers, enter the budget-safe prefilter, or force sticky reallocation.
  Primary-window pressure and recent transient errors retain their independent protection paths.

## Failure Mode Example

If one established ordinary session's preferred non-KYC account enters a short error backoff,
selection may immediately use an otherwise eligible healthy KYC account. If no policy-compatible
KYC fallback exists, selection returns the non-KYC account's remaining backoff as retry-after
metadata and HTTP bridge creation keeps the client connected while retrying within its original
budget. A KYC-required session never uses non-KYC capacity in either case.

For example, an active account at 96% weekly usage with no primary-window pressure remains
`HEALTHY` and stays in fresh and sticky routing. At 100% weekly exhaustion, the quota eligibility
path still excludes it independently of health-tier and budget-pressure policy.

## Operational Notes

### Least-loaded routing trade-offs

`least_loaded` balances current process-local pressure, not historical token consumption or
cluster-wide load. Request counts are normalized by their limits; bridge creation also considers
session pressure. Existing affinity is retained, so sticky-heavy workloads can remain uneven.
Starred/reset-primer concentration preferences are skipped, while claimed recovery probes and
hard eligibility remain authoritative. For example, balancing new sessions does not move an
already-pinned conversation just because another account becomes idle.

Concurrent selectors can observe the same load before acquiring leases; last-selected tie-breaking
reduces this effect, but hard concurrency acquisition remains the final guard. Multi-replica
deployments would need shared telemetry for cluster-global balancing. Adding the strategy does
not change the persisted operator selection automatically.

Monitor recoverable account-wait events separately from terminal `no_accounts`. A high wait rate
with concurrent successful requests usually indicates a narrow policy/account pool experiencing
transient errors, while terminal `no_accounts` indicates no known bounded recovery path.

Legacy `CODEX_LB_DRAIN_SECONDARY_THRESHOLD_PCT` values are ignored. Operators do not need a data
migration; removing the obsolete environment entry is optional cleanup.
The weekly threshold was removed rather than raised to 100% because hard quota eligibility
already owns exhaustion. Retaining a second threshold would duplicate policy and permit accidental
reservation of usable weekly quota; primary-window and transient-error protection remain separate.
