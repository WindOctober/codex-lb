# codex-session-risk-routing Specification

## Purpose

Define durable tenant-scoped Codex session identity, one authoritative session risk decision, exact cyber-policy escalation, and asymmetric KYC account routing.

## Requirements

### Requirement: Codex session identity is durable and tenant scoped

The system MUST resolve supported backend Codex requests to a durable canonical session
identity composed from a server-derived tenant scope and a stable root session identity.
Concrete thread and turn identities MUST be stored as aliases of that canonical session,
and the same client-supplied identity values MUST NOT share policy or affinity across tenant
scopes. Authenticated requests MUST derive tenant scope from the authenticated API-key
identity; unauthenticated requests MUST use an explicit server-defined anonymous scope.

#### Scenario: Identical client session IDs remain isolated across API keys

- **WHEN** two requests supply the same root, thread, and turn identifiers under different authenticated API keys
- **THEN** the system resolves different canonical session identities
- **AND** neither request can observe or reuse the other tenant's risk decision, sticky account, or continuity binding

#### Scenario: Transport aliases resolve one canonical session

- **WHEN** Responses, HTTP bridge, WebSocket, and Compact requests present compatible root, thread, or turn aliases for one tenant
- **THEN** the system resolves those aliases to the same canonical root session
- **AND** a per-turn alias does not replace the stable root identity merely because it is present on one transport

#### Scenario: Client input cannot select tenant scope

- **WHEN** a request changes its session, conversation, thread, or turn headers
- **THEN** the server continues deriving tenant scope from authenticated or server-side context
- **AND** no client-controlled identity header can select another tenant namespace

#### Scenario: New turn lacks canonical identity

- **WHEN** a new user turn does not provide or resolve an unambiguous root session and turn identity
- **THEN** the system rejects normal upstream admission with a structured session-identity error
- **AND** it does not route the turn to a non-KYC account

### Requirement: Each Codex session is classified at most once before normal routing

The system MUST obtain one authoritative risk decision for each tenant-scoped canonical root
session before its first normal account selection or normal upstream reuse. When no decision
exists, the first classifiable user request MUST either be classified through an eligible account
whose current `kyc_enabled` flag is true, or MUST be completed locally as `indeterminate` when no
structurally eligible non-KYC account exists inside the caller's hard account scope. Structural
eligibility MUST include API-key assigned-account and allowed-group scope, requested-model and
provider capability, and administrative account state; it MUST NOT disappear solely because of a
recoverable rate limit, quota window, runtime backoff, soft drain, budget threshold, or concurrency
limit. The durable verdict MUST be exactly one of `ordinary`, `risky`, or `indeterminate` and MUST
be reused by every later turn, child thread, retry, reconnect, owner-forward, restart replay, and
context-compaction request in that session.

Classifier traffic MUST be internal and MUST NOT create, replace, or consume the user's
sticky session, durable bridge ownership, previous-response ownership, or normal upstream
route. A local no-non-KYC decision MUST create no classifier stream or classifier request log,
MUST record no classifier account, and MUST constrain the session to KYC even if non-KYC inventory
appears later. Later requests MUST NOT invoke the classifier merely because their turn identity or
normalized content differs from the request that established the session decision.

#### Scenario: First session request is classified before account selection

- **WHEN** a canonical session has no authoritative risk decision, receives a representable user request, and has a structurally eligible non-KYC account
- **THEN** one KYC classifier call completes before normal account selection begins
- **AND** its durable session verdict constrains the first normal route

#### Scenario: No structural non-KYC candidate skips classification

- **WHEN** a new `classify_once` session receives a representable user request
- **AND** no non-KYC account survives its API-key scope, requested-model and provider capability, and administrative-status restrictions
- **THEN** the system durably completes a local `indeterminate` decision before normal selection
- **AND** it creates no classifier stream, classifier request log, or classifier-account association
- **AND** normal selection requires KYC

#### Scenario: Temporary non-KYC unavailability does not trigger the skip

