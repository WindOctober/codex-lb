# Responses API Compatibility Context

## Purpose and Scope

This capability implements OpenAI-compatible behavior for `POST /v1/responses`, including request validation, streaming events, non-streaming aggregation, and OpenAI-style error envelopes. The scope is limited to what the ChatGPT upstream can provide; unsupported features are explicitly rejected.

See `openspec/specs/responses-api-compat/spec.md` for normative requirements.

## Rationale and Decisions

- **Responses as canonical wire format:** Internally we treat Responses as the source of truth to avoid divergent streaming semantics.
- **Strict validation:** Required fields and mutually exclusive fields are enforced up front to match official client expectations.
- **No truncation support:** Requests that include `truncation` are rejected because upstream does not support it.
- **Compact as a separate contract:** Standalone compact is treated as a canonical opaque context-window contract, not as a variant of buffered normal `/responses`.

## Constraints

- Upstream limitations determine available modalities, tool output, and overflow handling.
- `store=true` is rejected; responses are not persisted.
- `include` values must be on the documented allowlist.
- `truncation` is rejected.
- `previous_response_id` is forwarded when `conversation` is absent, but the `conversation + previous_response_id` conflict remains rejected.
- In automatic transport mode, native Codex HTTP requests remain upstream HTTP, even with sticky metadata. Other eligible HTTP requests can use the upstream WebSocket bridge. An explicit operator transport override retains precedence.
- Codex-affinity HTTP bridge sessions can optionally use a conservative first-request prewarm (`generate=false`), but that behavior now stays behind an explicit flag so production defaults do not pay an extra upstream request unless operators opt in.
- When operators configure a multi-instance bridge ring, deterministic owner enforcement now applies only to hard continuity keys such as `x-codex-turn-state` and explicit session headers. Prompt-cache-derived bridge keys remain stable for local reuse, but in gateway-safe mode a non-owner replica may tolerate that locality miss and create or reuse a local session instead of failing with `bridge_instance_mismatch`.
- Codex-facing websocket routes now advertise `x-codex-turn-state` during websocket accept and honor client-provided turn-state on reconnect so routing can stay sticky at turn granularity even when the public websocket reconnects.
- Bridged HTTP routes return `x-codex-turn-state` for bridge continuity. Native HTTP bypass does not synthesize a bridge turn-state header.
- `/v1/responses/compact` keeps a final-JSON contract and preserves the raw upstream `/codex/responses/compact` payload shape as the canonical next context window instead of rewriting it through buffered `/codex/responses` streaming.
- Compact transport failures fail closed with respect to semantics: no surrogate `/codex/responses` fallback and no local compact-window reconstruction.
- Compact transport may use bounded same-contract retries only for safe pre-body transport failures and `401 -> refresh -> retry`.
- `/v1/responses/compact` is supported only when the upstream implements it.
- `prompt_cache_key` affinity on OpenAI-style routes is intentionally bounded by a dashboard-managed freshness window, unlike durable backend `session_id` or dashboard sticky-thread routing.
- Recoverable account-selection waits, including bounded transient-error backoff, reuse HTTP bridge keepalives and the existing request deadline instead of terminating immediately as `no_accounts`.
- Ordinary `non_kyc` Codex sessions may create or reuse an otherwise eligible KYC bridge when no
  eligible non-KYC account remains; `kyc` sessions remain KYC-only. The ordinary policy marker is
  retained so later fresh selection can prefer recovered non-KYC capacity.
- Canonical direct streams use a process-local latest-owner lease per session, concrete thread, and logical turn so a newer same-turn request can retire obsolete upstream work without serializing sibling agents.

## Include Allowlist (Reference)

- `code_interpreter_call.outputs`
- `computer_call_output.output.image_url`
- `file_search_call.results`
- `message.input_image.image_url`
- `message.output_text.logprobs`
- `reasoning.encrypted_content`
- `web_search_call.action.sources`

## Failure Modes

