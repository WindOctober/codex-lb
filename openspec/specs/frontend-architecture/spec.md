# frontend-architecture Specification

## Purpose

See context docs for background.
## Requirements
### Requirement: Mail frontend is removed

The dashboard SHALL NOT expose Mail navigation, inbox pages, mailbox management, mail API clients, or mail queries. The retired `/mail` path MUST remain unregistered, without a compatibility redirect or catch-all Dashboard fallback. Backend mail capabilities and stored data SHALL remain unchanged by this frontend removal.

#### Scenario: Operator opens a retired Mail bookmark
- **WHEN** the browser opens `/mail`
- **THEN** it matches no application route and does not redirect to Dashboard, load a Mail page, or issue mail requests
- **AND** neither desktop nor mobile navigation exposes Mail

### Requirement: Account list omits legacy Windows OAuth help

The Accounts list SHALL NOT display the `Need help?` toggle or Windows port-forward help panel. OAuth login and manual callback submission SHALL remain available through the OAuth dialog.

#### Scenario: Operator opens OAuth from Accounts
- **WHEN** the operator views the Accounts list
- **THEN** no Windows help toggle or command panel is displayed
- **AND** the OAuth action still opens the login dialog

### Requirement: Subscription date summary and modal update

The account detail SHALL show a highlighted recorded subscription date immediately above the reset section, with remaining calendar days and textual urgency. It SHALL keep editing controls inside an accessible Update dialog, use the existing subscriptionRenewsAt API field, and identify the date as manually recorded rather than verified subscription status.

#### Scenario: Read date and countdown
- **WHEN** a recorded date is displayed
- **THEN** the summary shows its YYYY-MM-DD date and calendar-day distance from the user's local today without shifting the stored UTC date
- **AND** dates more than seven days away use a calm accent, dates within seven days use a warning accent, and today/past dates use an attention accent
- **AND** the countdown updates while the page remains open

#### Scenario: Date is absent or elapsed
- **WHEN** the date is missing or invalid
- **THEN** the card shows Not set without a countdown
- **WHEN** a recorded date is today or past
- **THEN** the card shows Today or days past and does not claim the subscription is inactive

#### Scenario: Update or clear a date
- **WHEN** the operator selects Update
- **THEN** an accessible dialog opens with the saved date, Save, Clear date, and Cancel controls
- **AND** unchanged, empty, or invalid dates cannot be saved
- **AND** successful save or clear closes the dialog and refreshes the summary
- **AND** failure preserves the draft and shows an error without closing the dialog
- **AND** cancel discards the draft without a request
- **AND** date updates preserve unrelated account settings

### Requirement: Settings page
The Settings page SHALL include sections for: routing settings (sticky threads, reset priority, prompt-cache affinity TTL), password management (setup/change/remove), TOTP management (setup/disable), API key auth toggle, API key management (table, create, edit, delete, regenerate), and sticky-session administration.

#### Scenario: Save prompt-cache affinity TTL
- **WHEN** a user updates the prompt-cache affinity TTL from the routing settings section
- **THEN** the app calls `PUT /api/settings` with the updated TTL and reflects the saved value

#### Scenario: View sticky-session mappings
- **WHEN** a user opens the sticky-session section on the Settings page
- **THEN** the app fetches sticky-session entries and displays each mapping's kind, account, timestamps, and stale/expiry state

#### Scenario: Purge stale prompt-cache mappings
- **WHEN** a user requests a stale purge from the sticky-session section
- **THEN** the app calls the sticky-session purge API and refreshes the list afterward

### Requirement: Processes surface presents stable logical session activities

The Processes surface SHALL present one primary row per logical Codex root session and SHALL identify, select, watch, and mark activities by their stable opaque activity identifiers rather than by app-server PIDs. Child and subagent threads SHALL be shown within their root session details instead of as unrelated primary sessions.

#### Scenario: Multiple sessions share one app server

- **GIVEN** one app-server runtime owns multiple logical root sessions
- **WHEN** the user opens the Processes surface
- **THEN** each logical root session has its own primary activity row
- **AND** selecting one row shows only that session's logical thread details and attributable work

#### Scenario: Polling observes a host-process restart

- **GIVEN** a displayed logical session is resumed by a replacement host process
- **WHEN** the Processes surface receives the next inventory response
- **THEN** selection and watch state remain associated with the same opaque activity identifier
- **AND** the row is not duplicated solely because its host PID changed

#### Scenario: A session has subagents

- **GIVEN** a displayed root session has child or subagent threads
- **WHEN** the user views its details
- **THEN** the frontend renders those threads under the root session
- **AND** the primary activity selector still contains only one row for that root session

### Requirement: Processes surface distinguishes inference and recency status

The Processes surface SHALL render directly observed inference, recent observation, idle or ended state, and unavailable evidence as distinguishable textual statuses. A primary activity-selector row with direct `inference_active` evidence SHALL use a green-tinted background and border in both selected and unselected states. A recently seen session SHALL NOT use the same label or active-inference treatment as a session with direct evidence of current inference.