- **WHEN** an in-scope non-KYC account structurally supports the request but is temporarily rate-limited, quota-exhausted, in runtime backoff, soft-draining, above a budget threshold, or at a concurrency limit
- **THEN** the account remains evidence that the non-KYC class exists for the session's hard scope
- **AND** the normal one-time classifier path remains authoritative

#### Scenario: Non-KYC inventory appears after local KYC decision

- **WHEN** a session was locally completed as `indeterminate` because no structural non-KYC account existed
- **AND** a compatible non-KYC account is later added or reactivated
- **THEN** the existing session remains KYC-only and performs no delayed classifier call
- **AND** a new root session may evaluate the updated inventory independently

#### Scenario: Later turn reuses the session decision

- **WHEN** a session with a completed decision receives a different turn identity or child-thread request
- **THEN** the system reuses the completed session decision
- **AND** it performs no additional classifier call for that session

#### Scenario: Classifier account does not establish user continuity

- **WHEN** a KYC account classifies the session's first request
- **THEN** that classifier account is not persisted as the user's sticky or previous-response owner solely because it performed classification
- **AND** the session KYC class remains unchanged until a normal upstream route is admitted

#### Scenario: Unsupported initial user content is not treated as ordinary

- **WHEN** the complete normalized content of the session's first classifiable request cannot be represented within the classifier contract
- **THEN** the durable session verdict is `indeterminate`
- **AND** the system does not classify a truncated partial prefix as `ordinary`

#### Scenario: A user item contains an unsupported content block

- **WHEN** the session's first classifiable request contains an image, file, unknown block type, or other non-text block that the classifier contract cannot completely represent
- **THEN** the system durably completes the session decision as `indeterminate`
- **AND** it does not drop the unsupported block and classify the remaining text as `ordinary`

#### Scenario: A request contains multiple text-only user items

- **WHEN** the first normalized request contains multiple ordered user items and every item is completely representable as non-empty text
- **THEN** the system classifies the complete ordered user-item envelope in one classifier call
- **AND** it does not discard synthetic context, select only the final item, or infer trust from user-controlled wrapper text

#### Scenario: One of multiple user items is unsupported

- **WHEN** any item in a multi-item user envelope contains an image, file, unknown block, malformed text, or other unsupported content
- **THEN** the system durably completes the session verdict as `indeterminate`
- **AND** it does not classify a text-only subset as authoritative

### Requirement: Session classification is durable and singleflight

The system MUST persist one authoritative risk decision for each tenant-scoped canonical
session. Concurrent first requests for the same root session, including requests with
different thread or turn identities, MUST share one active classifier owner and MUST reuse
the completed decision. Claim takeover MUST be lease bounded and fenced so a stale owner
cannot overwrite a newer decision or a later cyber-policy escalation.

The initiating turn identity and normalized-content fingerprint MAY be retained as
prompt-free audit metadata, but later request content MUST NOT be compared against that
fingerprint as a routing or replay precondition.

#### Scenario: Concurrent distinct turns classify once

- **WHEN** multiple first requests for the same tenant-scoped root session arrive concurrently with different thread, turn, or normalized-content values
- **THEN** at most one authoritative classifier call is active for that session
- **AND** all successful waiters receive the same persisted verdict

#### Scenario: Restart or reconnect reuses the completed decision

- **WHEN** the backend restarts or a transport reconnects and replays a session whose decision is complete
- **THEN** the system reuses the durable decision
- **AND** it does not require the replayed normalized content to match the initiating fingerprint

#### Scenario: Context compaction reuses a logical turn identity with changed content

- **WHEN** Codex compacts context and reuses a logical `turn_id` with a different normalized request body
- **THEN** the request reuses the root session's completed decision without an identity or fingerprint conflict
- **AND** no second classifier call occurs

#### Scenario: Expired classifier owner is fenced

- **WHEN** a pending classifier owner loses its lease and another worker takes over
- **THEN** the takeover uses a newer fencing generation
- **AND** a later result from the expired owner cannot replace the authoritative decision

