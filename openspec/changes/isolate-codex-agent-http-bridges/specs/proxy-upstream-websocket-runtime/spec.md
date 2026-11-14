# Delta: proxy-upstream-websocket-runtime

## ADDED Requirements

### Requirement: HTTP bridge transport reuse is concrete-thread scoped

Session policy and account affinity MUST remain shared at canonical root-session scope, but an
HTTP bridge upstream transport MUST NOT be reused across different concrete Codex threads when
incremental upstream events cannot be unambiguously correlated to concurrent responses.

#### Scenario: Lead spawns a child agent

- **WHEN** a root Codex thread and a child-agent thread generate concurrently under one session
- **THEN** both requests reuse the root session's completed risk decision and account class
- **AND** each concrete thread uses a distinct HTTP bridge transport-affinity key
- **AND** anonymous incremental events cannot be delivered to or terminate the sibling thread

#### Scenario: Later turn in one thread

- **WHEN** the same concrete thread sends a later turn under the same root session
- **AND** its prior turn has reached a terminal event and the concrete-thread bridge is idle
- **THEN** its HTTP bridge transport-affinity key remains stable
- **AND** normal same-thread continuity remains eligible for reuse

#### Scenario: Overlapping turns in one concrete thread

- **WHEN** a concrete Codex thread submits another turn while its existing bridge has an unresolved request, discarded-request accounting, or submit lease
- **THEN** the new turn uses a distinct busy-parallel HTTP bridge transport
- **AND** root account affinity and previous-response ownership remain authoritative
- **AND** durable owner resolution preserves the canonical concrete-thread key as a hard key
- **AND** an anonymous late event on the older bridge cannot terminate the newer turn
- **AND** the service MUST NOT automatically replay either ambiguous upstream submission
