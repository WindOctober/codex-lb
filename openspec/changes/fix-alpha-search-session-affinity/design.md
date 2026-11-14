## Context

Normal Responses calls carry `Session-Id`, `Thread-Id`, and `X-Codex-Turn-Metadata`, while Codex 0.144/0.145 standalone web search sends only the standard authentication/originator headers. In the native client, alpha-search `payload.id` is populated from `session_store.level_id()`, the root session UUID. The current adapter sends a synthetic compact request through the strict header resolver and therefore rejects valid searches locally.

The durable session store already persists tenant-scoped hashed aliases, authoritative session decisions, routing class, and the established account. No schema migration is required.

## Goals / Non-Goals

**Goals:**

- Bridge the native alpha-search identifier to an existing canonical session without trusting the raw identifier globally.
- Preserve fail-closed risk routing and tenant isolation.
- Prefer the established account and retain policy-compatible failover.
- Keep the upstream alpha-search request shape unchanged.

**Non-Goals:**

- Creating a session from an alpha-search request.
- Classifying search queries independently.
- Adding identity headers to clients or changing Caddy.
- Treating arbitrary opaque search IDs as trusted session identity.

## Decisions

1. Add one public identity helper that validates a native UUID and derives the existing tenant-scoped hashed alias. This reuses the identity module's single hashing implementation; duplicating the hash recipe in search is rejected.
2. Add a continuation lookup path that resolves only `root_session` aliases and loads the completed session-level decision. Calling the normal request resolver is rejected because it both requires headers and can observe/create session state.
3. Represent the lookup result as a small established-session route without fabricating a `CodexSessionIdentity`; the raw root UUID is not recoverable from persisted hashes, and search does not provide thread/turn identity.
4. Scope the first account-selection attempt to `established_account_id` when present. If it is temporarily unavailable, the existing second attempt uses the full policy-compatible pool without rebinding the durable owner.
5. Keep prompt-cache affinity for the search protocol itself, but namespace it with the resolved tenant and constrain it by the established policy.

## Risks / Trade-offs

- **Old clients could send non-UUID search IDs** → Risk-routing-enabled requests fail closed; legacy behavior remains unchanged when the feature is disabled.
- **The established account may be temporarily unavailable** → The bounded second selection attempt permits only policy-compatible candidates.
- **A raw UUID can be guessed** → Alias hashing includes the trusted tenant scope, and repository lookup never crosses tenants.
- **Search has no turn identity for activity accounting** → Do not fabricate inference activity; parent Responses activity remains authoritative.

## Migration Plan

Deploy after unit/integration tests and isolated backend verification. No data migration is needed. Rollback is a code-only revert; durable aliases and session policies are unchanged.

## Open Questions

None.