### Requirement: Structured cyber-policy errors escalate session risk

When a normal upstream terminal `error` or `response.failed` event has the exact normalized error code `cyber_policy`, the system MUST atomically and idempotently change that canonical
session's authoritative risk verdict to `risky` with a bounded structured reason before
admitting a later request. This one-way escalation MUST fence any pending or stale classifier
owner and MUST NOT depend on free-form error-message text.

The system MUST pass the triggering upstream error through without converting it into a
cached response or silently migrating continuity. Other error codes or messages that merely
contain cybersecurity words MUST NOT mutate session risk.

#### Scenario: Direct Responses returns cyber_policy

- **WHEN** a direct Responses request for a resolved canonical session terminates with exact error code `cyber_policy`
- **THEN** the session decision is durably escalated to `risky` with reason `upstream_cyber_policy`
- **AND** duplicate delivery of the same terminal event is idempotent

#### Scenario: HTTP bridge or WebSocket returns cyber_policy

- **WHEN** a terminal HTTP-bridge or direct-WebSocket event with exact error code `cyber_policy` is associated with a resolved request state
- **THEN** the corresponding root session is durably escalated before a later request can be admitted
- **AND** no unrelated pending request or tenant session is modified

#### Scenario: Similar free-form error is ignored

- **WHEN** an upstream error message mentions cybersecurity but its structured code is not `cyber_policy`
- **THEN** the system does not change the session risk decision from that message
- **AND** normal error handling remains unchanged

### Requirement: Classification failures fail closed

Classifier timeout, unavailable KYC classifier capacity, malformed output, unsupported content, exhausted classifier failover, or an explicit classifier bypass MUST resolve the
initial session decision to `indeterminate`. A risky or indeterminate session MUST NOT be
admitted to a non-KYC account. If durable session or decision state cannot be read or
committed, the system MUST reject the normal request rather than route without policy state.

#### Scenario: Classifier output is malformed

- **WHEN** the initial session classifier returns no valid structured verdict
- **THEN** the session is persisted as `indeterminate`
- **AND** only a KYC normal route may proceed

#### Scenario: Classifier is unavailable

- **WHEN** initial classification times out or no eligible KYC classifier account is available
- **THEN** the session does not fall back to an ordinary verdict
- **AND** the system either admits normal work to an eligible KYC route as `indeterminate` or returns a structured KYC-route-unavailable error

#### Scenario: Runtime bypass is requested

- **WHEN** an operator setting disables or bypasses classifier execution for an unclassified session
- **THEN** the system treats that session as `indeterminate`
- **AND** the setting does not restore unclassified non-KYC routing

#### Scenario: Policy persistence is unavailable

- **WHEN** the canonical session or authoritative session decision cannot be read or durably committed
- **THEN** the system returns a structured session-policy-unavailable error before normal upstream contact
- **AND** it does not continue with process-local or stateless non-KYC routing

### Requirement: Administrators can repair known false-indeterminate sessions to non-KYC

The system MUST expose a dashboard-authenticated internal operation that repairs one canonical
session only when every completed non-ordinary decision is
`indeterminate/classifier_input_unsupported`, no decision is pending or risky, and no thread or
resident bridge has active inference. The operation MUST verify that a caller-supplied raw root
UUID hashes to the selected tenant-scoped policy and MUST require explicit acknowledgement that
upstream continuity will be invalidated.

The system MUST gate resident bridge admission while it atomically rewrites every repairable legacy
decision to `ordinary` with bounded reason `admin_repaired_classifier_input`, increments the
routing version, clears the former established account, and sets the session to the ordinary
`non_kyc` preference policy. Before releasing that gate, it MUST detach the old resident bridge;
before returning, it MUST close durable ownership and delete the canonical sticky binding plus
known legacy bindings. The operation MUST be idempotent, MUST emit a prompt-free audit event, and
MUST refresh the canonical activity observation. The next normal admission MUST prefer an eligible
non-KYC account and MUST permit an eligible KYC fallback when no non-KYC account remains after all
hard restrictions.

