# Account quality monitoring

## Scope and evidence

This monitors paid OpenAI OAuth accounts, not generic API providers or free accounts.
The badges describe only the Candy heuristic (21 正常; 29 or completed malformed answers 降智); they are not proof
of an upstream deployment identity. Candy HTTP errors and incomplete streams have
no verdict. Fingerprint errors block automatic status changes without overriding
a valid Candy verdict. The internal `smart` label remains for storage compatibility.

The implementation uses the existing local Candy question and the offline
`codex-cli-fingerprint` implementation from the operator's `candy-eval-run/fp`
environment. Candy requests use `gpt-6-astra` with high effort; three fingerprint
challenges use the same requested model with low effort. The reference library
also identifies other model families; these are not interchangeable with Astra.
Automatic transitions require all three valid fingerprint samples, at least 90%
detector confidence, and the exact `gpt-6-astra` / `gpt-5.6-luna` confirmation.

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

Regular checks run one hour after active-account results and 30 minutes after
paused-account results. Fingerprints run only before switching status: active degraded
before pause, or the final paused recovery sample before activation. Initial
active 21 and paused degraded results use just one Candy request. A first 21 on a paused account
starts observation, then three additional successful checks are scheduled ten
minutes apart. A late check is only one sample, never backfilled missed checks.
Paused paid accounts are included regardless of their original pause reason.

For example: 12:00 Candy 29 plus Luna pauses an active account. 12:30 Candy 21
starts recovery; 12:40, 12:50, and 13:00 must remain 21, with Astra confirmed on
the last check. Then the account returns to active and checks again at 14:00.
A Candy failure or failed final fingerprint cancels progress and does not activate
the account. For example, a final 21 with an unavailable fingerprint still shows
正常, remains paused, and returns to the 30-minute cadence. An already-active account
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
recovery progress is separate. Only failed Candy requests display detection errors;
fingerprint failures never hide Candy results, including historical entries saved
under the earlier policy. Routine Candy-only checks omit the fingerprint card.
Disabled/pending monitoring remains explicit. The Additional Quotas
card is removed only from this view; additional quota collection and routing
eligibility checks remain unchanged.

History groups consecutive equal Candy verdicts into sampled time spans, newest
first. For example, 01:25:51 and 02:26:35 both returning 21 become one 正常 span
with two checks, even if only the earlier check included a fingerprint. Fingerprint
and automatic pause/recovery events remain in expandable timestamped details.
Candy request failures/unknowns break runs and remain standalone; a later 21 is not merged
across a 29 or failed check. Fingerprint failures with a valid Candy answer do not
break a span. Bounds cover only the received observations, not the present time,
the next scheduled check, or proof of continuous health between samples. This is
presentation-only: raw history, retention, cadence, and switching rules are unchanged.

### Completed malformed answers

A successfully completed response that fails the final-line 21/29 format is
degraded, not a monitoring exception. The observation stores `candyAnswer: invalid`
so it does not pretend the model answered 29. HTTP errors, timeouts and incomplete
streams still have no verdict; catching those as degradation would conflate transport
health with response quality. An active degraded account still needs Luna confirmation
before automatic pause, while a paused one returns to its normal 30-minute schedule.

For example, adjacent results 29, `29。`, 29 share one degraded history span with
three samples and a one-format-failure note. A response ending `21。` is likewise
degraded because it violates the required format, not a successful recovery sample.
The summary and account-list badge show 降智; no separate abnormal stage is introduced.

Older stored observations with no numeric answer and the exact message
`Candy answer was not an unambiguous 21 or 29` are normalized at the model boundary.
This changes read presentation only: it does not rewrite history, change due times,
retroactively pause accounts, or issue any new probes. Other errors are not reclassified.

This revision passed 77 backend tests (including twelve isolated backend/mock-upstream
scenarios and historical read-only normalization), 80 Accounts frontend tests, Python
and TypeScript checks, scoped lint, strict change validation, and a temporary-output
frontend build. Mocked browser checks at desktop and 390px widths confirmed one
degraded span without error badges or horizontal overflow. Primary services and
served assets were not changed in this verification; deploying requires coordinated
backend/frontend rollout because the Candy result contract now includes `invalid`.

The grouped-history revision passed 77 Accounts tests, TypeScript, scoped ESLint,
strict change validation, an isolated backend health/dashboard preflight, and the
production frontend build. Browser checks with intercepted history verified the
01:25:51–02:26:35 two-sample span, desktop/mobile wrapping, and expandable evidence.
Only frontend assets were published; no extra probes, real mutations, or service
restarts were performed for this presentation change.

## Probe failures

OAuth refresh and the subsequent probe use the account's upstream route. A failed
refresh or an incomplete stream produces a sanitized stage and error code. Neither
the original upstream body nor credentials belong in diagnostic history.
