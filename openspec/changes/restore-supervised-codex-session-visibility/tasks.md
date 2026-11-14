## 1. Runtime Discovery

- [x] 1.1 Recognize Codex goal-supervisor processes as stable process-tree roots with bounded safe labels.
- [x] 1.2 Generalize rollout descriptor discovery to live `codex exec` processes while preserving app-server diagnostics.
- [x] 1.3 Propagate a safe supervisor label and exec surface into matching logical session activities.

## 2. Regression Coverage

- [x] 2.1 Cover supervisor process classification, safe-label rejection, and stable root grouping.
- [x] 2.2 Cover exec rollout discovery and canonical-session label/workspace enrichment.
- [x] 2.3 Verify existing app-server discovery, prompt-content protection, and process activity behavior remain intact.
- [x] 2.4 Preserve ended activity read/dismissed state across repeated canonical polls and verify resumption and retention expiry.

## 3. Verification and Deployment

- [x] 3.1 Run focused backend tests and relevant lint/type checks.
- [x] 3.2 Validate OpenSpec artifacts, or record the unavailable CLI if the environment lacks it.
- [ ] 3.3 Validate an isolated backend on a non-primary port, restart only backend port 2456, and verify health plus the supervised activity label through ports 2455 and 2456.