#### Scenario: Known classifier-input defect is repaired

- **WHEN** an authenticated administrator confirms continuity invalidation for an idle KYC session whose only non-ordinary decisions are `indeterminate/classifier_input_unsupported`
- **AND** the supplied root UUID resolves to that tenant-scoped policy
- **THEN** resident bridge and sticky continuity are invalidated
- **AND** every repairable decision becomes `ordinary/admin_repaired_classifier_input`
- **AND** the session exposes the ordinary non-KYC-preferred marker

#### Scenario: Repaired session uses KYC fallback

- **WHEN** a repaired `non_kyc` session has no eligible non-KYC account after API-key, health, model, provider, quota, and capacity filtering
- **AND** an eligible in-scope KYC account remains
- **THEN** the normal request may select that KYC account
- **AND** the persisted session policy remains ordinary and non-KYC-preferred

#### Scenario: Risk evidence cannot be downgraded

- **WHEN** the selected session contains a risky verdict, exact `cyber_policy` evidence, a pending decision, or an indeterminate reason other than `classifier_input_unsupported`
- **THEN** the repair operation returns a conflict
- **AND** it does not change the decisions, routing class, account binding, or continuity state

#### Scenario: Active inference cannot be rerouted

- **WHEN** a durable thread or resident bridge for the selected session has active inference or a submit lease
- **THEN** the repair operation returns a conflict
- **AND** it does not mutate the session policy

#### Scenario: Root identity does not match policy

- **WHEN** the supplied raw root UUID does not hash to the selected policy within its persisted tenant scope
- **THEN** the operation returns a conflict without invalidating continuity
- **AND** the response does not disclose another tenant's identity or policy state

#### Scenario: Repeating a completed repair is safe

- **WHEN** the same confirmed repair is repeated after the policy is already in its repaired non-KYC state
- **THEN** the operation succeeds without incrementing the routing version or rewriting decisions again
- **AND** continuity cleanup may safely run again

### Requirement: Session KYC class is immutable after normal upstream admission

A canonical session MUST have routing class `unestablished`, `non_kyc`, or `kyc`. Before the first
normal user payload is sent upstream, the system MUST atomically establish an ordinary verdict as
`non_kyc` and a risky or indeterminate verdict as `kyc`. The `non_kyc` class MUST mean that both
account classes are policy-compatible while eligible non-KYC accounts are preferred. The `kyc`
class MUST mean that only eligible KYC accounts are policy-compatible. Normal request processing
MUST NOT downgrade a persisted `kyc` class to `non_kyc`.

The authenticated false-indeterminate repair operation MAY set an idle repairable session to
`non_kyc` with no established account after invalidating account-bound continuity. A `non_kyc`
session without an account MUST atomically record its first selected eligible account before the
payload is sent, regardless of that selected account's KYC flag. Selecting a KYC fallback MUST NOT
replace the ordinary verdict or permanently disable later non-KYC preference.

#### Scenario: Ordinary first session decision prefers non-KYC

- **WHEN** an unestablished session has an `ordinary` decision
- **AND** an eligible non-KYC account remains in the selected effective health tier
- **THEN** the normal route selects a non-KYC account before KYC fallback
- **AND** the session is atomically established as `non_kyc` before the user payload is sent

#### Scenario: Ordinary first session decision falls back to KYC

- **WHEN** an unestablished session has an `ordinary` decision
- **AND** no eligible non-KYC account remains under the normal health and recovery-probe rules
- **AND** an eligible KYC account remains
- **THEN** the normal route may select the KYC account
- **AND** the session is established as `non_kyc` so later requests continue to prefer recovered non-KYC capacity

#### Scenario: KYC session does not downgrade during normal routing

- **WHEN** a session established as `kyc` continues after an ordinary or non-ordinary decision
- **THEN** only KYC normal accounts remain eligible
- **AND** the system does not migrate the session to non-KYC credentials through normal routing

