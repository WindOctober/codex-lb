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

Direct Responses attempts MUST record success only after an authoritative upstream success event. Before a terminal event the service MUST record same-key replacement as `request_superseded`, downstream abandonment as `downstream_cancelled` and clean upstream EOF as `stream_incomplete`. On cancellation the log MUST retain any observed upstream response ID.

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

### Requirement: Direct HTTP transport timing
Direct Responses over HTTP MUST record the actual egress, correlation ID, pool reuse, connection, request body submission, response headers, first body chunk and first SSE event timings when observed. Timing records MUST exclude payloads, proxy URLs and credentials.

#### Scenario: Tool-only response
- **WHEN** an HTTP stream produces events without a text delta
- **THEN** the timing record still reports the observed phases and body size

#### Scenario: Early abort
- **WHEN** a direct HTTP attempt ends before an event
- **THEN** unavailable phases remain distinguishable from zero latency

### Requirement: Interactive upstream efficiency
The shared HTTP client SHALL retain eligible idle connections for 90 seconds and cache DNS results for 300 seconds. JSON encoding SHALL preserve input content using compact UTF-8.

#### Scenario: Repeated turns
- **WHEN** consecutive requests target an available reusable connection
- **THEN** the second request can reuse it without dropping conversation history

### Requirement: Stable latency-aware auto egress
Auto mode SHALL use consecutive paired probe results and recent successful Responses transport samples to prefer a consistently faster healthy route subject to cooldown. Fixed routes MUST ignore this preference.

#### Scenario: Transient latency
- **WHEN** a single probe is slow
- **THEN** the active route remains unchanged with default settings

#### Scenario: Persistent latency
- **WHEN** a healthy alternative maintains a significant advantage across the configured streak and cooldown has elapsed
- **THEN** new requests use the alternative without replaying active streams

### Requirement: Native HTTP startup feedback
A slow native Codex HTTP startup SHALL produce a bounded-interval heartbeat without synthesizing model output. The proxy MUST retain early HTTP failures and convert post-commit startup failures into terminal SSE errors.

#### Scenario: Slow first event
- **WHEN** the native request is still pending after the grace period
- **THEN** the stream sends a keepalive while preserving the single pending read

#### Scenario: Client disconnects
- **WHEN** the client leaves during startup
- **THEN** the pending read is cancelled and closed

### Requirement: Fixed per-account upstream proxy
When a ChatGPT account ID is mapped to a local HTTP proxy port, account-scoped Responses, WebSocket, compact, search, transcription, model discovery, usage and token refresh requests using the managed clients MUST use that port. Assignments SHALL take precedence over global automatic selection and MUST NOT change the global route score. An unavailable pinned port MUST NOT cause a direct retry for that account. Requests without a binding SHALL retain global selection.

#### Scenario: Two accounts share a node
- **WHEN** two IDs share a port and a third ID has a distinct port
- **THEN** concurrent requests use their own account binding independent of inbound headers and the global selector

#### Scenario: Verify the actual route
- **WHEN** a pinned HTTP Responses attempt emits its timing record
- **THEN** it identifies the bound local port without including the account ID or credentials

### Requirement: Direct Responses attempts retain safe failure context

Direct HTTP Responses logs MUST correlate local traces with a stable digest of supplied turn IDs and bounded upstream request IDs when returned. Distinguish HTTP rejection from SSE failure. Keep provider code and type separate, with message fingerprint, phase, elapsed time and previous event if available. Logs MUST exclude bodies, credentials, raw turn IDs and free-form provider messages. Diagnostics MUST preserve public responses, routing and retries.

#### Scenario: A stream fails before text

- **WHEN** an HTTP 200 stream emits a created event then a failed event with only an error type
- **THEN** request history and the terminal log identify the failure before text, the previous event, the type and a missing code without inferring a policy

#### Scenario: The client sends another request in the same turn

- **WHEN** a later request uses the same turn ID and completes
- **THEN** both attempts can be found by one turn digest with independent local request IDs and outcomes

#### Scenario: Failure before SSE

- **WHEN** the provider rejects the HTTP request with an error status
- **THEN** the diagnostic identifies the HTTP status and does not report a synthetic SSE failure as an upstream event

#### Scenario: No upstream request header

- **WHEN** an upstream response omits X-Request-ID
- **THEN** the upstream request ID stays missing and the diagnostic separately reports a bounded CF-Ray and hashed SSE response ID when present

### Requirement: Bounded retry of a reset pinned HTTP connection
Managed HTTP Responses requests on a pinned account port SHALL retry a transient connection reset once on the same port only when transport tracing confirms connection creation began but did not finish and no request headers or body were submitted. Both attempts MUST share the original deadline. The retry MUST preserve routing, account, payload and circuit breaker checks and log the local request identifier, port and elapsed time without request content.

#### Scenario: Connection reset during TLS setup
- **WHEN** a pinned connection is reset before submission with at least one second of budget remaining
- **THEN** one new attempt uses the same listener within the original budget and the caller receives only the final result

#### Scenario: No replay
- **WHEN** the connection already succeeded, any submission occurred, the error involves certificate validation, the request is cancelled, the budget is too short or the retry already failed
- **THEN** the service performs no further connection retry under this rule
