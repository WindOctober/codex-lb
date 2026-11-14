## ADDED Requirements

### Requirement: Alpha search resolves only an established tenant-scoped root session

When Codex session risk routing is enabled, the alpha-search adapter MUST treat `payload.id` only as a candidate native root-session identifier. It MUST derive the root-session alias inside the authenticated tenant namespace, load an already persisted canonical session through that alias, and require both an established routing class and an authoritative completed risk decision before account selection. The adapter MUST NOT create a session, classify search content, or accept `payload.id` as identity without a matching durable alias.

#### Scenario: Headerless alpha search inherits established policy
- **WHEN** an alpha-search request omits Codex session identity headers and its `payload.id` resolves to an established root-session alias in the caller's tenant
- **AND** that session has a completed authoritative decision
- **THEN** account selection applies the established session policy
- **AND** the established account is preferred before policy-compatible failover
- **AND** the search request reaches the upstream without another classifier call

#### Scenario: Unknown alpha-search session fails closed
- **WHEN** `payload.id` does not resolve to an existing root-session alias in the caller's tenant
- **THEN** the adapter returns a structured session-policy error before account selection or upstream contact
- **AND** it does not create a new alias or session policy

#### Scenario: Cross-tenant alias does not authorize search
- **WHEN** the same raw `payload.id` is established only under another tenant
- **THEN** the adapter treats the reference as unknown and fails closed before upstream contact

#### Scenario: Unestablished or undecided session fails closed
- **WHEN** `payload.id` resolves to a session whose routing class is unestablished or whose authoritative decision is absent, pending, or invalid
- **THEN** the adapter returns a structured session-policy error before account selection or upstream contact

#### Scenario: Malformed native session identifier fails closed
- **WHEN** `payload.id` is not a valid native session UUID
- **THEN** the adapter returns a structured malformed-identity error before repository alias lookup, account selection, or upstream contact
