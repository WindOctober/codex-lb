## Why

Long-running Codex goal supervisors are currently invisible under their operator label in the
Processes activity inventory. The collector inspects rollout files only for app-server processes,
so a live `codex exec` session is returned as an anonymous canonical session plus a generic process
tree. Once an earlier cycle leaves the ten-minute durable activity window, the recognizable session
appears to disappear even though the supervisor and its current lead remain alive.

## What Changes

- Discover safe runtime session metadata from live `codex exec` processes as well as app servers.
- Recognize Codex goal-supervisor processes as stable process roots and expose their bounded
  operator-maintained `--label`.
- Propagate that safe supervisor label to the current logical session while preserving opaque
  activity identity and prompt-content protections.
- Keep a live supervisor visible independently of the durable session recent-activity cutoff.
- Preserve read/dismissed state for the same ended logical activity across repeated inventory polls; reset it when that activity resumes.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `codex-session-observability`: Require supervised `codex exec` sessions to retain safe runtime
  identity and remain discoverable while their supervisor is live.

## Impact

- Affects process/runtime discovery and Processes dashboard labels only.
- Does not change routing, persisted session identity, activity cutoff semantics, Caddy, or database
  schema.
