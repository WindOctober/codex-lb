# GPT-6.2 model support

This is an additive catalog and pricing update, not a model migration. Existing
defaults, earlier model IDs, account-quality probes and routing controls stay
unchanged. A successful upstream snapshot still takes precedence over bootstrap.

## Sources and metadata

On 2026-11-18 the authenticated upstream Codex models endpoint advertised both
IDs with low default reasoning and low/medium/high/xhigh/max/ultra options.
Its Codex contexts are 272000 for Astra and 500000 for Sol, with 872000 maximum
for both and minimum client 0.166.0. This client metadata is distinct from the
API's published 1050000 total context; copying the old Sol entry would be wrong.
The bootstrap uses the existing paid-plan set, while dynamic discovery remains
authoritative for additional/new plan names. Sol advertises Fast and Ultrafast;
Astra advertises Fast in the observed Codex catalog.

Official pricing and API sources:

- https://developers.openai.com/api/docs/models/gpt-6.2-astra
- https://developers.openai.com/api/docs/models/gpt-6.2-sol
- https://developers.openai.com/api/docs/pricing

Ultrafast promotional pricing ends at 2027-03-01 08:00 UTC. The calculator uses
the accounting-time clock; normal request costs are persisted on completion.
No Flex discount is inferred because these models are absent from the official
Flex table. The existing explicit-cache write accounting represents the 30m
rate, not a new implementation of 12h cache-write retention accounting.

## Usage and rollout

For example, select `model: "gpt-6.2-sol"` with `reasoning: {"effort": "low"}`
in a Responses request. Discovery does not grant upstream account entitlement.
Keep API-key model allowlists and quota/KYC/group restrictions enforced.

Validate on a separate backend/database first, then restart backend 2456 only;
never restart Caddy for a catalog update. A local explicit Codex catalog also
needs the new entries, with a pre-update backup and unchanged configured default.
Older clients below the advertised minimum may require a client update.

## Verification (2026-11-18)

245 focused model/request/routing/pricing tests and 60 existing account-quality
regression tests passed, as did Ruff and diff whitespace checks. Backend 3456
used an independent SQLite database with scheduled probes/refresh disabled;
liveness, readiness, dashboard and all three model endpoints passed. Empty-pool
Responses requests correctly returned the existing SSE no-accounts failure.
That backend was stopped before restarting 2456. The primary backend and Caddy
gateway then passed health checks and authenticated model discovery. Caddy's
PID stayed unchanged. Each new model completed one live minimal request and
reported its exact requested model ID (18 input, 5 output tokens each).

The local explicit client catalog grew from 13 to 15 entries, preserving all
previous entries and the `gpt-6-astra` default. Its pre-update copy is
`~/.codex/codex-lb-model-catalog.before-gpt62-20261118.json`. The installed VS Code
client reports 0.169.0-alpha.11.1; the separate CLI reports 0.161.0 and was not
upgraded as part of this backend change.

## Client catalog incident and repair (2026-11-18)

The initial sync checked JSON validity and backend requests but did not exercise
the installed client parser. Both new entries omitted the required
`experimental_supported_tools` array. Codex 0.169.0-alpha.11.1 rejected the
catalog and started with default configuration, switching history filtering
from `codex-lb` to `openai`. This exposed only the single OpenAI IDE conversation;
it did not delete the codex-lb history index.

The model response schema now supplies an empty tools array when absent and
preserves upstream-supplied values. The live explicit catalog was repaired by
adding only that field to the two new entries. Before applying it, an isolated
Codex home using the exact installed app-server passed config/read and model/list
with provider `codex-lb`, default `gpt-6-astra`, and both GPT-6.2 models. A read-only
copy of 131 IDE index rows returned 13 available codex-lb threads through
thread/list with default provider filtering. Older archived/missing rollout
files were not restored, and the source history database was not modified.

51 model registry/endpoint tests passed, including required-field emission and
upstream-value preservation. The isolated backend also passed health, dashboard
and exported-directory checks. Existing plugin processes that started with
fallback configuration need a VS Code window reload after the catalog repair.
