# admin-auth Specification

## Purpose

See context docs for background.

## Requirements

### Requirement: Login rate limiting

The system SHALL rate-limit failed password login attempts using atomic
database-backed admission shared across instances: maximum 8 failures per
60-second window. Admission MUST record an allowed attempt before credential
verification; successful authentication MUST clear the client's counter.
Rejected admission MUST NOT append another attempt. On rate-limit breach, the
system MUST return 429 with a `Retry-After` header. Requests rejected because
password login is not configured MUST NOT consume that failed-login budget.

#### Scenario: Rate limit triggered across instances

- **WHEN** 8 failed login attempts occur across backend instances within 60 seconds
- **THEN** the 9th attempt returns 429 with `Retry-After` indicating time until reset
- **AND** the rejection does not extend the stored attempt history

#### Scenario: Rate limit resets on success

- **WHEN** a successful login occurs after failed attempts
- **THEN** the failure counter for that client resets to zero

#### Scenario: Unconfigured password login does not spend rate-limit budget

- **WHEN** no password is configured and a login request is submitted
- **THEN** the system returns `password_not_configured`
- **AND** it does not consume one of the failed-login attempts for that client

### Requirement: Stateless logout clears the browser cookie directly

The logout endpoint MUST return success and expire the dashboard session cookie
at the HTTP boundary without acquiring a database-backed service merely to invoke
a no-op deletion. It MUST NOT claim to revoke a stateless cookie server-side.

#### Scenario: Browser logs out

- **WHEN** a client posts to the logout endpoint
- **THEN** the endpoint returns `status: ok` and expires the dashboard cookie at path `/`
- **AND** logout does not require a database session or server-side session deletion
