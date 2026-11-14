## Purpose

Provide GPT-6 Sol discovery and cost accounting for Codex clients without replacing existing models or defaults.
## Requirements
### Requirement: Sol model discovery
The bootstrap catalog SHALL expose `gpt-6-sol` through Codex, OpenAI-compatible, and dashboard model endpoints with text/image input, visible listing, medium default reasoning, and none/low/medium/high/xhigh/max reasoning options. Existing models and API-key restrictions SHALL remain unchanged. Successful upstream snapshots SHALL supersede bootstrap entries.

#### Scenario: Bootstrap discovery
- **WHEN** an unrestricted client requests a model list before a successful upstream refresh
- **THEN** `gpt-6-sol` is present with its supported reasoning options

#### Scenario: Restricted or refreshed catalog
- **WHEN** a key excludes Sol or a successful upstream snapshot omits Sol
- **THEN** the resulting catalog does not reintroduce Sol from bootstrap

### Requirement: Exact Sol requests and pricing
Responses payloads SHALL preserve `gpt-6-sol`. Standard input/cached-input/output prices SHALL be 2/0.2/10 USD per million tokens; priority prices SHALL be 4/0.4/20 and flex prices 1/0.1/5. Standard requests over 272000 input tokens SHALL use 4/0.4/15 prices. Explicit cache writes SHALL use a 1.25 input multiplier.

#### Scenario: Standard request
- **WHEN** a request selects `gpt-6-sol` with medium reasoning
- **THEN** its payload retains the model identifier
- **AND** 100000 uncached input tokens plus 1000 output tokens cost 0.21 USD at standard tier

### Requirement: Explicit client catalog preservation
Local catalog synchronization SHALL add Sol without removing existing entries or changing the configured default model, and SHALL preserve a recoverable copy of the original catalog.

#### Scenario: IDE explicit catalog
- **WHEN** the Codex app-server reloads the synchronized explicit catalog
- **THEN** its model list includes `gpt-6-sol` and previously configured models remain available

### Requirement: GPT-6.1 Sol model discovery

Before a successful dynamic model refresh, the bootstrap catalog SHALL expose
`gpt-6.1-sol` through Codex, OpenAI-compatible, and dashboard model endpoints
with text/image input, visible listing, `medium` default reasoning, and only
`low`, `medium`, `high`, `xhigh`, and `max` reasoning options. Existing models,
API-key restrictions, and configured defaults SHALL remain unchanged. A
successful upstream snapshot SHALL supersede the bootstrap entry.

#### Scenario: Bootstrap discovery

- **WHEN** an unrestricted client requests a model list before a successful
  upstream refresh
- **THEN** `gpt-6.1-sol` is present with its published metadata and supported
  reasoning options

#### Scenario: Restricted or refreshed catalog

- **WHEN** a key excludes 6.1 Sol or a successful upstream snapshot omits it
- **THEN** the resulting catalog does not reintroduce `gpt-6.1-sol` from
  bootstrap

### Requirement: Exact GPT-6.1 Sol requests and pricing

Responses payloads SHALL preserve `gpt-6.1-sol`. Standard input/cached-input/
output prices SHALL be 2/0.1/10 USD per million tokens; priority/Fast prices
SHALL be 4/0.2/20 and Flex prices SHALL be 1/0.05/5. Standard requests over
272000 input tokens SHALL use 4/0.2/15 prices. Explicit cache writes SHALL
use the existing 1.25 input multiplier.

#### Scenario: Standard request

- **WHEN** a request selects `gpt-6.1-sol` with medium reasoning
- **THEN** its payload retains the model identifier
- **AND** 100000 uncached input tokens plus 1000 output tokens cost 0.21 USD
  at standard tier

### Requirement: Client catalog preservation

Local catalog synchronization SHALL add `gpt-6.1-sol` without removing
existing entries or changing the configured default model, and SHALL preserve
a recoverable copy of the original catalog.

#### Scenario: Explicit client catalog synchronization

- **WHEN** the local Codex catalog is synchronized after backend validation
- **THEN** it contains exactly one `gpt-6.1-sol` entry and retains all existing
  model entries
- **AND** the configured default model and a timestamped pre-sync backup are
  unchanged and available respectively
