## Purpose

Expose GPT-6.2 Astra and Sol through the existing discovery, routing and usage
accounting paths without replacing older models or user defaults.

## Requirements

### Requirement: Client-readable exported catalogs

Every Codex model entry SHALL include `experimental_supported_tools` as a
string array, defaulting to empty when not supplied and preserving upstream
values. Before replacing a local explicit catalog, verification SHALL use the
installed client's app-server parser, not JSON syntax alone. A repaired catalog
SHALL preserve existing entries, the configured provider/default model, and
session data.

#### Scenario: Bootstrap catalog loaded by Codex

- **WHEN** a client reads the exported bootstrap catalog as model_catalog_json
- **THEN** config/read and model/list succeed without configuration fallback
- **AND** the configured provider remains codex-lb for default history filtering

### Requirement: GPT-6.2 discovery and exact routing

Before refresh, all three model-list endpoints SHALL expose `gpt-6.2-astra` and `gpt-6.2-sol` subject to API-key restrictions, excluding free plans. Requests SHALL preserve model IDs and routing gates. Successful upstream snapshots take precedence. Existing entries, configured defaults and quality-monitor models MUST remain unchanged.

#### Scenario: Inspect bootstrap capabilities
- **WHEN** a client reads either model
- **THEN** it advertises text and image input, low default reasoning, low through ultra levels, WebSocket preference, Fast and Ultrafast, minimum client 0.166.0 and maximum Codex context 872000
- **AND** default contexts are 272000 for Astra and 500000 for Sol

#### Scenario: Bootstrap model selection

- **WHEN** an unrestricted client lists models before upstream refresh
- **THEN** both 6.2 models appear with their own capabilities
- **AND** selecting either preserves its ID through the Responses payload

#### Scenario: Restricted or refreshed catalog

- **WHEN** a key excludes a model or a successful upstream snapshot omits it
- **THEN** bootstrap metadata does not reintroduce the excluded model

### Requirement: Independent GPT-6.2 cost accounting

Standard input/cached/output USD per million tokens SHALL be 8/0.4/40 for Astra and 2/0.1/10 for Sol. Above 272000 input tokens multiply input and cached rates by 2 and output by 1.5. Fast/priority doubles Standard at either length. Cache writes keep the 1.25 multiplier. Ultrafast uses 3× Standard before 2027-03-01 00:00 America/Los_Angeles and 6× thereafter. Snapshot aliases MUST stay in their exact model family. Flex has no inferred discount.

#### Scenario: Standard and long-context Fast prices

- **WHEN** either model reports 100000 uncached input and 1000 output tokens
- **THEN** Standard cost is 0.84 USD for Astra and 0.21 USD for Sol
- **WHEN** it reports 300000 uncached input and 1000 output tokens on Fast
- **THEN** cost is 9.72 USD for Astra and 2.43 USD for Sol

#### Scenario: Ultrafast promotion boundary

- **WHEN** the same usage is priced before and at the promotion end instant
- **THEN** the multiplier changes from 3 to 6 without changing Standard or Fast
