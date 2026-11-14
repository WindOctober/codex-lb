# Delta: responses-api-compat

## ADDED Requirements

### Requirement: Canonical full resend reestablishes transport-local continuity

When a canonical Codex session has no live local bridge or forwardable owner and supplies a full
resend, the HTTP bridge MUST send that full body without injecting a durable response anchor from
the retired transport. The bridge MAY continue using durable anchors for thin continuations that
cannot safely reconstruct prior context, and MAY use a completed response anchor within the same
live transport.

#### Scenario: backend restart receives a full resend

- **WHEN** a canonical Codex follow-up arrives after its prior upstream transport was retired
- **AND** the request contains a full-resend body
- **THEN** the new bridge sends the full body without a proxy-injected `previous_response_id`
- **AND** the new response establishes continuity for later turns on that transport
