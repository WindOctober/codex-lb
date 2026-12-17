# Account Codex Installation ID Context

## Purpose and Rationale

Native Codex clients (`codex_cli_rs` / Codex Desktop) generate a persistent local UUIDv4 (`~/.codex/installation_id`) and transmit it inside `response.create.client_metadata["x-codex-installation-id"]` and optionally nested in `x-codex-turn-metadata.installation_id`. When multiple accounts are pooled behind `codex-lb`, passing the downstream client's installation ID verbatim causes every pooled account to present the exact same client installation identity upstream.

Assigning one durable UUIDv4 per stored account (`accounts.codex_installation_id`) aligns each account with a stable, independent Codex installation identity while keeping wire framing consistent with observed Codex CLI Responses traffic (inside `client_metadata`, not as a synthesized standalone HTTP/WS header).

## Key Decisions

1. **Account-owned persistence**: Each `Account` row gets a `NOT NULL` `codex_installation_id` generated via `uuid.uuid4()` on creation or migration backfill. Re-import, OAuth reauth, and duplicate merge preserve the target account's existing ID so the account's virtual installation identity stays stable over time.
2. **Codex OAuth accounts only for injection**: Third-party `api_key` upstream providers (`provider_kind == "api_key"`) do not receive synthesized Codex `client_metadata`, though inbound `x-codex-installation-id` headers are still stripped globally.
3. **Consistent turn-metadata normalization**: Whenever `x-codex-turn-metadata` is valid JSON containing an `"installation_id"` key, it is rewritten to match the selected account's `codex_installation_id`. Malformed or non-object values are left untouched.
4. **Canonical session identity runs first**: `codex-session-risk-routing` resolves tenant-scoped session identity from inbound requests before account selection; installation-ID stamping happens strictly at upstream dispatch after account selection and on failover/reconnect.

## Example

- Downstream client sends:
  - Header `X-Codex-Installation-Id: 11111111-1111-4111-8111-111111111111`
  - Header `X-Codex-Turn-Metadata: {"turn_id":"turn-1","installation_id":"11111111-1111-4111-8111-111111111111"}`
  - Payload `client_metadata`: `{"x-codex-installation-id":"11111111-1111-4111-8111-111111111111","x-codex-turn-metadata":"{\"turn_id\":\"turn-1\",\"installation_id\":\"11111111-1111-4111-8111-111111111111\"}"}`
- Selected account `A` has `codex_installation_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"`.
- Outbound upstream request carries:
  - No `x-codex-installation-id` header
  - Header `X-Codex-Turn-Metadata: {"turn_id":"turn-1","installation_id":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}`
  - Payload `client_metadata`: `{"x-codex-turn-metadata":"{\"turn_id\":\"turn-1\",\"installation_id\":\"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa\"}","x-codex-installation-id":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}`
