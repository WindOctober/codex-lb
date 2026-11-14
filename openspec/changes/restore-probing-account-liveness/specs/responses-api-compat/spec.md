## ADDED Requirements

### Requirement: Probing accounts receive bounded recovery traffic

When soft drain is enabled, the proxy MUST allow an otherwise eligible PROBING account to claim a recovery selection from rebindable traffic even while a HEALTHY account exists. Rebindable traffic includes requests without an affinity key and prompt-cache affinity requests that do not yet have a stored account binding; it excludes existing affinity bindings and continuity-bearing Codex-session or sticky-thread requests. Each load-balancer runtime MUST admit no more than one such selection for the same account during the configured probe interval, MUST choose among due PROBING accounts by the oldest prior selection with account identifier as a deterministic tie-breaker, and MUST preserve normal `HEALTHY > PROBING > DRAINING` preference between recovery opportunities. A claimed recovery selection MUST take precedence over starred, reset-primer, and configured routing-strategy preferences, but MUST NOT bypass account scope, group, model, quota, rate-limit, cooldown, transient-error backoff, or caller-supplied exclusions. A prompt-cache request used for recovery MUST NOT create a reusable soft prompt-cache binding to the PROBING account. If that request establishes an explicit hard turn-state continuity key, the proxy MAY preserve the selected account only for requests carrying that hard continuity key.

#### Scenario: Due probing account receives recovery traffic while healthy capacity exists

- **GIVEN** an otherwise eligible PROBING account is due for recovery selection
- **AND** an otherwise eligible HEALTHY account exists
- **WHEN** a rebindable account selection runs
- **THEN** the PROBING account is selected for that recovery request.

#### Scenario: Probe cadence bounds repeated recovery selections

- **GIVEN** a PROBING account has received a recovery selection
- **WHEN** another rebindable selection runs before that account's configured probe interval has elapsed
- **THEN** that account is not selected as a recovery override
- **AND** normal health-tier and routing-strategy selection applies.

#### Scenario: Probe opportunity is atomic under concurrent selection

- **GIVEN** one PROBING account is due for recovery selection
- **WHEN** multiple rebindable selections concurrently evaluate that account
- **THEN** at most one selection claims that account for the current probe interval.

#### Scenario: Multiple probing accounts receive deterministic opportunities

- **GIVEN** multiple otherwise eligible PROBING accounts are due for recovery selection
- **WHEN** successive rebindable selections run
- **THEN** the least recently selected PROBING account is claimed first
- **AND** account identifier provides a deterministic tie-breaker.

#### Scenario: Hard eligibility constraints are preserved

- **GIVEN** a PROBING account is due by time
- **AND** that account is paused, deactivated, rate-limited, quota-exhausted, cooling down, in transient-error backoff, outside the request scope, incompatible with the requested model or group, or explicitly excluded
- **WHEN** account selection runs
- **THEN** the account is not selected as a recovery override.

#### Scenario: Existing sticky continuity is not displaced for probing

- **GIVEN** a request's account-affinity key has an existing account binding
- **WHEN** account selection runs while a PROBING account is due
- **THEN** active recovery admission does not override sticky-session selection
- **AND** the proxy does not create a synthetic upstream request to probe the account.

#### Scenario: Unbound prompt-cache traffic can probe without becoming sticky

- **GIVEN** a prompt-cache affinity key has no stored account binding
- **AND** an otherwise eligible PROBING account is due for recovery selection
- **WHEN** account selection runs
- **THEN** the request may select the PROBING account for recovery
- **AND** the proxy does not persist or retain a reusable soft prompt-cache binding from that key to the PROBING account.

#### Scenario: Recovery bridge does not bypass probe cadence through soft reuse

- **GIVEN** an unbound prompt-cache request selects a PROBING account for recovery
- **WHEN** the request uses the reusable HTTP bridge transport
- **THEN** the bridge is not published under the soft prompt-cache key
- **AND** concurrent or later requests using only that soft key must run account selection again.

#### Scenario: Explicit hard continuation remains usable

- **GIVEN** a recovery-selected HTTP request establishes a hard turn-state continuity key
- **WHEN** the bridge prepares to submit the recovery request
- **THEN** the bridge is promoted and published only under the hard turn-state key
- **AND** a later request may reuse the account only by presenting that hard continuity key.

#### Scenario: Long-lived native websocket is not active probe traffic

- **GIVEN** a native websocket connection would hold an account across multiple turns
- **WHEN** connection account selection runs
- **THEN** it does not claim an active PROBING recovery slot.

#### Scenario: New continuity-bearing session does not become probe traffic

- **GIVEN** a Codex-session or sticky-thread affinity key has no stored account binding
- **WHEN** account selection runs while a PROBING account is due
- **THEN** active recovery admission does not override ordinary affinity selection.

#### Scenario: Disabled soft drain does not schedule recovery traffic

- **GIVEN** soft drain is disabled
- **WHEN** account selection runs
- **THEN** no PROBING recovery override is claimed.
