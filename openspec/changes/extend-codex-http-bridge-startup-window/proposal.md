# Change: Prevent Codex bridge startup stalls after transport replacement

## Why

After a backend restart, canonical Codex full-resend requests can be optimized into a trimmed
payload with a durable `previous_response_id` from the retired upstream transport. Production
evidence shows those cross-transport anchored requests can receive metadata indefinitely without
ever receiving `response.created`, while unanchored full resends on the same accounts succeed.

## What Changes

- Keep the HTTP bridge `response.created` deadline unchanged.
- Send a canonical Codex full-resend body unchanged on a newly created transport instead of
  injecting a durable response ID from the retired transport and trimming the body.
- Preserve the total request budget and the existing timeout retirement/correlation safeguards.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: reestablish canonical continuity with an unanchored full resend on a new transport.

## Impact

- Affected runtime: HTTP bridge durable-anchor selection.
- Affected configuration: none.
- No database, API schema, Caddy, or routing-policy change.
