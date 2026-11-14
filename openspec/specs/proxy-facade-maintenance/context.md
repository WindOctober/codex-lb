# Proxy Facade Maintenance Context

## Purpose and Scope

Repeated responsibility extraction can leave private wrappers, aliases, constants, imports, and passthroughs behind after their behavior owners and consumers have moved. This capability defines a conservative evidence threshold for removing that residue without treating facade size as a goal by itself.

It applies only to private symbols proven redundant across code, tests, string-based injection seams, architecture ownership, and normative OpenSpec contracts. It does not authorize removal of public APIs, compatibility-protected exports, canonical implementations, or active routing and continuity behavior.

## Decisions and Constraints

The responsibility-extraction changes are consolidated here rather than retained as sixteen
separate development diaries. Their stable contracts are in `spec.md`; ownership is enforced by
`tests/unit/test_proxy_architecture.py`, not by a target line count.

| Responsibility | Canonical owner under `app/modules/proxy/_service/` unless noted |
| --- | --- |
| Shared request/session/settlement state | `support.py` |
| Bridge policy and lifecycle | `http_bridge/policy.py`, `keys.py`, `lifecycle.py`, `capacity.py`, `session_create.py`, `session_acquire.py` |
| Submit, upstream events, stream orchestration | `http_bridge/request_submit.py`, `upstream_events.py`, `stream.py`, `stream_policy.py` |
| Immutable runtime calculations / live collection | `http_bridge/runtime.py` / `runtime_collection.py` |
| Ordinary streaming / WebSocket lifecycle | `streaming.py` / `websocket/connection.py`, `relay.py`, `orchestration.py`, `events.py` |
| Concurrency and account continuity | `concurrency.py`, `continuity.py` |
| Rate-limit read model / terminal persistence | `rate_limits.py` / `request_logging.py` |
| Audio transcription | `transcription.py` |
| Pure payload transforms / diagnostic side effects | `app/core/openai/response_create.py` / `response_create.py` |

Mixin capabilities preserve service-instance state and supported replacement seams without a
second hidden dependency on service-module globals. Keeping collection separate from pure runtime
math avoids database I/O under the global bridge lock. Shared mutable request state is intentionally
not split by transport. Pure payload policy lives in core because putting it under the proxy would
invert the core-client dependency direction; filesystem dumps remain a proxy concern.

Continuity misses are deliberately not cached: concurrent work can make a miss stale. The old
no-op miss-reporting hook was removed; regressions exercise actual owner lookups instead.
Logging is deliberately awaited and cancellation-shielded rather than fire-and-forget;
model rewrite retries open fresh repository scopes to observe rows committed by another task.
Transcription's one-request timeout helper remains local to avoid leaking push/pop state.

For example, moving bridge acquisition does not authorize evicting a busy session or dropping its
durable owner. An eligible replacement releases ownership before asynchronous socket cleanup,
while a remote owner is forwarded to rather than duplicated locally. Current transport, risk,
and admission specs govern behavior; these structural contracts do not restore obsolete limits,
introduce hidden retries, or weaken later native-HTTP and tenant-isolation rules.

- A private facade symbol is removable only after a module-aware audit finds no internal loads, no repository callers or dotted monkeypatch/import references, and no architecture or normative OpenSpec contract requiring it.
- A dead wrapper or alias is removed together with only its dedicated now-unused import. The canonical implementation remains in its existing owner.
- A same-name re-export is still accidental surface when no repository caller uses the facade path and all live loads resolve inside the canonical owner.
- Similar-looking constants are not assumed duplicate when they belong to independent policies and have real callers.
- Single-caller passthroughs may be folded only when the exact argument forwarding, dynamic lookup, compatibility filtering, and exception behavior remain at the required seam.
- Removed names are added to an architecture absent-name ratchet so accidental facade reintroduction fails quickly.
- Low caller count does not override explicit compatibility evidence. Response-create diagnostic helpers and other protected exports remain until a separate specification decision changes their contract.
- Maintenance changes must avoid active selection, failover, account-health, owner-forwarding, and durable-continuity work unless those behaviors are explicitly in scope.

## Failure Modes

- Text search alone can miss indirect module attribute loads or string-based monkeypatch paths, causing an apparently private deletion to break tests or integrations.
- Deleting a source import together with a wrapper can accidentally remove the canonical implementation if ownership was not established first.
- Confusing a live canonical helper with its zero-reference facade re-export can either preserve residue or delete real behavior; both definitions and loads must be resolved by module.
- Collapsing a passthrough into a statically bound function can break runtime replacement and legacy fake signatures even when ordinary production calls still work.
- Removing an unused conventional logger can still be unsafe if structured observability is routed through it; callers and side effects must be checked independently.
- Broad cleanup during active routing or continuity work can produce ambiguous failures and invalidate before/after attribution.

## Concrete Example

