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
