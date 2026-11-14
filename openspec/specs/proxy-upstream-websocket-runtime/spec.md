# proxy-upstream-websocket-runtime Specification

## Purpose

Define the typed shared boundary and behavior-preservation contract for admitted, budgeted upstream Responses WebSocket creation.
## Requirements
### Requirement: Upstream WebSocket creation has a shared typed runtime boundary

Upstream Responses WebSocket creation shared by HTTP bridge and downstream WebSocket orchestration MUST be implemented outside the proxy facade behind an explicit typed service capability boundary, while the existing `ProxyService` method names and signatures remain callable.

#### Scenario: HTTP bridge consumer
- **WHEN** HTTP bridge session creation or reconnection opens an upstream WebSocket
- **THEN** it MUST use the inherited shared runtime method with the existing call signature

#### Scenario: Downstream WebSocket consumer
- **WHEN** downstream WebSocket connection policy opens an upstream WebSocket
- **THEN** it MUST use the inherited shared runtime method with the existing call signature

#### Scenario: Dependency direction
- **WHEN** the runtime consumes encryption, admission, provider transforms, or the replaceable socket factory
- **THEN** it MUST use explicit service capabilities or canonical helpers without importing the proxy facade

### Requirement: Provider and socket-factory semantics are preserved

The extracted runtime MUST preserve provider transport gating, token decryption, upstream account-header derivation, base URL and wire API forwarding, and service-module socket-factory replacement behavior.

#### Scenario: Supported provider connection
- **WHEN** a supported account opens an upstream WebSocket
- **THEN** the runtime MUST invoke the current socket factory exactly once with the existing headers, decrypted token, derived account header, base URL, and wire API

#### Scenario: Unsupported provider transport
- **WHEN** an account configuration does not support WebSocket transport
- **THEN** the runtime MUST return the existing `unsupported_transport` error before acquiring connection admission or invoking the socket factory

#### Scenario: Legacy replacement factory
- **WHEN** a service-module replacement socket factory omits a newer optional keyword
- **THEN** the runtime MUST retain the existing compatible dispatch behavior

### Requirement: WebSocket connection budget and admission cleanup are preserved

The extracted runtime MUST preserve outer request-budget enforcement, nested connection-timeout semantics, local admission ordering, and exactly-once release of the acquired connection lease on every terminal factory path.

#### Scenario: Successful creation
- **WHEN** connection admission succeeds and the socket factory returns an upstream WebSocket
- **THEN** the runtime MUST return that WebSocket and release the connection lease

#### Scenario: Factory failure or cancellation
- **WHEN** the socket factory raises or is cancelled after connection admission succeeds
- **THEN** the runtime MUST release the connection lease and propagate the original terminal condition

#### Scenario: Outer connection budget exhaustion
- **WHEN** the outer WebSocket creation budget expires before the socket factory completes
- **THEN** the runtime MUST raise the existing proxy-budget-exhausted error

#### Scenario: Nested connect timeout before budget exhaustion
- **WHEN** the socket client raises its shorter per-attempt connect timeout while outer request budget remains
- **THEN** the runtime MUST preserve that transient connect failure
- **AND** it MUST NOT report that the full proxy request budget was exhausted

### Requirement: Direct Responses connect failure remains retryable before first event

The direct Responses WebSocket path MUST preserve the distinction between a per-attempt handshake failure and total request-budget exhaustion, and MUST expose a pre-first-event handshake timeout to the account retry layer before emitting a terminal downstream event.

#### Scenario: Direct handshake timeout with remaining budget
- **WHEN** the direct Responses WebSocket handshake reaches its per-attempt timeout while total request budget remains
- **THEN** the attempt MUST be classified as `upstream_connect_timeout`
- **AND** it MUST NOT emit `Proxy request budget exhausted`

#### Scenario: First-event classification enables account failover
- **WHEN** `upstream_connect_timeout` is the first event and another eligible account remains
- **THEN** the account retry layer MUST select another eligible account before the failure event is visible downstream

#### Scenario: Final candidate preserves streaming contract
- **WHEN** the final eligible account also reaches its handshake timeout
- **THEN** the client MUST receive an `upstream_connect_timeout` terminal SSE event
- **AND** the endpoint MUST preserve its existing streaming HTTP status contract

### Requirement: HTTP bridge safely fails over before request submission

HTTP bridge startup MUST use another eligible account for a transient connection failure when no upstream request has been submitted and both candidate and request budgets remain.

