# responses-api-compat Specification

## Purpose

Define wire compatibility, identity, prompt-cache affinity, and continuity behavior for OpenAI Responses and Codex-native Responses traffic.

## Requirements
### Requirement: Use prompt_cache_key as OpenAI cache affinity
For OpenAI-style `/v1/responses`, `/v1/responses/compact`, and chat-completions requests mapped onto Responses, the service MUST treat a non-empty `prompt_cache_key` as a bounded upstream account affinity key for prompt-cache correctness. This affinity MUST apply even when dashboard `sticky_threads_enabled` is disabled, the service MUST continue forwarding the same `prompt_cache_key` upstream unchanged, and the stored affinity MUST expire after the configured freshness window so older keys can rebalance. The freshness window MUST come from dashboard settings so operators can adjust it without restart.

#### Scenario: dashboard prompt-cache affinity TTL is applied
- **WHEN** an operator updates the dashboard prompt-cache affinity TTL
- **THEN** subsequent OpenAI-style prompt-cache affinity decisions use the new freshness window

### Requirement: Responses preserves supported remote-compaction output items

The Responses public-contract boundary MUST preserve the current `compaction` output item type. For a client that advertises `remote_compaction_v2`, the boundary MUST continue accepting the legacy `context_compaction` type and MUST normalize an encrypted `compaction_summary` output item to the current `compaction` wire shape. Support for remote compaction MUST NOT cause unrelated unknown output item types to pass through.

#### Scenario: Current compaction item completes a Responses stream

- **WHEN** an upstream Responses stream emits a `compaction` output item and a terminal response containing that item
- **THEN** the proxy preserves the item in both the output-item event and terminal response
- **AND** it does not replace the terminal response with `invalid_output_item`

#### Scenario: Remote-compaction beta emits a compaction summary item

- **GIVEN** the downstream client advertises `remote_compaction_v2`
- **WHEN** the upstream stream emits a `compaction_summary` item with encrypted content
- **THEN** the proxy emits the item using type `compaction` while preserving its non-empty identifier and encrypted content

#### Scenario: Unrelated unknown item remains rejected

- **WHEN** an upstream stream emits an unknown non-text output item that is not a supported compact item
- **THEN** the proxy preserves the existing public-contract rejection behavior

### Requirement: HTTP bridge bounds response creation startup

The HTTP bridge MUST use upstream-idle and total-request budgets by default, without an additional response-creation deadline. An operator MAY enable a positive creation timeout after a `response.create` send completes and before `response.created`. Upstream metadata and downstream keepalives MUST NOT satisfy that optional creation deadline. Once `response.created` assigns a response ID, the creation deadline MUST stop applying.

#### Scenario: metadata does not mask a missing response
- **WHEN** an operator enables a creation timeout and a sent request receives metadata but no `response.created` before that deadline
- **THEN** the bridge classifies the request as `response_created_timeout`
- **AND** it does not wait for the full request budget

#### Scenario: long response continues after creation
- **WHEN** upstream emits `response.created` and reasoning continues beyond the optional startup interval
- **THEN** only total and stream-idle budgets continue to govern the response

#### Scenario: default slow creation remains connected
- **WHEN** no creation timeout override is set and upstream activity continues before response creation
- **THEN** the bridge does not impose a 120-second creation cutoff
- **AND** the total request deadline still applies

### Requirement: Canonical full resend reestablishes transport-local continuity

When a canonical Codex session has no live local bridge or forwardable owner and supplies a full resend, the HTTP bridge MUST send that full body without injecting a durable response anchor from the retired transport. The bridge MAY continue using durable anchors for thin continuations that cannot safely reconstruct prior context, and MAY use a completed response anchor within the same live transport. Replacing the upstream socket MUST invalidate the bridge's implicit completed-response and prefix state before later requests use that socket.

#### Scenario: backend restart receives a full resend

- **WHEN** a canonical Codex follow-up arrives after its prior upstream transport was retired with a full-resend body
- **THEN** the new bridge sends the full body without a proxy-injected `previous_response_id`
- **AND** the new response establishes continuity for later turns on that transport

#### Scenario: live bridge replaces its socket
- **WHEN** a bridge successfully replaces its upstream socket
- **THEN** it clears the prior implicit completed-response identifier, input count, and prefix fingerprint
- **AND** it does not rewrite explicit client-owned continuations

### Requirement: HTTP bridge startup replay is proof-gated

