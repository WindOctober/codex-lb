# Design

Backend restart evidence also shows that a durable response anchor is not a reliable substitute
for a full-resend body on a newly created upstream transport: affected accounts continue serving
other requests, while the anchored first follow-up receives metadata but never `response.created`.
When canonical Codex traffic has no live local bridge or forwardable owner and already supplies a
full-resend payload, keep that payload unanchored and do not seed the new session's local anchor
from durable state. After the full resend completes, its new response and prefix become the
transport-local continuity state. Thin follow-ups that cannot safely reconstruct history retain
the existing durable-anchor behavior.

The existing response-created startup deadline remains unchanged. It continues to detect a true
send-without-response stall; the fix removes the invalid cross-transport optimization that caused
normal full-resend recovery requests to enter that state.