The compact facade formerly called `_call_core_compact_responses`, which had exactly one caller and only delegated to the shared optional-keyword adapter. The redundant function can be removed because `_core_compact_responses_compatible` now performs the identical adapter call while still resolving the service-module `core_compact_responses` binding at invocation time. Tests that replace that binding or expose an older signature therefore continue to work, while the extra facade layer stays absent through an architecture ratchet.

The request-budget and usage-row helpers later remained as same-name facade imports even though their only real loads were already inside `budget.py` and `rate_limits.py`. Removing those imports changes neither deadline calculation nor rate-limit projection; direct owner assertions and identical before/after tests distinguish the dead facade paths from the live implementations.

Usage-row projection and latest-model overlays now have shared implementations in
`app/core/usage/__init__.py`, used directly by accounts, dashboard, usage APIs,
load balancing, and rate-limit projection. They preserve source record fields and
do not mutate input mappings. Both request-history types use the same projection;
weekly normalization and account capacity remain separate policies.

Account group projection lives in `app/core/account_groups.py`; provider model
snapshot parsing lives in `_service/upstream_account.py` with the caller's logger.
OAuth payload error fields are normalized in `app/core/auth/models.py`, while
`app/core/clients/http.py` owns tolerant JSON reading. Error classification,
credential refresh decisions, and retry budgets remain with their original callers.

Quota-based account selection reads `get_additional_quota_key_for_model` directly
from the usage registry. The former `additional_model_limits` module only wrapped
that registry in an otherwise unused data object; its normalization and registry
reload tests now live with the other additional-usage tests.

Readiness and internal drain use `app.core.shutdown` as their shared state owner.
The former `app.core.draining` module dynamically forwarded one private variable
and added no lifecycle policy. Readiness returns its existing draining error before
opening a database session. Testing this boundary does not require mocking Python
imports or retaining an alternate state module.

Additional quota details remain per-account. The dashboard does not publish the
old cross-account additional-quota average, so its isolated builder, result types,
and builder-only tests were removed. API integration checks still cover account
details and the deliberate absence of aggregate additional quotas on the dashboard.
Process discovery tests call the shared runtime discovery implementation directly;
the obsolete app-server-only forwarding name is not a separate behavior owner.

Additional-model lookup keeps one model-to-quota-key index; definition lookup
uses the existing quota-key registry instead of storing a second model index.
Budget-safe account selection returns account IDs directly; callers needing a
count use the returned collection. Sticky-session administration lists and deletes
explicit tenant/key/kind triples. The former repository wrappers that discarded
the tenant field were test-only; legacy binding validation and safe adoption are
still required for existing data and are not removed.

Model refresh timing belongs to `ModelRefreshScheduler` and its configured
`model_registry_refresh_interval_seconds`. The unused registry-local TTL,
`needs_refresh` method, and timestamp were removed without changing scheduled
refresh, bootstrap fallback, plan merging, or retention of the last good snapshot.
Security tests now exercise bootstrap validation status, safe image-fetch target
resolution, and connection IP resolution directly, rather than boolean/private
forwarders. Price aggregation and depletion helpers with no production consumers
were removed; actual settlement pricing, dashboard totals, and risk calculations
remain covered at their owners. Tracing initialization tests assert the operation's
result and installed instrumentation instead of a test-only status accessor.

## Operational Notes

For each cleanup, freeze a focused pre-change matrix covering the canonical owners and compatibility seams, rerun the identical matrix after editing, and pair it with format, lint, compilation, scoped type, import, reference, and OpenSpec checks. Runtime preflight uses only isolated backend/mock ports with explicit cleanup. It must not drain or restart the primary backend, modify Caddy, or retarget the gateway.

The earlier consolidated-contract verification handoff was resolved on 2026-11-13:
cached Node 22.23.4 ran the account-reset, requested/actual-tier, theme, and mock
suites (19 tests), and cached OpenSpec 1.6.0 validated all 34 main specs. Its
tasks-only directory was removed after retaining this result; no backup was made.

On 2026-11-14, 33 historical change directories were deleted: 19 repeated current
requirement bodies, 12 described earlier versions explicitly superseded by
current contracts, and two concerned the retired Reset Odds feature already
documented in frontend context. Examples include tenant-scoped sticky identities, asymmetric
KYC fallback, pre-submission-only recovery, and distinguishing nested connection
timeouts from outer request-budget expiry. Historical design and verification
diaries are not additional contracts. Archives with requirements not yet
represented in main specs were not bulk-deleted.

Two further duplicate March 12 directories were removed: SQLite startup/query
tuning was byte-identical to its March 9 copy, and session pinning differed only
by a repeated paragraph. Their March 9 sources remain until their historical
contracts have been reconciled with the main specs; no backup or new archive was
created.

The subsequent batch audit removed three untracked draft archives for initial
session-risk routing, classify-once behavior, and starred override. Their current
requirements are already in the main risk-routing, observability, transport,
admission, sticky-session, and frontend specs. The older per-turn classifier
description is superseded, not an alternative supported mode. An otherwise empty
local-dashboard restriction change was also removed; no Linux-user authentication
feature is claimed by that cleanup. No backup archive was created.
