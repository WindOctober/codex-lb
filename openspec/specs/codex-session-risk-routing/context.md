# Codex Session Risk Routing Context

## Purpose

Codex risk routing uses one durable policy decision for a tenant-scoped root session. The
decision is made before the session's first normal upstream route and then reused across
later turns, child threads, reconnects, backend restarts, and context compaction. This keeps
classification cost bounded while preserving a stable asymmetric KYC policy for upstream
state that may be account-specific.

## Decisions

- Classification is session-scoped, even though the compatibility persistence table retains
  initiating turn and content-fingerprint metadata for audit.
- Multiple ordered `role=user` items in one normalized request are one classifier envelope
  when every item is non-empty and text-only. The renderer includes all items and does not
  trust or remove textual environment/AGENTS wrappers that a user could spoof.
- A Codex `turn_id` identifies an evolving logical turn. Later tool results, replay, or
  compaction may legitimately change the normalized body under the same identifier, so the
  initiating fingerprint is not a replay or authorization gate.
- Existing legacy decision rows are reduced conservatively: an `upstream_cyber_policy`
  escalation wins, followed by completed `risky`, `indeterminate`, and `ordinary` decisions.
- Only an exact structured upstream error code of `cyber_policy` changes an existing session
  decision. Free-form error text is not used as a security signal.
- The routing class records the session risk policy rather than the selected account's exact KYC
  flag. `kyc` is a hard KYC-only requirement; `non_kyc` denotes an ordinary session that prefers
  non-KYC but may use KYC capacity. Normal routing never downgrades `kyc`. A narrowly scoped
  administrative repair may restore a known false-indeterminate session to the ordinary policy
  after invalidating its account-bound continuity. A later risky escalation still requires a new
  Codex session instead of reusing ordinary continuity through either account class.

## Constraints and Failure Modes

- The first classification is singleflight under a durable session lock, lease, and fencing
  generation so concurrent turns cannot create competing authoritative decisions.
- Classifier timeout, unsupported initial content, malformed output, explicit bypass, and
  unavailable classifier capacity fail closed as `indeterminate`.
- If any item in a multi-item user envelope is non-text, malformed, or makes the complete
  envelope exceed the classifier limit, the renderer rejects the whole envelope rather than
  classifying a partial text subset.
- A structured cyber-policy escalation advances the fence and is idempotent, preventing a
  stale classifier completion from restoring a less restrictive verdict.
- If escalation persistence fails, the upstream error is still delivered and the failure is
  logged; the service never interprets persistence failure as an ordinary verdict.
- Prompt bodies, tool output, repository content, classifier reasoning, and raw classifier
  output are not retained in the policy store.

## Administrative repair of historical false-indeterminate sessions

The internal repair endpoint exists only for sessions created before complete text-only multi-item
classification was supported. It requires dashboard authentication, the canonical Process activity
ID, the raw root UUID, and the literal confirmation `invalidate_upstream_continuity`. The raw UUID
must reproduce the selected tenant-scoped policy key and is never written to the audit log.

The bridge admission gate remains held while the repository rejects active work and rewrites only
`indeterminate/classifier_input_unsupported` rows. Risky, exact `cyber_policy`, pending, and other
indeterminate states cannot be repaired. The policy then enters an ordinary `non_kyc` state with no
account; the next normal request prefers an eligible non-KYC account but may bind an eligible KYC
fallback when the preferred pool is unavailable.
Resident bridge ownership, previous-response indexes, and canonical/known legacy sticky mappings
are retired before the operation returns. Because upstream response chains cannot move between
accounts, the client may reconnect once and replay its current context.

The repair refreshes the policy's activity observation timestamp without changing the idempotent
routing version on a repeated repair. This keeps the canonical Process card visible long enough to
show `ordinary` and non-KYC immediately, even when the last model request predates the inventory
retention window.

## Reactive non-KYC mode

`reactive_non_kyc` avoids a model-classifier request for each newly established root session. It
still creates one durable local `ordinary` decision so concurrency, restart, compaction, and audit
paths use the same session state machine as classifier-backed sessions. Before warning evidence,
account selection is deliberately non-KYC-only: depleted or unhealthy non-KYC capacity is surfaced
as unavailable instead of silently falling back to KYC.

