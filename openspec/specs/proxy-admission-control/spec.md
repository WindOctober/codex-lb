# proxy-admission-control Specification

## Purpose
Define how the proxy protects itself under load while preserving short request paths and surfacing local overload clearly.

## Requirements
### Requirement: Downstream proxy admission is split by traffic class

The system MUST enforce independent downstream admission limits for proxy HTTP requests, proxy websocket sessions, compact HTTP requests, and dashboard traffic. Exhausting one proxy lane MUST NOT consume capacity from the others.

#### Scenario: Websocket session load does not starve HTTP responses
- **WHEN** the proxy websocket admission lane is full
- **THEN** new websocket sessions are rejected locally
- **AND** eligible proxy HTTP requests may still proceed if their own lane has capacity

#### Scenario: Compact lane survives general proxy load
- **WHEN** the general proxy HTTP lane is saturated
- **AND** the compact lane still has capacity
- **THEN** `/backend-api/codex/responses/compact` and `/v1/responses/compact` requests continue to be admitted

### Requirement: Local overload responses are explicit

When the proxy rejects a request locally because an admission lane or expensive-work stage is full, it MUST return a local-overload response with a `Retry-After` header. HTTP requests MUST use an OpenAI-style error envelope and websocket handshake denials MUST use an HTTP denial response instead of a pre-accept close frame.

#### Scenario: HTTP admission rejection returns explicit overload envelope
- **WHEN** a proxy HTTP request is rejected locally for overload
- **THEN** the response status is `429`
- **AND** the response includes `Retry-After`
- **AND** the error payload identifies the failure as local proxy overload instead of upstream unavailability

#### Scenario: Websocket handshake rejection returns explicit overload status
- **WHEN** a websocket handshake is rejected locally for overload
- **THEN** the client receives an HTTP denial response with the real overload status
- **AND** the server access log reflects that overload status instead of `403 Forbidden`

### Requirement: Expensive upstream work is admission controlled

The proxy MUST enforce separate in-process admission limits for token refresh, upstream websocket connect, and first-turn response creation.

#### Scenario: Token refresh admission rejects excess work
- **WHEN** concurrent forced token refresh work reaches the configured refresh limit
- **THEN** additional refresh attempts are rejected locally with an explicit overload response

#### Scenario: Response creation admission releases after first upstream acceptance
- **WHEN** the proxy is waiting for an upstream response to be created
- **THEN** that request holds a response-create admission slot
- **AND** the slot is released when the request receives `response.created` or fails before creation completes

### Requirement: Codex session policy constrains account eligibility before routing

When Codex session risk routing is enabled, the proxy MUST resolve the current turn's tenant-scoped session policy before applying sticky affinity, preferred-account reuse, HTTP bridge reuse, upstream WebSocket reuse, routing-strategy scoring, or retry selection. Session-policy eligibility MUST be intersected with account status, model support, service tier, API-key assigned-account and group restrictions, API-key KYC restrictions, local capacity, and all other existing eligibility rules; session policy MUST NOT expand the candidate set permitted by those rules.

Classification requests and KYC-required or indeterminate main turns MUST select only eligible KYC
accounts. An ordinary `unestablished` or `non_kyc` session MUST allow both account classes and MUST
prefer eligible non-KYC accounts. It MUST permit an eligible KYC account when no non-KYC account
remains under the effective health tier, recovery-probe cadence, and all hard restrictions. A
persisted `kyc` session MUST remain KYC-only and MUST NOT select a non-KYC account.

When the persisted starred-account override is enabled, an eligible starred account MUST take
precedence over the ordinary non-KYC preference. A pre-warning `reactive_non_kyc` ordinary session
MUST also admit eligible KYC accounts while the override is enabled. The override MUST NOT expand
the candidate set permitted by API-key scope, account groups, model/provider capability, health,
quota, concurrency, recovery-probe cadence, or KYC-required policy. When disabled, ordinary and
reactive non-KYC behavior MUST remain unchanged.

The ordinary non-KYC preference MUST operate only inside the highest-priority effective health tier selected by normal `HEALTHY > PROBING > DRAINING` routing. It MUST NOT promote a lower-tier non-KYC account over a higher-tier KYC account. A PROBING account MAY override a HEALTHY account only through an explicit recovery-probe claim admitted by the existing bounded probe cadence.

#### Scenario: New turn classification uses only KYC credentials

- **WHEN** a new user turn requires a classification decision
- **THEN** classifier account selection considers only eligible KYC accounts
- **AND** the main upstream request is not admitted until classification reaches a terminal policy decision

#### Scenario: Risky turn excludes non-KYC accounts before affinity

- **WHEN** a turn resolves to KYC-required risk
- **AND** a sticky mapping, preferred account, bridge, or WebSocket points to a non-KYC account
- **THEN** the non-KYC account is excluded before that affinity or reuse candidate is applied
- **AND** the affinity candidate cannot bypass session-policy eligibility

#### Scenario: Indeterminate classification fails closed

- **WHEN** classification times out, fails, or returns an indeterminate result
- **THEN** the main turn is treated as KYC-required for account eligibility
- **AND** the proxy does not fall back to a non-KYC account

