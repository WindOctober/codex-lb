# Dynamic Account Model Discovery Context

## Purpose

Replaces manual static model registration with live per-account upstream `/codex/models` discovery so new OpenAI model releases appear automatically in:
1. `codex-lb` routing and `/backend-api/codex/models` (`/v1/models`)
2. The Dashboard **Upstream Models** card (highlighting newly launched models with `NEW` badge, exact discovery time, and last refresh timestamp)
3. The Accounts detail panel (**Available Models** per account + refresh timestamp)
4. `codex-subagent` and local Codex CLI dynamic model discovery

## Failure Modes & Safeguards

- **Upstream / GitHub temporary outage**: `CodexVersionCache` falls back to npm (`@openai/codex`), then cached version, then `settings.model_registry_client_version` (`0.177.1`), never blocking startup.
- **Per-account refresh failure**: If one account fails refresh, its previous persisted snapshot is retained rather than wiped.
- **No snapshot yet (tests / cold start with no active accounts)**: `ModelRegistry.get_models_with_fallback()` continues falling back to `_BOOTSTRAP_STATIC_MODELS`, preserving 100% compatibility with offline tests.
- **New unknown model pricing**: Unpriced new slugs still route and execute immediately; `pricing.py` simply records unknown/zero cost until optional pricing entries are added.