#### Scenario: Ordinary account handshake timeout
- **WHEN** an ordinary selected account fails to establish its HTTP bridge WebSocket before `response.create` is sent
- **AND** another eligible account and request budget remain
- **THEN** the failed account MUST be excluded for this request
- **AND** bridge startup MUST attempt another eligible account

#### Scenario: Retry bounds
- **WHEN** transient pre-send connection failures continue
- **THEN** retries MUST stop at the existing account-attempt limit or outer request deadline
- **AND** the final error MUST describe the connection failure unless the outer deadline actually expired

#### Scenario: Required continuity account fails
- **WHEN** a bridge request requires a preferred account because its upstream response state cannot safely move
- **AND** the bounded same-account retry also fails
- **THEN** bridge startup MUST surface the connection failure without rebinding the request to another account

### Requirement: HTTP bridge WebSocket has one receive owner

Each live HTTP bridge upstream WebSocket MUST have exactly one registered reader task, including while the bridge replaces its upstream connection during transparent recovery.

#### Scenario: Reader initiates reconnect
- **WHEN** the registered upstream reader initiates a bridge reconnect
- **THEN** the current reader retains ownership of the replacement WebSocket
- **AND** the bridge does not create a second reader task

#### Scenario: External task initiates reconnect
- **WHEN** a task other than the registered reader initiates a reconnect that requires a reader restart
- **THEN** the old reader is cancelled and settled before a replacement reader is created

#### Scenario: Old reader cannot stop
- **WHEN** an external reconnect cannot settle the old reader within the cancellation budget
- **THEN** the bridge is marked closed and the replacement WebSocket is not installed

### Requirement: Upstream WebSocket creation and reuse require resolved session policy

For both direct downstream Responses WebSocket traffic and HTTP bridge traffic, the service MUST
resolve the canonical tenant-scoped session identity, authoritative session decision, and KYC
routing policy before creating, selecting, prewarming, reconnecting, or reusing an upstream
WebSocket and before sending `response.create`. Accepting a downstream WebSocket connection MUST
NOT itself authorize creation or reuse of an upstream connection.

Each reusable upstream WebSocket binding MUST retain its tenant namespace, canonical root-session
identity, resolved routing policy, and selected account. A WebSocket MAY be reused only when those
values are compatible with the request and the account remains eligible under all existing
restrictions. A `kyc` policy MUST accept only a KYC-bound WebSocket. A `non_kyc` ordinary policy
MUST accept an otherwise eligible WebSocket from either account class, while fresh selection MUST
continue to prefer non-KYC. `X-Codex-Turn-State`, prompt-cache affinity, previous-response
ownership, or transport residency MUST NOT bypass policy resolution. Later turns in the same root
session MUST reuse the completed session decision and MUST NOT invoke another classifier.

For HTTP bridge traffic, reusable upstream transport identity MUST additionally be scoped to
the concrete Codex thread. Session policy and account affinity remain rooted at the canonical
root session, but sibling threads MUST NOT share one bridge transport when incremental
upstream events cannot be unambiguously correlated to concurrent responses.

#### Scenario: Root and child agent generate concurrently

- **WHEN** a root Codex thread and a child-agent thread generate concurrently under one session
- **THEN** both requests reuse the root session's completed risk decision and routing policy
- **AND** each concrete thread uses a distinct HTTP bridge transport-affinity key
- **AND** anonymous incremental events cannot be delivered to or terminate the sibling thread

#### Scenario: Later turn in one concrete thread retains continuity

- **WHEN** one concrete thread sends a later turn under the same root session
- **AND** its prior turn has reached a terminal event and the concrete-thread bridge is idle
- **THEN** its HTTP bridge transport-affinity key remains stable
- **AND** normal same-thread continuity remains eligible for reuse

#### Scenario: Overlapping turns in one concrete thread use isolated transports

- **WHEN** a concrete Codex thread submits another turn while its existing bridge has an unresolved request, discarded-request accounting, or submit lease
- **THEN** the new turn uses a distinct busy-parallel HTTP bridge transport
- **AND** root account affinity and previous-response ownership remain authoritative
- **AND** durable owner resolution preserves the canonical concrete-thread key as a hard key
- **AND** an anonymous late event on the older bridge cannot terminate the newer turn
- **AND** the service MUST NOT automatically replay either ambiguous upstream submission

For a long-lived authenticated downstream WebSocket, each `response.create` MUST refresh the
current API-key policy before resident upstream reuse or reconnect selection. In particular,
the account bound at handshake or to a resident upstream MUST still satisfy the current
assigned-account and allowed-group restrictions for that API key. A handshake-time policy
snapshot MUST NOT remain authoritative for later turns.