Only an exact normalized terminal code of `cyber_policy` activates the fallback boundary. The
repository atomically changes the session to `risky/kyc`, clears its established account, and fences
duplicates. The failed warning remains visible to the client; a later retry may discard incompatible
resident, sticky, legacy, or WebSocket continuity and establish a KYC account. Similar prose or
ordinary capacity failure never triggers promotion.

## Classifier bypass when the non-KYC class is absent

For a new `classify_once` session, a model classification has no routing benefit when the
caller's stable account scope cannot contain a non-KYC route. The proxy therefore performs a
read-only structural inventory check before opening the classifier stream. The check includes
API-key assignments and groups, requested-model support, prompt-cache wire capability, and
administrative status. It deliberately treats active, rate-limited, and quota-exhausted accounts
as evidence that the class still exists, while paused and deactivated accounts do not count.

If no structural non-KYC candidate exists, the proxy records a local `indeterminate` decision with
reason `no_structural_non_kyc_account` and requires KYC. It does not mark the content risky, because
no content assessment occurred, and it does not mark the session ordinary, because that could let
a never-classified session move to non-KYC after inventory changes. The decision is durable and
singleflight like other session decisions. A failure to read inventory retains the existing model
classifier path rather than silently changing policy.

For example, an API key assigned only KYC accounts skips the classifier and routes its new session
through KYC. If a non-KYC account is added later, that existing session stays KYC-only; a new root
session evaluates the updated scope. Conversely, a non-KYC account at its weekly quota still
causes the normal one-time classifier to run because the account class may recover during the
session lifetime.

## Example

Repository callers observe canonical sessions through `observe_session` and read
risk state through `get_session_risk_decision`. The older create-name forwarder
and exact-turn lookup shortcuts were unused outside tests and are removed; tests
now exercise the same session-level decision selection as production. Persisted
legacy turn rows and their conservative session-level reconciliation remain intact.

Explicit root-session completion is retained: it records durable terminal evidence
and fences stale completion against resumed activity, as required by the activity
inventory contract. It is not interchangeable with completing one child turn.

A new root session begins with an environment-context user item followed by an ordinary
coding-question user item. Both are serialized into one ordered classifier envelope. One KYC
classifier call records `ordinary`, and the normal request establishes the `non_kyc` policy. It
uses non-KYC when available and may use a KYC fallback without changing that policy. Subsequent
tool calls and a compacted replay reuse the same decision even if the request body and `turn_id`
envelope evolve. If a later upstream terminal event carries exact code `cyber_policy`, the session is
durably changed to `risky` with reason `upstream_cyber_policy`. The triggering error remains
unchanged, and the next request receives the explicit new-session-required response because
ordinary continuity cannot be reused after the security boundary changes.

For a session pinned to `reactive_non_kyc`, the same exact event instead performs the explicitly
configured one-way transition: the triggering request still receives the warning, and its next
retry establishes KYC continuity without rerunning a classifier or reusing the former non-KYC
account.

## Temporary KYC routing suspension

`CODEX_LB_CODEX_SESSION_KYC_ROUTING_ENABLED=false` suspends classifier traffic, KYC-only account
selection, and reactive KYC promotion without disabling the canonical session router. Keep
`CODEX_LB_CODEX_SESSION_RISK_ROUTING_ENABLED=true`: canonical identity is also the lookup key for
sticky accounts, HTTP bridge owners, direct WebSocket owners, and previous-response continuity.
Disabling the broader session router can move an account-bound continuation to different
credentials and cause an upstream invalid-request response.

The suspension is deliberately non-destructive. Historical `kyc` policies and risky decisions
remain stored, but runtime compatibility treats their existing owner under the effective non-KYC
policy. New sessions receive a local ordinary decision and no model classifier call. Operators
should clear all account `kyc_enabled` flags and turn off legacy KYC enforcement during rollout;
an accidentally retained KYC-tagged account is excluded while the suspension is active.

For example, a historical KYC session owned by account A can continue after account A is marked
non-KYC because its canonical policy and continuity keys still resolve account A. To restore KYC,
first restore the intended account flags, then enable the KYC routing switch and restart only the
backend. Monitor both health endpoints, classifier request logs, `upstream_error` rate, and KYC
inventory during either transition. Caddy does not need to be restarted.
