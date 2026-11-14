# codex-session-observability Specification

## Purpose

Define tenant-safe logical Codex session activity inventory, lifecycle evidence, risk markers, and diagnostic process boundaries.

## Requirements

### Requirement: Ended activity acknowledgement survives repeated observations

Within the process lifetime, the inventory MUST preserve an ended logical activity's read or dismissed state while the same terminal event is repeatedly observed. It MUST suppress terminal activities after the retention window and clear previous acknowledgement when an activity resumes.

#### Scenario: Canonical inventory repeats an acknowledged terminal activity
- **WHEN** the same ended activity is returned after being marked read or cleared
- **THEN** it remains read or hidden respectively, without reappearing as unread
- **AND** an expired terminal event remains hidden even if the database continues returning it

#### Scenario: A previously dismissed activity resumes
- **WHEN** the same activity resumes running
- **THEN** it becomes visible again with its previous terminal acknowledgement cleared

### Requirement: Logical Codex session activity inventory

The system SHALL expose a dashboard-authenticated, read-only activity inventory whose primary Codex session entries represent logical root sessions rather than the operating-system processes that host them. Each activity SHALL have a stable opaque identifier that remains unchanged across polling cycles and host-process restarts and SHALL NOT use a PID as its identity.

#### Scenario: One app server hosts multiple sessions

- **GIVEN** one Codex app-server runtime currently owns two distinct logical root sessions
- **WHEN** the activity inventory is collected
- **THEN** the response contains two primary Codex session activities
- **AND** neither activity uses the app-server PID as its activity identifier

#### Scenario: Agent threads are grouped under their root session

- **GIVEN** a root session has one or more child or subagent threads
- **WHEN** the activity inventory is collected
- **THEN** the child threads are associated with the same root session activity
- **AND** the child threads are not presented as unrelated primary sessions

#### Scenario: The same session is observed through multiple runtimes

- **GIVEN** the same logical root session is observable through more than one live runtime or process lineage
- **WHEN** the activity inventory is collected
- **THEN** the response contains one primary activity for that root session
- **AND** its stable opaque activity identifier is unchanged

#### Scenario: A hosting process restarts

- **GIVEN** a logical session was previously associated with one app-server PID
- **AND** the app server restarts and resumes that session under another PID
- **WHEN** the activity inventory is refreshed
- **THEN** the logical session retains its existing activity identifier
- **AND** it is not reported as an ended session followed by an unrelated new session solely because the PID changed

### Requirement: Session activity status distinguishes inference from recent observation

Each logical session activity SHALL expose a bounded activity status and observation timestamps that distinguish directly observed inference from a session that was only seen recently. `inference_active` SHALL require direct evidence of a currently active turn or inference. Recency evidence alone SHALL be reported as `recently_seen` and SHALL NOT be promoted to `inference_active`.

The absence of a previously observed logical session from one collection cycle SHALL NOT be
treated as terminal evidence. The inventory SHALL retain that activity with `unknown`
evidence for a bounded grace period so app-server restart and temporary inspection failure
do not synthesize an ended session. If no direct terminal evidence arrives before the grace
period expires, the activity MAY age out of the live inventory, but it SHALL NOT be emitted
as `ended` solely because it was absent.

#### Scenario: A turn has direct active-inference evidence

- **GIVEN** the collector has a direct, non-terminal lifecycle signal for the current turn
- **WHEN** the logical session activity is returned
- **THEN** its activity status is `inference_active`
- **AND** the response identifies when that status was observed

#### Scenario: A session has only recent activity evidence

- **GIVEN** a logical session was observed within the configured recent-activity window
- **AND** the collector has no direct evidence that a turn is currently inferring
- **WHEN** the logical session activity is returned
- **THEN** its activity status is `recently_seen`
- **AND** the response does not label the session as actively inferring

#### Scenario: A direct terminal turn signal is observed

- **GIVEN** a session was previously reported as `inference_active`
- **WHEN** the collector observes completion or abortion of that turn
- **THEN** the session is no longer reported as `inference_active`
- **AND** the terminal observation is associated with the same stable session activity

#### Scenario: Activity evidence is unavailable

- **GIVEN** the runtime remains discoverable but its session or lifecycle evidence cannot be inspected
- **WHEN** the activity inventory is returned
- **THEN** the affected activity is reported with an unknown or unavailable status
- **AND** the system does not infer active inference from the runtime process being alive

#### Scenario: A previously observed logical session is temporarily missing

- **GIVEN** a logical session was present in the preceding inventory result without terminal evidence
- **WHEN** a later collection cannot resolve that session during the bounded missing-evidence grace period
- **THEN** the inventory retains the same opaque activity with `unknown` activity evidence and no `ended_at`
- **AND** it does not change the lifecycle to `ended`

#### Scenario: Missing evidence exceeds the grace period

