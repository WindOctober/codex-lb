# promax-account-support Specification

## Purpose
Define Pro Max plan identity, group membership, and conservative capacity estimates.
## Requirements
### Requirement: Preserve Pro Max identity with Pro grouping
The system SHALL recognize `promax` case-insensitively, preserve its canonical `promax` plan identity, and assign it the built-in `pro` group. KYC membership SHALL remain additive. Pro Max SHALL NOT be treated as Free or general solely because its plan is not exactly `pro`.

#### Scenario: Existing or refreshed Pro Max account
- **WHEN** an imported, stored, or usage-refreshed account has plan `promax`
- **THEN** its summary retains `promax` and includes the built-in `pro` group
- **AND** a Pro-only group filter accepts the account

### Requirement: Conservative Pro Max capacity fallback
The system SHALL use its existing Pro capacity estimate for Pro Max when applying static capacity estimates, including balancer fallback. It SHALL NOT infer a 50x numeric allowance or additional model permissions from the plan label.

#### Scenario: Capacity estimate without a measured allowance
- **WHEN** a Pro Max account needs a static five-hour or weekly capacity estimate
- **THEN** the estimate equals the existing Pro estimate rather than the Free fallback
- **AND** upstream-reported usage percentages and model catalog remain authoritative

### Requirement: Pro Max bootstrap model eligibility
When using the bootstrap model catalog, the system SHALL include `promax` in the shared supported-plan set for models available to Pro. Group eligibility SHALL compose with model eligibility so an otherwise eligible Pro Max account can be selected by the load balancer. All existing KYC, quota, status, and model-specific checks SHALL remain enforced.

#### Scenario: Pro-only least-loaded selection
- **WHEN** an active Pro Max account with available quota is the eligible account for a bootstrap model and the requested group is pro
- **THEN** normal model/group filtering and least-loaded selection return that account
- **AND** its stored plan remains promax

#### Scenario: Dynamic catalog remains authoritative
- **WHEN** a dynamic snapshot supports a model for pro but not promax
- **THEN** promax remains ineligible for that model
- **WHEN** the dynamic snapshot explicitly includes promax
- **THEN** promax becomes eligible subject to unchanged routing checks
