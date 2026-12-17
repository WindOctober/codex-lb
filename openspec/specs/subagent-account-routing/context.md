# Subagent Account & Service-Tier Routing Context

## Purpose

When orchestrator agents (such as Antigravity lead sessions) delegate parallel or bounded implementation, formal verification, or review tasks to OpenAI Codex CLI via `codex-lb`, operators frequently specify per-task routing constraints:
- Consuming quota from a specific paid account (`example.user2@example.com`, `example.pro@example.net`, etc.) or specific plan tier (`promax` vs `pro`) without mutating the shared pool API key in PostgreSQL (which would disrupt concurrent IDE sessions) and without decrypting raw OAuth credentials onto disk.
- Selecting execution speed tiers (`default`, `fast` -> `priority`, `ultrafast`) subject to strict upstream subscription rules: **only `promax` accounts support `ultrafast`**, other paid plans (`pro`, `plus`, `team`, `edu`, etc.) support at most `fast` (`priority`), and **`free` accounts must never be targeted or selected**.

## Key Decisions

1. **Canonical HTTP Headers (`X-Codex-Lb-Account`, `X-Codex-Lb-Plan`)**:
   - Codex CLI supports per-invocation header injection via `-c 'model_providers.codex-lb.http_headers={...}'` without touching `~/.codex/config.toml`.
   - Using canonical request headers keeps routing stateless, per-process, and safe for concurrent workers sharing a single `sk-clb-...` API key.
   - Both headers are added to `IGNORE_INBOUND_HEADERS` so they are never leaked to `chatgpt.com` or external upstream providers.
2. **Strict Scope Intersection (Never Privilege Escalation)**:
   - Header selectors intersect with `_api_key_allows_account(api_key, account)`. A restricted API key cannot use `X-Codex-Lb-Account` to reach accounts outside its `assigned_account_ids` or `allowed_groups`.
3. **Dual-Layer Service-Tier Enforcement**:
   - **Preflight**: When explicit account/plan headers narrow candidate accounts and none support the requested `service_tier` (e.g., `pro` + `ultrafast`), `codex-lb` fails immediately with HTTP 400 (`service_tier_not_supported_for_plan`).
   - **Balancer & HTTP Bridge**: Even when no routing headers are sent, `LoadBalancer` and HTTP bridge session reuse filter OAuth accounts by `service_tier` (`ultrafast` -> `promax` only; `priority` -> non-`free` only), preventing silent tier downgrades or routing `ultrafast` turns onto `pro` sockets.
4. **Secret-Free Proxy Discovery & Post-Run Audit**:
   - `/api/accounts` requires a Dashboard session cookie (`password + TOTP`), which non-interactive CLI workers do not hold.
   - Exposing `GET /backend-api/codex/accounts` and `GET /backend-api/codex/routing/sessions/{session_id}` under `validate_proxy_api_key` allows `codex-subagent` to pre-validate account availability/quotas before spawning `codex exec` and record authoritative `routed_accounts` and `actual_service_tier` metadata after completion.

## Concrete Example

```bash
# Run Codex CLI on a specific promax account in ultrafast mode with internal subagents disabled:
codex exec \
  -C /path/to/repo \
  -m gpt-6.2-astra \
  -c model_provider="codex-lb" \
  -c model_reasoning_effort="high" \
  -c service_tier="ultrafast" \
  -c 'model_providers.codex-lb.http_headers={"X-Codex-Lb-Account":"example.user2","X-Codex-Lb-Plan":"promax"}' \
  --disable multi_agent \
  --disable multi_agent_v2 \
  "Prove target lemma"
```
