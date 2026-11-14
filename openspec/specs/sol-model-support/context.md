# GPT-6 Sol family support

The installed Codex VS Code extension queries app-server `model/list`. The local explicit catalog had omitted Sol even though the extension included Sol upgrade UI. The backend bootstrap entry supplies discovery when dynamic refresh is unavailable; a successful upstream snapshot remains authoritative.

The Sol entry uses the official model identifier, 272,000-token Codex context, 1,050,000 maximum context, and none through max reasoning. The official standard prices are $2 input, $0.20 cached input, and $10 output per million tokens, with the documented priority and flex tiers.

Operationally, the catalog is backed up with a timestamped `.before-sol-*` file before synchronization. Reloading the VS Code window/app-server may be required to clear a cached model list. Upstream entitlement remains separate from local discovery.

`gpt-6.1-sol` is a separate entry, not an alias replacing `gpt-6-sol`. In particular, its advertised
reasoning options omit `none` and `ultra`, and its cached-input prices differ. Keep exact identifiers
through request handling and cost accounting; the rates and catalog contracts live in `spec.md`.
The same snapshot-authority and explicit-client-catalog precautions apply to both entries.
