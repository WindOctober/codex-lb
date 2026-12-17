## ADDED Requirements

### Requirement: Local DNS and Google routing are opt-in

The Mihomo launcher SHALL preserve source proxy DNS and skip Google selection unless explicitly configured. A selected Google node MUST be applied to its group before selecting that group. Failure of either configured selection MUST fail the launcher.

#### Scenario: A host without local overrides starts the launcher
- **WHEN** no nameserver or Google group is configured
- **THEN** only the OpenAI route is selected and the original proxy nameserver setting is preserved

#### Scenario: A configured group rejects its node
- **WHEN** the node selection fails
- **THEN** the launcher exits unsuccessfully without selecting the group on Google