- **GIVEN** a logical session remains unresolved through the bounded missing-evidence grace period
- **AND** no direct terminal lifecycle evidence has been observed
- **WHEN** the inventory is collected after the grace period
- **THEN** the system may omit the retained activity from the live inventory
- **AND** it does not synthesize an `ended` lifecycle or terminal timestamp from absence

#### Scenario: Direct session terminal evidence is observed

- **GIVEN** a logical session has an explicit durable terminal lifecycle state and timestamp
- **WHEN** the activity inventory is collected
- **THEN** the activity is reported and retained as `ended` using that terminal timestamp for a bounded recent-ended window
- **AND** ordinary collection absence is not substituted for the explicit terminal evidence

#### Scenario: Explicit completion occurs between inventory polls

- **GIVEN** a logical session was active in one inventory poll
- **AND** durable session completion records `ended` and `ended_at` before the next poll
- **WHEN** the next inventory is collected within the recent-ended window
- **THEN** the completed session is still returned with the same opaque activity identifier and explicit terminal timestamp
- **AND** it is not converted to missing-evidence `unknown`

#### Scenario: Recent-ended retention expires

- **GIVEN** a logical session has explicit durable terminal evidence older than the configured recent-ended window
- **WHEN** the activity inventory is collected
- **THEN** the ended activity is omitted from the inventory and any bounded in-memory retention
- **AND** old ended sessions are not returned indefinitely

### Requirement: Active turn lifecycle transitions are durable and fenced

The system SHALL durably associate each `inference_active` observation with the opaque turn
identity and a monotonically increasing activity generation. Every observed terminal path,
including successful completion, upstream failure, cancellation, request timeout, and
downstream disconnect, SHALL durably clear that same active turn and transition the thread
to a non-active status. A terminal write SHALL match both the turn identity and generation;
a stale terminal signal SHALL NOT clear or overwrite a newer active turn.

#### Scenario: Active inference completes normally

- **GIVEN** a thread has durably entered `inference_active` for one turn and activity generation
- **WHEN** that turn completes successfully
- **THEN** the same durable thread activity records a terminal observation and becomes non-active
- **AND** its active-turn identity is cleared without changing the stable logical activity identifier

#### Scenario: Active inference terminates without a completed response

- **GIVEN** a thread has durably entered `inference_active` for one turn and activity generation
- **WHEN** upstream failure, cancellation, timeout, or downstream disconnect terminates that turn
- **THEN** the same durable active turn is transitioned to a non-active status
- **AND** subsequent inventory reads do not keep reporting that terminated turn as `inference_active`

#### Scenario: Stale completion races with a newer turn

- **GIVEN** a thread has entered a newer `inference_active` generation after an earlier turn
- **WHEN** a delayed terminal write for the earlier turn arrives
- **THEN** the generation and turn-identity fence rejects the stale write
- **AND** the newer turn remains `inference_active` until its own terminal observation is durably recorded

### Requirement: Session activities expose canonical KYC and risk markers

Each logical session activity SHALL expose the canonical session policy's current KYC routing requirement, authoritative session risk-decision state, bounded reason code, and policy update time without independently reclassifying the session for display. Unknown, pending, indeterminate, or failed classification state SHALL remain visibly distinct from an ordinary decision and SHALL NOT be represented as safe for non-KYC routing. Legacy multi-turn decision history SHALL be reduced through the same conservative canonical selector used by routing.

#### Scenario: Session policy requires KYC routing

- **GIVEN** the canonical session policy requires KYC credentials
- **WHEN** the activity inventory is returned
- **THEN** the session activity exposes a KYC-required marker
- **AND** it exposes the authoritative session risk state separately from that routing requirement

#### Scenario: Ordinary session decision permits non-KYC preference

- **GIVEN** the authoritative session decision is ordinary
- **AND** the canonical session policy permits non-KYC preference
- **WHEN** the activity inventory is returned
- **THEN** the session activity exposes a non-KYC-preferred marker
- **AND** the marker reflects the persisted canonical policy rather than a dashboard-local guess

#### Scenario: Classification is not conclusively ordinary

- **GIVEN** classification is pending, indeterminate, unavailable, or failed
- **WHEN** the activity inventory is returned
- **THEN** the session activity exposes that non-ordinary state
- **AND** it does not expose a non-KYC-preferred marker for that state

#### Scenario: Cyber-policy escalation is visible

- **GIVEN** an exact upstream `cyber_policy` error has escalated the authoritative session decision
- **WHEN** the activity inventory is returned
- **THEN** the session activity exposes risk `risky`, reason `upstream_cyber_policy`, and KYC-required state
- **AND** a later ordinary historical row cannot hide the escalation

#### Scenario: Continuity prevents policy migration

- **GIVEN** a session's established routing continuity prevents a requested KYC-class change
- **WHEN** the activity inventory is returned
- **THEN** the session activity exposes the continuity conflict or new-session-required state
- **AND** the displayed marker does not imply that the existing session was silently migrated

