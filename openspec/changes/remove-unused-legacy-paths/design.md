# Legacy cleanup decisions and verification

## Context and goals

Remove unused internal alternatives and consolidate equivalent implementations;
do not remove live protocol/data migrations merely because they contain `legacy`.
Reference checks include Python AST, repository-wide text/dotted references,
test replacement seams, package entry points, and normative specs. No production
service, gateway, account/reset state, or migration history has been changed.

Non-goals: changing routing policy, rewriting historical migrations, removing
working client compatibility, or deploying/restarting production services.

## Decisions

- Remove unused alternatives rather than leaving deprecated forwarding wrappers.
  Keep replacement seams only when there is a real consumer or explicit contract.
- Put identical pure projections/parsers in their existing canonical modules;
  do not introduce a new utility package, inheritance tree, or configuration layer.
- Preserve useful behavioral coverage by moving it to current APIs or an existing
  test module; remove tests whose only purpose is calling an obsolete method.
- Retain component-owned lifecycle code when extraction would couple unrelated
  state machines. A similar body alone is not evidence of dead functionality.

## Completed batches

- Removed six unreachable helpers, four obsolete limiter methods, the unused
  continuity miss hook, five facade re-exports, and three frontend type aliases.
  Useful limiter and continuity regressions now exercise the production APIs.
- Removed unused repository/accessor helpers, eight isolated request-shape types,
  the obsolete global breaker registry, and the entire unused client retry module.
  Stateless logout now expires the cookie directly without an empty service/store chain.
- Consolidated eight usage-row projections and two latest-model overlays in the
  existing usage core, plus duplicate port/trusted-proxy primitives. Read-only
  consumers accept mappings rather than demanding mutable dictionaries.
- Shared account-group/model-support projection, tolerant HTTP JSON reading,
  OAuth error fields, and numeric error-metadata parsing through existing owners.
  The 12 numeric boundary cases moved into the existing proxy error tests; the
  now-redundant standalone test file was deleted.
- Removed the invalid `context_docs` artifact rule and commented template from
  OpenSpec configuration. The same useful documentation constraints now live in
  shared context, which the actual schema supports.
- Completed the old consolidated-contract verification handoff and removed its
  task-only directory; stable evidence remains in the main capability context.

Example: an owner miss is tested by a real strict-scope lookup followed by a
cached-owner lookup; calling an empty miss method no longer constitutes coverage.

## Historical cleanup validation evidence

- Final deduplicated backend matrix: **960 passed**, including real HTTP health,
  dashboard, native streaming, and bridge behavior on temporary non-primary ports.
  Two third-party websockets/uvicorn deprecation warnings remain; no test failed.
- Baselines were run before each batch. Two obsolete-method-only tests were
  removed; a stale KYC assertion was aligned with the existing asymmetric
  fallback contract, without changing routing behavior. Numeric cases are retained.
- Auth tests use test-process-only `CODEX_LB_DASHBOARD_AUTH_MODE=standard` to
  avoid local bypass settings disabling password-management APIs.
- Legacy proxy fixtures use test-process-only
  `CODEX_LB_CODEX_SESSION_RISK_ROUTING_ENABLED=false`; production configuration is untouched.
- Node 22.23.4 from the existing npm cache: frontend typecheck and 19 selected
  theme/reset/service-tier/mock tests passed. OpenSpec 1.6.0 from the existing
  npm cache validated all 34 main specs after synchronization and this change
  passed strict validation.
- The installed Python environment is 3.14, despite project metadata saying 3.13.
  Type checks must specify the actual interpreter/version to resolve dependencies.
  The touched-file check has zero errors and two existing `rowcount` warnings
  in `accounts/repository.py`. Do not add unsafe casts or alter SQL merely to
  suppress those warnings. All 45 touched Python implementation/test files pass
  scoped Ruff lint and format checks; `git diff --check` passes.

## Verification mapping

All five tasks and all five changed requirements are implemented; the five
delta requirements match their main-spec sections after whitespace normalization.

- Atomic login admission: `core/rate_limiter/db_rate_limiter.py` and
  `modules/dashboard_auth/api.py`; limiter unit tests and multi-replica integration.
- Stateless logout: `modules/dashboard_auth/api.py`; password-auth integration
  checks success, cookie expiry, and root path. The route has no DB dependency.
- Facade absent-name ratchet: `modules/proxy/service.py` and architecture tests.
- Continuity cache semantics: `_service/continuity.py`; proxy utility tests cover
  strict misses, later committed owners, known-owner preservation, and cache bounds.