- **Stream ends without terminal event:** Emit `response.failed` with `stream_incomplete`.
- **Same-turn direct request is replaced:** Emit one `request_superseded` terminal on the obsolete attached stream; preserve an authoritative upstream terminal if it wins the race.
- **Only policy-compatible account is in bounded backoff:** Keep the bridge alive and retry within the original request budget; ordinary sessions may use in-scope KYC fallback, while KYC-required sessions never cross to non-KYC.
- **Upstream error / no accounts:** Non-streaming responses return an OpenAI error envelope with 5xx status.
- **Compact upstream transport/client failure:** Retry only inside `/codex/responses/compact` when the failure is safely retryable; otherwise return an explicit upstream error without surrogate fallback.
- **HTTP bridge session closes or expires:** The next compatible HTTP `/v1/responses` or `/backend-api/codex/responses` request recreates a fresh upstream websocket bridge session; continuity is guaranteed only within the lifetime of one active bridged session.
- **Multi-instance routing without bridge owner policy:** if operators do not configure a bridge ring or front-door affinity, continuity can still fragment across replicas. With a configured bridge ring, hard continuity keys still fail closed on the wrong replica, while gateway-safe prompt-cache requests may accept locality misses instead of failing.
- **Codex websocket reconnects:** Reconnect continuity now depends on the client replaying the accepted `x-codex-turn-state`; generated turn-state is emitted on accept for backend Codex routes and echoed back when the client already supplies one.
- **Websocket handshake forbidden/not-found:** Auto transport now fails loud on `403` / `404` instead of silently hiding the websocket regression behind HTTP fallback.
- **Invalid request payloads:** Return 4xx with `invalid_request_error`.

## Error Envelope Mapping (Reference)

- 401 → `invalid_api_key`
- 403 → `insufficient_permissions`
- 404 → `not_found`
- 429 → `rate_limit_exceeded`
- 5xx → `server_error`

## Examples

Non-streaming request/response:

```json
// request
{ "model": "gpt-5.1", "input": "hi" }
```

```json
// response
{ "id": "resp_123", "object": "response", "status": "completed", "output": [] }
```

## Operational Notes

### Transparent stream waiting (2026-09-05)

HTTP bridging no longer adds a default 120-second `response.created` deadline. The optional
`CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_RESPONSE_CREATED_TIMEOUT_SECONDS` remains available for
operators explicitly requiring a progress deadline. The default upstream silence limit is 7200 seconds;
the HTTP response/bridge total budget remains 7200 seconds. Direct WebSocket total budgets retain
their separate existing configuration. This is not a guarantee against upstream overload or network failure.

For example, creation at 150 seconds with upstream metadata every 20 seconds does not hit a local
120-second cutoff. A completely silent upstream fails at its configured idle or total budget. Local queue notifications
and downstream SSE keepalives do not restart the upstream silence clock, and metadata cannot extend
the total request budget. These distinguish transport liveness from response progress.

Socket replacement clears the bridge's implicit completed-response/prefix cache. A verified full body
prepared with a proxy-owned anchor is restored when recovering an unsubmitted request on a closed
bridge. Explicit client continuations remain client-owned. A successful or ambiguous send without a
creation acknowledgement is not automatically replayed: full-body availability is not idempotency proof.

Remaining failure sources include upstream silence, actual total-budget exhaustion, peer/network closes,
invalid explicit continuations, and client-side cancellation/retry limits. Do not mask these with hidden
retries or fake upstream activity. Isolated backend checks use synthetic upstreams and temporary databases;
they do not establish long-term production reliability or reproduce provider-side load.

### Native HTTP parity and long generation (2026-09-05)

The earlier 300-second event-idle default was too aggressive for a WebSocket bridge carrying long
Astra reasoning. It is superseded by the upstream-aligned 7200-second generation-idle default.
This is not a change to the native client's own SSE timeout: client and proxy deadlines remain
independent, and forwarding upstream heartbeat comments is not proof of native-client timer behavior.

Reference upstream/main at `5ad638b6a4c9c094bcc8866b1d7487173fe3b54e`, especially native HTTP parity
in `82a58aff3a25e33903f41fb094dd29b492f80c1e`. Native originator/User-Agent detection is intentionally
separate from sticky/continuation metadata. Both bridge admission and direct upstream selection use
the same HTTP override rule; otherwise the model/native-header auto-selector would upgrade HTTP again.
For example, VS Code HTTP with a prompt-cache key now makes one upstream POST, forwards real SSE
comments/events, and does not inject a bridge response anchor or a bridge turn-state response header.

