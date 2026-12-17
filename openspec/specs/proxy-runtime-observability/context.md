# Proxy Runtime Observability Context

## Purpose and Scope

This capability defines what operators should be able to see in the live server console while debugging proxy traffic.

See `openspec/specs/proxy-runtime-observability/spec.md` for normative requirements.

## Decisions

- **Timestamps are always on:** timestamped console logs are a baseline operator need, not a debug-only feature.
- **Request tracing is opt-in:** outbound request summary and payload tracing remain configurable because payload logs can be noisy or sensitive.
- **Error logs must be correlated:** request id, endpoint, status, code, and message are the minimum useful fields for debugging 4xx/5xx failures.
- **Direct success requires terminal evidence:** pre-terminal supersession, downstream abandonment, and clean upstream EOF are distinct non-success outcomes; local cancellations remain neutral to account health.
- **Public errors and operator diagnostics are separate:** clients keep stable sanitized errors, while internal records retain only a bounded category, safe provider identifiers, and a deterministic fingerprint. Raw provider messages are not retained by this path.

## Operational Notes

### Transport failure evidence

`http_bridge_event event=stream_failure` is emitted at warning level for startup deadlines,
upstream-idle timeouts, request-budget expiry, and peer disconnects. Its `phase` distinguishes
`before_send`, `awaiting_first_event`, `events_without_response`, and `response_started`; `anchor`
is `none`, `client`, or `proxy`. Submission age, first-event delay, last upstream-event age,
pending count, and reconnect count support diagnosis without recording the request body.

Example: `phase=events_without_response, anchor=client, reconnect_count=0` indicates that transport
activity was observed but no creation acknowledgement was assigned. It does not prove the request
was unaccepted or authorize replay. Request and bridge identifiers on this diagnostic are hashed;
raw prompt, continuation identifiers, and credentials are not included. An optional
`response_created_timeout` also emits this warning-level lifecycle diagnostic.

- Use request ids to correlate inbound proxy logs, outbound upstream traces, and client-visible failures.
- Prefer summary tracing in normal debugging sessions; enable payload tracing only when the exact normalized outbound request matters.
- For direct compact `5xx` failures, look for `proxy_compact_failure` alongside `upstream_request_complete`; together they show the compact failure phase, failure detail, exception type, retry metadata, and affinity source.
- When diagnosing rapid same-turn retries, correlate `request_superseded` and `downstream_cancelled` rows by canonical session/thread/turn. A row may retain an upstream response ID even when no terminal usage was available.
- For provider terminal failures, group request-history rows by `category`, `provider_code`, and
  `fingerprint` in the bracketed diagnostic suffix. Equal fingerprints identify the same normalized
  provider error without exposing its free-form message. Unsafe code/type identifiers appear as
  `sha256:<prefix>` rather than raw values.


### Direct Responses timing and outcomes

Join `responses_local_timing`, `responses_http_timing` and `responses_http_outcome`
by request ID. Upload ends when the local writer returns. A missing phase has no
observation. Reused connections can omit connection timing. A shared turn hash
can join tool continuations, so it cannot establish that two attempts are identical.
For example, HTTP 200 followed by `event=error phase=before_text` means the stream
opened and failed before text arrived. A downstream disconnect can also produce
`closed_without_terminal`. Compare the request history before attributing a cause.

Auto selection uses paired probes and up to nine recent cold connections per route.
It includes connection medians only with at least three samples on both routes in
180 seconds. A change requires a persistent advantage of at least 100 ms and 20%
plus the cooldown. Model reasoning time and pinned connections do not affect this
score. For slow account selection, compare both usage windows against the
`COALESCE(window, 'primary')` expression used by the latest-usage index.

### Account proxy assignments

Set `CODEX_LB_ACCOUNT_PROXY_PORTS` in the ignored local configuration. For example,
`{"example-account":17806,"other-account":17803}` maps exact upstream account IDs
to loopback HTTP listeners. Update the mapping if an ID changes. The dashboard
shows the global route. Check `pinned_port` on individual attempts to verify a binding.

The primary launcher checks the optional private `var/account-mihomo/config.yaml`
(JSON syntax) and listener ownership. Keep this directory owner-only. A node change
behind an existing port needs a private proxy restart. Different ports can share
an external IP. A traced reset during connection setup can retry once on that same
port after 150 ms if at least one second remains. Inspect
`responses_pinned_connect_retry` for the elapsed time and port.