#### Scenario: Session is actively inferring

- **GIVEN** a session activity has status `inference_active`
- **WHEN** its primary row and details are rendered
- **THEN** the frontend displays an `Inference active` status
- **AND** its primary activity-selector row uses a green-tinted background and border whether or not it is selected
- **AND** the status remains identifiable without relying on color alone

#### Scenario: Session was only recently observed

- **GIVEN** a session activity has status `recently_seen`
- **WHEN** its primary row and details are rendered
- **THEN** the frontend displays a `Recently seen` status
- **AND** it does not display the active-inference label or green card treatment

#### Scenario: Activity evidence is unavailable

- **GIVEN** a session activity reports unavailable or unknown evidence
- **WHEN** the Processes surface renders it
- **THEN** the frontend shows an explicit unavailable or unknown status
- **AND** the live app-server process alone does not cause an active-inference badge or green card treatment

### Requirement: Completion watch notifies only on terminal evidence

The Processes completion watch SHALL notify and remove a watch only when a previously
watched activity transitions to an explicit terminal lifecycle or when a directly active
inference transitions to the API's terminal turn status. A transition from
`inference_active` to `unknown`, temporary omission from a poll, or unavailable inspection
evidence SHALL NOT be treated as completion.

#### Scenario: Watched process reaches an ended lifecycle

- **GIVEN** a watched process activity was previously `running`
- **WHEN** the API reports its lifecycle as `ended`
- **THEN** the frontend emits one completion notification and removes the watch
- **AND** repeated polls containing the same `ended` activity do not emit another completion notification

#### Scenario: Watched inference receives terminal turn status

- **GIVEN** a watched logical session was previously `inference_active`
- **WHEN** the API reports the directly observed terminal turn status as `recently_seen`
- **THEN** the frontend emits one completion notification and removes the watch

#### Scenario: Watched inference becomes unknown

- **GIVEN** a watched logical session was previously `inference_active`
- **WHEN** a later poll reports `unknown` activity evidence without terminal lifecycle evidence
- **THEN** the frontend emits no completion notification
- **AND** the watch remains enabled for a later authoritative terminal transition

### Requirement: Processes surface renders KYC and risk policy badges

Each logical session row SHALL render the canonical KYC routing requirement and latest risk classification as separate, accessible badges. Pending, indeterminate, failed, unavailable, and continuity-conflict states SHALL remain visible and SHALL NOT be styled or worded as ordinary non-KYC-safe state.

#### Scenario: KYC is required

- **GIVEN** a session activity reports that KYC routing is required
- **WHEN** the Processes surface renders the activity
- **THEN** it displays a `KYC required` badge
- **AND** it also displays the latest risk classification state

#### Scenario: Non-KYC routing is preferred

- **GIVEN** a session activity reports an ordinary classification and a canonical non-KYC preference
- **WHEN** the Processes surface renders the activity
- **THEN** it displays a `Non-KYC preferred` badge
- **AND** the badge is not derived from local frontend inference

#### Scenario: Classification is indeterminate or unavailable

- **GIVEN** a session activity reports pending, indeterminate, failed, or unavailable classification
- **WHEN** the Processes surface renders the activity
- **THEN** it displays the corresponding non-ordinary risk badge
- **AND** it does not display `Non-KYC preferred`

#### Scenario: A new session is required for escalation

- **GIVEN** a session activity reports that routing continuity prevents KYC escalation in the existing session
- **WHEN** the Processes surface renders the activity
- **THEN** it displays a visible new-session-required or continuity-conflict badge
- **AND** it does not imply that the current session has changed routing class

### Requirement: Processes surface uses safe session labels

The Processes surface SHALL render only operator-maintained labels or bounded labels derived from non-prompt metadata. It SHALL NOT render raw prompts, first user messages, conversation previews, or prompt-derived stored titles in selectors, badges, notifications, tooltips, accessible names, or diagnostics.

#### Scenario: No operator label exists

- **GIVEN** a logical session has no operator-maintained label
- **WHEN** its activity row is rendered
- **THEN** the frontend uses a safe workspace label plus a shortened opaque identifier or an equivalent non-prompt fallback
- **AND** it does not use the stored conversation title or preview

#### Scenario: Safe label metadata is unavailable

- **GIVEN** neither an operator label nor a safe workspace label is available
- **WHEN** the activity row is rendered
- **THEN** the frontend uses a bounded opaque identifier label
- **AND** it does not attempt to derive a label from message content

### Requirement: App-server details remain outside primary Process rows

The Processes surface SHALL omit Codex app-server processes from the primary activity selector and primary summary counts. Bounded app-server inspection details MAY be shown in a separate, collapsed diagnostics surface, and diagnostics failures SHALL NOT replace or hide successfully resolved session activities.