Retained WebSocket connections use an explicit 20-second ping interval and the existing 120-second
pong grace setting. Safe `upstream_websocket_closed` diagnostics distinguish `local_keepalive_timeout`,
`peer_close`, and `connection_lost` using close provenance and codes, never free-form reason text.
These labels do not claim the network or provider was healthy. Native HTTP synthetic transport
failures are terminal and account-neutral; the client owns recovery, not a hidden backend replay.

### Historical incident evidence and verification limits

On 2026-09-05, thread `01a06fe3-fda7-7e10-ad52-a34187ffc4bf` was correlated through its
tenant-scoped transport-affinity hash `56c847b9b56f`, without logging prompts or credentials.
Matched failures had already started responses, received initial events within roughly 0.5–2
seconds, and then hit exactly 300 seconds of upstream silence. Both proxy-anchored and unanchored
requests failed: a stale anchor or the former 120-second creation deadline alone could not explain
the incident. The local idle cutoff was established; provider-side stall versus slow reasoning
was not. A separate early disconnect could not be attributed from the old diagnostics.

At 16:11 UTC+08:00 that day, backend replacement interrupted the still-open reported stream after
the old process exceeded its 15-second shutdown grace. Caddy was unchanged. This interruption was
not evidence of a new-path timeout. Other direct-HTTP requests later completed, but recovery of
that specific thread remained unverified at the last passive check. Stale `inference_active`
observations are not live-request proof; require a new terminal event or useful tool activity.

The isolated tests use temporary databases and synthetic upstreams; they check byte forwarding,
single submission, idle expiry, disconnect and cancellation, not provider capacity or the native
client's SSE timeout semantics. Neither this evidence nor backend health proves task completion.

### Test configuration caveats

Local `.env` policy overrides can change legacy fixture behavior. Historical transport-only runs
used `CODEX_LB_CODEX_SESSION_RISK_ROUTING_ENABLED=false`; KYC-specific suites used
`CODEX_LB_CODEX_SESSION_KYC_ROUTING_ENABLED=true`. Keep such overrides test-scoped and appropriate
to the suite; never apply them to production or use them to suppress policy coverage.

Two independently observed failures were not declared passing by the September rollout:
`test_live_http_bridge_reuse_enforces_session_policy_and_kyc_class[non-kyc-needs-non-kyc]`
had an expectation inconsistent with the existing policy helper;
`test_stream_via_http_bridge_prefers_durable_account_for_soft_prompt_cache_follow_up_recovery`
entered the durable-anchor path and supplied a non-callable repository factory. These are dated
diagnostic leads, not permanent exemptions. A cancellation fixture also needed a 200ms rather
than 20ms setup deadline to reach the intended race; no production budget was changed.

### Routine checks

- Pre-release: run unit/integration tests and optional OpenAI client compatibility tests.
- Smoke tests: stream a response, validate non-stream responses, and verify error envelopes.
- Post-deploy: monitor `no_accounts`, `upstream_unavailable`, compact retry attempts, and compact failure phases, especially on direct compact requests.
- Post-deploy: monitor HTTP bridge reuse/create/evict/reconnect counts and any `previous_response_not_found` or queue-saturation errors on `/v1/responses` and `/backend-api/codex/responses`.
- Post-deploy: monitor `capacity_exhausted_active_sessions`, Codex-session bridge reuse/evict counts, websocket handshake 403/404 rates after the narrower auto-fallback policy, and backend Codex HTTP vs websocket cache-ratio gaps.
- When tracing compact incidents, confirm that request logs and upstream logs show direct `/codex/responses/compact` usage without surrogate `/codex/responses` fallback.
- Post-deploy: monitor `no_accounts`, `stream_incomplete`, and `upstream_unavailable`.
- Websocket/Codex CLI tier verification runbook: `openspec/specs/responses-api-compat/ops.md`
