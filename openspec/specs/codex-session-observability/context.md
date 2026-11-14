# Codex Session Observability Context

## Purpose and Scope

The activity inventory presents canonical logical Codex sessions and threads rather than host
processes. It combines durable policy and lifecycle evidence with bounded runtime observations
without exposing prompt content. See `spec.md` for the normative contract.

## Lifecycle Decisions

- Activity generations fence ordinary stale completions from newer turns.
- Repeated request bodies can still represent one logical turn. For direct streaming, a
  process-local latest-owner lease decides which same-turn request may publish the shared durable
  completion.
- A superseded older request remains visible in request accounting but cannot clear the successor's
  active lifecycle evidence.
- Process disappearance is not terminal evidence; explicit durable completion remains required.

## Failure Modes and Operations

If an obsolete upstream iterator ignores cancellation past the bounded handoff, its cleanup may
finish after the successor is active. The lease fence prevents that cleanup from ending the shared
turn. Operators should correlate `request_superseded` request-log rows with the same session/thread
activity when diagnosing rapid Codex continuation behavior.

## Risk-routing presentation

The inventory reports policy state rather than deriving it from an account email, key name, or
workspace label. A pre-warning reactive session uses the distinct `reactive_non_kyc` marker so an
operator can distinguish “non-KYC until warning” from the classifier-backed non-KYC preference.
After exact warning promotion, the same activity reports `required` and `risky`; consumers must not
retain the earlier reactive badge.

For example, a Process card initially labeled `Non-KYC until warning` changes to `KYC required` and
`Risk risky` after durable `cyber_policy` evidence, even if the client has not yet retried on a KYC
account.

## Retained activity timestamp ordering

Live observations, database snapshots, and retained activities may mix UTC-aware and UTC-naive
datetimes. Normalize only the comparison key (`ended_at` or `last_seen_at`) with `to_utc_naive`;
do not rewrite API values or stored rows. UTC-naive values retain the repository's UTC convention.
For example, two retained terminal activities with different timezone representations should
remain chronologically ordered rather than failing the whole inventory request with a type error.
Malformed non-datetime values are not silently hidden by this normalization.
