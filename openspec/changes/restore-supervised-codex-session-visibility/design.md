## Context

The activity inventory combines durable canonical sessions with rollout metadata discovered through
open process file descriptors. Runtime discovery currently considers only `codex app-server`
processes. A detached goal supervisor instead owns a `codex exec` child, and each supervisor cycle
creates a fresh canonical root session. The supervisor process is Python and is not classified as a
Codex root, so its stable `--label` is unavailable to both the process activity and logical session.

## Goals / Non-Goals

**Goals:**

- Inspect rollout files held by live `codex exec` processes using the same bounded reader used for
  app servers.
- Recognize the known goal-supervisor entry point and use a strictly bounded safe `--label` as
  operator metadata.
- Keep the supervisor as the stable process-tree root across lead cycles.
- Enrich the current canonical session with its workspace and supervisor label.

**Non-Goals:**

- Reinsert stale historical sessions by modifying `last_seen_at`.
- Combine all historical supervisor cycles into one canonical routing session.
- Read prompts, prompt-derived titles, supervisor prompt files, or arbitrary command arguments.
- Change Caddy or durable routing behavior.

## Decisions

### Treat the known supervisor entry point as a Codex process root

The process classifier recognizes only the `codex-goal-supervisor/scripts/supervise_codex.py`
entry point. Its process tree therefore remains stable while individual `codex exec` children rotate
between cycles. The collector extracts only `--label` and `--cwd`; all other supervisor arguments
remain unexposed.

### Apply a strict safe-label contract

An operator label is accepted only when it is 1-128 characters and consists of ASCII letters,
digits, dot, underscore, or hyphen. Invalid labels fall back to the generic supervisor role. This
keeps labels useful without admitting prompt content, paths, control characters, or credentials.

### Reuse bounded rollout discovery for exec runtimes

The existing file-descriptor rollout reader is generalized from app-server-only discovery to any
explicit runtime host. App-server diagnostics retain their existing meaning. Exec-discovered thread
snapshots carry the safe supervisor label and `exec` source, allowing canonical merge logic to
derive the visible label without adding persistence fields.

### Keep session and process identities separate

The logical canonical session retains its existing opaque activity ID and routing state. The
supervisor process activity retains its PID/start-time-derived opaque process ID. They may both be
shown because they expose different lifecycle boundaries, but both carry the same recognizable
operator label instead of anonymous/generic names.

## Risks / Trade-offs

- **[Risk] Duplicate rollout descriptors appear in wrapper and native exec processes.** Runtime
  snapshots are deduplicated by thread ID and newest observation before canonical merge.
- **[Risk] A similarly named unrelated Python script is misclassified.** Recognition requires the
  known skill path suffix, not only the script basename.
- **[Risk] A live supervisor has no current rollout yet.** Its process activity remains visible with
  the safe operator label while the logical session appears once canonical/runtime evidence exists.

## Migration Plan

1. Run focused process-service unit tests and lint/type checks.
2. Validate the activity API against an isolated backend on a non-primary port.
3. Restart only backend port 2456 and verify health on ports 2455 and 2456 plus the live supervisor
   label in `/api/processes/activities`.

Rollback is a code revert; no persistence or gateway migration is required.

## Open Questions

None.
