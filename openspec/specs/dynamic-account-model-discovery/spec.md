# dynamic-account-model-discovery Specification

## Purpose

Defines automatic per-account upstream model discovery, persistent launch-time tracking for newly released upstream models, dashboard/account visibility, and downstream dynamic catalog synchronization.

## Requirements

### Requirement: Automatic upstream model discovery runs by default per active OAuth account

`model_registry_enabled` MUST default to `true`. `ModelRefreshScheduler` MUST hydrate persisted model snapshots on startup and periodically refresh `/codex/models?client_version=<latest>` for each active `openai_oauth` account using staggered requests. `CodexVersionCache` MUST honor `select_upstream_egress()`, fall back to the npm `@openai/codex` registry if GitHub releases fail, and never downgrade below `settings.model_registry_client_version`.

#### Scenario: Merging models across plans preserves richest speed tiers
- **GIVEN** account `A` (`promax`) advertises `gpt-6.2-astra` with `["fast", "ultrafast"]`
- **AND** account `B` (`pro`) advertises `gpt-6.2-astra` with `["fast"]`
- **WHEN** the registry updates with both accounts' catalogs
- **THEN** account `A`'s snapshot lists `["fast", "ultrafast"]` and account `B`'s snapshot lists `["fast"]`
- **AND** the merged global catalog preserves `["fast", "ultrafast"]` regardless of merge order

### Requirement: Discovered models and per-account snapshots persist across restarts

The system MUST persist `discovered_models` with `first_seen_at`, `last_seen_at`, `is_initial_seed` and metadata, and `account_model_snapshots` with `models_json`, `client_version` and `refreshed_at`. The first successful population of an empty catalog MUST set `is_initial_seed=true`. Later new slugs MUST set it to false and record the refresh timestamp as `first_seen_at`.

#### Scenario: Newly launched model is recorded as new with discovery timestamp
- **GIVEN** `discovered_models` already contains baseline seeded models
- **WHEN** a later upstream refresh returns a previously unseen model slug `gpt-6.3-astra`
- **THEN** `discovered_models` persists `gpt-6.3-astra` with `is_initial_seed = false` and `first_seen_at` equal to that refresh timestamp
- **AND** subsequent restarts preserve `first_seen_at` and `is_initial_seed = false`

### Requirement: Dashboard and account APIs expose latest models, per-account models, and refresh timestamps

`GET /api/dashboard/models` MUST support `?refresh=true` and return refresh time, resolved `client_version`, automatic refresh status and interval. New models (`is_new=true`) come first by descending `first_seen_at`, then listed models by ascending priority. `GET /backend-api/codex/models` MUST narrow the live catalog to accounts selected by `X-Codex-Lb-Account` or `X-Codex-Lb-Plan`.

#### Scenario: Inspect the account catalog
- **WHEN** a client fetches `/api/accounts`, `/api/dashboard/overview` or `/backend-api/codex/accounts`
- **THEN** each account summary exposes its available models and last model refresh time (`available_models` and `models_refreshed_at` before serialization)

#### Scenario: Targeted account catalog query returns that account's live models
- **GIVEN** account `A` supports `gpt-6.2-astra` (`ultrafast`) and `gpt-6.3-beta`, while account `B` only supports `gpt-6.2-astra` (`fast`)
- **WHEN** a client requests `GET /backend-api/codex/models` with `X-Codex-Lb-Account: <A>`
- **THEN** the response includes `gpt-6.3-beta` and advertises `ultrafast` on `gpt-6.2-astra`

### Requirement: Routing honors per-account discovered models with safe fallback

For `openai_oauth` accounts, model compatibility checks MUST consult the account's live discovered model list when a snapshot exists for that account, and fall back to plan-level / bootstrap catalog checks when no per-account snapshot is present.

#### Scenario: An account snapshot narrows plan eligibility
- **GIVEN** a plan allows a model and one account's snapshot omits it
- **WHEN** the proxy selects an account or considers reusing its bridge
- **THEN** the account with that snapshot is ineligible
- **AND** an account without a snapshot still uses the plan or bootstrap catalog
