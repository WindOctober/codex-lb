## 1. Recovery Selection Contract

- [x] 1.1 Add a validated `probe_interval_seconds` soft-drain setting with a 30-second default.
- [x] 1.2 Extend pure account selection with a claimed-PROBING override that preserves hard availability filtering and precedes soft routing preferences.

## 2. Runtime Admission

- [x] 2.1 Implement deterministic oldest-first probe claiming with per-account atomic interval checks.
- [x] 2.2 Apply active probe claiming to non-affinity and unbound prompt-cache selections without displacing or creating sticky continuity.
- [x] 2.3 Propagate recovery metadata, exclude long-lived native WebSocket claims, and prevent HTTP bridge soft-key reuse while preserving hard turn-state continuity.

## 3. Verification

- [x] 3.1 Add pure selector tests for override precedence, cadence-independent normal selection, all routing strategies, and hard eligibility.
- [x] 3.2 Add runtime and bridge tests for interval boundaries, deterministic fairness, concurrent atomicity, sticky lookup failures, reusable-transport isolation, and disabled soft drain.
- [x] 3.3 Run focused and relevant regression suites plus OpenSpec validation.
- [x] 3.4 Validate health and dashboard behavior on an isolated non-primary backend, then restart only backend port 2456 and re-check ports 2455 and 2456.