### Requirement: Session observability does not expose prompt-derived content

The activity inventory and its diagnostics SHALL NOT expose raw prompts, first user messages, conversation previews, prompt-derived stored titles, authentication material, or unredacted command lines. Display labels SHALL be derived only from an operator-maintained label or bounded non-prompt metadata such as a safe workspace label and an opaque identifier suffix.

#### Scenario: Stored thread title contains the first prompt

- **GIVEN** a Codex thread store provides a title or preview derived from the first user message
- **WHEN** the activity inventory is built
- **THEN** the title, preview, and first user message are not returned
- **AND** the activity receives a safe non-prompt display label

#### Scenario: Session metadata contains a secret

- **GIVEN** inspected runtime metadata contains a credential, token, or unredacted command argument
- **WHEN** the activity inventory or diagnostics are returned
- **THEN** the sensitive value is omitted or redacted
- **AND** the remaining activity remains usable without exposing that value

### Requirement: App-server infrastructure is diagnostic-only

Codex app-server processes SHALL NOT appear as primary logical session activities. The system MAY expose bounded app-server runtime diagnostics separately from the primary activity collection, including inspected and uninspectable runtime counts, but diagnostic collection failures SHALL NOT prevent observable logical sessions or non-app-server process activities from being returned.

#### Scenario: An inspectable app server owns sessions

- **GIVEN** an app-server runtime can be inspected and owns one or more logical sessions
- **WHEN** the activity inventory is returned
- **THEN** its logical sessions appear as primary activities
- **AND** the app-server process itself appears only in diagnostics, if diagnostics are requested or returned

#### Scenario: A runtime belongs to another operating-system user

- **GIVEN** an app-server process is visible but its session metadata is not readable by the codex-lb process
- **WHEN** the activity inventory is collected
- **THEN** collection continues for all other observable activities
- **AND** diagnostics report an uninspectable runtime without exposing inaccessible paths or process contents

#### Scenario: No logical sessions are observable

- **GIVEN** app-server processes exist but no logical session can be safely resolved
- **WHEN** the activity inventory is returned
- **THEN** those app-server processes do not become placeholder primary session rows
- **AND** diagnostics can distinguish the absence of resolved sessions from an empty runtime inventory

### Requirement: Superseded same-turn attempts cannot clear successor activity

When a newer direct request replaces an older request for the same canonical Codex thread and logical turn, the superseded request MUST NOT publish a durable completion that can clear the successor's active inference evidence. The current same-turn owner MUST remain responsible for the eventual durable terminal transition, including when the bounded handoff expires before older iterator cleanup finishes.

#### Scenario: Older cleanup finishes after successor activation

- **GIVEN** a newer same-turn request has replaced an older direct request and published active inference evidence
- **WHEN** the older request finishes delayed cancellation cleanup
- **THEN** the older request does not clear the shared active-turn lifecycle state
- **AND** the successor remains active until its own terminal path is recorded

#### Scenario: Successor eventually completes the shared turn

- **GIVEN** one or more older same-turn requests were superseded
- **WHEN** the current same-turn owner reaches a terminal path
- **THEN** the current owner publishes the durable terminal transition
- **AND** the thread no longer remains falsely active after the successor ends

### Requirement: Activity inventory distinguishes reactive non-KYC routing

The logical-session activity inventory MUST expose a distinct `reactive_non_kyc` KYC-routing marker while a session is pinned to reactive mode and has not been warning-promoted. Once exact warning evidence promotes the session, the effective marker MUST be `required` and the risk marker MUST be `risky`; the inventory MUST NOT continue presenting the session as pre-warning reactive.

#### Scenario: Reactive session is visible before warning

- **WHEN** a reactive canonical session has an ordinary local decision and non-KYC routing class
- **THEN** its Process activity reports `reactive_non_kyc`
- **AND** it remains distinguishable from ordinary `non_kyc_preferred` classifier mode

#### Scenario: Promoted reactive session is visible

- **WHEN** exact `cyber_policy` evidence has promoted a reactive session
- **THEN** its Process activity reports KYC `required` and risk `risky`
- **AND** it does not report `reactive_non_kyc` as the effective route

### Requirement: Retained activity ordering is timezone invariant

The process activity inventory MUST normalize retained activity ordering timestamps to a common UTC comparison representation before sorting. The normalization MUST NOT mutate the timestamps exposed by the activity API.

#### Scenario: Retained activities mix UTC-aware and UTC-naive timestamps

- **GIVEN** retained logical activities contain semantically valid UTC timestamps represented by both UTC-aware and UTC-naive datetimes
- **WHEN** the process activity inventory sorts those activities
- **THEN** the inventory returns successfully
- **AND** the retained activities are ordered chronologically
- **AND** their exposed timestamp values retain their original representations.
