# account-reset-credit-deadlines Specification

## Purpose
Define safe account-level reset-credit visibility, explicit idempotent consumption, and deadline presentation.
## Requirements
### Requirement: Reset-credit status exposes safe deadline metadata

The system SHALL include display-safe metadata for every currently available reset credit in the account reset-credit status response and SHALL NOT expose the upstream credit identifier.

#### Scenario: Available credits include deadlines

- **WHEN** an authenticated dashboard admin requests reset-credit status and upstream returns available credits with grant and expiry timestamps
- **THEN** the response includes each credit's reset type, title, grant time, and expiry time as ISO 8601 values
- **AND** orders the credits from earliest known expiry to latest known expiry
- **AND** does not include the upstream credit ID

#### Scenario: Upstream omits deadline metadata

- **WHEN** an available upstream credit omits its grant time, expiry time, or title
- **THEN** the response preserves the available credit with nullable metadata
- **AND** keeps the aggregate available count unchanged

### Requirement: Account detail displays every reset deadline

The Accounts page SHALL display every available reset opportunity for the selected account with a clear deadline state.

#### Scenario: Admin views reset deadlines

- **WHEN** reset-credit status contains one or more credits with expiry timestamps
- **THEN** the reset panel displays each exact deadline in the browser's local timezone
- **AND** displays a readable remaining-time or expired label
- **AND** visually prioritizes the earliest deadline

#### Scenario: Credit deadline is unavailable

- **WHEN** an available reset credit has no expiry timestamp
- **THEN** the reset panel displays that opportunity with a `Deadline unavailable` state instead of hiding it

#### Scenario: Reset is consumed

- **WHEN** an admin successfully consumes a reset credit
- **THEN** the existing reset-credit query refresh removes or updates the consumed opportunity and its displayed deadline

### Requirement: Account reset credits are visible per account

The system SHALL expose the number of earned Codex rate-limit reset credits currently available for an OpenAI OAuth account.

#### Scenario: Admin reads reset credits

- **WHEN** an authenticated dashboard admin requests reset-credit status for an account
- **THEN** the response includes `availableCount`
- **AND** the account access token is refreshed before retrying a 401 usage request

### Requirement: Account reset credit consumption is explicit

The system SHALL allow an authenticated dashboard admin to consume one earned Codex rate-limit reset credit for a selected OpenAI OAuth account only through an explicit account-level action.

#### Scenario: Admin consumes one reset

- **WHEN** an authenticated dashboard admin confirms reset consumption for an account with an available reset
- **THEN** the system calls the upstream reset-credit consume endpoint with an idempotency key
- **AND** returns the upstream outcome
- **AND** refreshes stored usage state after a successful reset or idempotent success

#### Scenario: No reset is consumed

- **WHEN** upstream reports `no_credit` or `nothing_to_reset`
- **THEN** the response preserves that outcome
- **AND** the dashboard does not report a successful reset

#### Scenario: Admin targets a deadline

- **WHEN** an admin supplies a future `expectedExpiresAt` and exactly one available credit expires within five seconds of that timestamp
- **THEN** the service SHALL select that credit and preserve its identifier when retrying after authentication refresh

#### Scenario: A targeted deadline is missing or ambiguous

- **WHEN** the requested deadline has passed or the available credits do not uniquely match it
- **THEN** the service SHALL return `no_credit` without consuming another credit
- **AND** the remaining count SHALL reflect a fresh lookup when available
