# subagent-account-routing Specification

## Purpose

Define per-request account/plan targeting, free-account prohibition, plan-level service-tier capability enforcement (`promax` for `ultrafast`, paid plans for `fast`/`priority`), and secret-free proxy routing inspection for subagent workloads.

## Requirements

### Requirement: Per-request account and plan targeting within authorized scope

Protected Responses and compact routes under `/backend-api/codex` and `/v1`, Responses WebSockets and `/backend-api/codex/alpha/search` SHALL accept optional case-insensitive `X-Codex-Lb-Account` and `X-Codex-Lb-Plan` headers. Both MUST be stripped upstream. Selectors MUST only narrow API-key assignments and group permissions.

#### Scenario: Account and plan selectors are combined
- **WHEN** a caller supplies comma-separated accounts and a plan
- **THEN** exact IDs, exact emails and unique email local parts match case-insensitively within authorized non-free accounts
- **AND** the plan accepts `paid` or a canonical non-free name (`promax`, `pro`, `plus`, `team`, `business`, `enterprise`, `edu`)

#### Scenario: Unique account selector narrows pool routing to the requested account

- **WHEN** a caller sends `X-Codex-Lb-Account: example.user2` (or full email / ID) with a pool API key
- **THEN** candidate selection and HTTP bridge session reuse restrict execution exclusively to that matched non-free account
- **AND** `X-Codex-Lb-Account` is not forwarded to the upstream provider

#### Scenario: Ambiguous or unauthorized account selector fails fast

- **WHEN** `X-Codex-Lb-Account` matches multiple authorized non-free accounts by local-part or matches zero authorized non-free accounts
- **THEN** the proxy rejects the request with HTTP 400 (`ambiguous_target_account` or `target_account_not_found`) before upstream submission

#### Scenario: Targeted account unavailable does not silently spill over to other accounts

- **WHEN** a caller targets a specific paid account whose status is `paused` or `quota_exceeded`
- **THEN** the proxy fails closed with no eligible account rather than routing to an unselected pool account

### Requirement: Free accounts cannot be targeted or selected under paid/fast/ultrafast policies

The proxy MUST reject any `X-Codex-Lb-Plan` containing `free` or `free_workspace` and MUST reject any `X-Codex-Lb-Account` selector that matches only free accounts with HTTP 400 and error code `free_account_forbidden`. Whenever `X-Codex-Lb-Plan: paid` (or any explicit plan/account header) is supplied, all `free` and `free_workspace` accounts MUST be excluded from selection.

#### Scenario: Targeting a free account by email or plan is rejected

- **WHEN** a caller sends `X-Codex-Lb-Plan: free` or `X-Codex-Lb-Account` matching a `free` account
- **THEN** the proxy returns HTTP 400 in OpenAI error format with `code: "free_account_forbidden"`

### Requirement: Service-tier plan capability enforcement for ultrafast and fast

For OAuth accounts `ultrafast` MUST require `promax`. The `priority` tier (alias `fast`) MUST require a paid plan, including recognized paid subtypes. API-key `enforced_service_tier` MUST accept `ultrafast`. Load balancing and bridge reuse MUST enforce the effective tier even without selectors. Explicit scopes with no compatible account MUST fail preflight with HTTP 400 and `service_tier_not_supported_for_plan`.

#### Scenario: Non-promax account rejected for ultrafast

- **WHEN** a caller targets a `pro` account (or `X-Codex-Lb-Plan: pro`) with `service_tier: "ultrafast"`
- **THEN** the proxy rejects the request with HTTP 400 and `code: "service_tier_not_supported_for_plan"`

#### Scenario: Pool ultrafast request routes exclusively to promax

- **WHEN** a pool contains both active `pro` and active `promax` accounts and a caller sends `service_tier: "ultrafast"` without `X-Codex-Lb-Account`
- **THEN** `LoadBalancer` selects only from eligible `promax` accounts and does not reuse an HTTP bridge session bound to a `pro` account

#### Scenario: Non-promax paid account accepts fast

- **WHEN** a caller targets an active `pro` account with `service_tier: "fast"` (normalized to `"priority"`)
- **THEN** the request is accepted and routed to that `pro` account with `service_tier: "priority"`

### Requirement: Secret-free proxy account and session routing inspection

Under `/backend-api/codex` and `/v1`, the proxy SHALL use `validate_proxy_api_key` for `GET /accounts` and `GET /routing/sessions/{session_id}`. Return only authorized non-free accounts with ID, email, selector alias, plan, provider, status, supported tiers and latest primary/secondary remaining quota. Neither endpoint may expose credentials.

#### Scenario: Scope a session summary
- **WHEN** the client requests a session by ID
- **THEN** only `request_logs` for that session and authenticated `api_key_id` contribute, using the local unauthenticated scope when proxy auth is disabled
- **AND** the summary includes `request_count`, `routed_accounts`, `models`, `requested_service_tiers`, `actual_service_tiers` and token totals

#### Scenario: Authorized caller lists eligible non-free accounts and capabilities

- **WHEN** a caller invokes `GET /backend-api/codex/accounts` with a valid proxy API key
- **THEN** only non-free accounts permitted for that API key are returned, with `ultrafast` listed in `supported_service_tiers` for `promax` accounts and `priority` (not `ultrafast`) as the top speed tier for `pro` accounts

#### Scenario: Session routing summary verifies routed account and tier

- **WHEN** a Codex session completes one or more turns through `codex-lb` and queries `GET /backend-api/codex/routing/sessions/{session_id}` with the same API key
- **THEN** the response reports the exact account email(s), `plan_type`, `requested_service_tier`, and `actual_service_tier` recorded for that session