#### Scenario: Ordinary turn prefers non-KYC without widening access

- **WHEN** an ordinary `unestablished` or `non_kyc` session has both non-KYC and KYC accounts in the same effective health tier after all hard restrictions
- **THEN** account selection prefers a non-KYC account
- **AND** a KYC fallback remains subject to the authenticated API key's existing restrictions

#### Scenario: Starred override selects a compatible KYC account for ordinary work

- **GIVEN** the starred-account override is enabled
- **AND** an ordinary session can use both an eligible non-KYC account and an eligible starred KYC account
- **WHEN** account selection runs
- **THEN** the starred KYC account is selected

#### Scenario: Starred override preserves KYC-required isolation

- **GIVEN** the starred-account override is enabled
- **AND** a KYC-required session has only a starred non-KYC account in scope
- **WHEN** account selection runs
- **THEN** the non-KYC account remains ineligible
- **AND** the existing KYC-route-unavailable behavior is returned

#### Scenario: Existing ordinary affinity moves at the next safe boundary

- **GIVEN** the starred-account override is enabled
- **AND** an ordinary session is pinned to a non-starred account
- **AND** an eligible starred account exists and affinity mutation is allowed
- **WHEN** the next account selection runs
- **THEN** the session is rebound to the starred account before the request is sent

#### Scenario: Established ordinary session falls back to KYC

- **WHEN** an established `non_kyc` session has no eligible non-KYC account in the effective selection tier
- **AND** an eligible in-scope KYC account remains
- **THEN** selection may return the KYC account instead of terminal `no_accounts`
- **AND** the persisted session remains ordinary and non-KYC-preferred

#### Scenario: Ordinary preference does not bypass health recovery cadence

- **WHEN** an ordinary session has an eligible HEALTHY KYC account and an eligible PROBING non-KYC account
- **AND** the PROBING account has not received an explicit bounded recovery-probe claim for this request
- **THEN** account selection uses the HEALTHY KYC tier
- **AND** non-KYC preference does not consume or bypass the PROBING account's controlled recovery cadence

#### Scenario: Claimed recovery probe remains authoritative

- **WHEN** an eligible PROBING account receives an explicit bounded recovery-probe claim
- **AND** a HEALTHY account also remains eligible
- **THEN** the claimed PROBING account receives that recovery request
- **AND** ordinary non-KYC preference does not suppress or create additional probe opportunities

#### Scenario: No permitted KYC account is available

- **WHEN** a classifier, risky turn, indeterminate turn, or persisted `kyc` session requires KYC
- **AND** no KYC account remains after existing tenant, API-key, model, status, and capacity restrictions
- **THEN** the proxy returns a stable fail-closed unavailability error
- **AND** it neither selects a non-KYC account nor retries outside the permitted candidate set

#### Scenario: Same session identifier does not cross tenant restrictions

- **WHEN** two tenants use the same raw Codex session identifier
- **AND** their API keys permit different account sets
- **THEN** admission evaluates each tenant-scoped session only against its own permitted account set
- **AND** a decision or sticky candidate from one tenant does not affect the other

### Requirement: Classifier attempts obey current account admission and health state

Before sending an internal classification request, the proxy MUST reserve capacity against
both the selected account's concurrency limit and that account's configured classifier-model
concurrency limit. It MUST then re-read or otherwise authoritatively verify that the account
is currently `ACTIVE`, remains `kyc_enabled`, and still supports the configured classifier
model immediately before upstream submission. A failed or rejected classifier attempt MUST
settle its capacity reservation exactly once and MUST update the existing account-health
failure and cooldown state used by subsequent classifier selection. These controls MUST NOT
be bypassed merely because classifier traffic is internal.

#### Scenario: Classifier account-model capacity is exhausted

- **WHEN** an otherwise eligible KYC classifier account has no account-level or classifier-model concurrency capacity
- **THEN** the proxy does not send a classifier request through that account
- **AND** bounded classifier failover considers only another KYC account with available capacity, otherwise the turn resolves fail-closed as `indeterminate`

#### Scenario: Selected classifier account changes before send

- **WHEN** a selected classifier account becomes non-`ACTIVE`, loses `kyc_enabled`, or loses classifier-model eligibility after selection but before upstream submission
- **THEN** the pre-send recheck rejects that attempt and sends no user content through the account
- **AND** the reservation is released before bounded failover or an `indeterminate` result

#### Scenario: Classifier upstream failure enters health backoff

- **WHEN** a classifier attempt reaches an eligible KYC account and fails with an account-health-relevant upstream error
- **THEN** the proxy records that failure through the normal account health mechanism and settles the classifier reservation
- **AND** subsequent classifier selection observes the resulting cooldown or backoff instead of immediately hot-looping on the same unhealthy account

### Requirement: Recoverable account exhaustion waits within request budgets

When no account is immediately selectable because every otherwise eligible account is temporarily rate-limited, quota-limited, cooling down, or held in bounded transient-error backoff with a known recovery time, the proxy MUST treat the selection result as recoverable until the existing request budget expires. The proxy MUST NOT wait for permanently unavailable states such as paused, deactivated, missing model support, or unknown recovery time.

