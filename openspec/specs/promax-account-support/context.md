# Pro Max account support

## Scope and source

The affected account's stored OAuth claims and the live usage endpoint returned `promax`.
Storage already retained that value; exact `pro` checks caused a misleading Free badge and general
group membership. This capability addresses classification, not subscription management.

## Decisions

`account_plan_family` maps the recognized subtype to Pro for built-in grouping and static capacity
estimates. Canonical identity remains `promax` in storage, summaries, usage synchronization, and
model catalog keys. Unknown plan names are not automatically assigned to Pro.

## Limits

The live payload did not provide an explicit 50x multiplier. Static capacity calculations use the
existing Pro estimate as a conservative fallback rather than inventing a larger allowance. Actual
usage percentages and model permissions remain upstream-controlled. No tokens or DB rows need to
be rewritten, and KYC remains an independent setting.

## Example and operations

An account with plan `promax` and KYC disabled has built-in group `pro`; with KYC enabled it has
both `pro` and `kyc`. A Pro-only group filter can select it subject to the unchanged model and
availability checks. The frontend labels it Pro Max with a gold/crown treatment. Deploy through
an isolated backend preflight before restarting the main backend; do not change Caddy.

## Bootstrap model eligibility follow-up

Correct grouping alone was insufficient: exact model-plan filtering still rejected `promax`
because the shared bootstrap supported-plan set omitted it. The explicit bootstrap catalog now
includes `promax` alongside Pro. Dynamic snapshots remain authoritative and exact: a Pro-only
dynamic model entry does not implicitly grant Pro Max access.

For example, an active Pro Max account with quota can pass the Pro group and `gpt-6.1-sol`
model filters and participate in least-loaded routing. Exhausted quota, KYC requirements,
incompatible groups, status, and session affinity still apply. Eligibility does not guarantee
immediate selection or upstream acceptance. No forced request is needed to verify local filtering.

The 2026-11-06 eligibility rollout verified local filtering with a synthetic account, but the
affected real account still had no completed request records at that check. No model request was
sent solely for verification; real upstream success was unobserved, not established by the preflight.
