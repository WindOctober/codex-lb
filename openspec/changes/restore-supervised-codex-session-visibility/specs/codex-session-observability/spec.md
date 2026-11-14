## ADDED Requirements

### Requirement: Supervised exec sessions remain safely identifiable

The activity inventory SHALL inspect bounded rollout metadata from live `codex exec` runtimes in
addition to app-server runtimes. When a `codex exec` runtime is owned by a recognized Codex goal
supervisor, the inventory SHALL expose the supervisor's safe operator-maintained label on the
supervisor process activity and its current logical session. The inventory SHALL NOT derive that
label from prompt text, prompt files, conversation titles, or unrestricted command arguments.

#### Scenario: A goal supervisor owns a live exec session

- **GIVEN** a recognized Codex goal supervisor has a safe `--label`
- **AND** its live `codex exec` descendant holds rollout metadata for a canonical root session
- **WHEN** the process activity inventory is collected
- **THEN** the supervisor is returned as the stable process-tree root under that label
- **AND** the current canonical session is enriched with the same label and its safe workspace
- **AND** the raw Codex root UUID is not exposed.

#### Scenario: A supervisor rotates to another lead cycle

- **GIVEN** a live goal supervisor ends one `codex exec` child and starts another
- **WHEN** the inventory is collected after the new child starts
- **THEN** the supervisor process activity retains its existing opaque identity and label
- **AND** the new canonical session is discoverable through its own opaque activity identity.

#### Scenario: The durable session recent window does not include an older cycle

- **GIVEN** an older canonical cycle has aged out of the durable recent-activity query
- **AND** the recognized goal supervisor remains alive
- **WHEN** the inventory is collected
- **THEN** the supervisor process activity remains visible under its operator label
- **AND** the system does not mutate durable activity timestamps to resurrect the older cycle.

#### Scenario: A supervisor label is unsafe

- **GIVEN** a recognized supervisor has a missing, overlong, or nonconforming `--label`
- **WHEN** the inventory is collected
- **THEN** the activity uses a generic supervisor label
- **AND** the unsafe value is not exposed in activity output.
