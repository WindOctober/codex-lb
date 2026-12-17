from __future__ import annotations

from datetime import datetime
from typing import List

from pydantic import Field

from app.modules.accounts.quality import AccountQuality
from app.modules.shared.schemas import DashboardModel


class UsageTrendPoint(DashboardModel):
    t: datetime
    v: float


class AccountUsageTrend(DashboardModel):
    primary: list[UsageTrendPoint] = Field(default_factory=list)
    secondary: list[UsageTrendPoint] = Field(default_factory=list)


class AccountQuotaTimelineBucket(DashboardModel):
    start_at: datetime
    end_at: datetime
    primary_used_percent: float
    primary_used_credits: float | None = None
    secondary_remaining_percent: float | None = None
    secondary_reset: bool = False
    secondary_reset_at: datetime | None = None


class AccountUsage(DashboardModel):
    primary_remaining_percent: float | None = None
    secondary_remaining_percent: float | None = None


class AccountRequestUsage(DashboardModel):
    request_count: int = 0
    total_tokens: int = 0
    tokens_7d: int = 0
    cached_input_tokens: int = 0
    total_cost_usd: float = 0.0
    estimated_total_cost: float | None = None
    estimated_total_cost_currency: str | None = None


class AccountTokenStatus(DashboardModel):
    expires_at: datetime | None = None
    state: str | None = None


class AccountAuthStatus(DashboardModel):
    access: AccountTokenStatus | None = None
    refresh: AccountTokenStatus | None = None
    id_token: AccountTokenStatus | None = None


class AccountAdditionalWindow(DashboardModel):
    used_percent: float
    reset_at: int | None = None
    window_minutes: int | None = None


class AccountAdditionalQuota(DashboardModel):
    quota_key: str | None = None
    limit_name: str
    metered_feature: str
    display_label: str | None = None
    primary_window: AccountAdditionalWindow | None = None
    secondary_window: AccountAdditionalWindow | None = None


class AccountAvailabilityBreakdown(DashboardModel):
    total: int = 0
    active: int = 0
    rate_limited: int = 0
    quota_limited: int = 0
    paused: int = 0
    deactivated: int = 0


class AccountAvailableModel(DashboardModel):
    slug: str
    display_name: str
    visibility: str = "list"
    service_tiers: list[str] = Field(default_factory=list)


class AccountSummary(DashboardModel):
    quality: AccountQuality | None = None
    account_id: str
    email: str
    display_name: str
    plan_type: str
    provider_kind: str = "openai_oauth"
    stored_api_key: str | None = None
    routing_tier: str = "openai_paid"
    routing_priority: int = 0
    configured_priority: int = 0
    kyc_enabled: bool = False
    fast_service_tier_enabled: bool = False
    primary_drain_priority_enabled: bool = False
    subscription_renews_at: datetime | None = None
    groups: list[str] = Field(default_factory=list)
    status: str
    usage: AccountUsage | None = None
    reset_at_primary: datetime | None = None
    reset_at_secondary: datetime | None = None
    window_minutes_primary: int | None = None
    window_minutes_secondary: int | None = None
    last_refresh_at: datetime | None = None
    capacity_credits_primary: float | None = None
    remaining_credits_primary: float | None = None
    capacity_credits_secondary: float | None = None
    remaining_credits_secondary: float | None = None
    request_usage: AccountRequestUsage | None = None
    additional_quotas: list[AccountAdditionalQuota] = Field(default_factory=list)
    availability: AccountAvailabilityBreakdown | None = None
    deactivation_reason: str | None = None
    auth: AccountAuthStatus | None = None
    available_models: list[AccountAvailableModel] = Field(default_factory=list)
    models_refreshed_at: datetime | None = None


class AccountsResponse(DashboardModel):
    accounts: List[AccountSummary] = Field(default_factory=list)