#### Scenario: Administrative repair establishes an ordinary preference

- **WHEN** false-indeterminate repair has set a session to `non_kyc` with no established account
- **THEN** normal selection prefers eligible non-KYC accounts and may use an eligible KYC fallback
- **AND** the selected account is atomically recorded before the first repaired payload is sent

#### Scenario: Established non-KYC session uses KYC fallback

- **WHEN** an established `non_kyc` session has no eligible non-KYC account under current restrictions
- **AND** an eligible KYC account remains
- **THEN** retry, reconnect, or fresh selection may use the KYC account
- **AND** the session remains `non_kyc` and prefers non-KYC again when compatible capacity recovers

#### Scenario: Cyber escalation reaches an established non-KYC session

- **WHEN** a session established as `non_kyc` is durably escalated to `risky` by `cyber_policy`
- **THEN** its next request returns an explicit new-session-required error before normal account selection, continuity-owner lookup, or upstream reuse
- **AND** the system does not send that request through either existing ordinary continuity or a replacement account

#### Scenario: Capacity fallback is asymmetric

- **WHEN** a `non_kyc` session has no eligible non-KYC account but has an eligible KYC account
- **THEN** KYC fallback is permitted
- **AND** when a `kyc` session has no eligible KYC account, the system returns the applicable capacity or availability error without selecting non-KYC

### Requirement: Session risk policy intersects existing API-key restrictions

The system MUST apply the resolved KYC constraint as an additional intersection with every
existing API-key assigned-account, allowed-group, allowed-model, enforced-model,
service-tier, and provider-capability restriction. Session policy MUST NOT make an account
eligible when the caller's API key excludes it. Existing health, quota, and concurrency
constraints MUST remain authoritative inside the intersected pool. Non-KYC preference and KYC
fallback MUST operate only among accounts that survive those hard restrictions.

#### Scenario: Risky turn has no KYC account inside key scope

- **WHEN** a risky or indeterminate turn requires KYC
- **AND** the caller's assigned-account or allowed-group policy excludes every KYC account
- **THEN** the system returns a structured KYC-route-unavailable error
- **AND** it does not weaken the key policy or select a non-KYC account

#### Scenario: Ordinary fallback remains inside key scope

- **WHEN** an ordinary `non_kyc` session has no eligible non-KYC account inside the caller's key scope
- **AND** a KYC account inside that same key scope remains eligible
- **THEN** KYC fallback may select only that in-scope account
- **AND** no out-of-scope account is introduced by the fallback

#### Scenario: Existing routing strategy operates inside resolved policy

- **WHEN** preferred-group, high-waterline, budget-safe, health, or concurrency selection runs
- **THEN** it considers only accounts surviving API-key restrictions and the asymmetric session KYC policy
- **AND** no preference or failover rule can override a hard KYC requirement

### Requirement: All continuity paths enforce session class before reuse

The system MUST resolve the session policy and authoritative session decision before sticky lookup,
previous-response owner lookup, durable HTTP-bridge lookup or owner-forward, live or in-flight
HTTP-bridge reuse, and direct WebSocket upstream reuse. Compatibility MUST be asymmetric: a `kyc`
policy MUST reject non-KYC account continuity, while a `non_kyc` policy MUST allow either account
class and prefer non-KYC only during fresh or fallback selection. Availability reallocation and
failover MUST remain inside the caller's current API-key and account eligibility scope.

#### Scenario: Sticky account conflicts with KYC-required policy

- **WHEN** a `codex_session` sticky row for a `kyc` policy resolves to a non-KYC account
- **THEN** the system rejects reuse as a policy conflict
- **AND** it does not weaken the policy or select that account

#### Scenario: KYC sticky account is compatible with ordinary policy

- **WHEN** a `codex_session` sticky row for a `non_kyc` policy resolves to an otherwise eligible KYC account
- **THEN** the account is policy-compatible and may be reused
- **AND** transport residency does not change the ordinary verdict or persisted preference

#### Scenario: Durable bridge owner follows asymmetric compatibility

