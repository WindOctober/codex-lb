# proxy-facade-maintenance Specification

## Purpose

Define canonical proxy runtime ownership, compatibility boundaries, and behavior-preserving maintenance constraints.

## Requirements

### Requirement: Proven redundant proxy facade symbols remain absent

The proxy facade MUST NOT define or re-export the ratcheted redundant names `_resolve_prompt_cache_key`, `_account_supports_http_bridge_request_model`, `_match_websocket_request_state_for_previous_response_error`, `_TEXT_DELTA_EVENT_TYPES`, `_call_core_compact_responses`, `_request_budget_seconds`, `_usage_window_row_from_entry`, `_preferred_http_bridge_reconnect_turn_state`, `_monotonic_age_ms`, `_effective_service_tier`, `_service_tier_from_compact_payload`, or `_message_mentions_previous_response_id`.

#### Scenario: Architecture verification
- **WHEN** proxy architecture checks inspect the service module
- **THEN** every ratcheted redundant name MUST be absent

#### Scenario: Future facade cleanup
- **WHEN** another private facade symbol is proposed for removal
- **THEN** repository callers, monkeypatch/import strings, architecture ownership, and normative OpenSpec contracts MUST be audited before it is added to the absent-name ratchet

### Requirement: Canonical proxy behavior owners are preserved

Removing redundant facade symbols MUST preserve the canonical affinity, request-budget, rate-limit usage-row, HTTP bridge model-support, WebSocket previous-response matching, streaming text-event, and HTTP bridge session-acquisition implementations.

#### Scenario: Canonical helper consumers
- **WHEN** affinity, budget, rate-limit, HTTP bridge, or WebSocket runtimes invoke their canonical helpers
- **THEN** their results and side effects MUST remain unchanged without routing through the removed facade names

#### Scenario: Session acquisition observability
- **WHEN** HTTP bridge session acquisition records structured timing or continuity observations
- **THEN** removing its unused module logger MUST NOT change those existing observability calls

#### Scenario: Budget and rate-limit owner retention
- **WHEN** the service facade aliases are removed
- **THEN** request deadline calculation MUST continue using the canonical budget helper
- **AND** rate-limit header and payload projection MUST continue using the canonical usage-row helper

### Requirement: Compact transport compatibility uses one facade layer

The compact runtime MUST retain service-module core transport replacement and optional-keyword compatibility without a separate single-caller module-level passthrough.

#### Scenario: Current compact factory
- **WHEN** compact orchestration invokes the current core transport
- **THEN** payload, headers, token, account ID, base URL, and wire API MUST be forwarded with the existing behavior

#### Scenario: Legacy compact factory
- **WHEN** a service-module compact transport replacement omits newer optional keywords
- **THEN** unsupported optional keywords MUST be filtered while required arguments remain forwarded

#### Scenario: Unsupported provider contract
- **WHEN** the selected provider does not support the compact wire contract
- **THEN** the existing provider fail-closed behavior MUST remain unchanged

### Requirement: Proxy runtime responsibilities have explicit typed boundaries

HTTP bridge submission, upstream events, session policy/lifecycle/capacity/creation/acquisition,
stream orchestration, WebSocket connection/relay/orchestration, ordinary streaming, concurrency,
continuity, runtime collection, rate-limit projection, logging, and transcription MUST have
canonical implementations outside `ProxyService`. Dependencies MUST be explicit typed capabilities;
implementation modules MUST NOT import or dynamically inspect `app.modules.proxy.service`.

#### Scenario: Existing service caller or replacement hook
- **WHEN** a caller invokes an extracted method through `ProxyService` or replaces a supported settings, budget, registry, metric, or upstream-factory hook
- **THEN** inheritance or a declared adapter preserves the method signature and observes the replacement
- **AND** the extracted implementation does not rediscover the service module dynamically

#### Scenario: Shared policy ownership
- **WHEN** multiple transports use event identification, error extraction, previous-response matching, terminal removal, affinity, bridge keys, resend/prefix matching, request stages, idle lifetime, recovery predicates, or runtime configuration
- **THEN** each policy has one canonical owner rather than transport-local duplicate implementations

### Requirement: Shared state and snapshot contracts retain identity

Request, session, settlement, affinity, and transport-control state MUST have one shared definition.
Supported facade exports MUST retain canonical type identity, constructor field order and defaults,
exception attributes, and affinity-strength derivation. Snapshot contracts and pure calculations
MUST remain separate from mutable-state collection and repository I/O.

#### Scenario: State crosses transport implementation boundaries
- **WHEN** submission, relay, and streaming access the same request
- **THEN** they observe the same state object and field definitions

#### Scenario: Snapshot compatibility
- **WHEN** unchanged observations are serialized through existing dashboard or service consumers
- **THEN** health thresholds, egress states, session/count/capacity fields, and request-status semantics remain unchanged

### Requirement: Session management preserves ownership and resource safety