The HTTP bridge MUST NOT automatically replay a pre-created request once upstream submission has started and acceptance is ambiguous. Before submission starts, recovery MAY send exactly one pending unanchored request, or its retained prefix-verified full body without a proxy-injected anchor. A retained full body MUST NOT by itself be treated as proof that upstream did not accept an earlier submission. Client-owned continuations and downstream-visible response output MUST NOT enter this automatic startup replay path.

#### Scenario: verified full resend recovers transparently
- **WHEN** exactly one pending request has not started upstream submission and carries a proxy-injected anchor with a retained verified full body
- **THEN** safe recovery may clear the injected anchor and submit the retained body once

#### Scenario: client continuation remains fail-closed
- **WHEN** a client-owned continuation times out before `response.created`
- **THEN** the bridge does not automatically resubmit it
- **AND** it returns a terminal failure and retires the stale bridge

#### Scenario: multiplexed timeout retires ambiguous bridge
- **WHEN** a pre-created request reaches an enabled startup deadline while another request remains pending on the same socket
- **THEN** the bridge does not replay the timed-out request
- **AND** it retires the socket so late anonymous events cannot be assigned to a sibling

#### Scenario: completed send has no creation acknowledgement
- **WHEN** submission started but no `response.created` arrived before timeout or disconnect
- **THEN** the bridge returns failure without automatic resubmission even if a full body is retained

### Requirement: Stream silence uses upstream activity

HTTP bridge and direct WebSocket waits MUST default to a 7200-second upstream-idle budget. Actual upstream events MAY refresh idle waiting; local pending changes and downstream keepalives MUST NOT. Total deadlines MUST remain independent of activity. A request submitted on an idle reusable socket MUST receive a new idle window.

#### Scenario: local notifications cannot keep silent upstream alive
- **WHEN** local pending changes continue without new upstream events
- **THEN** the original active submission's silence deadline still expires

#### Scenario: active metadata does not remove total budget
- **WHEN** upstream metadata continues but the total request deadline expires
- **THEN** the request terminates under the total budget

#### Scenario: idle socket accepts a later turn
- **WHEN** a socket with no pending work receives a new submission
- **THEN** idle waiting starts no earlier than that new submission

### Requirement: HTTP bridge startup failure respects stream commitment

The HTTP bridge MUST preserve an upstream startup failure as an HTTP error when no downstream event has been emitted, and MUST emit a terminal `response.failed` SSE event instead of raising through the ASGI server when a keepalive has already committed the stream.

#### Scenario: Startup fails before stream commitment
- **WHEN** bridge session acquisition fails before any downstream event is emitted
- **THEN** the original proxy error status and error envelope remain available to the API response layer

#### Scenario: Startup fails after keepalive
- **WHEN** the bridge emits a startup keepalive and session acquisition later fails
- **THEN** the stream emits one terminal `response.failed` event carrying the normalized failure detail
- **AND** the failure does not escape as an ASGI application exception

#### Scenario: Downstream abandons startup wait
- **WHEN** the downstream closes after a startup keepalive while session acquisition is still pending
- **THEN** the bridge cancels and settles its owned acquisition task
- **AND** a later task failure does not appear as an unretrieved exception

### Requirement: Codex-native requests resolve a canonical tenant-scoped identity

Before session classification, affinity selection, continuity lookup, or upstream submission, the service MUST resolve current Codex-native request identity from case-insensitive `Session-Id` and `Thread-Id` headers and the JSON value of `X-Codex-Turn-Metadata`. `Session-Id` MUST identify the root Codex session, `Thread-Id` MUST identify the concrete thread, and `turn_id` from the metadata MUST identify the current logical turn. The service MUST preserve root-session and concrete-thread identity as distinct values even when they happen to be equal.

The canonical registry keys MUST be namespaced by the effective downstream tenant produced by proxy authentication, including one explicit stable namespace for permitted unauthenticated local traffic. Legacy aliases MAY fill a missing identity field, but they MUST NOT override a current Codex header. `prompt_cache_key`, `X-Codex-Turn-State`, and `X-Client-Request-Id` MUST NOT independently establish root-session or concrete-thread identity. These identity signals MUST NOT grant account access or widen API-key restrictions.

A logical `turn_id` MUST NOT be treated as an immutable request-body identifier. Tool-result growth, restart replay, transport reconnect, and context compaction MAY produce different normalized content under the same corroborated root, thread, and turn identities without creating an identity conflict or requiring another session classifier call.

#### Scenario: Root thread has equal session and thread identifiers

