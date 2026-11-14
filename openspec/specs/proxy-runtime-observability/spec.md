# proxy-runtime-observability Specification

## Purpose

Define the terminal evidence, correlated error detail, and runtime signals operators use to distinguish successful proxy work from local cancellation, incomplete upstream streams, and bridge startup failures.
## Requirements
### Requirement: Bridge failures expose safe lifecycle diagnostics

Bridge startup, silence, and disconnect failures MUST expose warning-level diagnostics identifying the failure phase, elapsed submission and first-event timing when known, anchor provenance, reconnect count, and pending count. Diagnostics MUST NOT include prompt bodies, credentials, or raw continuation identifiers.

#### Scenario: creation fails before an acknowledgement
- **WHEN** a sent bridge request fails without `response.created`
- **THEN** normal warning logs distinguish no upstream event from upstream events without response creation
- **AND** they identify whether the anchor was absent, client-owned, or proxy-injected

#### Scenario: an acknowledged stream stalls
- **WHEN** an acknowledged bridge response hits upstream-idle timeout
- **THEN** warning diagnostics distinguish that phase from startup and include available timing and reconnect metadata

### Requirement: Proxy 4xx/5xx responses are logged with error detail
When the proxy returns a 4xx or 5xx response for a proxied request, the system MUST log the request id, method, path, status code, error code, and error message to the console. For local admission rejections, the log MUST also include the rejection stage or lane.

#### Scenario: Local admission rejection is logged
- **WHEN** the proxy rejects a request locally because a downstream or expensive-work admission lane is full
- **THEN** the console log includes the local response status, normalized error code and message
- **AND** it includes which admission lane or stage rejected the request

### Requirement: Expected bridge startup failures have one terminal signal

An HTTP bridge startup failure MUST be reported through the request's applicable HTTP or SSE error channel without also producing a shield-future warning, unretrieved-task warning, or duplicate ASGI exception for the same failure.

#### Scenario: Failure completes during keepalive polling
- **WHEN** the session-acquisition task fails while the bridge is polling it for keepalive delivery
- **THEN** the task exception is consumed by the request stream or its cleanup owner exactly once
- **AND** the event loop does not report an exception in a shielded future

#### Scenario: Post-commit failure is observable
- **WHEN** the downstream stream has already committed and bridge startup fails
- **THEN** the terminal SSE error remains visible to the client
- **AND** normal bridge diagnostics identify the startup failure without an ASGI traceback

### Requirement: Direct stream success requires upstream terminal evidence

The service MUST persist a direct Responses attempt as successful only after observing an authoritative successful upstream terminal event. A direct stream that ends before any upstream terminal event MUST be persisted as non-success with a bounded cause: `request_superseded` for same-key replacement, `downstream_cancelled` for downstream abandonment, or `stream_incomplete` for clean upstream EOF. Once an upstream response ID has been observed, the attempt log MUST retain that response ID on a later pre-terminal cancellation.

#### Scenario: Same-turn replacement is not logged as empty success

- **WHEN** a newer same-turn request replaces an older direct stream before terminal usage arrives
- **THEN** the older attempt is logged as non-success with code `request_superseded`
- **AND** it is not logged as a successful request with null token and cost fields

#### Scenario: Downstream abandons a pre-terminal stream

- **WHEN** the downstream closes a direct stream before an upstream terminal and no same-turn successor caused the close
- **THEN** the attempt is logged as non-success with code `downstream_cancelled`
- **AND** the selected account is not penalized for that local cancellation

#### Scenario: Upstream closes without a terminal event

- **WHEN** the direct upstream iterator reaches clean EOF without a Responses terminal event
- **THEN** the attempt is logged as non-success with code `stream_incomplete`
- **AND** the attempt is eligible for normal upstream-health failure handling

#### Scenario: Created response is cancelled before completion

- **GIVEN** a direct stream has observed `response.created` with an upstream response ID
- **WHEN** the stream is superseded or abandoned before a terminal event
- **THEN** the request log uses the observed upstream response ID
- **AND** it retains the applicable non-success cause

### Requirement: Direct cancellation settlement preserves authoritative usage

Supersession and downstream cancellation MUST set account success recording to false and MUST remain neutral to account health. If authoritative terminal usage becomes available through the active read or its retained late-result reconciliation, the service MUST settle that usage exactly once; otherwise it MUST release the unsettled API-key reservation without inventing token usage.

#### Scenario: Terminal usage races with supersession

- **WHEN** an upstream terminal with usage completes while a same-turn supersession cancels the observed read
- **THEN** the retained cleanup owner reconciles and settles the authoritative usage exactly once
- **AND** the proxy does not also release the same reservation as unused

#### Scenario: Superseded stream has no authoritative usage

- **WHEN** a superseded direct stream closes without any authoritative terminal usage
- **THEN** the service releases its unsettled API-key reservation
- **AND** it neither records account success nor records an account-health error

### Requirement: Upstream terminal failures retain safe internal diagnostics

For an upstream terminal `error` or `response.failed` event, the service MUST preserve an internal
diagnostic category, bounded provider code/type identifiers, and deterministic message fingerprint
while retaining the existing sanitized public error contract. The service MUST NOT persist or log
the raw provider error message through this diagnostic path.

#### Scenario: Unknown provider error reaches a client

- **WHEN** the provider returns an error code or message outside the public allowlist
- **THEN** the client receives the existing generic sanitized error
- **AND** the bridge log and request history retain a safe category, provider code/type tokens, and
  message fingerprint
- **AND** neither internal record contains the raw provider message

#### Scenario: Recurring provider failure is correlated

- **WHEN** multiple requests receive the same normalized provider error
- **THEN** their diagnostic fingerprints are equal
- **AND** their records remain correlated with request, session, account, model, and transport data

#### Scenario: Unsafe provider identifier is bounded

- **WHEN** a provider code or type is missing, overlong, or contains characters outside the safe
  diagnostic token grammar
- **THEN** the internal diagnostic uses a missing marker or hash token instead of the raw value