Session reuse MUST preserve affinity, API-key scope, model eligibility, submit leases, indexes,
and durable ownership. Creation MUST acquire one account-model session lease, open one upstream
socket, register aliases, and start one reader; failures MUST release acquired resources.

#### Scenario: Unknown bootstrap model verdict
- **WHEN** no dynamic snapshot exists and an otherwise compatible session owns a model absent from bootstrap
- **THEN** reuse treats model support as unknown, using the same conservative eligibility policy as fresh selection

#### Scenario: Same-key replacement
- **WHEN** a session is detached for replacement under its durable key
- **THEN** durable ownership is released before the replacement claims it
- **AND** reader/socket cleanup may finish asynchronously

#### Scenario: Capacity pressure
- **WHEN** a new session needs capacity
- **THEN** only sessions eligible under canonical reclamation policy are reclaimed
- **AND** busy, leased, interactive, and continuity-critical protections remain intact

### Requirement: Bridge submission and event settlement are exactly once

Submission, prewarm, replay, interruption cleanup, detachment, and upstream event handling MUST
preserve canonical queue admission, account rotation, continuity, event normalization, and error
contracts. Cleanup MUST settle queue counts, pending state, response-create admission, account
leases, and API-key reservations consistently without double release.

#### Scenario: Downstream detachment or interrupted insertion
- **WHEN** a request is interrupted before or after insertion, or its downstream disconnects
- **THEN** cleanup disconnects the appropriate event queue and settles only the resources owned by that request

#### Scenario: Terminal event arrives
- **WHEN** an upstream event terminates a matched pending request
- **THEN** account concurrency, response-create admission, and usage are finalized before the downstream queue closes
- **AND** the queue still closes if finalization raises

#### Scenario: Unsafe or exhausted replay
- **WHEN** an upstream disconnect or deadline occurs without a permitted replay
- **THEN** pending requests receive the canonical terminal error and retain the existing eviction and settlement behavior

### Requirement: Transport orchestration preserves recovery boundaries

HTTP bridge orchestration MUST preserve preparation, signed affinity, owner dispatch, acquisition,
submission, SSE order/keepalives, API-key accounting, and cleanup. Ordinary HTTP retry and WebSocket
connection/relay/orchestration MUST preserve selected-model identity, token freshness, total budgets,
event matching, terminal frame order, account health, latency, service-tier accounting, and cancellation.
Structural extraction MUST NOT broaden replay eligibility or bypass native-HTTP no-replay rules.

#### Scenario: Remote owner or continuation recovery
- **WHEN** a request resolves to an active remote owner or encounters a recoverable continuation condition
- **THEN** it follows the canonical forwarding or bounded recovery policy without a conflicting local session
- **AND** hard-affinity protections, payload transformations, and fail-closed errors remain intact

#### Scenario: Eligible transient retry or account failover
- **WHEN** the current transport policy permits a retry or failover
- **THEN** bounded same-account retries and subsequent eligible account rotation retain the requested model
- **AND** a required previous-response owner is not silently replaced outside canonical continuity policy

### Requirement: Concurrency policy preserves limiter topology and budgets

Ordinary requests and HTTP bridge connects MUST share their limiter state while retaining their
respective configured limits; durable bridge sessions MUST use the dedicated session limiter.
Limit normalization, saturation keys/logging, and request-budget termination MUST remain unchanged.

#### Scenario: Saturated acquisition or bounded connect wait
- **WHEN** ordinary acquisition is full
- **THEN** it returns `None` with the existing saturation observation
- **AND** a waiting connect acquires released capacity for the same account/model only within its remaining budget, otherwise returning the existing request-budget error

#### Scenario: Repeated release or total local overload
- **WHEN** a request lease is finalized repeatedly or all eligible accounts are saturated
- **THEN** release clears the state reference before releasing and subsequent releases are no-ops
- **AND** overload retains its HTTP 429 code and model-specific message

### Requirement: Continuity resolution retains scoped caching and fail-closed behavior

Durable validation MUST clone ORM accounts before repository scope ends, retain compatible active
bindings, and reject missing/inactive/incompatible bindings with the existing support indicators.
Repository failure MUST retain the existing logged optimistic durable binding, not elect a new owner.
Previous-response lookup MUST retain scoped and applicable general caches, request-log fallback,
bounded insertion-order eviction, and disabled negative caching. No separate miss-reporting hook
is required; misses MUST be handled through the canonical lookup path.

#### Scenario: Scoped hit or request-log hit
- **WHEN** a scoped cached owner exists or request logs resolve an owner for response, API key, and session
- **THEN** lookup returns that owner, records its source, and caches the applicable key forms without an unnecessary query on a scoped hit

#### Scenario: Repository miss or failure
- **WHEN** a scoped lookup misses and the request-log query misses or fails
- **THEN** the existing permitted general-cache fallback is preserved
- **AND** a query failure without a cached fallback emits fail-closed observability and the existing HTTP 502 owner-lookup error

