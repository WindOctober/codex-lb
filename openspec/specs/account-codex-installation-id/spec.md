# account-codex-installation-id Specification

## Purpose

Defines persistent per-account `codex_installation_id` storage and wire-aligned outbound normalization so every pooled OpenAI OAuth account presents its own stable Codex installation identity upstream instead of leaking a shared downstream client installation ID.

## Requirements

### Requirement: Each stored account owns a persistent Codex installation ID

Every account MUST store a non-null `accounts.codex_installation_id`. The forward migration MUST backfill existing rows with generated UUIDv4 values independent of client input. New accounts without an explicit ID MUST receive a generated UUIDv4. Re-import, OAuth reauthentication and duplicate merges MUST preserve the target account's non-empty ID.

#### Scenario: Existing rows are backfilled during migration
- **GIVEN** an `accounts` table migrated from revision `20261114_000000_add_account_quality_monitor` containing existing rows
- **WHEN** migration `20261212_000000_add_accounts_codex_installation_id` runs
- **THEN** every existing row receives a non-null unique UUIDv4 in `codex_installation_id`
- **AND** the column constraint is `NOT NULL`

#### Scenario: Re-authentication preserves stored installation ID
- **GIVEN** an existing account `A` with stored `codex_installation_id = "inst-a"`
- **WHEN** `A` is updated via `upsert`, `upsert_openai_reauth`, or `update_openai_reauth_target`
- **THEN** `A.codex_installation_id` remains `"inst-a"`

### Requirement: Inbound client installation IDs are never trusted upstream

Inbound `x-codex-installation-id` HTTP and WebSocket headers MUST be stripped before upstream dispatch on all proxy endpoints. For Responses HTTP/SSE and WebSocket handshakes, `codex-lb` MUST NOT emit a standalone `x-codex-installation-id` header upstream.

#### Scenario: Standalone client installation header is stripped
- **WHEN** a downstream client sends `X-Codex-Installation-Id: client-inst-1`
- **THEN** upstream HTTP and WebSocket request headers omit `x-codex-installation-id`

### Requirement: Codex Responses payloads carry the selected account's installation ID

OpenAI OAuth Responses using `wire_api=codex` MUST overwrite any case variant of `client_metadata["x-codex-installation-id"]` with the selected account's ID and preserve unrelated keys. This applies to direct HTTP/SSE, per-request and relayed WebSockets, bridge prewarm, retries, failover and quality probes.

#### Scenario: Turn metadata follows account selection
- **WHEN** `x-codex-turn-metadata` in headers or `client_metadata` is a JSON object with `installation_id`
- **THEN** only that field is rewritten to the selected account's ID
- **AND** missing, malformed or non-object values remain unchanged

#### Scenario: A retry changes the selected account
- **WHEN** a retry or failover selects B after A
- **THEN** all outbound installation fields carry B's ID

#### Scenario: Client-supplied installation ID and turn metadata are replaced consistently
- **GIVEN** selected OpenAI OAuth account `A` has `codex_installation_id = "acct-a-uuid"`
- **AND** a client sends `client_metadata` with `x-codex-installation-id: "client-uuid"` and `x-codex-turn-metadata: '{"turn_id":"t1","installation_id":"client-uuid"}'`
- **WHEN** `codex-lb` dispatches the upstream Responses request or WebSocket `response.create` frame
- **THEN** `client_metadata["x-codex-installation-id"]` equals `"acct-a-uuid"`
- **AND** `client_metadata["x-codex-turn-metadata"]` has `"installation_id": "acct-a-uuid"` while preserving `"turn_id": "t1"`
- **AND** no standalone `x-codex-installation-id` header is sent

#### Scenario: Failover to a different account updates installation metadata
- **GIVEN** an HTTP bridge request originally prepared for account `A` reconnects and replays on account `B`
- **WHEN** the replayed `response.create` frame is sent to account `B`
- **THEN** `client_metadata["x-codex-installation-id"]` equals account `B`'s `codex_installation_id`

### Requirement: Compact payloads omit unsupported client metadata

Upstream Compact requests MUST strip inbound `x-codex-installation-id` headers, rewrite any nested `installation_id` inside `x-codex-turn-metadata` headers to the selected account's `codex_installation_id`, and omit `client_metadata` from the Compact JSON payload.

#### Scenario: Compact strips client_metadata and normalizes turn metadata header
- **GIVEN** a Compact request carries `X-Codex-Installation-Id` and `X-Codex-Turn-Metadata: '{"installation_id":"client-uuid","turn_id":"t2"}'`
- **WHEN** `codex-lb` forwards the Compact request for account `A`
- **THEN** the upstream request omits `x-codex-installation-id` header and omits `client_metadata` in the body
- **AND** `X-Codex-Turn-Metadata` contains `"installation_id":"<A.codex_installation_id>"`
