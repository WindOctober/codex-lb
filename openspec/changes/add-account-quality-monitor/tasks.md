## 1. Durable monitoring
- [x] 1.1 Add persisted state, migration, fenced claims and manual-operation invalidation.
- [x] 1.2 Implement Candy/fingerprint adapter and evidence-gated state transitions.
- [x] 1.3 Wire bounded scheduler, configuration, account summaries and bounded history through the existing list endpoint.

## 2. Account presentation
- [x] 2.1 Add typed quality data, prominent list badges and default monitoring/history panel.
- [x] 2.2 Add quota-history switch and remove Additional Quotas presentation only.

## 3. Verification
- [x] 3.1 Cover scheduling, recovery, failures, restart/concurrent claims and manual-operation races.
- [x] 3.2 Run frontend/backend checks and isolated backend/migration preflight.
- [x] 3.3 Sync stable requirements/context and document activation status without archiving.

## 4. Candy-only quality labels
- [x] 4.1 Limit fingerprint probes to pending status switches; separate Candy verdicts from fingerprint failures.
- [x] 4.2 Display 正常 / 降智 from Candy alone, with recovery progress separate and no fingerprint-error badge.
- [x] 4.3 Update focused regressions and specs, validate on an isolated backend, then deploy backend-only.

## 5. Grouped monitoring history
- [x] 5.1 Group consecutive equal Candy results into observed time spans, retaining fingerprint/action details and error boundaries.
- [x] 5.2 Verify ordering, boundaries, evidence, and mobile presentation; sync specs and publish frontend-only assets.
