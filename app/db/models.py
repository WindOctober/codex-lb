from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    literal_column,
    text,
    true,
)
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.db.types import UTCDateTime


class Base(DeclarativeBase):
    pass


def _enum_values(enum_cls: type[Enum]) -> list[str]:
    return [str(member.value) for member in enum_cls]


def new_codex_installation_id() -> str:
    return str(uuid.uuid4())


class AccountStatus(str, Enum):
    ACTIVE = "active"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    PAUSED = "paused"
    DEACTIVATED = "deactivated"


class StickySessionKind(str, Enum):
    CODEX_SESSION = "codex_session"
    STICKY_THREAD = "sticky_thread"
    PROMPT_CACHE = "prompt_cache"


LEGACY_STICKY_TENANT_ID = "legacy:shared"


class CodexSessionRoutingClass(str, Enum):
    UNESTABLISHED = "unestablished"
    NON_KYC = "non_kyc"
    KYC = "kyc"


class CodexRiskRoutingMode(str, Enum):
    CLASSIFY_ONCE = "classify_once"
    REACTIVE_NON_KYC = "reactive_non_kyc"


class CodexThreadActivityStatus(str, Enum):
    INFERENCE_ACTIVE = "inference_active"
    RECENTLY_SEEN = "recently_seen"
    IDLE = "idle"
    ENDED = "ended"
    UNAVAILABLE = "unavailable"


class CodexTurnDecisionState(str, Enum):
    PENDING = "pending"
    COMPLETE = "complete"


class CodexTurnRiskVerdict(str, Enum):
    ORDINARY = "ordinary"
    RISKY = "risky"
    INDETERMINATE = "indeterminate"


class MailAccountProvider(str, Enum):
    GMAIL = "gmail"
    OUTLOOK = "outlook"
    IMAP = "imap"


class MailSyncStatus(str, Enum):
    NEVER_SYNCED = "never_synced"
    SYNCED = "synced"
    ERROR = "error"
    DISABLED = "disabled"


class MailFocusRuleKind(str, Enum):
    SENDER_EMAIL = "sender_email"
    SENDER_DOMAIN = "sender_domain"
    KEYWORD = "keyword"


