# sticky-session-operations Specification

## Purpose

See context docs for background.

## Requirements
### Requirement: Sticky sessions are explicitly typed

The system SHALL persist each sticky-session mapping with an explicit kind and effective downstream tenant so durable Codex backend affinity, durable dashboard sticky-thread routing, and bounded prompt-cache affinity can be managed independently. Mapping identity SHALL be the tuple `(tenant_id, key, kind)` rather than a process-global raw key.

#### Scenario: Backend Codex session affinity is stored as durable

- **WHEN** a backend Codex request creates or refreshes stickiness from the canonical root `Session-Id`
- **THEN** the stored mapping kind is `codex_session`
- **AND** the mapping is scoped to the request's effective downstream tenant

#### Scenario: Dashboard sticky thread routing is stored as durable

- **WHEN** sticky-thread routing creates or refreshes stickiness from a prompt-derived key
- **THEN** the stored mapping kind is `sticky_thread`
- **AND** the mapping is scoped to the request's effective downstream tenant

#### Scenario: OpenAI prompt-cache affinity is stored as bounded

- **WHEN** an OpenAI-style request creates or refreshes prompt-cache affinity
- **THEN** the stored mapping kind is `prompt_cache`
- **AND** the mapping is scoped to the request's effective downstream tenant

#### Scenario: Identical keys remain isolated across sticky-session kinds

- **WHEN** the same tenant and sticky-session key value are used for more than one kind
- **THEN** each `(tenant_id, key, kind)` mapping is stored and managed independently without overwriting the others

#### Scenario: Identical keys remain isolated across tenants

- **WHEN** two downstream tenants use the same sticky-session key and kind
- **THEN** each tenant receives an independent mapping
- **AND** refreshing or deleting one mapping does not mutate the other

### Requirement: Dashboard exposes sticky-session administration

The system SHALL provide dashboard APIs for listing sticky-session mappings, deleting one tenant-scoped mapping, and purging stale mappings.

#### Scenario: List sticky-session mappings

- **WHEN** the dashboard requests sticky-session entries
- **THEN** the response includes each mapping's `tenant_id`, `key`, `account_id`, `kind`, `created_at`, `updated_at`, `expires_at`, and `is_stale`
- **AND** the response includes the total number of stale `prompt_cache` mappings that currently exist beyond the returned page

#### Scenario: List only stale mappings

- **WHEN** the dashboard requests sticky-session entries with `staleOnly=true`
- **THEN** the system applies stale prompt-cache filtering before enforcing the result limit
- **AND** entries from different tenants remain independently identifiable

#### Scenario: Delete one mapping

- **WHEN** the dashboard deletes a sticky-session mapping by `tenant_id`, `key`, and `kind`
- **THEN** the system removes only that mapping and returns a success response

#### Scenario: Purge stale prompt-cache mappings

- **WHEN** the dashboard requests a stale purge
- **THEN** the system deletes only stale `prompt_cache` mappings across tenant namespaces and leaves durable mappings untouched

### Requirement: Prompt-cache mappings are cleaned up proactively
The system SHALL run a background cleanup loop that deletes stale `prompt_cache` mappings using the current dashboard prompt-cache affinity TTL.

#### Scenario: Cleanup loop removes stale prompt-cache mappings
- **WHEN** the cleanup loop runs and finds `prompt_cache` mappings older than the configured TTL
- **THEN** it deletes those mappings

#### Scenario: Cleanup loop preserves durable mappings
- **WHEN** the cleanup loop runs
- **THEN** it does not delete `codex_session` or `sticky_thread` mappings regardless of age

### Requirement: Sticky affinity cannot bypass an established session KYC class

Before a sticky mapping is applied or refreshed for a Codex-native request, the system MUST resolve the tenant-scoped session policy and verify that the mapped account is eligible under both that policy and all existing account restrictions. A mapping from another tenant or an incompatible established KYC class MUST NOT be reused as a preferred candidate.

