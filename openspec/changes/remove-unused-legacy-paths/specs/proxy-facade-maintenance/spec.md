## MODIFIED Requirements

### Requirement: Proven redundant proxy facade symbols remain absent

The proxy facade MUST NOT define or re-export the ratcheted redundant names `_resolve_prompt_cache_key`, `_account_supports_http_bridge_request_model`, `_match_websocket_request_state_for_previous_response_error`, `_TEXT_DELTA_EVENT_TYPES`, `_call_core_compact_responses`, `_request_budget_seconds`, `_usage_window_row_from_entry`, `_preferred_http_bridge_reconnect_turn_state`, `_monotonic_age_ms`, `_effective_service_tier`, `_service_tier_from_compact_payload`, or `_message_mentions_previous_response_id`.

#### Scenario: Architecture verification
- **WHEN** proxy architecture checks inspect the service module
- **THEN** every ratcheted redundant name MUST be absent

#### Scenario: Future facade cleanup
- **WHEN** another private facade symbol is proposed for removal
- **THEN** repository callers, monkeypatch/import strings, architecture ownership, and normative OpenSpec contracts MUST be audited before it is added to the absent-name ratchet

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

## ADDED Requirements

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
