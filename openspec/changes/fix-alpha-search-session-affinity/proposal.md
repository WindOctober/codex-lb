## Why

Codex standalone web-search requests do not carry the canonical session headers required by normal Responses requests. The current alpha-search adapter nevertheless invokes the strict header resolver, so locally valid searches are rejected before reaching the upstream.

## What Changes

- Resolve `alpha/search.payload.id` only as a tenant-scoped candidate for an already persisted root-session alias.
- Require an established session policy and completed authoritative risk decision before search account selection.
- Prefer the session's established account while retaining policy-compatible failover.
- Fail closed for malformed, unknown, cross-tenant, unestablished, or undecided search session references.
- Add regression tests for successful inheritance and every fail-closed boundary.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `codex-session-risk-routing`: Specify the native alpha-search identity bridge and its same-tenant, established-policy requirements.

## Impact

The change affects Codex session identity helpers, session-routing lookup, the alpha-search proxy runtime, and its unit/integration coverage. It does not change Caddy or the upstream alpha-search wire payload.