- Canonical usage projection/overlay: `core/usage/__init__.py`; account/dashboard,
  usage API, additional-usage and load-balancer tests cover the consuming paths.

No critical implementation/spec divergence was found. The two pre-existing SQL
result type warnings and two dependency deprecations above are not runtime failures.

## Retention decisions

- `load_dialect_impl` is an SQLAlchemy callback, not dead code. The account merge
  module is the registered `codex-lb-accounts` CLI. Neither is removable.
- Database migration/remapping, legacy request-log pricing, tenant-scoped sticky
  adoption, supported wire/model aliases, and documented runtime replacement seams
  have real consumers and remain. Do not replace permission checks with defaults.
- Firewall and locality XFF resolvers intentionally differ on malformed headers;
  only their identical pure primitives were shared.
- At the earlier retention review, none of the 49 checked active changes had all delta requirements exactly
  synchronized to current main specs. Do not delete those directories on task
  checkbox status alone; newer or missing contracts need separate reconciliation.
- News and Scholar own separate snapshot schemas, bootstrap recovery, process
  sets, and refresh tasks; News additionally owns TrendRadar refresh and item
  state. Small cache/time/process helpers remain local rather than introducing
  a generic stateful mixin. Old bootstrap detection still migrates persisted caches.
- Usage shutdown cancels the global refresh singleflight; model and sticky
  schedulers have different lock/work ownership. Their short start/stop loops
  remain explicit. Historical Alembic revision bodies stay self-contained.
- Pydantic validators are framework entry points for separate request models;
  cleanup closures capture different transport/lifecycle owners. Neither is an
  unused alternative implementation to delete.
- Final source/spec/test reference and exact-body scans found no additional
  proven dead entry points; remaining duplicate groups have the reasons above.

## Risks / trade-offs

- Dynamic imports and monkeypatch hooks can look unused → audit text/string
  references and normative ownership as well as AST calls before deletion.
- Merging similar security helpers can change fallback behavior → retain distinct
  XFF boundary resolvers and caller-specific OAuth error classification.
- Local environment overrides can distort tests → use explicit test-process-only
  auth/routing settings, without changing `.env` or the running backend.
- Broad dirty worktree obscures attribution → preserve unrelated changes and do
  not report the repository-wide diff as the size of this cleanup.

## Migration and deployment

Follow-up UI cleanup (2026-11-14): remove the Accounts Windows OAuth help component,
toggle state, and its frontend-only runtime-address client/schema. Login and manual
callbacks remain in the existing OAuth dialog; the public backend address route is
retained. This follow-up publishes rebuilt frontend assets only, with no backend
or Caddy restart. Earlier backend cleanup deployment notes below remain historical.

The same frontend-only cleanup removes Mail navigation (desktop/mobile), its page,
client, hooks, schemas, obsolete page/schema tests, and dedicated mock state/handlers.
The retired `/mail` path remains unregistered, without a compatibility route or
catch-all Dashboard redirect. Backend mail APIs, synchronization, credentials, and messages
are deliberately untouched; ordinary account email fields are not mailbox features.

Mail-removal verification: TypeScript, scoped ESLint, production build, strict
change validation, and isolated-backend health/dashboard preflight passed. Full
frontend testing passed 407 tests; one unrelated TOTP assertion still omits the
existing `starredAccountOverrideEnabled` payload field. Neither that test nor TOTP
implementation was changed in this follow-up. Live browser checks verified
desktop/mobile navigation omits Mail and no mail API requests are issued. The
initial generic Dashboard fallback and its two tests were subsequently removed
at the user's request; retired Mail is not a valid route. No backend/Caddy restart or mail-data deletion
was performed; removed tracked frontend files remain recoverable from Git.

## Batch audit update

The later commit audit fixed the stale TOTP assertion, isolated tests from deployment
`.env` settings and shutdown state, and removed duplicate React keys in account
details. Its final backend run passed 3153 tests with 43 environment-dependent
skips; the separate launcher matrix passed five cases. All 408 frontend tests,
TypeScript, ESLint, the isolated-output production build, Ruff, and all 35 main
spec validations passed. These results supersede the earlier incomplete test
handoff above, not the historical deployment record.

Cleanup and related features are submitted in separate audited commits. No schema
or data migration is needed for this cleanup itself, and this commit audit performs
no production deployment. Deleted tracked source/test files
have their committed versions in Git; no backup archives were created. A future
deployment must repeat the isolated-backend preflight before restarting only the
2456 backend, leaving the 2455 Caddy gateway untouched.