- **WHEN** a Codex-native request carries equal non-empty `Session-Id` and `Thread-Id` values
- **AND** `X-Codex-Turn-Metadata` contains the same `session_id` and `thread_id` plus a non-empty `turn_id`
- **THEN** the service resolves one root session and one concrete thread without discarding either identity field

#### Scenario: Spawned thread remains distinct from its root session

- **WHEN** a spawned Codex thread carries a `Session-Id` for its root and a different `Thread-Id` for the spawned thread
- **AND** the metadata corroborates both values
- **THEN** session policy and continuity use the tenant-scoped root-session identity
- **AND** turn tracking retains the tenant-scoped concrete-thread and turn identities

#### Scenario: Duplicate identity signals conflict

- **WHEN** a current Codex identity header conflicts with the corresponding non-empty value in `X-Codex-Turn-Metadata` or a legacy alias
- **THEN** the service rejects the request with a stable invalid-request error before session classification, affinity lookup, bridge acquisition, or upstream work
- **AND** it does not merge, create, or update either candidate session identity

#### Scenario: Sequential WebSocket turns retain the handshake root

- **WHEN** one WebSocket handshake fixes `Session-Id` and `Thread-Id`
- **AND** two sequential `response.create` messages carry corroborating canonical client metadata with distinct `turn_id` values
- **THEN** both messages resolve under the same tenant-scoped root and concrete thread
- **AND** both messages reuse the same authoritative session risk decision
- **AND** the handshake metadata's first-turn identifier does not override a later message's `turn_id`

#### Scenario: Same logical turn evolves after tool activity

- **WHEN** a later request corroborates the same root, thread, and logical `turn_id` but contains additional tool results or rewritten normalized content
- **THEN** the service accepts the identity and reuses the root session decision
- **AND** it does not return a normalized-content fingerprint conflict

#### Scenario: Same logical turn resumes after compaction or restart

- **WHEN** context compaction or backend restart causes the same corroborated logical `turn_id` to be replayed with a smaller or otherwise different normalized body
- **THEN** the request remains in the same tenant-scoped root session
- **AND** it performs no additional classifier call

#### Scenario: Metadata is malformed

- **WHEN** a Codex-native request supplies `X-Codex-Turn-Metadata` that is not a JSON object or contains an invalid identity field
- **THEN** the service treats canonical identity as unresolved and fails closed before non-KYC account selection
- **AND** raw metadata content is not included in the public error

#### Scenario: Equal raw identifiers from different tenants remain isolated

- **WHEN** two downstream tenants submit the same `Session-Id`, `Thread-Id`, and `turn_id` values
- **THEN** the service resolves different canonical session, thread, and turn keys
- **AND** neither request can read or mutate the other tenant's policy or continuity state

#### Scenario: Prompt cache override does not replace session identity

- **WHEN** a Codex-native request carries valid current identity headers and a `prompt_cache_key` whose value differs from `Session-Id`
- **THEN** the explicit prompt-cache value remains available for prompt-cache behavior
- **AND** it does not replace the canonical root-session or concrete-thread identity

### Requirement: HTTP bridge reuse is gated by resolved session policy

The HTTP Responses bridge MUST resolve the canonical tenant-scoped session identity and its
authoritative session-level KYC routing policy before prewarm, durable-owner lookup, alias lookup,
session creation, account selection, or reuse of an existing bridge. A `prompt_cache_key`,
previous-response identifier, or `X-Codex-Turn-State` MAY locate continuity state only after that
alias has been bound to the same tenant-scoped canonical session and a policy-compatible account.

The bridge MUST NOT send a request through an account that is ineligible under the resolved session
policy or existing API-key restrictions. A `kyc` policy MUST preserve KYC-only bridge creation,
reuse, recovery, and owner forwarding. A `non_kyc` ordinary policy MUST prefer eligible non-KYC
accounts but MAY create, reuse, recover, or forward through an eligible KYC account when non-KYC
capacity is unavailable. A later exact `cyber_policy` escalation MUST NOT reuse ordinary continuity
through either account class.

#### Scenario: Session classification completes before fresh bridge creation

- **WHEN** a root session has no completed authoritative decision
- **THEN** HTTP bridge prewarm and session acquisition wait for the policy decision within the original request budget
- **AND** no ordinary upstream account is selected or connected first

#### Scenario: Compatible bridge is reused

- **WHEN** an existing bridge belongs to the same tenant-scoped root session
- **AND** its account is compatible with the asymmetric KYC policy and remains otherwise eligible
- **THEN** the request may reuse the bridge without changing its session verdict or reclassifying a later turn

