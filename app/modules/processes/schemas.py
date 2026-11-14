from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from app.modules.shared.schemas import DashboardModel


class ProcessTreeNode(DashboardModel):
    pid: int
    ppid: int
    pgid: int
    sid: int
    state: str
    status_label: str
    started_at: datetime | None = None
    elapsed_seconds: int | None = None
    command_name: str
    command_kind: str
    display_command: str
    role: str
    task_label: str | None = None
    lifecycle_status: str = "running"
    ended_at: datetime | None = None
    read_at: datetime | None = None
    cwd: str | None = None
    repo_path: str | None = None
    children: list[ProcessTreeNode]


class ProcessTreesResponse(DashboardModel):
    collected_at: datetime
    poll_interval_seconds: int
    total_trees: int
    total_processes: int
    trees: list[ProcessTreeNode]


class ProcessTreesClearUnreadResponse(DashboardModel):
    cleared_count: int


ProcessActivityStatus = Literal["inference_active", "recently_seen", "unknown"]
ProcessActivityLifecycle = Literal["running", "ended"]
ProcessActivityKind = Literal["codex_session", "process_tree"]
ProcessActivitySurface = Literal["vscode", "exec"]
ProcessKycRouting = Literal["required", "non_kyc_preferred", "reactive_non_kyc", "unknown"]
ProcessRiskStatus = Literal["ordinary", "risky", "indeterminate", "pending", "failed", "unknown"]


class LogicalSessionThreadActivity(DashboardModel):
    activity_id: str
    parent_activity_id: str | None = None
    display_label: str
    activity_status: ProcessActivityStatus
    status_observed_at: datetime | None = None
    last_seen_at: datetime


class ProcessActivity(DashboardModel):
    activity_id: str
    activity_kind: ProcessActivityKind
    surface: ProcessActivitySurface
    display_label: str
    workspace_label: str | None = None
    activity_status: ProcessActivityStatus
    status_observed_at: datetime | None = None
    last_seen_at: datetime
    lifecycle_status: ProcessActivityLifecycle = "running"
    started_at: datetime | None = None
    ended_at: datetime | None = None
    read_at: datetime | None = None
    kyc_routing: ProcessKycRouting = "unknown"
    risk_status: ProcessRiskStatus = "unknown"
    new_session_required: bool = False
    policy_updated_at: datetime | None = None
    threads: list[LogicalSessionThreadActivity]
    process_tree: ProcessTreeNode | None = None


class ProcessRuntimeDiagnostics(DashboardModel):
    app_servers_observed: int
    app_servers_inspectable: int
    app_servers_uninspectable: int
    logical_sessions_resolved: int


class ProcessActivitiesResponse(DashboardModel):
    collected_at: datetime
    poll_interval_seconds: int
    total_activities: int
    total_processes: int
    logical_sessions: int
    exec_activities: int
    activities: list[ProcessActivity]
    diagnostics: ProcessRuntimeDiagnostics


class CodexSessionNonKycRepairRequest(DashboardModel):
    root_session_id: UUID
    confirmation: Literal["invalidate_upstream_continuity"]


class CodexSessionNonKycRepairResponse(DashboardModel):
    activity_id: str
    routing_class: Literal["non_kyc"]
    risk_status: Literal["ordinary"]
    routing_version: int
    repaired_decision_count: int
    idempotent: bool
    continuity_invalidated: bool
    retired_bridge_sessions: int
    deleted_sticky_bindings: int
