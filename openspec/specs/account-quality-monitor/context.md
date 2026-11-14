# Account quality monitoring

## Scope and evidence

This monitors paid OpenAI OAuth accounts, not generic API providers or free accounts.
The badges describe only the Candy heuristic (21 正常, 29 降智); they are not proof
of an upstream deployment identity. Candy HTTP errors and incomplete streams have
no verdict. Fingerprint errors block automatic status changes without overriding
a valid Candy verdict. The internal `smart` label remains for storage compatibility.

The implementation uses the existing local Candy question and the offline
`codex-cli-fingerprint` implementation from the operator's `candy-eval-run/fp`
environment. Candy requests use `gpt-6-astra` with high effort; three fingerprint
challenges use the same requested model with low effort. The reference library
also identifies `gpt-6.1-sol` with Astra. Automatic transitions require all three
valid fingerprint samples and at least 90% detector confidence.

## Configuration and deployment

Monitoring is opt-in with `CODEX_LB_ACCOUNT_QUALITY_MONITOR_ENABLED=true` and
`CODEX_LB_ACCOUNT_QUALITY_FINGERPRINT_DIR` set to a trusted local directory
containing `codex_fingerprint.py` and `data/bundle.json`,
`data/shared_detector.bin`, `data/templates.json`. The configured script is
executable operator-supplied Python and must not be writable by untrusted users.
All files must be available locally; the adapter never invokes the script's CLI
or download function. Other deployments must provision their own trusted assets.
Change these environment settings and restart the backend to enable or disable.

Probes consume the account's normal upstream quota. They use exact account
credentials through the existing direct HTTP client and configured egress, not
the load balancer; a paused account need not be activated to test it. No temporary
API keys, subprocesses, prompt tools, or quota reset credits are involved.

## Scheduling and recovery

Regular checks run one hour after active-account results and two hours after
paused-account results. Fingerprints run only before switching status: active 29
before pause, or the final paused recovery sample before activation. Initial
active 21 and paused 29 use just one Candy request. A first 21 on a paused account
starts observation, then three additional successful checks are scheduled ten
minutes apart. A late check is only one sample, never backfilled missed checks.
Paused paid accounts are included regardless of their original pause reason.

For example: 12:00 Candy 29 plus Luna pauses an active account. 14:00 Candy 21
starts recovery; 14:10, 14:20, and 14:30 must remain 21, with Astra confirmed on
the last check. Then the account returns to active and checks again at 15:30.
A Candy failure or failed final fingerprint cancels progress and does not activate
the account. For example, a final 21 with an unavailable fingerprint still shows
正常, remains paused, and returns to the two-hour cadence. An already-active account
returning 21 stays on its hourly cadence without a fingerprint or recovery phase.

## Concurrency and failure handling

Each account has persisted due time, bounded state/history, and a unique expiring
claim. Claims last eleven minutes; the whole probe is bounded to nine minutes
and each upstream request to four minutes. Each backend processes at most two
accounts concurrently. Fingerprint challenges for one account run together and
are cancelled together. No probe holds a database transaction while generating.
Process failure leaves the claim to expire; stale completions are fenced out.

Manual status changes invalidate any existing claim and recovery progress,
including a repeated pause of an already-paused account. They do not permanently
opt an account out of monitoring. Applying an automatic result also rechecks
eligibility, account status, and the claim inside the same transaction as the
status update. Other workers cannot apply the same result twice.

## Presentation and retained functionality

The Accounts response includes quality summaries and the most recent twelve
observations through its existing polling query; storage retains forty-eight.
The default detail view displays monitoring, with an explicit quota-history
switch. Colored text badges distinguish normal and degraded using Candy alone;
recovery progress is separate. Only Candy failures display detection errors;
fingerprint failures never hide Candy results, including historical entries saved
under the earlier policy. Routine Candy-only checks omit the fingerprint card.
Disabled/pending monitoring remains explicit. The Additional Quotas
card is removed only from this view; additional quota collection and routing
eligibility checks remain unchanged.

History groups consecutive equal Candy answers into sampled time spans, newest
first. For example, 01:25:51 and 02:26:35 both returning 21 become one 正常 span
with two checks, even if only the earlier check included a fingerprint. Fingerprint
and automatic pause/recovery events remain in expandable timestamped details.
Candy failures/unknowns break runs and remain standalone; a later 21 is not merged
across a 29 or failed check. Fingerprint failures with a valid Candy answer do not
break a span. Bounds cover only the received observations, not the present time,
the next scheduled check, or proof of continuous health between samples. This is
presentation-only: raw history, retention, cadence, and switching rules are unchanged.

The grouped-history revision passed 77 Accounts tests, TypeScript, scoped ESLint,
strict change validation, an isolated backend health/dashboard preflight, and the
production frontend build. Browser checks with intercepted history verified the
01:25:51–02:26:35 two-sample span, desktop/mobile wrapping, and expandable evidence.
Only frontend assets were published; no extra probes, real mutations, or service
restarts were performed for this presentation change.

## Verification and local activation

Validated with 105 combined backend tests (three PostgreSQL-only cases skipped
in the SQLite run), 22 tests on a separate temporary PostgreSQL database with
successful upgrade/policy/drift checks, and 72 Accounts frontend tests. A real
isolated backend and mock upstream verified exact-account HTTP probes and atomic
auto-pause. Browser checks covered desktop/mobile layout, default monitoring,
recovery progress, and quota-history switching. The temporary PostgreSQL database
was removed after verification.

The local instance was enabled on 2026-11-14 using the existing detector at
`/home/kejingyu/candy-eval-run/fp`. Only backend 2456 was restarted; Caddy 2455
remained running, and both liveness and readiness passed on both ports. Seven
eligible accounts entered scheduling. The first real observation returned Candy
29 with only two valid fingerprint samples; under the original policy it recorded
an error and retained the paused status. The revised policy displays this stored
result as 降智 from Candy and will not fingerprint routine paused 29 checks. This is not
an assertion that the entire first monitoring cycle or a real thirty-minute
recovery observation has completed.

The Candy-only label / switch-only fingerprint revision was verified with 66
backend tests and 75 Accounts frontend tests, plus type/lint checks and a production
frontend build. Seven isolated backend/mock-upstream scenarios checked exact
request counts, automatic pause/recovery, and incomplete/failed fingerprints.
Backend 2456 was restarted on 2026-11-14; Caddy retained its original process and
both ports passed health checks. No extra live-account probes or resets were
triggered for this revision.
