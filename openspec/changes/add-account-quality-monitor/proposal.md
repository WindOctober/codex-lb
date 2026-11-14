## Why

Account-level upstream substitutions can leave a nominally active paid account serving lower-quality responses. Existing local Candy and statistical fingerprint probes are manual and their observations are not visible in account scheduling or the dashboard.

## What Changes

- Add persistent per-account monitoring for paid OpenAI OAuth accounts: active every hour, paused every two hours, with independent direct authenticated probes.
- Use Candy alone for quality labels (21 normal, 29 degraded). Run the offline fingerprint only before an actual automatic status switch: Luna before pausing an active account, Astra after a full 30-minute recovery before reactivating a paused account. Fingerprint failures block switching but do not override Candy labels.
- Persist observations, due times and fenced leases; never interpret network errors or incomplete fingerprints as model identities.
- Display prominent quality badges in the account list and a monitoring/history panel by default, with a quota-timeline toggle. Remove the Additional Quotas presentation only; retain its backend routing data.
- Group consecutive equal Candy observations into newest-first time spans with sample counts. Candy failures/unknowns break spans; fingerprint evidence and automatic actions remain available within each span without changing scheduling or stored history.

## Capabilities

### New Capabilities
- `account-quality-monitor`: Probe scheduling, guarded quality transitions and account-level monitoring UI.

### Modified Capabilities
None. Existing quota collection, routing restrictions, and manual account APIs remain available.

## Impact

Accounts ORM/migration, service summaries, background lifecycle, existing direct upstream client, frontend account components, focused backend/frontend tests. Fingerprint assets are operator-supplied local files; no runtime downloads, third-party credential transmission, CLI processes, or quota resets.