- **WHEN** durable HTTP-bridge lookup or owner-forward resolves an account for a canonical session
- **THEN** a KYC owner is compatible with `kyc` or `non_kyc`, while a non-KYC owner is compatible only with `non_kyc`
- **AND** tenant, API-key, model, provider, health, and capacity restrictions remain authoritative

#### Scenario: Later WebSocket turn reuses session decision before live upstream reuse

- **WHEN** a downstream WebSocket with a live upstream receives a later user turn
- **THEN** the completed session decision is loaded before the live upstream is reused
- **AND** no later-turn classifier call is made

#### Scenario: Policy-compatible failover remains available

- **WHEN** an established session's selected account becomes unavailable
- **AND** another eligible account is compatible under the asymmetric policy relation
- **THEN** existing continuity and failover rules may select that account
- **AND** a `kyc` policy still excludes every non-KYC candidate

### Requirement: Continuation requests inherit established policy without reclassification

Compact, alpha-search, transport retries, reconnects, and other subrequests that do not introduce the session's first classifiable user request MUST inherit the canonical session
policy and its authoritative `complete` session decision. They MUST NOT create an independent
classifier call, require an exact parent-turn decision, or infer a verdict from dashboard-local
state. A continuation whose session decision is missing or remains `pending`, or that cannot
resolve the required established session policy, MUST fail closed before normal upstream
contact.

#### Scenario: Compact continues an established session

- **WHEN** Compact resolves an established canonical session with a completed session decision
- **THEN** it applies that session's asymmetric KYC policy and existing continuity owner
- **AND** it does not classify the compact payload as a new user turn

#### Scenario: Compact has no established policy

- **WHEN** Compact cannot resolve an established canonical session policy
- **THEN** it returns a structured session-policy or continuity error
- **AND** it does not select an arbitrary KYC or non-KYC account for opaque compact state

#### Scenario: Alpha search inherits the root session decision

- **WHEN** an alpha-search request resolves a tenant-scoped session with a durable completed decision
- **THEN** its account selection remains inside the parent session policy and caller-policy intersection
- **AND** it does not create a second risk classification decision

#### Scenario: Session decision is missing

- **WHEN** a continuation resolves an established session but no authoritative session decision exists
- **THEN** the continuation fails with a structured session-policy or continuity error before normal upstream contact
- **AND** it does not infer a verdict from request content or another tenant

#### Scenario: Session decision is still pending

- **WHEN** a continuation resolves its session decision in state `pending`
- **THEN** it may wait only within the bounded request deadline for that decision to become `complete`
- **AND** if it remains `pending`, the continuation fails closed without upstream contact or an independent classifier call

### Requirement: Risk-routing persistence does not retain prompt contents

The session-policy and compatibility decision stores MUST persist only opaque or hashed
identities, the initiating normalized-content fingerprint, structured verdict and bounded
reason metadata, classifier version/account metadata, timestamps, leases/fences, and routing
state. They MUST NOT persist raw user prompt content, later turn content, tool output,
repository content, classifier free-form reasoning, or raw classifier output.

#### Scenario: Completed session classification is inspected

- **WHEN** an administrator or test reads a completed session policy and its authoritative decision
- **THEN** the records expose the structured verdict, bounded reason code, classifier metadata, and opaque initiating identities needed for audit
- **AND** no raw classifier input, user prompt, later request body, or free-form classifier response is present

### Requirement: Reactive non-KYC sessions bypass classification until structured warning evidence

The system MUST pin the authenticated API key's risk-routing mode when it first creates a tenant-scoped canonical session. A session pinned to `reactive_non_kyc` MUST complete one durable local `ordinary` decision without contacting a model classifier and MUST admit normal work only to eligible non-KYC accounts until an exact structured `cyber_policy` terminal error is persisted. Non-KYC capacity exhaustion by itself MUST NOT select a KYC account in this pre-warning state.

#### Scenario: First reactive request creates a local decision