#### Scenario: Downstream connection is accepted before a turn is known

- **WHEN** the proxy accepts a downstream Responses WebSocket handshake before receiving a `response.create`
- **THEN** it may keep the downstream connection open
- **AND** it does not create, reserve, or reuse an upstream WebSocket until the message's session policy is resolved

#### Scenario: Compatible upstream WebSocket is reused

- **WHEN** an upstream WebSocket binding matches the request's tenant-scoped root session
- **AND** the bound account is compatible with the asymmetric routing policy and remains otherwise eligible
- **THEN** the service may reuse the connection and send the request

#### Scenario: KYC fallback WebSocket is compatible with ordinary policy

- **WHEN** a `non_kyc` ordinary session has no eligible non-KYC WebSocket/account candidate
- **AND** an otherwise eligible KYC-bound WebSocket or KYC reconnect account remains
- **THEN** the service may reuse or connect through that KYC account
- **AND** the session remains non-KYC-preferred for later fresh selection

#### Scenario: Reuse candidate is incompatible with KYC-required policy

- **WHEN** a resident upstream WebSocket is bound to a non-KYC account for a `kyc` policy
- **THEN** the service excludes that WebSocket before sending any request frame
- **AND** transport residency does not override session-policy eligibility

#### Scenario: Initial WebSocket session classification is unresolved

- **WHEN** a root session's first WebSocket user request has no terminal session decision or resolves as indeterminate
- **THEN** the service completes fail-closed policy resolution before upstream creation or reuse
- **AND** no non-KYC upstream receives `response.create`

#### Scenario: Later WebSocket turn reuses session decision

- **WHEN** a later `response.create` in the same tenant-scoped root session carries a distinct logical `turn_id`
- **THEN** it reuses the authoritative completed session decision before resident upstream reuse
- **AND** it performs no new classifier call

#### Scenario: Startup prewarm does not establish session policy

- **WHEN** a WebSocket `response.create` carries `generate=false`
- **THEN** the request is treated as connection prewarm rather than the first classifiable user request
- **AND** it does not create a risk decision or establish the session's KYC policy
- **AND** it may proceed only by inheriting an already-established compatible policy, otherwise it fails closed before normal upstream contact

#### Scenario: Conflicting WebSocket identity is rejected before upstream work

- **WHEN** WebSocket handshake identity and `response.create` metadata resolve different tenant-scoped session or thread identities
- **THEN** the message receives a stable invalid-request failure
- **AND** the proxy does not create, reuse, reconnect, or send on an upstream WebSocket for that message

#### Scenario: Turn-state cannot cross a policy boundary

- **WHEN** `X-Codex-Turn-State` matches transport state bound to another tenant, root session, or incompatible KYC-required policy
- **THEN** the service does not use that transport state for upstream reuse
- **AND** it does not disclose whether the conflicting state exists

#### Scenario: Pre-send reconnect follows asymmetric policy

- **WHEN** an upstream WebSocket fails before request submission and retry is otherwise safe
- **THEN** reconnect and account failover prefer non-KYC then permit KYC for `non_kyc`, and permit only KYC for `kyc`
- **AND** the existing account-attempt and absolute request budgets remain authoritative

#### Scenario: Established WebSocket continuity cannot bypass cyber escalation

- **WHEN** a session with ordinary continuity is durably escalated by exact `cyber_policy`
- **THEN** the service returns an explicit new-session requirement before sending a later request
- **AND** it does not reuse either non-KYC or KYC ordinary continuity for the escalated session

#### Scenario: Cyber-policy terminal event marks only its session

- **WHEN** an associated WebSocket or HTTP-bridge request terminates with exact error code `cyber_policy`
- **THEN** finalization durably escalates that request state's canonical root session to risky
- **AND** other pending request states and tenant sessions are unchanged

#### Scenario: API-key scope narrows while a WebSocket remains connected

- **WHEN** an API key's assigned account or allowed groups are changed after the downstream WebSocket handshake
- **AND** a later `response.create` would reuse a resident upstream account excluded by the refreshed policy
- **THEN** the service excludes that resident upstream before sending the turn
- **AND** transport residency or the handshake-time policy snapshot does not preserve access to the removed account

#### Scenario: WebSocket reconnect uses refreshed API-key restrictions

- **WHEN** a long-lived downstream WebSocket requires a safe pre-send reconnect for a later turn
- **THEN** reconnect and failover candidates are recomputed from the API key's current assigned-account and allowed-group restrictions
- **AND** every candidate must also satisfy the asymmetric session KYC policy and all other current eligibility constraints