Once upstream generation establishes a session's KYC class, rebinding, retry, and failover MUST remain within that class. A policy escalation that cannot preserve established continuity MUST return an explicit new-session requirement instead of overwriting the mapping with an account from the other class.

During the forward migration, a tenant-scoped miss MAY consult `legacy:shared` only for `codex_session` and `prompt_cache` mappings. A legacy mapping MUST NOT be treated as policy or account authorization. Its account MUST first survive the current tenant's API-key assignment, group, model, provider capability, status, quota, concurrency, and resolved KYC-class restrictions. A validated legacy mapping MUST be copied with an insert-if-absent operation after any session-class compare-and-swap; it MUST NOT overwrite a scoped mapping created concurrently or delete the shared legacy row. Legacy `prompt_cache` lookup MUST retain the configured TTL using the database clock. Legacy `sticky_thread` mappings MUST NOT be adopted because their prompt-derived key does not establish tenant provenance and their affinity is safely re-creatable.

#### Scenario: Compatible mapping is applied

- **WHEN** a mapping belongs to the same tenant-scoped session and established KYC class
- **AND** its account remains otherwise eligible
- **THEN** the system may apply and refresh that mapping

#### Scenario: Legacy Codex affinity is cold-adopted under a canonical key

- **WHEN** a canonical tenant-hashed Codex affinity key has no scoped mapping
- **AND** the current corroborated session or turn-state header resolves an older raw `codex_session` key in `legacy:shared`
- **AND** that legacy account survives every current caller, model, availability, continuity, and KYC restriction
- **THEN** the system may select that account and copy the raw-key binding to the canonical scoped key only after the session-class compare-and-swap succeeds
- **AND** the scoped row does not persist the raw legacy key

#### Scenario: Legacy prompt-cache affinity remains TTL bounded

- **WHEN** a tenant-scoped `prompt_cache` lookup misses and the same tenant-and-model-derived v2 key exists in `legacy:shared`
- **THEN** the system considers it only while its database timestamp is within the configured prompt-cache affinity TTL
- **AND** an expired legacy row is neither adopted nor refreshed

#### Scenario: Concurrent scoped binding wins legacy adoption

- **WHEN** a validated legacy candidate is selected but another request creates the scoped `(tenant_id, key, kind)` mapping first
- **THEN** legacy adoption leaves the scoped mapping unchanged and re-runs selection against that scoped state
- **AND** the request does not submit through the losing legacy candidate merely because it passed an earlier check

#### Scenario: Prompt-derived legacy sticky thread is not adopted

- **WHEN** a scoped `sticky_thread` mapping is absent but a raw matching row exists in `legacy:shared`
- **THEN** the service ignores the legacy row and creates fresh tenant-scoped affinity through normal selection

#### Scenario: Cross-tenant mapping is not a candidate

- **WHEN** the raw key and kind match a mapping in another tenant namespace
- **THEN** the system treats that mapping as absent for selection
- **AND** it does not refresh, delete, or expose the other tenant's mapping

#### Scenario: Uncommitted mapping can be safely rebound

- **WHEN** a session has not produced upstream generation
- **AND** its provisional mapping points to an account outside the newly resolved KYC class
- **THEN** the system may discard or rebind the provisional mapping to a policy-compatible eligible account
- **AND** no established upstream context is treated as migrated

#### Scenario: Established non-KYC mapping cannot escalate in place

- **WHEN** a session has produced upstream generation through its mapped non-KYC account
- **AND** a later turn requires KYC
- **THEN** the system preserves the existing mapping and returns an explicit new-session requirement
- **AND** it does not overwrite the mapping with a KYC account

#### Scenario: Failover stays within the established class

- **WHEN** a mapped account becomes unavailable and failover is otherwise safe
- **THEN** replacement selection considers only accounts in the session's established KYC class
- **AND** all existing API-key, model, status, budget, and capacity restrictions still apply