- **WHEN** a new canonical session is created under a `reactive_non_kyc` API key
- **THEN** its authoritative decision completes as `ordinary` with bounded local-policy reason metadata
- **AND** no classifier account, classifier stream, or classifier request log is created

#### Scenario: Reactive request has no non-KYC capacity

- **WHEN** a pre-warning reactive session has no eligible non-KYC account after API-key, health, quota, model, provider, and capacity restrictions
- **AND** an eligible KYC account exists
- **THEN** the request returns the applicable availability or capacity error
- **AND** it does not select the KYC account merely as a capacity fallback

#### Scenario: API-key mode changes after session creation

- **WHEN** an administrator changes the API key's configured mode after a canonical session has been observed
- **THEN** that existing session retains its pinned mode
- **AND** a newly created root session uses the updated mode

### Requirement: Structured warnings promote reactive sessions one-way to KYC

When a reactive session receives an exact normalized `cyber_policy` terminal error, the system MUST atomically and idempotently persist `risky/upstream_cyber_policy`, change the session routing class to `kyc`, advance its routing version, and clear its former established account. It MUST pass the failed upstream event to the client without transparently replaying the request. A later retry MUST require an eligible KYC account and MUST NOT reuse non-KYC continuity.

#### Scenario: Warning promotes an established reactive session

- **WHEN** a pre-warning reactive session established on a non-KYC account returns exact error code `cyber_policy`
- **THEN** the decision and routing policy are atomically promoted to risky and KYC with no established account
- **AND** duplicate delivery of the same warning does not advance the version again

#### Scenario: Client retries after reactive promotion

- **WHEN** a client retries or reconnects after a reactive session was promoted
- **THEN** incompatible non-KYC resident, sticky, legacy, or direct-WebSocket continuity is not reused
- **AND** selection may establish eligible KYC continuity before sending the retried payload

#### Scenario: Warning request is not hidden by automatic replay

- **WHEN** a normal reactive request terminates with `cyber_policy`
- **THEN** that terminal error remains visible to the client
- **AND** the proxy does not automatically resubmit the same request on KYC credentials

#### Scenario: Similar text does not promote the session

- **WHEN** an error message mentions cybersecurity but its normalized structured code is not `cyber_policy`
- **THEN** the reactive session remains ordinary and pre-warning non-KYC
- **AND** its next request still excludes KYC accounts

### Requirement: Operators can disable KYC routing without disabling canonical session affinity

The system MUST provide a deployment setting that disables Codex KYC classification and KYC-specific account routing independently of canonical Codex session routing. While this setting is disabled, the system MUST continue to resolve tenant-scoped canonical session identity, durable session policy, sticky affinity, HTTP bridge ownership, direct WebSocket ownership, and previous-response continuation ownership. It MUST NOT rewrite historical risk decisions or established routing classes merely because the setting is disabled.

#### Scenario: Existing KYC session continues on its owner

- **WHEN** KYC routing is disabled and a canonical session has a historical `kyc` routing class with an established continuity owner whose account is now non-KYC
- **THEN** the system retains canonical affinity and admits the continuation to that compatible owner without attempting to downgrade the stored routing class

#### Scenario: New session bypasses classification

- **WHEN** KYC routing is disabled and a new canonical user turn arrives
- **THEN** the system performs no KYC classifier request and establishes the session under an effective non-KYC policy before normal upstream admission

#### Scenario: KYC-tagged inventory is excluded during suspension

- **WHEN** KYC routing is disabled and an otherwise eligible account still has `kyc_enabled=true`
- **THEN** the system does not select that account for the normal request

#### Scenario: Structured warning does not promote during suspension

- **WHEN** KYC routing is disabled and a normal upstream response contains the exact structured `cyber_policy` error
- **THEN** the system forwards the error without persisting a KYC promotion or changing the session's continuity owner

#### Scenario: Re-enabling restores historical behavior

- **WHEN** KYC routing is enabled again
- **THEN** the system applies the persisted session risk decisions and routing classes under the existing KYC routing requirements