#### Scenario: Ordinary bridge falls back to KYC

- **WHEN** a `non_kyc` ordinary session cannot create or recover a bridge through any eligible non-KYC account
- **AND** an eligible KYC account remains
- **THEN** bridge creation or recovery may select the KYC account instead of returning terminal `no_accounts`
- **AND** the session remains non-KYC-preferred for later selection

#### Scenario: Alias from another tenant is ignored

- **WHEN** a prompt-cache, previous-response, or turn-state alias matches a bridge owned by another downstream tenant
- **THEN** the service does not resolve or reuse that bridge
- **AND** it does not disclose whether the other tenant's bridge exists

#### Scenario: Non-KYC continuity is escalated by cyber_policy

- **WHEN** a session has ordinary continuity through either account class
- **AND** an associated upstream request terminates with exact error code `cyber_policy`
- **THEN** the session is durably marked risky and the next bridge request returns a stable error that explicitly requires a new Codex session
- **AND** it does not rebind, replay, or migrate the ordinary context through another account

#### Scenario: KYC-required continuity is not downgraded

- **WHEN** a session has a persisted `kyc` policy
- **THEN** bridge reuse and recovery consider only eligible KYC accounts
- **AND** ordinary non-KYC preference never makes a non-KYC bridge policy-compatible

### Requirement: HTTP bridge streaming shall keep downstream clients connected during backend waits

When codex-lb is still processing an HTTP bridge streaming request but is waiting for session creation, account capacity, recoverable account rate-limit recovery, reconnect recovery, or upstream response events, it SHALL periodically emit a lightweight SSE keepalive event before the existing stream idle timeout would make the downstream appear dead.

#### Scenario: Session creation waits for recoverable account rate-limit recovery

- **WHEN** an HTTP bridge streaming request cannot immediately select an account because all eligible accounts are temporarily rate-limited, cooling down, or held in bounded transient-error backoff with a known recovery time
- **THEN** codex-lb SHALL keep waiting within the existing request budget
- **AND** codex-lb SHALL emit `codex.keepalive` SSE events at bounded intervals until selection succeeds or a terminal error occurs.

### Requirement: Canonical same-turn direct streams use latest-request ownership

For direct HTTP Responses traffic with a resolved tenant-scoped Codex identity, the service MUST maintain one current request owner per canonical session policy, concrete thread, and logical turn within a backend process. When a newer request acquires the same owner key before the older request reaches an upstream terminal event, the service MUST signal the older request to stop reading upstream, MUST bound any handoff wait, and MUST allow the newer request to proceed without waiting indefinitely. Releasing an older owner MUST NOT remove or cancel a newer owner for the same key.

#### Scenario: Newer same-turn request supersedes an active direct stream

- **GIVEN** one direct request is awaiting upstream events for a resolved session, thread, and turn
- **WHEN** a newer direct request resolves the same canonical session, thread, and turn
- **THEN** the service signals and closes the older upstream stream through its existing cleanup ownership path
- **AND** the newer request becomes the current owner and proceeds after at most a bounded handoff wait

#### Scenario: Stale owner cleanup races with a successor

- **GIVEN** a newer same-key request has replaced an older current owner
- **WHEN** the older request completes its delayed cleanup
- **THEN** the cleanup releases only the older lease
- **AND** the newer request remains registered as the current owner

#### Scenario: Sibling threads remain concurrent

- **GIVEN** two requests belong to the same root session and logical turn but have different canonical concrete-thread identities
- **WHEN** both direct streams are active
- **THEN** neither request supersedes the other
- **AND** both may continue concurrently

#### Scenario: Distinct turns remain independent

- **GIVEN** two requests belong to the same canonical concrete thread but carry distinct corroborated logical turn identities
- **WHEN** both requests are observed
- **THEN** they receive distinct owner keys
- **AND** lifecycle handling for one does not cancel the other

#### Scenario: Unresolved identity does not create a supersession key

- **GIVEN** a direct Responses request is not Codex-native or has no resolved canonical Codex session identity
- **WHEN** it enters direct streaming
- **THEN** the service does not register it in the same-turn owner registry
- **AND** existing non-Codex streaming behavior remains unchanged

### Requirement: Superseded direct streams preserve the Responses terminal contract