#### Scenario: All eligible accounts have known recovery times

- **WHEN** every eligible account is temporarily unavailable due to a rate limit, quota reset, cooldown, or bounded transient-error backoff
- **AND** at least one unavailable account has a known future recovery time
- **THEN** account selection reports a retry-after duration instead of a terminal `no_accounts` condition
- **AND** callers may wait within their existing request budgets for a later selection attempt.

#### Scenario: Permanent unavailability still fails fast

- **WHEN** every matching account is paused, deactivated, unsupported, or unavailable without a known recovery time
- **THEN** account selection reports a terminal failure
- **AND** the proxy does not hold the request open solely for account recovery.

#### Scenario: A single policy-compatible account is in transient-error backoff

- **WHEN** an established Codex session has exactly one otherwise policy-compatible account
- **AND** that account is temporarily excluded only by bounded transient-error backoff
- **THEN** account selection reports the remaining backoff as retry-after metadata instead of terminal `no_accounts`
- **AND** the proxy preserves the established session policy while waiting.

### Requirement: Least-loaded routing spreads current account/model pressure

The proxy SHALL support a `least_loaded` routing strategy. After hard eligibility, health-tier,
KYC, API-key, model, quota-safety, and recovery-probe processing, it MUST select from the eligible
priority pool using the lowest current normalized account/model load. HTTP bridge selection MUST
also account for active bridge-session pressure. Disabled limits MAY use raw active count.

The strategy MUST preserve sticky affinity when it remains eligible. It MUST NOT apply starred or
reset-primer concentration preferences to a new unpinned selection. Reaching a hard concurrency
limit MUST continue to exclude the full account.

#### Scenario: Partially loaded account loses to idle peer

- **GIVEN** two otherwise equivalent eligible accounts
- **AND** one has active work while the other is idle for the requested model
- **WHEN** `least_loaded` selection runs
- **THEN** the idle account is selected

#### Scenario: Existing sticky affinity remains stable

- **GIVEN** an eligible sticky mapping to a more-loaded account
- **WHEN** `least_loaded` selection runs for that session
- **THEN** the pinned account remains selected

#### Scenario: Star does not concentrate least-loaded routing

- **GIVEN** an idle non-starred account and a busier starred account are both eligible
- **WHEN** `least_loaded` selection runs for an unpinned request
- **THEN** the idle non-starred account is selected

#### Scenario: Claimed probe remains authoritative

- **GIVEN** a PROBING account has a bounded recovery-probe claim
- **WHEN** `least_loaded` selection runs
- **THEN** the claimed account receives that probe regardless of ordinary load score

### Requirement: Weekly quota usage is health-tier neutral

The proxy MUST NOT assign or retain `DRAINING` or `PROBING` health tiers solely because of an account's secondary or weekly usage percentage. An account with remaining weekly quota MUST remain eligible for its ordinary health tier unless another health or eligibility rule applies. Explicit weekly quota exhaustion MUST continue to make the account unavailable through the existing quota eligibility path.

#### Scenario: High weekly usage remains healthy

- **WHEN** an active account has 96% weekly usage
- **AND** it has no primary-window drain signal, recent error drain signal, or other eligibility restriction
- **THEN** weekly usage does not demote the account from `HEALTHY`
- **AND** ordinary account selection may route traffic to it

#### Scenario: Weekly exhaustion remains enforced

- **WHEN** an account's weekly quota is exhausted
- **THEN** the existing quota eligibility path excludes the account
- **AND** health-tier neutrality does not bypass quota exhaustion

#### Scenario: Independent soft-drain signals remain effective

- **WHEN** an account meets the primary-window drain condition or the recent-error drain condition
- **THEN** the soft-drain state machine may demote the account according to those signals
- **AND** its weekly usage percentage does not alter that decision

### Requirement: Weekly quota usage does not create budget pressure

The proxy MUST NOT classify an account as above the proactive budget threshold solely because of its secondary or weekly usage percentage. Weekly usage below exhaustion MUST NOT remove an account from fresh budget-safe routing or force reallocation of an otherwise eligible sticky mapping. The configured budget threshold MUST continue to apply to primary-window usage.

#### Scenario: High weekly usage remains in fresh routing

- **WHEN** an account has 96% weekly usage and no primary-window budget pressure
- **AND** another account remains below the configured budget threshold
- **THEN** the budget-safe prefilter retains both accounts
- **AND** the configured routing strategy decides between them

#### Scenario: High weekly usage preserves sticky affinity

- **WHEN** an otherwise eligible sticky mapping points to an account with 96% weekly usage and no primary-window budget pressure
- **THEN** weekly usage does not force the mapping to reallocate
- **AND** the pinned account remains eligible for continuity

#### Scenario: Primary-window budget pressure remains effective

- **WHEN** an account's primary-window usage exceeds the configured budget threshold
- **THEN** existing budget-safe routing and sticky reallocation policy may prefer a lower-pressure account
- **AND** weekly neutrality does not disable that primary-window policy
