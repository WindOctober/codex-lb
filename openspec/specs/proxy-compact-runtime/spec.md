# proxy-compact-runtime Specification

## Purpose

Define the typed internal boundary and behavior-preservation contract for compact response orchestration.

## Requirements

### Requirement: Compact orchestration has a typed runtime boundary

The compact request state machine MUST be implemented outside the proxy facade behind an explicit typed service capability boundary, while `ProxyService.compact_responses` remains callable with the existing signature.

#### Scenario: Existing compact caller
- **WHEN** an existing API route invokes `ProxyService.compact_responses`
- **THEN** method lookup, arguments, return type, and raised proxy errors MUST remain compatible

#### Scenario: Runtime dependencies
- **WHEN** compact orchestration needs settings, encryption, admission, account selection, refresh, accounting, or logging
- **THEN** it MUST use explicit service capabilities or existing pure helpers without importing the proxy facade back into the runtime module

### Requirement: Compact account and retry semantics are preserved

The extracted compact runtime MUST preserve affinity, account selection, request-budget, retry,
refresh, failover, and provider compatibility behavior. For a Codex-native compact request, it
MUST resolve an existing tenant-scoped canonical session policy and its authoritative completed
session risk decision before affinity lookup, account selection, or upstream work and MUST apply
the asymmetric KYC policy: `kyc` permits only KYC accounts, while `non_kyc` prefers non-KYC and
permits KYC fallback.

Compact is a continuation operation rather than the session's first classifiable user request. The
compact runtime MUST NOT invoke the risk classifier, derive a new risk verdict from compact input,
require a decision for the exact compact `turn_id`, establish a missing session policy, or downgrade
a `kyc` policy. Missing, pending, conflicting, or incompatible session-policy state MUST fail
closed before upstream submission.

#### Scenario: Successful compact request

- **WHEN** a policy-compatible eligible account returns a successful compact response
- **THEN** the runtime MUST record account success, settle API-key usage, and return the response without selecting another account

#### Scenario: First authentication failure

- **WHEN** the upstream returns 401 before the forced-refresh retry has been used
- **THEN** the runtime MUST force-refresh the same account once and retry within the remaining request budget

#### Scenario: Repeated transient server failure

- **WHEN** an account repeatedly returns HTTP 500 through the configured same-account retry count
- **THEN** the runtime MUST record the transient failures, exclude that account, and attempt another policy-compatible eligible account when the failover budget allows

#### Scenario: Same-contract retry

- **WHEN** an upstream transport error is marked retryable on the same contract and the safe retry budget remains
- **THEN** the runtime MUST retry without prematurely changing account or surfacing the error

#### Scenario: Unsupported provider wire API

- **WHEN** the selected provider does not expose the Codex compact wire API
- **THEN** the runtime MUST fail closed with the existing not-implemented proxy error and MUST NOT synthesize compact output through a different transport

#### Scenario: Compact preserves KYC-required policy

- **WHEN** a tenant-scoped session has a persisted `kyc` policy
- **AND** that session submits a compact request with corroborating canonical identity
- **THEN** affinity and retry selection remain constrained to eligible KYC accounts
- **AND** ordinary-account preference does not downgrade KYC-required continuity

#### Scenario: Ordinary compact falls back to KYC

- **WHEN** a tenant-scoped `non_kyc` session submits compact with no eligible non-KYC account
- **AND** an eligible in-scope KYC account remains
- **THEN** compact selection may use the KYC account
- **AND** the persisted session remains ordinary and non-KYC-preferred

#### Scenario: Compact input is not independently classified

- **WHEN** a compact request contains text or a changed logical-turn body that would produce a different verdict if classified independently
- **THEN** the compact runtime reuses the root session's completed decision without invoking the classifier or comparing content fingerprints
- **AND** it continues under the previously established session policy

#### Scenario: Compact has no established session policy

- **WHEN** a Codex-native compact request resolves no tenant-scoped session policy
- **THEN** the runtime returns a stable policy-required error before affinity lookup or upstream submission
- **AND** it does not infer policy from `prompt_cache_key` or compact input

#### Scenario: Compact session decision is missing or pending

- **WHEN** Compact resolves an established session whose authoritative session decision is missing or remains pending beyond the bounded wait
- **THEN** the runtime fails closed before affinity lookup or upstream submission
- **AND** it does not create a compact-specific decision or classifier call

#### Scenario: Compact identity conflicts with persisted continuity

- **WHEN** compact identity signals conflict or resolve continuity owned by another tenant or incompatible KYC-required policy
- **THEN** the runtime fails closed without reusing that affinity, account, bridge, or previous response state
- **AND** it does not reveal the other tenant's continuity details

#### Scenario: Compact cannot bypass cyber escalation

- **WHEN** the root session has been escalated from ordinary to risky by exact `cyber_policy`
- **THEN** the runtime returns an explicit new-session requirement
- **AND** it does not submit compact through either ordinary account class

### Requirement: Compact accounting and observability are preserved

The extracted compact runtime MUST preserve API-key reservation settlement, request logging, service-tier attribution, and error reporting on every terminal path.

#### Scenario: Successful accounting
- **WHEN** a compact response contains usage and service-tier data
- **THEN** the runtime MUST settle usage and log token counts, latency, requested tier, actual tier, and successful status using the existing rules

#### Scenario: Terminal failure accounting
- **WHEN** all retries fail or a non-retryable error is surfaced
- **THEN** the runtime MUST release or settle the reservation according to existing API-key semantics and write the terminal request log from the `finally` path

#### Scenario: Session admission fails after reservation ownership transfer
- **WHEN** starting session inference fails or is cancelled after the compact runtime takes ownership of the reservation
- **THEN** the runtime MUST execute terminal reservation cleanup even if no upstream call has started

#### Scenario: Local admission overload
- **WHEN** local compact response-create admission rejects work
- **THEN** the runtime MUST surface the existing local overload error without penalizing the selected upstream account

### Requirement: Compact attempt resources remain request-scoped

The extracted compact runtime MUST restore attempt-local timeout override state on every terminal path.

#### Scenario: Failure before the upstream compact call
- **WHEN** provider validation or local admission terminates an attempt before the upstream compact call starts
- **THEN** the runtime MUST leave compact timeout overrides at their pre-attempt values
