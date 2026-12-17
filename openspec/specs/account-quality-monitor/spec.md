# Account quality monitor Specification

## Purpose

Monitor paid account response quality with guarded automatic state transitions.

## Requirements

### Requirement: Persistent account-specific probe scheduling
When enabled, the monitor SHALL probe non-free OpenAI OAuth accounts in active state every hour and paused state every 30 minutes. Other providers and states MUST be excluded. Due times and expiring claims MUST survive process restart; only one valid claim per account may commit a result. Probes MUST target that account directly without routing, temporary activation, or resets.

#### Scenario: Paused paid account is due
- **WHEN** its persisted due time arrives
- **THEN** one worker claims it and directly tests its credentials while the account remains paused
- **AND** another worker cannot claim the same unexpired lease

### Requirement: Evidence-gated degradation

Candy SHALL report 21 as normal and 29 or a completed malformed final answer as degraded. Store malformed answers as `invalid`. Transport failures and incomplete streams have no verdict. Fingerprints MUST NOT change Candy results. Only a degraded active account with three complete Luna challenges and confidence of at least 0.90 SHALL be automatically paused.

#### Scenario: Deciding whether to fingerprint
- **WHEN** the monitor prepares to pause a degraded active account or reactivate a paused account after its final recovery sample
- **THEN** it runs one three-challenge fingerprint
- **AND** routine checks skip fingerprinting and model names alone never confirm a fingerprint

#### Scenario: Normal account changes to 29
- **WHEN** Candy changes from 21 to 29 and the fingerprint confidently matches Luna
- **THEN** the account is marked degraded and paused atomically with the observation
- **AND** its next regular probe is due in 30 minutes

#### Scenario: Fingerprint is incomplete or conflicting
- **WHEN** Candy is 29 but fingerprint evidence is incomplete, low-confidence, or non-Luna
- **THEN** the UI still labels Candy 29 as degraded, without a fingerprint-error badge, and the account is not automatically paused

#### Scenario: No status switch is pending
- **WHEN** an active account returns 21 or a paused account returns 29
- **THEN** the monitor performs only one Candy request and no fingerprint requests, including first observations
- **AND** the quality badge is normal for 21 and degraded for 29

#### Scenario: Completed response does not follow the answer format
- **WHEN** a completed Candy response has no valid final 21/29 answer
- **THEN** the observation records `invalid` and the account is labeled degraded, not abnormal or unknown
- **AND** recovery progress is cancelled
- **AND** a paused account remains on its 30-minute schedule without a fingerprint
- **AND** an active account is paused only if a switch-confirmation fingerprint confidently matches Luna

### Requirement: Sustained recovery before activation

Candy 21 on a paused account SHALL start 30 minutes of observation. Reactivation requires three further 21 results at least ten minutes apart, the last at least 30 minutes after the first, with a complete Astra fingerprint at confidence ≥0.90. A Candy failure, 29 or invalid answer MUST cancel progress. Active accounts returning 21 keep hourly checks.

#### Scenario: Final confirmation fails
- **WHEN** the final fingerprint fails or does not confirm Astra
- **THEN** the account stays paused and recovery progress resets
- **AND** the normal Candy verdict remains visible

#### Scenario: Recovery succeeds
- **WHEN** t0 starts observation and t+10, t+20, t+30 each return 21 with Astra on the last check
- **THEN** the account becomes active and next runs in one hour
- **AND** all Candy 21 observations show normal, with recovery progress separate from the quality badge

#### Scenario: Restart or failure during recovery
- **WHEN** a worker restarts or any sample times out or returns a different answer
- **THEN** persisted successes are not duplicated and failures reset the observation sequence
- **AND** no account is activated from stale, missed, or incomplete samples

### Requirement: Manual operations and errors fence automation
Manual account pause/reactivate operations SHALL invalidate in-flight monitor claims and recovery samples. Result application MUST recheck account eligibility and claim expiry. Candy errors MUST NOT invent quality verdicts. Detector errors MUST NOT authorize status changes or override a valid Candy verdict. Monitoring MUST support an explicit global disable switch and bounded request timeouts.

#### Scenario: Operator changes status while a probe runs
- **WHEN** an operator pauses an account after its probe started
- **THEN** the older probe cannot reactivate it or restore old recovery progress

### Requirement: Account-level monitoring UI

Accounts SHALL display distinct colored text badges (正常 for 21, 降智 for 29 or malformed answers). The default panel MUST show last observation, Candy result, next check, separate recovery progress and bounded history. Users can switch to quota history. Removing the Additional Quotas card MUST preserve backend quota collection and routing constraints.

#### Scenario: Review malformed results and switch evidence
- **WHEN** a result is invalid or a stored observation has no number and exactly `Candy answer was not an unambiguous 21 or 29`
- **THEN** the panel displays 降智 with a format explanation without an alert, separate stage, extra probe or account mutation
- **AND** only attempted switches show fingerprint evidence and failures never replace current or historical Candy labels or values

#### Scenario: Monitoring is unavailable
- **WHEN** monitoring is disabled, has no result, or the last Candy probe failed
- **THEN** the UI explicitly distinguishes that condition from a normal or degraded account

#### Scenario: Account list cannot be loaded or refreshed
- **WHEN** the Accounts list request fails, including response validation
- **THEN** the page SHALL show a retryable list error instead of a loading placeholder
- **AND** a failed refresh SHALL keep the previously loaded list visible and identify it as stale

### Requirement: Consecutive Candy history spans

History SHALL group chronologically consecutive equal Candy verdicts and display spans newest first with quality, count and first and last observed times. Single samples show one time. Adjacent 29 and invalid answers share one degraded span with format failures identified. Each unknown or failed Candy request MUST break the span. Fingerprint changes or failures MUST NOT split a verdict span.

#### Scenario: Inspect a grouped span
- **WHEN** the operator opens a span
- **THEN** fingerprint evidence and automatic actions retain their original timestamps
- **AND** no span extends to the present or the next check
- **AND** grouping leaves storage, query cache, scheduling and account status unchanged

#### Scenario: Malformed answers continue a degraded span
- **WHEN** chronological Candy results are 29, invalid, 29, invalid
- **THEN** history displays one degraded span with four observations and two format failures
- **AND** no detection-error badge or separate invalid stage is displayed

#### Scenario: Repeated normal checks include an earlier fingerprint
- **WHEN** 01:25 and 02:26 both return 21, with a fingerprint only at 01:25
- **THEN** history displays one normal span from 01:25 to 02:26 with two checks
- **AND** the original fingerprint remains available inside that span

#### Scenario: A changed or failed Candy result interrupts a span
- **WHEN** the chronological answers are 21, 21, 29, unknown, 21
- **THEN** four separate spans are displayed newest-first
- **AND** the final 21 is not merged with the first two observations