#### Scenario: App servers and logical sessions are both observed

- **GIVEN** the inventory reports app-server diagnostics and resolved logical sessions
- **WHEN** the Processes surface renders its primary selector and summary
- **THEN** only the logical sessions appear as primary session rows
- **AND** app-server counts and PIDs do not appear as session totals

#### Scenario: Operator opens diagnostics

- **GIVEN** bounded runtime diagnostics are available
- **WHEN** the operator explicitly expands the diagnostics surface
- **THEN** the frontend may show runtime counts and inspection state
- **AND** the diagnostic surface does not reveal prompts, stored titles, credentials, or unredacted commands

#### Scenario: Some runtimes cannot be inspected

- **GIVEN** one or more runtime diagnostics report an inspection failure
- **WHEN** the Processes surface renders
- **THEN** successfully resolved logical sessions remain visible and usable
- **AND** the diagnostics surface reports the partial inspection state separately

### Requirement: Dashboard configures and displays API-key risk-routing mode

The API-key create and edit surfaces MUST provide an accessible selector for `classify_once` and `reactive_non_kyc`, describe that reactive mode performs no pre-classifier call, and submit the selected value through the typed API contract. The API-key list MUST display the persisted mode without inferring it from the key name or allowed groups.

#### Scenario: Administrator edits Pro-only routing mode

- **WHEN** an administrator opens an API key and selects reactive non-KYC routing
- **THEN** the update request includes `codexRiskRoutingMode: reactive_non_kyc`
- **AND** the refreshed key row displays the reactive mode

### Requirement: Processes surface labels reactive routing accurately

The Processes surface MUST render `reactive_non_kyc` as a separate accessible policy badge whose wording communicates warning-based KYC escalation rather than permanent non-KYC-only routing. A promoted activity reporting `required` MUST continue to render the existing KYC-required badge.

#### Scenario: Pre-warning reactive activity is rendered

- **WHEN** a Process activity reports `kycRouting: reactive_non_kyc`
- **THEN** the row renders a distinct reactive non-KYC badge
- **AND** it does not label the route as ordinary non-KYC preference or KYC required

#### Scenario: Warning-promoted activity is rendered

- **WHEN** the same session later reports `kycRouting: required` and risk `risky`
- **THEN** the row renders KYC required and risky badges
- **AND** no stale reactive badge remains

### Requirement: Dashboard controls starred routing for ordinary sessions

The Routing settings surface MUST expose the persisted starred-account override as an accessible
switch. Its label and description MUST state that compatible ordinary sessions can move to the
starred account and that the first request after a move may lose prompt-cache locality. The typed
settings response and update request MUST preserve the switch value.

#### Scenario: Operator enables starred routing override

- **WHEN** an operator enables the starred routing override
- **THEN** the settings update request sends `starredAccountOverrideEnabled: true`
- **AND** the refreshed switch remains enabled

### Requirement: Dashboard exposes least-loaded routing

The Accounts routing selector and status label SHALL recognize `least_loaded` and describe it as
live-load distribution rather than quota balancing. Existing persisted strategies MUST remain
unchanged until the operator explicitly selects it.

#### Scenario: Operator selects least-loaded strategy

- **WHEN** an operator chooses `Least loaded`
- **THEN** the settings update sends `routingStrategy: least_loaded`
- **AND** the routing status displays `Least loaded`

### Requirement: Distinctive and accurate Pro Max presentation
The account list and detail SHALL identify `promax` as Pro Max with a distinct gold-accented treatment and crown icon, readable in light and dark themes and mobile widths. KYC, status, reset counts, quota percentages, and privacy masking SHALL remain functional. Other unrecognized plans SHALL display their own label, not Free.

#### Scenario: View Pro Max account
- **WHEN** an operator selects a Pro Max account
- **THEN** both list and detail show Pro Max with its dedicated visual treatment
- **AND** the account still shows status and quota without asserting an unverified multiplier

#### Scenario: Unknown plan
- **WHEN** an account carries an unrecognized nonempty plan
- **THEN** its label reflects that plan instead of Free

### Requirement: Request logs distinguish actual and requested service tiers
When a request log entry includes service-tier data, the dashboard request-log API response MUST expose the billable tier, requested tier, and actual tier separately. The recent-requests UI MUST display the actual tier when available and MUST show the requested tier when it differs from the visible actual tier.

#### Scenario: Dashboard shows upstream-selected tier and requested tier
- **WHEN** a request log entry is recorded with `requested_service_tier: "priority"`, `actual_service_tier: "default"`, and billable `service_tier: "default"`
- **THEN** the `GET /api/request-logs` response includes `requestedServiceTier: "priority"`, `actualServiceTier: "default"`, and `serviceTier: "default"`
- **AND** the dashboard renders the model label with `default`
- **AND** the dashboard also shows that the request asked for `priority`
