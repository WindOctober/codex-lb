# API Key Context

## Purpose

API keys define both access scope and the policy used when a new canonical Codex session is first observed. The normative contracts remain in `spec.md`; this document records why risk routing is configured explicitly rather than inferred from group names.

## Decisions

- `classify_once` preserves the default session-scoped classifier behavior.
- `reactive_non_kyc` is an explicit operator choice for keys whose ordinary traffic should avoid classifier cost and use only non-KYC accounts until structured warning evidence appears.
- The mode is copied into a session policy on creation. Editing a key changes new root sessions only; it does not silently rewrite established session policy or account continuity.
- The mode is returned by the API and shown in the dashboard so operators do not have to infer behavior from labels such as “Pro-only”.

## Constraints and Failure Modes

- Usage accounting enters through reservation admission and terminal settlement.
  The unused direct-increment service/repository path was removed so there is no
  alternate caller path bypassing reservation status transitions. Token/filter
  and tier-pricing regressions exercise the real reservation lifecycle; historical
  model pricing remains supported.

- API-key authentication cache entries must be invalidated after a mode edit, otherwise new sessions could temporarily observe the old value.
- Unknown or null mode values are rejected; existing rows and omitted create fields use `classify_once` for compatibility.
- A key's account groups remain an independent eligibility boundary. Selecting reactive mode does not grant access to an account outside those groups.

## Example

An operator sets `Pro-Only (Spread)` to `reactive_non_kyc`. A new root session records that mode and skips the classifier, while a root session created before the edit keeps its previously pinned mode. If the new session later receives exact `cyber_policy` evidence, session routing—not the API-key configuration—is promoted to KYC.
