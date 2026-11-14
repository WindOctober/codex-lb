# Remove unused legacy paths

## Why

Repository-wide reference checks found unreachable private helpers, obsolete
rate-limiter entry points exercised only by stale tests, and an unused no-op
continuity miss hook. Keeping them suggests alternative behavior owners and
makes future changes harder to reason about.

## What changes

- Remove proven unreferenced private helpers; preserve their active canonical alternatives.
- Keep atomic rate-limit admission, success clearing, and cleanup; remove obsolete read/check-and-record/failure-only entry points after moving useful tests to the current API.
- Remove the no-op miss hook while retaining no-negative-cache behavior and regression coverage through actual owner lookup.
- Remove unused repository accessors, the obsolete global circuit-breaker registry, the orphan client retry module, and unused request-shape types. Keep account-scoped breakers, active retry budgets, and real wire parsing unchanged.
- Remove unused theme/mock type aliases; mock callers import canonical schema types directly.
- Remove the Accounts `Need help?` Windows port-forward panel and its private frontend client/schema; preserve OAuth login, manual callbacks, and public backend routes.
- Remove the Mail frontend surface, navigation, route, request hooks/types, and dedicated test fixtures; retain backend mail APIs, synchronization, credentials, and stored messages. Retired Mail is not a valid route and has no compatibility redirect or catch-all Dashboard fallback.
- Collapse stateless logout to cookie deletion at the HTTP boundary; remove the empty service/store deletion chain and its unnecessary database dependency.
- Consolidate identical usage-row projections and latest-model overlays in the existing usage core. Reuse canonical port parsing and trusted-proxy primitives without merging security-boundary resolvers with different invalid-header behavior.
- Share account-group/model-support projection, tolerant HTTP JSON reading, OAuth error fields, and numeric error-metadata parsing through their existing owners; preserve caller-specific logging, error classification, and retry behavior.
- Remove the invalid OpenSpec `context_docs` artifact rule and unused template comments; retain the documentation policy in shared context.
- Audit redundant aliases, wrappers, and stale documents; record evidence and retain live migration/wire compatibility.

## Scope

No changes to public backend routes, account/reset state, routing policy, database
migrations, or gateway configuration. Preserve the dirty worktree. Validate
isolated backends before any primary-service action; deployment is not required
for this cleanup. A cached Node 22/OpenSpec CLI is available for official validation.