class AccountQuotaWindow(DashboardModel):
    remaining_percent: float | None = None
    reset_at: datetime | None = None
    window_minutes: int | None = None
    capacity_credits: float | None = None
    remaining_credits: float | None = None


class AccountRuntimeState(DashboardModel):
    occupied: bool = False
    sessions: int = 0
    pending_requests: int = 0
    queued_requests: int = 0
    busy_sessions: int = 0
    codex_sessions: int = 0
    reconnect_requested_sessions: int = 0


class AccountQuotaStatus(DashboardModel):
    account_id: str
    email: str
    display_name: str
    status: str
    primary_window: AccountQuotaWindow
    secondary_window: AccountQuotaWindow
    runtime: AccountRuntimeState


class AccountQuotaListResponse(DashboardModel):
    accounts: list[AccountQuotaStatus] = Field(default_factory=list)


class AccountQuotaResponse(DashboardModel):
    account: AccountQuotaStatus


class AccountFastServiceTierBulkUpdateRequest(DashboardModel):
    enabled: bool


class AccountFastServiceTierBulkUpdateResponse(DashboardModel):
    enabled: bool
    updated_count: int


class AccountImportResponse(DashboardModel):
    account_id: str
    email: str
    plan_type: str
    status: str


class ApiProviderCreateRequest(DashboardModel):
    name: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str = Field(min_length=1, max_length=1024)
    priority: int = Field(default=100, ge=0, le=100000)


class ApiProviderCreateResponse(AccountImportResponse):
    base_url: str
    wire_api: str
    priority: int
    supported_models: list[str] = Field(default_factory=list)


class AccountUpdateRequest(DashboardModel):
    configured_priority: int = Field(ge=0, le=100000)
    kyc_enabled: bool | None = None
    fast_service_tier_enabled: bool | None = None
    primary_drain_priority_enabled: bool | None = None
    subscription_renews_at: datetime | None = None
    groups: list[str] | None = None


class AccountPauseResponse(DashboardModel):
    status: str


class AccountReactivateResponse(DashboardModel):
    status: str


class AccountDeleteResponse(DashboardModel):
    status: str


class AccountRateLimitResetCredit(DashboardModel):
    reset_type: str | None = None
    title: str | None = None
    granted_at: datetime | None = None
    expires_at: datetime | None = None


class AccountRateLimitResetCreditsResponse(DashboardModel):
    account_id: str
    available_count: int
    credits: list[AccountRateLimitResetCredit] = Field(default_factory=list)


class AccountRateLimitResetConsumeRequest(DashboardModel):
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    expected_expires_at: datetime | None = None


class AccountRateLimitResetConsumeResponse(DashboardModel):
    account_id: str
    outcome: str
    available_count: int | None = None
    windows_reset: int = 0


class AccountMergeRequest(DashboardModel):
    source_account_id: str = Field(min_length=1)
    target_account_id: str = Field(min_length=1)


class AccountMergeResponse(DashboardModel):
    status: str
    source_account_id: str
    target_account_id: str
    usage_history_rows: int = 0
    additional_usage_history_rows: int = 0
    request_log_rows: int = 0
    sticky_session_rows: int = 0
    http_bridge_session_rows: int = 0
    api_key_assignment_rows: int = 0
    duplicate_api_key_assignment_rows: int = 0
    account_group_rows: int = 0
    duplicate_account_group_rows: int = 0


class AccountAvailabilityResponse(DashboardModel):
    status: str
    target_id: str
    tested_count: int = 0
    passed_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    active_count: int = 0
    total_count: int = 0
    failed_account_ids: list[str] = Field(default_factory=list)


class AccountTrendsResponse(DashboardModel):
    account_id: str
    primary: list[UsageTrendPoint] = Field(default_factory=list)
    secondary: list[UsageTrendPoint] = Field(default_factory=list)
    quota_timeline: list[AccountQuotaTimelineBucket] = Field(default_factory=list)