When a same-turn successor supersedes an older direct stream before its upstream terminal event and the older downstream remains attached, the service MUST emit at most one `response.failed` event with stable code `request_superseded`. If an authoritative upstream terminal event wins the race, the service MUST preserve that terminal and MUST NOT replace it with a supersession failure.

#### Scenario: Attached older stream receives a stable terminal

- **WHEN** a same-turn successor supersedes an older stream whose downstream is still consuming events
- **THEN** the older stream receives one `response.failed` terminal with code `request_superseded`
- **AND** the successor stream is not failed by that terminal

#### Scenario: Upstream terminal wins the race

- **WHEN** the older stream observes an authoritative terminal event before or concurrently with its supersession signal
- **THEN** the authoritative terminal remains the terminal result
- **AND** the service does not emit an additional `request_superseded` event

### Requirement: Native HTTP transport choice is preserved

In automatic upstream transport mode, native Codex HTTP Responses requests MUST bypass the WebSocket session bridge and use upstream HTTP, even with sticky or continuation metadata. A native identity MUST be recognized from first-party originator or User-Agent, not from continuity headers alone. Explicit operator HTTP or WebSocket configuration MUST retain precedence. Native downstream WebSocket requests MUST retain their WebSocket path. Account authorization, routing and risk policies MUST remain enforced.

#### Scenario: native sticky HTTP fallback
- **WHEN** VS Code sends HTTP with prompt-cache, session or turn-state metadata and automatic transport is configured
- **THEN** the upstream request uses HTTP without bridge-injected continuation state

#### Scenario: explicit operator override
- **WHEN** an operator explicitly configures upstream WebSocket
- **THEN** native HTTP does not override that configured transport

#### Scenario: native WebSocket remains WebSocket
- **WHEN** the downstream uses WebSocket in automatic mode
- **THEN** the native HTTP preservation rule does not downgrade its transport

#### Scenario: ambiguous transport failure
- **WHEN** a native HTTP upstream stream disconnects or times out after submission without a terminal result
- **THEN** the failure reaches the client without proxy replay or transport fallback

### Requirement: WebSocket connection liveness is distinguished from generation silence

The upstream WebSocket transport MUST allow a 120-second default pong grace independently of generation-event idle time. A locally initiated keepalive timeout MUST be distinguishable from a peer-initiated close in safe diagnostics. Such connection failures MUST NOT penalize account health or trigger ambiguous replay. Raw upstream close reasons MUST NOT be exposed to clients or logs.

#### Scenario: locally timed out pong
- **WHEN** the local transport closes for a missing pong before any peer close
- **THEN** diagnostics identify a local keepalive timeout and report only safe close metadata

#### Scenario: peer sends a similar reason
- **WHEN** the peer initiates a close whose reason resembles a keepalive timeout
- **THEN** diagnostics do not misclassify it as a locally detected liveness timeout

### Requirement: API key service tier enforcement applies to upstream Responses requests

When an API key carries an enforced service tier, the proxy MUST override any incoming Responses request service tier with that enforced value before forwarding upstream. The legacy alias `fast` MUST be treated as `priority`.

#### Scenario: Enforced service tier overrides the request payload

- **WHEN** an API key is configured with `enforcedServiceTier: "priority"`
- **AND** an incoming Responses request asks for `service_tier: "default"`
- **THEN** the forwarded upstream payload uses `service_tier: "priority"`

#### Scenario: Fast alias is applied as priority

- **WHEN** an API key is configured with `enforcedServiceTier: "fast"`
- **THEN** the forwarded upstream payload uses the canonical value `priority`

### Requirement: Request logs persist requested, actual, and billable service tiers separately
For Responses proxy traffic, the system MUST persist the operator-requested tier, the upstream-reported actual tier when available, and the effective billable tier used for pricing as separate request-log fields.

#### Scenario: Upstream reports a downgraded actual tier
- **WHEN** a client sends a Responses request with `service_tier: "priority"`
- **AND** the upstream response later reports `service_tier: "default"`
- **THEN** the persisted request log entry records `requested_service_tier = "priority"`
- **AND** the persisted request log entry records `actual_service_tier = "default"`
- **AND** the persisted request log entry records billable `service_tier = "default"`

#### Scenario: Upstream omits the actual tier
- **WHEN** a client sends a Responses request with `service_tier: "priority"`
- **AND** the upstream response omits `service_tier`
- **THEN** the persisted request log entry records `requested_service_tier = "priority"`
- **AND** the persisted request log entry records `actual_service_tier = null`
- **AND** the persisted request log entry records billable `service_tier = "priority"`
