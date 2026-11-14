# Legacy cleanup

- [x] Audit production, test, string-based, and normative references for the first cleanup batch.
- [x] Record baseline tests, remove unused helpers, and migrate obsolete limiter/miss-hook tests to current behavior.
- [x] Audit facade exports, frontend aliases, duplicate wrappers, and remaining change documents; remove safe candidates or record specific retention reasons.
- [x] Run focused regressions, lint/type checks, reference checks, and an isolated backend preflight without touching primary ports.
- [x] Sync stable requirements/context and run official OpenSpec validation; do not mark unverified work archived.
- [x] Remove the Accounts Windows OAuth help surface and its unused frontend dependencies; verify retained OAuth actions and publish frontend assets without restarting services.
- [x] Remove Mail frontend implementation and dedicated mocks/tests, verify navigation, and publish frontend-only assets.
- [x] Remove the unrequested unknown-route Dashboard fallback and its dedicated tests; keep retired Mail unregistered.