ACCOUNT_PROVIDER_OPENAI_OAUTH = "openai_oauth"
ACCOUNT_PROVIDER_API_KEY = "api_key"


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    chatgpt_account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    codex_installation_id: Mapped[str] = mapped_column(
        String,
        default=new_codex_installation_id,
        nullable=False,
    )
    email: Mapped[str] = mapped_column(String, nullable=False)
    plan_type: Mapped[str] = mapped_column(String, nullable=False)
    provider_kind: Mapped[str] = mapped_column(
        String,
        default=ACCOUNT_PROVIDER_OPENAI_OAUTH,
        server_default=text(f"'{ACCOUNT_PROVIDER_OPENAI_OAUTH}'"),
        nullable=False,
    )
    upstream_base_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    upstream_wire_api: Mapped[str | None] = mapped_column(String, nullable=True)
    upstream_priority: Mapped[int] = mapped_column(Integer, default=100, server_default=text("100"), nullable=False)
    supported_models_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    kyc_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    fast_service_tier_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    primary_drain_priority_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    subscription_renews_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    access_token_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    refresh_token_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    id_token_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    last_refresh: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    status: Mapped[AccountStatus] = mapped_column(
        SqlEnum(
            AccountStatus,
            name="account_status",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=AccountStatus.ACTIVE,
        nullable=False,
    )
    deactivation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    reset_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    blocked_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    api_key_assignments: Mapped[list["ApiKeyAccountAssignment"]] = relationship(
        "ApiKeyAccountAssignment",
        back_populates="account",
        cascade="all, delete-orphan",
    )
    group_memberships: Mapped[list["AccountGroupMembership"]] = relationship(
        "AccountGroupMembership",
        back_populates="account",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    request_logs: Mapped[list["RequestLog"]] = relationship(
        "RequestLog",
        back_populates="account",
    )


class AccountQualityMonitor(Base):
    __tablename__ = "account_quality_monitors"

    account_id: Mapped[str] = mapped_column(String, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    state_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}", server_default="{}")
    next_check_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    claim_token: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UsageHistory(Base):
    __tablename__ = "usage_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    window: Mapped[str | None] = mapped_column(String, nullable=True)
    used_percent: Mapped[float] = mapped_column(Float, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reset_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    credits_has: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    credits_unlimited: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    credits_balance: Mapped[float | None] = mapped_column(Float, nullable=True)


class AdditionalUsageHistory(Base):
    __tablename__ = "additional_usage_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    quota_key: Mapped[str] = mapped_column(String, nullable=False)
    limit_name: Mapped[str] = mapped_column(String, nullable=False)
    metered_feature: Mapped[str] = mapped_column(String, nullable=False)
    window: Mapped[str] = mapped_column(String, nullable=False)
    used_percent: Mapped[float] = mapped_column(Float, nullable=False)
    reset_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class RequestLog(Base):
    __tablename__ = "request_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str | None] = mapped_column(String, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True)
    api_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    request_id: Mapped[str] = mapped_column(String, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    plan_type: Mapped[str | None] = mapped_column(String, nullable=True)
    transport: Mapped[str | None] = mapped_column(String, nullable=True)
    service_tier: Mapped[str | None] = mapped_column(String, nullable=True)
    requested_service_tier: Mapped[str | None] = mapped_column(String, nullable=True)
    actual_service_tier: Mapped[str | None] = mapped_column(String, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_first_token_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    account: Mapped[Account | None] = relationship(
        "Account",
        back_populates="request_logs",
    )


class NewsItem(Base):
    __tablename__ = "news_items"
    __table_args__ = (UniqueConstraint("section", "item_identity", name="uq_news_items_section_identity"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    section: Mapped[str] = mapped_column(String, nullable=False)
    item_identity: Mapped[str] = mapped_column(String, nullable=False)
    semantic_signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    full_json: Mapped[str] = mapped_column(Text, nullable=False)
    compact_json: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_published_at: Mapped[str | None] = mapped_column(String, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class MailAccount(Base):
    __tablename__ = "mail_accounts"
    __table_args__ = (UniqueConstraint("provider", "address", name="uq_mail_accounts_provider_address"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: uuid.uuid4().hex)
    provider: Mapped[MailAccountProvider] = mapped_column(
        SqlEnum(
            MailAccountProvider,
            name="mail_account_provider",
            native_enum=False,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    address: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    sync_status: Mapped[MailSyncStatus] = mapped_column(
        SqlEnum(
            MailSyncStatus,
            name="mail_sync_status",
            native_enum=False,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=MailSyncStatus.NEVER_SYNCED,
        server_default=text("'never_synced'"),
        nullable=False,
    )
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    imap_host: Mapped[str | None] = mapped_column(String, nullable=True)
    imap_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    imap_username: Mapped[str | None] = mapped_column(String, nullable=True)
    credential_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    messages: Mapped[list["MailMessage"]] = relationship(
        "MailMessage",
        back_populates="account",
        cascade="all, delete-orphan",
    )


class MailMessage(Base):
    __tablename__ = "mail_messages"
    __table_args__ = (
        UniqueConstraint("account_id", "provider_message_id", name="uq_mail_messages_account_provider_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: uuid.uuid4().hex)
    account_id: Mapped[str] = mapped_column(String, ForeignKey("mail_accounts.id", ondelete="CASCADE"), nullable=False)
    provider_message_id: Mapped[str] = mapped_column(String, nullable=False)
    thread_id: Mapped[str | None] = mapped_column(String, nullable=True)
    sender_email: Mapped[str] = mapped_column(String, nullable=False)
    sender_name: Mapped[str | None] = mapped_column(String, nullable=True)
    recipients_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default=text("'[]'"))
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    snippet: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    unread: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    starred: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    has_attachments: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    focused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    focus_label: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    account: Mapped[MailAccount] = relationship("MailAccount", back_populates="messages")


class MailFocusRule(Base):
    __tablename__ = "mail_focus_rules"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: uuid.uuid4().hex)
    kind: Mapped[MailFocusRuleKind] = mapped_column(
        SqlEnum(
            MailFocusRuleKind,
            name="mail_focus_rule_kind",
            native_enum=False,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    value: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now(), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    actor_ip: Mapped[str | None] = mapped_column(String(50), nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(100), nullable=True)


class SchedulerLeader(Base):
    __tablename__ = "scheduler_leader"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    leader_id: Mapped[str] = mapped_column(String(100), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class StickySession(Base):
    __tablename__ = "sticky_sessions"

    tenant_id: Mapped[str] = mapped_column(
        String(255),
        primary_key=True,
        default=LEGACY_STICKY_TENANT_ID,
        server_default=text(f"'{LEGACY_STICKY_TENANT_ID}'"),
    )
    key: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[StickySessionKind] = mapped_column(
        SqlEnum(
            StickySessionKind,
            name="sticky_session_kind",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        primary_key=True,
        default=StickySessionKind.STICKY_THREAD,
        server_default=text("'sticky_thread'"),
        nullable=False,
    )
    account_id: Mapped[str] = mapped_column(String, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class DashboardSettings(Base):
    __tablename__ = "dashboard_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    sticky_threads_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    upstream_stream_transport: Mapped[str] = mapped_column(
        String,
        default="default",
        server_default=text("'default'"),
        nullable=False,
    )
    prefer_earlier_reset_accounts: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    ignore_five_hour_limit: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    routing_strategy: Mapped[str] = mapped_column(
        String,
        default="high_waterline",
        server_default=text("'high_waterline'"),
        nullable=False,
    )
    openai_cache_affinity_max_age_seconds: Mapped[int] = mapped_column(
        Integer,
        default=1800,
        server_default=text("1800"),
        nullable=False,
    )
    import_without_overwrite: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=true(),
        nullable=False,
    )
    totp_required_on_login: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    bootstrap_token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    bootstrap_token_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    api_key_auth_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )
    totp_secret_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    totp_last_verified_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    http_responses_session_bridge_prompt_cache_idle_ttl_seconds: Mapped[int] = mapped_column(
        Integer,
        default=3600,
        server_default=text("3600"),
        nullable=False,
    )
    http_responses_session_bridge_gateway_safe_mode: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    sticky_reallocation_budget_threshold_pct: Mapped[float] = mapped_column(
        Float,
        default=95.0,
        server_default=text("95.0"),
        nullable=False,
    )
    kyc_routing_enforcement_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=true(),
        nullable=False,
    )
    starred_account_override_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class ApiFirewallAllowlist(Base):
    __tablename__ = "api_firewall_allowlist"

    ip_address: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    key_hash: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    key_prefix: Mapped[str] = mapped_column(String, nullable=False)
    key_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    allowed_models: Mapped[str | None] = mapped_column(Text, nullable=True)
    enforced_model: Mapped[str | None] = mapped_column(String, nullable=True)
    enforced_reasoning_effort: Mapped[str | None] = mapped_column(String, nullable=True)
    enforced_service_tier: Mapped[str | None] = mapped_column(String, nullable=True)
    kyc_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    codex_risk_routing_mode: Mapped[CodexRiskRoutingMode] = mapped_column(
        SqlEnum(
            CodexRiskRoutingMode,
            name="codex_risk_routing_mode",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=CodexRiskRoutingMode.CLASSIFY_ONCE,
        server_default=text("'classify_once'"),
        nullable=False,
    )
    account_assignment_scope_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    limits: Mapped[list["ApiKeyLimit"]] = relationship(
        "ApiKeyLimit",
        back_populates="api_key",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    account_assignments: Mapped[list["ApiKeyAccountAssignment"]] = relationship(
        "ApiKeyAccountAssignment",
        back_populates="api_key",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    allowed_group_assignments: Mapped[list["ApiKeyAllowedGroup"]] = relationship(
        "ApiKeyAllowedGroup",
        back_populates="api_key",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    preferred_group_assignments: Mapped[list["ApiKeyPreferredGroup"]] = relationship(
        "ApiKeyPreferredGroup",
        back_populates="api_key",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class AccountGroupMembership(Base):
    __tablename__ = "account_groups"

    account_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_name: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    account: Mapped["Account"] = relationship("Account", back_populates="group_memberships")


class ApiKeyAccountAssignment(Base):
    __tablename__ = "api_key_accounts"

    api_key_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    account_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    api_key: Mapped["ApiKey"] = relationship("ApiKey", back_populates="account_assignments")
    account: Mapped["Account"] = relationship("Account", back_populates="api_key_assignments")


class ApiKeyAllowedGroup(Base):
    __tablename__ = "api_key_allowed_groups"

    api_key_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_name: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    api_key: Mapped["ApiKey"] = relationship("ApiKey", back_populates="allowed_group_assignments")


class ApiKeyPreferredGroup(Base):
    __tablename__ = "api_key_preferred_groups"

    api_key_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_name: Mapped[str] = mapped_column(String, primary_key=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, server_default=text("100"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    api_key: Mapped["ApiKey"] = relationship("ApiKey", back_populates="preferred_group_assignments")


class LimitType(str, Enum):
    TOTAL_TOKENS = "total_tokens"
    INPUT_TOKENS = "input_tokens"
    OUTPUT_TOKENS = "output_tokens"
    COST_USD = "cost_usd"
    CREDITS = "credits"


class LimitWindow(str, Enum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    FIVE_HOURS = "5h"
    SEVEN_DAYS = "7d"


class ApiKeyLimit(Base):
    __tablename__ = "api_key_limits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        nullable=False,
    )
    limit_type: Mapped[LimitType] = mapped_column(
        SqlEnum(
            LimitType,
            name="limit_type",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    limit_window: Mapped[LimitWindow] = mapped_column(
        SqlEnum(
            LimitWindow,
            name="limit_window",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    max_value: Mapped[int] = mapped_column(BigInteger, nullable=False)
    current_value: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"), nullable=False)
    model_filter: Mapped[str | None] = mapped_column(String, nullable=True)
    reset_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    api_key: Mapped["ApiKey"] = relationship("ApiKey", back_populates="limits")


class ApiKeyUsageReservation(Base):
    __tablename__ = "api_key_usage_reservations"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    api_key_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        nullable=False,
    )
    model: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="reserved")
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cached_input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_microdollars: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    items: Mapped[list["ApiKeyUsageReservationItem"]] = relationship(
        "ApiKeyUsageReservationItem",
        back_populates="reservation",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class ApiKeyUsageReservationItem(Base):
    __tablename__ = "api_key_usage_reservation_items"
    __table_args__ = (UniqueConstraint("reservation_id", "limit_id", name="uq_reservation_limit"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reservation_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("api_key_usage_reservations.id", ondelete="CASCADE"),
        nullable=False,
    )
    limit_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("api_key_limits.id", ondelete="CASCADE"),
        nullable=False,
    )
    limit_type: Mapped[str] = mapped_column(String, nullable=False)
    reserved_delta: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actual_delta: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expected_reset_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    reservation: Mapped[ApiKeyUsageReservation] = relationship(
        "ApiKeyUsageReservation",
        back_populates="items",
    )
    limit: Mapped[ApiKeyLimit] = relationship("ApiKeyLimit")


class RateLimitAttempt(Base):
    __tablename__ = "rate_limit_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now(), nullable=False)
    type: Mapped[str] = mapped_column(String(50), nullable=False)


class CacheInvalidation(Base):
    __tablename__ = "cache_invalidation"

    namespace: Mapped[str] = mapped_column(String(50), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class BridgeRingMember(Base):
    __tablename__ = "bridge_ring_members"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    instance_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    registered_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=func.now())
    last_heartbeat_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=func.now())
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class HttpBridgeSessionState(str, Enum):
    ACTIVE = "active"
    DRAINING = "draining"
    CLOSED = "closed"


class HttpBridgeSessionRecord(Base):
    __tablename__ = "http_bridge_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    session_key_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    session_key_value: Mapped[str] = mapped_column(Text, nullable=False)
    session_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    api_key_scope: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_instance_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    state: Mapped[HttpBridgeSessionState] = mapped_column(
        SqlEnum(
            HttpBridgeSessionState,
            name="http_bridge_session_state",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=HttpBridgeSessionState.ACTIVE,
        server_default=text("'active'"),
        nullable=False,
    )
    account_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    service_tier: Mapped[str | None] = mapped_column(String, nullable=True)
    latest_turn_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    latest_response_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    latest_input_item_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latest_input_full_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=func.now(),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=func.now(),
        server_default=func.now(),
        onupdate=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=func.now(),
        server_default=func.now(),
    )
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    aliases: Mapped[list["HttpBridgeSessionAlias"]] = relationship(
        "HttpBridgeSessionAlias",
        back_populates="session",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint(
            "session_key_kind",
            "session_key_hash",
            "api_key_scope",
            name="uq_http_bridge_sessions_session_key",
        ),
    )


class HttpBridgeSessionAlias(Base):
    __tablename__ = "http_bridge_session_aliases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("http_bridge_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    alias_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    alias_value: Mapped[str] = mapped_column(Text, nullable=False)
    alias_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    api_key_scope: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=func.now(),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=func.now(),
        server_default=func.now(),
        onupdate=func.now(),
    )

    session: Mapped[HttpBridgeSessionRecord] = relationship(
        "HttpBridgeSessionRecord",
        back_populates="aliases",
    )

    __table_args__ = (
        UniqueConstraint(
            "alias_kind",
            "alias_hash",
            "api_key_scope",
            name="uq_http_bridge_session_aliases_alias",
        ),
    )


class CodexSessionPolicy(Base):
    __tablename__ = "codex_session_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_scope: Mapped[str] = mapped_column(String(128), nullable=False)
    root_identity_key: Mapped[str] = mapped_column(String(128), nullable=False)
    codex_risk_routing_mode: Mapped[CodexRiskRoutingMode] = mapped_column(
        SqlEnum(
            CodexRiskRoutingMode,
            name="codex_risk_routing_mode",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=CodexRiskRoutingMode.CLASSIFY_ONCE,
        server_default=text("'classify_once'"),
        nullable=False,
    )
    routing_class: Mapped[CodexSessionRoutingClass] = mapped_column(
        SqlEnum(
            CodexSessionRoutingClass,
            name="codex_session_routing_class",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=CodexSessionRoutingClass.UNESTABLISHED,
        server_default=text("'unestablished'"),
        nullable=False,
    )
    routing_version: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    established_account_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )
    established_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    aliases: Mapped[list["CodexSessionAlias"]] = relationship(
        "CodexSessionAlias",
        back_populates="session_policy",
        cascade="all, delete-orphan",
    )
    thread_activities: Mapped[list["CodexThreadActivity"]] = relationship(
        "CodexThreadActivity",
        back_populates="session_policy",
        cascade="all, delete-orphan",
    )
    turn_decisions: Mapped[list["CodexTurnRiskDecision"]] = relationship(
        "CodexTurnRiskDecision",
        back_populates="session_policy",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint(
            "id",
            "tenant_scope",
            name="uq_codex_session_policy_id_tenant",
        ),
        UniqueConstraint(
            "tenant_scope",
            "root_identity_key",
            name="uq_codex_session_policy_tenant_root",
        ),
    )


class CodexSessionAlias(Base):
    __tablename__ = "codex_session_aliases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    session_policy_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
    )
    tenant_scope: Mapped[str] = mapped_column(String(128), nullable=False)
    alias_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    alias_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )

    session_policy: Mapped[CodexSessionPolicy] = relationship(
        "CodexSessionPolicy",
        back_populates="aliases",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["session_policy_id", "tenant_scope"],
            ["codex_session_policies.id", "codex_session_policies.tenant_scope"],
            name="fk_codex_session_alias_policy_tenant",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_scope",
            "alias_kind",
            "alias_key",
            name="uq_codex_session_alias_tenant_kind_key",
        ),
    )


class CodexThreadActivity(Base):
    __tablename__ = "codex_thread_activities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    session_policy_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("codex_session_policies.id", ondelete="CASCADE"),
        nullable=False,
    )
    thread_identity_key: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_thread_identity_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    thread_source: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[CodexThreadActivityStatus] = mapped_column(
        SqlEnum(
            CodexThreadActivityStatus,
            name="codex_thread_activity_status",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=CodexThreadActivityStatus.RECENTLY_SEEN,
        server_default=text("'recently_seen'"),
        nullable=False,
    )
    activity_generation: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    active_turn_identity_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status_observed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    session_policy: Mapped[CodexSessionPolicy] = relationship(
        "CodexSessionPolicy",
        back_populates="thread_activities",
    )
    turn_decisions: Mapped[list["CodexTurnRiskDecision"]] = relationship(
        "CodexTurnRiskDecision",
        back_populates="thread_activity",
        foreign_keys="CodexTurnRiskDecision.thread_activity_id",
    )

    __table_args__ = (
        UniqueConstraint(
            "id",
            "session_policy_id",
            name="uq_codex_thread_activity_id_session",
        ),
        UniqueConstraint(
            "session_policy_id",
            "thread_identity_key",
            name="uq_codex_thread_activity_session_thread",
        ),
    )


class CodexTurnRiskDecision(Base):
    __tablename__ = "codex_turn_risk_decisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    session_policy_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("codex_session_policies.id", ondelete="CASCADE"),
        nullable=False,
    )
    thread_activity_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
    )
    turn_identity_key: Mapped[str] = mapped_column(String(128), nullable=False)
    content_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[CodexTurnDecisionState] = mapped_column(
        SqlEnum(
            CodexTurnDecisionState,
            name="codex_turn_decision_state",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        default=CodexTurnDecisionState.PENDING,
        server_default=text("'pending'"),
        nullable=False,
    )
    verdict: Mapped[CodexTurnRiskVerdict | None] = mapped_column(
        SqlEnum(
            CodexTurnRiskVerdict,
            name="codex_turn_risk_verdict",
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    classifier_policy_version: Mapped[str] = mapped_column(String(128), nullable=False)
    classifier_model: Mapped[str] = mapped_column(String(255), nullable=False)
    classifier_account_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claim_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    fencing_generation: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        default=func.now(),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    session_policy: Mapped[CodexSessionPolicy] = relationship(
        "CodexSessionPolicy",
        back_populates="turn_decisions",
    )
    thread_activity: Mapped[CodexThreadActivity] = relationship(
        "CodexThreadActivity",
        back_populates="turn_decisions",
        foreign_keys=[thread_activity_id],
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["thread_activity_id", "session_policy_id"],
            ["codex_thread_activities.id", "codex_thread_activities.session_policy_id"],
            name="fk_codex_turn_decision_thread_session",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "session_policy_id",
            "turn_identity_key",
            name="uq_codex_turn_decision_session_turn",
        ),
    )


_PRIMARY_WINDOW_INDEX_EXPR = func.coalesce(UsageHistory.window, literal_column("'primary'"))

Index("idx_usage_recorded_at", UsageHistory.recorded_at)
Index("idx_usage_account_time", UsageHistory.account_id, UsageHistory.recorded_at)
Index(
    "idx_usage_window_account_time",
    _PRIMARY_WINDOW_INDEX_EXPR,
    UsageHistory.account_id,
    UsageHistory.recorded_at,
)
Index(
    "idx_usage_window_account_latest",
    _PRIMARY_WINDOW_INDEX_EXPR,
    UsageHistory.account_id,
    UsageHistory.recorded_at.desc(),
    UsageHistory.id.desc(),
)
Index("idx_accounts_email", Account.email)
Index("idx_api_keys_name", ApiKey.name)
Index("idx_logs_account_time", RequestLog.account_id, RequestLog.requested_at)
Index("idx_logs_requested_at", RequestLog.requested_at)
Index("idx_logs_requested_at_id", RequestLog.requested_at.desc(), RequestLog.id.desc())
Index(
    "idx_logs_requested_at_model_tier",
    RequestLog.requested_at.desc(),
    RequestLog.model,
    RequestLog.service_tier,
)
Index(
    "idx_logs_model_effort_time",
    RequestLog.model,
    RequestLog.reasoning_effort,
    RequestLog.requested_at.desc(),
    RequestLog.id.desc(),
)
Index(
    "idx_logs_status_error_time",
    RequestLog.status,
    RequestLog.error_code,
    RequestLog.requested_at.desc(),
    RequestLog.id.desc(),
)
Index(
    "idx_logs_request_status_api_key_time",
    RequestLog.request_id,
    RequestLog.status,
    RequestLog.api_key_id,
    RequestLog.requested_at.desc(),
    RequestLog.id.desc(),
)
Index(
    "idx_logs_request_status_api_key_session_time",
    RequestLog.request_id,
    RequestLog.status,
    RequestLog.api_key_id,
    RequestLog.session_id,
    RequestLog.requested_at.desc(),
    RequestLog.id.desc(),
)
Index("idx_news_items_section_recorded_at", NewsItem.section, NewsItem.recorded_at.desc())
Index("idx_news_items_section_generated_at", NewsItem.section, NewsItem.generated_at.desc())
Index("idx_news_items_recorded_at", NewsItem.recorded_at.desc())
Index("idx_mail_accounts_provider_address", MailAccount.provider, MailAccount.address)
Index("idx_mail_messages_account_received", MailMessage.account_id, MailMessage.received_at.desc())
Index("idx_mail_messages_received", MailMessage.received_at.desc())
Index("idx_mail_messages_focused_received", MailMessage.focused, MailMessage.received_at.desc())
Index("idx_mail_messages_unread_received", MailMessage.unread, MailMessage.received_at.desc())
Index("idx_mail_focus_rules_kind_value", MailFocusRule.kind, MailFocusRule.value)
Index("idx_sticky_account", StickySession.account_id)
Index("idx_sticky_kind_updated_at", StickySession.kind, StickySession.updated_at.desc())
Index("idx_sticky_tenant_kind_updated_at", StickySession.tenant_id, StickySession.kind, StickySession.updated_at.desc())
Index("idx_api_keys_hash", ApiKey.key_hash)
Index("idx_api_key_accounts_account_id", ApiKeyAccountAssignment.account_id)
Index("idx_account_groups_group_name", AccountGroupMembership.group_name)
Index("idx_api_key_allowed_groups_group_name", ApiKeyAllowedGroup.group_name)
Index("idx_api_key_preferred_groups_group_name", ApiKeyPreferredGroup.group_name)
Index("idx_api_key_limits_key_id", ApiKeyLimit.api_key_id)
Index("idx_api_key_usage_reservations_key_id", ApiKeyUsageReservation.api_key_id)
Index("idx_api_key_usage_reservations_status", ApiKeyUsageReservation.status)
Index("idx_api_key_usage_res_items_reservation_id", ApiKeyUsageReservationItem.reservation_id)
Index("idx_http_bridge_sessions_owner_state", HttpBridgeSessionRecord.owner_instance_id, HttpBridgeSessionRecord.state)
Index("idx_http_bridge_sessions_lease", HttpBridgeSessionRecord.lease_expires_at)
Index("idx_http_bridge_sessions_last_seen", HttpBridgeSessionRecord.last_seen_at.desc())
Index(
    "idx_http_bridge_session_aliases_session_id",
    HttpBridgeSessionAlias.session_id,
)
Index(
    "idx_http_bridge_session_aliases_alias_kind_hash_scope",
    HttpBridgeSessionAlias.alias_kind,
    HttpBridgeSessionAlias.alias_hash,
    HttpBridgeSessionAlias.api_key_scope,
)
Index(
    "idx_codex_session_policy_tenant_last_seen",
    CodexSessionPolicy.tenant_scope,
    CodexSessionPolicy.last_seen_at.desc(),
)
Index(
    "idx_codex_session_policy_active_inventory",
    CodexSessionPolicy.ended_at,
    CodexSessionPolicy.last_seen_at.desc(),
    CodexSessionPolicy.id.desc(),
)
Index("idx_codex_session_policy_routing", CodexSessionPolicy.routing_class)
Index("idx_codex_session_alias_session", CodexSessionAlias.session_policy_id)
Index(
    "idx_codex_thread_activity_session_status",
    CodexThreadActivity.session_policy_id,
    CodexThreadActivity.status,
)
Index("idx_codex_thread_activity_last_seen", CodexThreadActivity.last_seen_at.desc())
Index(
    "idx_codex_turn_decision_session_started",
    CodexTurnRiskDecision.session_policy_id,
    CodexTurnRiskDecision.started_at.desc(),
)
Index(
    "idx_codex_turn_decision_session_latest",
    CodexTurnRiskDecision.session_policy_id,
    CodexTurnRiskDecision.started_at.desc(),
    CodexTurnRiskDecision.id.desc(),
)
Index(
    "idx_codex_turn_decision_state_lease",
    CodexTurnRiskDecision.state,
    CodexTurnRiskDecision.lease_expires_at,
)
Index("idx_codex_turn_decision_thread", CodexTurnRiskDecision.thread_activity_id)
Index("ix_additional_usage_history_account_id", AdditionalUsageHistory.account_id)
Index("ix_additional_usage_history_recorded_at", AdditionalUsageHistory.recorded_at)
Index(
    "ix_rate_limit_attempts_type_key_attempted_at",
    RateLimitAttempt.type,
    RateLimitAttempt.key,
    RateLimitAttempt.attempted_at,
)
Index(
    "ix_additional_usage_history_composite",
    AdditionalUsageHistory.account_id,
    AdditionalUsageHistory.quota_key,
    AdditionalUsageHistory.window,
    AdditionalUsageHistory.recorded_at,
)
Index(
    "ix_additional_usage_quota_window",
    AdditionalUsageHistory.quota_key,
    AdditionalUsageHistory.window,
    AdditionalUsageHistory.account_id,
    AdditionalUsageHistory.recorded_at,
)


class DiscoveredModel(Base):
    __tablename__ = "discovered_models"

    slug: Mapped[str] = mapped_column(String, primary_key=True)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    visibility: Mapped[str] = mapped_column(String, default="list", server_default=text("'list'"), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    service_tiers_json: Mapped[str] = mapped_column(Text, default="[]", server_default=text("'[]'"), nullable=False)
    minimal_client_version: Mapped[str | None] = mapped_column(String, nullable=True)
    context_window: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    is_initial_seed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    last_client_version: Mapped[str | None] = mapped_column(String, nullable=True)


class AccountModelSnapshot(Base):
    __tablename__ = "account_model_snapshots"

    account_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    models_json: Mapped[str] = mapped_column(Text, default="[]", server_default=text("'[]'"), nullable=False)
    client_version: Mapped[str | None] = mapped_column(String, nullable=True)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