#### Scenario: Cache bound
- **WHEN** insertion exceeds the bound
- **THEN** the oldest insertion is evicted while refreshed/newest keys are retained

#### Scenario: Owner miss followed by a committed owner
- **WHEN** an owner lookup misses and another request later commits its owner
- **THEN** a subsequent lookup queries again and observes the owner
- **AND** the earlier miss does not install negative cache state or evict an existing cached owner

### Requirement: Runtime collection preserves lock scope and diagnostic fallbacks

Collection MUST copy global session maps under the bridge lock and pending state under each
session's lock, without repository I/O under the global lock. Pure calculations MUST consume
observations rather than call back into collection. Diagnostics MUST preserve lookup match priority,
blank/missing-identifier `None` results, state/age/session metadata, grouping, sampling, inflight
creation, occupancy, health, capacity, and egress fields.

#### Scenario: Repository unavailable during observation
- **WHEN** health loading or active-account loading fails
- **THEN** health retains its empty snapshot and derived status, while capacity falls back to accounts represented by observed session counts
- **AND** repository errors do not escape into diagnostic consumers

### Requirement: Rate-limit read models remain transport independent

The read model MUST retain repository lifetimes, cached header behavior, eligible-account selection,
primary/secondary aggregation, latest-model weekly substitution, credits, reset metadata, additional
quota availability, display labels, and ordering. Header computation MUST NOT introduce a usage
refresh; dashboard payload computation MUST preserve its existing refresh behavior.

#### Scenario: Dashboard has no eligible accounts
- **WHEN** the rate-limit payload is requested with an empty eligible-account set
- **THEN** the existing guest payload is returned

### Requirement: Request logging preserves durable terminal accounting

Logging MUST retain account, key, session, model, token, reasoning, transport, tier, latency, status,
and error fields. Persistence MUST be awaited under cancellation shielding; repository failures
MUST remain warning-only for the proxied request. Session-ID normalization MUST be transport-neutral
and preserve `None` for absent/blank input and stripping for nonblank input.

#### Scenario: Preflight failure
- **WHEN** a stream fails before upstream establishment
- **THEN** its error log retains elapsed latency, reasoning, requested tier, and the default HTTP transport

#### Scenario: Completed model rewrite
- **WHEN** a terminal row needs its public model name rewritten
- **THEN** bounded retry delays and fresh repository scope per attempt are preserved, stopping at the first updated row
- **AND** blank identifiers are no-ops and persistence errors remain isolated

### Requirement: Transcription preserves its bounded request workflow

`ProxyService.transcribe()` MUST retain filtered headers, account-specific base URL, decrypted
credentials, scoped timeout overrides, account selection/freshness/health, and HTTP terminal logging.
It MUST perform at most one forced-refresh retry on the same account after an upstream 401 and
MUST NOT start another attempt after the total budget expires.

#### Scenario: Success or terminal failure
- **WHEN** transcription succeeds, selection fails, freshness fails permanently, or a non-401 upstream error occurs
- **THEN** the existing success accounting or selection/invalid-key/upstream error and health handling is preserved
- **AND** timeout overrides are restored even when an exception occurs

### Requirement: Response-create policy and compatibility adapters are canonical

Pure historical slimming, byte sizing, oversized-error construction, image capability detection,
and payload summaries MUST have one core owner. Proxy-specific diagnostic dumps MUST remain outside
the pure core. Supported service and core-client threshold/dump-directory replacement points MUST
remain independent. Optional-keyword compatibility MUST have one shared policy that always forwards
required arguments and omits optional arguments only when signature inspection proves them unsupported.

#### Scenario: Oversized historical input
- **WHEN** eligible historical images or tool output are slimmed
- **THEN** omission notices and the recent-user suffix policy are shared across transports, leaving the latest user turn and subsequent input unchanged
- **AND** a still-oversized payload retains HTTP 413 `payload_too_large` and diagnostic naming, metadata, and redaction

#### Scenario: Image input, replacement threshold, or legacy callable
- **WHEN** a request has image input/tools, a legacy module's thresholds are replaced, or a callable has an older optional-argument signature
- **THEN** canonical capability detection is preserved, each module observes its own replacement values, and supported optional arguments are forwarded without dropping required arguments

### Requirement: Usage consumers share canonical row projection

Account summaries, dashboards, usage endpoints, rate-limit read models, and
account selection MUST use the same pure usage-row projection. Projection MUST
preserve account ID, nullable usage percentage, reset timestamp, window duration,
and observation timestamp without mutating the source record. Latest-model
overlays MUST replace only matching account entries and leave input mappings
unchanged.

#### Scenario: Standard or additional usage is projected
- **WHEN** a consumer projects either usage-history record type
- **THEN** it receives the same field values through the shared core helper
- **AND** weekly normalization and pricing policies remain unchanged

#### Scenario: Latest-model rows supplement aggregate usage
- **WHEN** a latest-model row exists for only some accounts
- **THEN** matching entries use those rows and unmatched accounts retain their base rows
- **AND** neither input mapping is modified
