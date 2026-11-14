# Account quality monitor Specification

## Purpose

Monitor paid account response quality with guarded automatic state transitions.

## Requirements

### Requirement: Persistent account-specific probe scheduling
When enabled, the monitor SHALL probe non-free OpenAI OAuth accounts in active state every hour and paused state every two hours. Other providers and states MUST be excluded. Due times and expiring claims MUST survive process restart; only one valid claim per account may commit a result. Probes MUST target that account directly without routing, temporary activation, or resets.

#### Scenario: Paused paid account is due
- **WHEN** its persisted due time arrives
- **THEN** one worker claims it and directly tests its credentials while the account remains paused
- **AND** another worker cannot claim the same unexpired lease

### Requirement: Evidence-gated degradation
Candy SHALL distinguish 21 (normal), 29 (degraded), and unknown/error independently of fingerprint results. Routine checks MUST NOT fingerprint. The monitor SHALL run one three-challenge fingerprint only when preparing to pause an active account with Candy 29 or reactivate a paused account after the final recovery sample. Only a complete Luna fingerprint with confidence at least 0.90 alongside Candy 29 SHALL automatically pause an active account. Returned model names alone MUST NOT serve as fingerprints.

#### Scenario: Normal account changes to 29
- **WHEN** Candy changes from 21 to 29 and the fingerprint confidently matches Luna
- **THEN** the account is marked degraded and paused atomically with the observation
- **AND** its next regular probe is due in two hours

#### Scenario: Fingerprint is incomplete or conflicting
- **WHEN** Candy is 29 but fingerprint evidence is incomplete, low-confidence, or non-Luna
- **THEN** the UI still labels Candy 29 as degraded, without a fingerprint-error badge, and the account is not automatically paused

#### Scenario: No status switch is pending
- **WHEN** an active account returns 21 or a paused account returns 29
- **THEN** the monitor performs only one Candy request and no fingerprint requests, including first observations
- **AND** the quality badge is normal for 21 and degraded for 29

### Requirement: Sustained recovery before activation
Candy 21 on a paused account SHALL begin a 30-minute observation period. Three subsequent 21 observations SHALL occur at least ten minutes apart, with the final sample no earlier than thirty minutes after observation began and accompanied by a complete Astra fingerprint of confidence at least 0.90. Only then SHALL a paused account become active. A Candy failure or 29 MUST cancel progress. A failed or unconfirmed final fingerprint MUST keep the account paused and reset recovery progress, but MUST NOT override the normal Candy verdict. An already-active account returning 21 MUST stay on its hourly schedule without recovery probing.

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
Accounts SHALL show prominent text-and-color quality badges (正常 for Candy 21, 降智 for Candy 29) and a default monitoring panel containing last observation, Candy answer, next check, separate recovery progress, and bounded history. Fingerprint evidence SHALL be displayed only when attempted for a switch; fingerprint failures MUST NOT replace Candy values or labels with error indicators, including stored historical observations. Users SHALL be able to switch to quota history. The Additional Quotas card SHALL be removed from this view without deleting backend quota collection or selection constraints.

#### Scenario: Monitoring is unavailable
- **WHEN** monitoring is disabled, has no result, or the last Candy probe failed
- **THEN** the UI explicitly distinguishes that condition from a normal or degraded account

### Requirement: Consecutive Candy history spans
The monitoring history SHALL sort observations chronologically and group only consecutive equal valid Candy answers into newest-first spans showing the first and last observed timestamps, quality label, and sample count. Single-sample spans SHALL show one timestamp. Unknown or failed Candy observations MUST each form a separate boundary, even between equal answers. Fingerprint differences or failures accompanying a valid Candy answer MUST NOT split a span. Fingerprint evidence and automatic actions MUST remain inspectable with their original timestamps within the span. Grouping MUST NOT modify stored history, query-cache data, probe scheduling, or account status, and MUST NOT extend a span to the present or next scheduled check.

#### Scenario: Repeated normal checks include an earlier fingerprint
- **WHEN** 01:25 and 02:26 both return 21, with a fingerprint only at 01:25
- **THEN** history displays one normal span from 01:25 to 02:26 with two checks
- **AND** the original fingerprint remains available inside that span

#### Scenario: A changed or failed Candy result interrupts a span
- **WHEN** the chronological answers are 21, 21, 29, unknown, 21
- **THEN** four separate spans are displayed newest-first
- **AND** the final 21 is not merged with the first two observations
