from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, cast
from uuid import UUID

from app.core.utils.time import to_utc_naive
from app.db.models import (
    CodexRiskRoutingMode,
    CodexSessionRoutingClass,
    CodexThreadActivityStatus,
    CodexTurnDecisionState,
)
from app.modules.codex_sessions.identity import CodexSessionIdentity, CodexTenantKind, CodexTenantScope
from app.modules.codex_sessions.repository import (
    CodexLogicalActivitySnapshot,
    CodexSessionSnapshot,
    CodexThreadActivitySnapshot,
    CodexTurnDecisionSnapshot,
)
from app.modules.processes.schemas import (
    LogicalSessionThreadActivity,
    ProcessActivitiesResponse,
    ProcessActivity,
    ProcessActivityLifecycle,
    ProcessActivityStatus,
    ProcessKycRouting,
    ProcessRiskStatus,
    ProcessRuntimeDiagnostics,
    ProcessTreeNode,
    ProcessTreesClearUnreadResponse,
    ProcessTreesResponse,
)

PROCESS_POLL_INTERVAL_SECONDS: Final = 10
ENDED_TREE_RETENTION_SECONDS: Final = 5 * 60
LOGICAL_SESSION_MISSING_GRACE_SECONDS: Final = 3 * PROCESS_POLL_INTERVAL_SECONDS
LOGICAL_SESSION_ENDED_RETENTION_SECONDS: Final = ENDED_TREE_RETENTION_SECONDS
DOCKER_LINEAGE_CACHE_SECONDS: Final = 5
RECENT_SESSION_ACTIVITY_SECONDS: Final = 5 * 60
ROLLOUT_TAIL_BYTES: Final = 4 * 1024 * 1024
PROC_ROOT: Final = Path("/proc")
DOCKER_CONTAINER_ID_PATTERN: Final = re.compile(r"(?:docker[-/]|cri-containerd-)?([0-9a-f]{64})(?:\.scope)?")
DOCKER_LAUNCHER_PID_PATTERN: Final = re.compile(r"-(?P<pid>[1-9][0-9]*)-[^-]+$")
ROLLOUT_LIFECYCLE_PATTERN: Final = re.compile(rb'"type"\s*:\s*"(task_started|task_complete|turn_aborted)"')
SAFE_OPERATOR_LABEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CODEX_GOAL_SUPERVISOR_SCRIPT_SUFFIX: Final = "/codex-goal-supervisor/scripts/supervise_codex.py"
RuntimeLifecycleEvent = Literal["task_started", "task_complete", "turn_aborted"]

STATE_LABELS: Final = {
    "R": "Active",
    "S": "Running",
    "D": "I/O wait",
    "Z": "Zombie",
    "T": "Stopped",
    "t": "Tracing",
    "I": "Running",
}


@dataclass(frozen=True)
class ProcessSnapshot:
    pid: int
    ppid: int
    pgid: int
    sid: int
    state: str
    started_at: datetime | None
    elapsed_seconds: int | None
    command_name: str
    args: tuple[str, ...]
    cwd: str | None
    container_id: str | None = None


@dataclass(frozen=True)
class ProcessDescription:
    command_kind: str
    display_command: str
    role: str
    task_label: str | None
    repo_path: str | None


@dataclass
class RetainedProcessTree:
    tree: ProcessTreeNode
    ended_at: datetime | None = None
    read_at: datetime | None = None


_PROCESS_TREE_CACHE: dict[int, RetainedProcessTree] = {}


@dataclass(frozen=True)
class RuntimeThreadSnapshot:
    thread_id: str
    root_session_id: str
    parent_thread_id: str | None
    source_kind: str
    cwd: str | None
    started_at: datetime | None
    last_seen_at: datetime
    activity_status: ProcessActivityStatus
    status_observed_at: datetime | None
    lifecycle_event: RuntimeLifecycleEvent | None = None
    operator_label: str | None = None


@dataclass(frozen=True)
class _RuntimeThreadInspection:
    thread: RuntimeThreadSnapshot | None
    inspectable: bool


@dataclass
class RetainedLogicalSession:
    activity: ProcessActivity
    ended_at: datetime | None = None
    read_at: datetime | None = None
    missing_since: datetime | None = None
    dismissed: bool = False


_LOGICAL_SESSION_CACHE: dict[str, RetainedLogicalSession] = {}

# Runtime inspection can discover a root session before its durable policy is
# visible to the dashboard query.  Preserve the already-exposed opaque runtime
# activity ID when that policy subsequently appears, including polls where the
# runtime evidence is temporarily unavailable.  Keys and values are both
# prompt-safe opaque identifiers; raw Codex UUIDs are never retained here.
_CANONICAL_LOGICAL_SESSION_ACTIVITY_IDS: dict[str, str] = {}


@dataclass(frozen=True)
class DockerContainerLineage:
    container_id: str
    name: str
    launcher_pid: int | None


@dataclass
class DockerLineageCache:
    expires_at: datetime
    lineage_by_container_id: dict[str, DockerContainerLineage]


_DOCKER_LINEAGE_CACHE: DockerLineageCache | None = None


class ProcessTreeService:
    def list_codex_trees(self) -> ProcessTreesResponse:
        collected_at = datetime.now(UTC)
        snapshots = _scan_processes(collected_at)
        docker_lineage_by_container_id = _docker_lineage_by_container_id(snapshots, collected_at)
        children_by_parent = _build_child_index(snapshots, docker_lineage_by_container_id)
        root_pids = _find_codex_root_pids(snapshots, docker_lineage_by_container_id)
        trees = [_build_node(pid, snapshots, children_by_parent) for pid in root_pids if pid in snapshots]
        trees = _merge_retained_trees(trees, collected_at)
        total_processes = sum(_count_nodes(tree) for tree in trees)
        return ProcessTreesResponse(
            collected_at=collected_at,
            poll_interval_seconds=PROCESS_POLL_INTERVAL_SECONDS,
            total_trees=len(trees),
            total_processes=total_processes,
            trees=trees,
        )

    def list_codex_activities(
        self,
        *,
        canonical_activities: Sequence[CodexLogicalActivitySnapshot] = (),
    ) -> ProcessActivitiesResponse:
        tree_response = self.list_codex_trees()
        app_server_nodes = [
            node
            for tree in tree_response.trees
            for node in _walk_tree(tree)
            if node.command_kind == "codex_app_server" and node.lifecycle_status == "running"
        ]
        exec_runtime_nodes = [
            (node, tree.task_label if tree.command_kind == "codex_supervisor" else None)
            for tree in tree_response.trees
            for node in _walk_tree(tree)
            if node.command_kind == "codex_exec" and node.lifecycle_status == "running"
        ]
        runtime_threads: list[RuntimeThreadSnapshot] = []
        inspectable_app_servers = 0
        for node in app_server_nodes:
            threads, inspectable = _discover_runtime_threads(node.pid, tree_response.collected_at)
            runtime_threads.extend(threads)
            if inspectable:
                inspectable_app_servers += 1
        for node, operator_label in exec_runtime_nodes:
            threads, _ = _discover_runtime_threads(
                node.pid,
                tree_response.collected_at,
                operator_label=operator_label,
            )
            runtime_threads.extend(threads)

        live_logical_sessions = _merge_canonical_and_runtime_sessions(
            canonical_activities,
            runtime_threads,
        )
        logical_sessions = _merge_retained_logical_sessions(
            live_logical_sessions,
            tree_response.collected_at,
        )
        process_activities = [
            _process_tree_activity(tree, tree_response.collected_at)
            for tree in tree_response.trees
            if tree.command_kind != "codex_app_server"
        ]
        activities = sorted(
            [*logical_sessions, *process_activities],
            key=_activity_sort_key,
        )
        return ProcessActivitiesResponse(
            collected_at=tree_response.collected_at,
            poll_interval_seconds=tree_response.poll_interval_seconds,
            total_activities=len(activities),
            total_processes=sum(
                _count_nodes(activity.process_tree)
                for activity in process_activities
                if activity.process_tree is not None
            ),
            logical_sessions=len(logical_sessions),
            exec_activities=len(process_activities),
            activities=activities,
            diagnostics=ProcessRuntimeDiagnostics(
                app_servers_observed=len(app_server_nodes),
                app_servers_inspectable=inspectable_app_servers,
                app_servers_uninspectable=len(app_server_nodes) - inspectable_app_servers,
                logical_sessions_resolved=len(live_logical_sessions),
            ),
        )

    def mark_tree_read(self, pid: int) -> bool:
        retained = _PROCESS_TREE_CACHE.get(pid)
        if retained is None or retained.ended_at is None:
            return False
        read_at = retained.read_at or datetime.now(UTC)
        retained.read_at = read_at
        retained.tree = _with_lifecycle(
            retained.tree,
            lifecycle_status="ended",
            ended_at=retained.ended_at,
            read_at=read_at,
        )
        return True

    def mark_unread_ended_trees_read_and_clear(self) -> ProcessTreesClearUnreadResponse:
        cleared_count = 0
        for pid, retained in list(_PROCESS_TREE_CACHE.items()):
            if retained.ended_at is None or retained.read_at is not None:
                continue
            retained.read_at = datetime.now(UTC)
            del _PROCESS_TREE_CACHE[pid]
            cleared_count += 1
        return ProcessTreesClearUnreadResponse(cleared_count=cleared_count)

    def mark_activity_read(self, activity_id: str) -> bool:
        retained_session = _LOGICAL_SESSION_CACHE.get(activity_id)
        if retained_session is not None and retained_session.ended_at is not None:
            read_at = retained_session.read_at or datetime.now(UTC)
            retained_session.read_at = read_at
            retained_session.activity = retained_session.activity.model_copy(
                update={"read_at": read_at},
            )
            return True

        for pid, retained_tree in _PROCESS_TREE_CACHE.items():
            if _process_activity_id(retained_tree.tree) == activity_id:
                return self.mark_tree_read(pid)
        return False

    def mark_unread_ended_activities_read_and_clear(self) -> ProcessTreesClearUnreadResponse:
        tree_response = self.mark_unread_ended_trees_read_and_clear()
        cleared_count = tree_response.cleared_count
        for activity_id, retained in list(_LOGICAL_SESSION_CACHE.items()):
            if retained.ended_at is None or retained.read_at is not None or retained.dismissed:
                continue
            retained.dismissed = True
            cleared_count += 1
        return ProcessTreesClearUnreadResponse(cleared_count=cleared_count)


def _walk_tree(node: ProcessTreeNode) -> list[ProcessTreeNode]:
    nodes = [node]
    for child in node.children:
        nodes.extend(_walk_tree(child))
    return nodes


def _discover_runtime_threads(
    pid: int,
    now: datetime,
    *,
    operator_label: str | None = None,
) -> tuple[list[RuntimeThreadSnapshot], bool]:
    fd_dir = PROC_ROOT / str(pid) / "fd"
    try:
        entries = list(fd_dir.iterdir())
    except OSError:
        return [], False

    threads_by_id: dict[str, RuntimeThreadSnapshot] = {}
    inspected_paths: set[Path] = set()
    readlink_succeeded = not entries
    inspection_failed = False
    for entry in entries:
        try:
            target = os.readlink(entry)
        except PermissionError:
            inspection_failed = True
            continue
        except OSError:
            continue
        readlink_succeeded = True
        rollout_path = _rollout_path_from_fd_target(target)
        if rollout_path is None or rollout_path in inspected_paths:
            continue
        inspected_paths.add(rollout_path)
        inspection = _read_runtime_thread_snapshot(rollout_path, now)
        if not inspection.inspectable:
            inspection_failed = True
        thread = inspection.thread
        if thread is None:
            continue
        if operator_label is not None:
            thread = replace(thread, operator_label=_safe_operator_label(operator_label))
        existing = threads_by_id.get(thread.thread_id)
        if existing is None or existing.last_seen_at < thread.last_seen_at:
            threads_by_id[thread.thread_id] = thread
    return list(threads_by_id.values()), readlink_succeeded and not inspection_failed


def _rollout_path_from_fd_target(target: str) -> Path | None:
    if target.endswith(" (deleted)"):
        target = target.removesuffix(" (deleted)")
    path = Path(target)
    if not path.is_absolute() or path.suffix != ".jsonl" or not path.name.startswith("rollout-"):
        return None
    if "sessions" not in path.parts or ".codex" not in path.parts:
        return None
    return path


def _read_runtime_thread_snapshot(path: Path, now: datetime) -> _RuntimeThreadInspection:
    try:
        with path.open("rb") as handle:
            first_line = handle.readline(1024 * 1024 + 1)
        stat = path.stat()
    except OSError:
        return _RuntimeThreadInspection(thread=None, inspectable=False)
    if not first_line or len(first_line) > 1024 * 1024:
        return _RuntimeThreadInspection(thread=None, inspectable=True)
    try:
        metadata = json.loads(first_line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _RuntimeThreadInspection(thread=None, inspectable=True)
    if not isinstance(metadata, dict) or metadata.get("type") != "session_meta":
        return _RuntimeThreadInspection(thread=None, inspectable=True)
    payload = metadata.get("payload")
    if not isinstance(payload, dict):
        return _RuntimeThreadInspection(thread=None, inspectable=True)

    thread_id = _valid_uuid(payload.get("id"))
    root_session_id = _valid_uuid(payload.get("session_id"))
    if thread_id is None or root_session_id is None:
        return _RuntimeThreadInspection(thread=None, inspectable=True)
    parent_thread_id, source_kind = _runtime_thread_source(payload.get("source"))
    cwd_value = payload.get("cwd")
    cwd = cwd_value if isinstance(cwd_value, str) and cwd_value else None
    started_at = _parse_datetime(metadata.get("timestamp"))
    last_seen_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    activity_status, status_observed_at, lifecycle_event = _read_rollout_activity_status(
        path,
        now=now,
        last_seen_at=last_seen_at,
    )
    return _RuntimeThreadInspection(
        thread=RuntimeThreadSnapshot(
            thread_id=thread_id,
            root_session_id=root_session_id,
            parent_thread_id=parent_thread_id,
            source_kind=source_kind,
            cwd=cwd,
            started_at=started_at,
            last_seen_at=last_seen_at,
            activity_status=activity_status,
            status_observed_at=status_observed_at,
            lifecycle_event=lifecycle_event,
        ),
        inspectable=True,
    )


def _runtime_thread_source(source: object) -> tuple[str | None, str]:
    if isinstance(source, str) and source in {"vscode", "exec"}:
        return None, source
    if not isinstance(source, dict):
        return None, "unknown"
    source_mapping = cast(Mapping[str, object], source)
    subagent = source_mapping.get("subagent")
    if not isinstance(subagent, Mapping):
        return None, "unknown"
    subagent_mapping = cast(Mapping[str, object], subagent)
    thread_spawn = subagent_mapping.get("thread_spawn")
    if not isinstance(thread_spawn, dict):
        return None, "subagent"
    thread_spawn_mapping = cast(Mapping[str, object], thread_spawn)
    return _valid_uuid(thread_spawn_mapping.get("parent_thread_id")), "subagent"


def _valid_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _read_rollout_activity_status(
    path: Path,
    *,
    now: datetime,
    last_seen_at: datetime,
) -> tuple[ProcessActivityStatus, datetime | None, RuntimeLifecycleEvent | None]:
    try:
        size = path.stat().st_size
        offset = max(0, size - ROLLOUT_TAIL_BYTES)
        with path.open("rb") as handle:
            handle.seek(offset)
            tail = handle.read(ROLLOUT_TAIL_BYTES)
    except OSError:
        return "unknown", None, None

    lines = tail.splitlines()
    if offset > 0 and lines:
        lines = lines[1:]
    for line in reversed(lines):
        if ROLLOUT_LIFECYCLE_PATTERN.search(line) is None:
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        event_type = payload.get("type")
        if event_type not in {"task_started", "task_complete", "turn_aborted"}:
            continue
        observed_at = _parse_datetime(event.get("timestamp"))
        if event_type == "task_started":
            return "inference_active", observed_at or last_seen_at, "task_started"
        return "recently_seen", observed_at or last_seen_at, cast(RuntimeLifecycleEvent, event_type)

    if now - last_seen_at <= timedelta(seconds=RECENT_SESSION_ACTIVITY_SECONDS):
        return "recently_seen", last_seen_at, None
    return "unknown", last_seen_at, None


def _merge_canonical_and_runtime_sessions(
    canonical_activities: Sequence[CodexLogicalActivitySnapshot],
    runtime_threads: list[RuntimeThreadSnapshot],
) -> list[ProcessActivity]:
    runtime_groups = _runtime_threads_by_root(runtime_threads)
    runtime_by_activity_id: dict[str, list[RuntimeThreadSnapshot]] = defaultdict(list)
    matched_runtime_roots: set[str] = set()

    for root_session_id, group in runtime_groups.items():
        matches = [
            activity
            for activity in canonical_activities
            if _runtime_root_matches_session(root_session_id, activity.session)
        ]
        # Runtime metadata has no trustworthy tenant identifier. Refuse to merge an
        # ambiguous raw root across more than one tenant-scoped canonical activity.
        if len(matches) > 1:
            matched_runtime_roots.add(root_session_id)
            _LOGICAL_SESSION_CACHE.pop(_opaque_activity_id("session", root_session_id), None)
            continue
        if not matches:
            continue
        runtime_by_activity_id[matches[0].activity_id].extend(group)
        matched_runtime_roots.add(root_session_id)

    merged = [
        _canonical_session_activity(
            activity,
            runtime_threads=runtime_by_activity_id.get(activity.activity_id, []),
        )
        for activity in canonical_activities
    ]
    unmatched_runtime_threads = [
        thread
        for root_session_id, group in runtime_groups.items()
        if root_session_id not in matched_runtime_roots
        for thread in group
    ]
    merged.extend(_build_logical_session_activities(unmatched_runtime_threads))
    return merged


def _runtime_threads_by_root(
    threads: list[RuntimeThreadSnapshot],
) -> dict[str, list[RuntimeThreadSnapshot]]:
    grouped: dict[str, dict[str, RuntimeThreadSnapshot]] = defaultdict(dict)
    for thread in threads:
        existing = grouped[thread.root_session_id].get(thread.thread_id)
        if existing is None or existing.last_seen_at < thread.last_seen_at:
            grouped[thread.root_session_id][thread.thread_id] = thread
    return {root_session_id: list(thread_map.values()) for root_session_id, thread_map in grouped.items()}


def _runtime_root_matches_session(root_session_id: str, session: CodexSessionSnapshot) -> bool:
    root_id = UUID(root_session_id)
    scope = CodexTenantScope(kind=CodexTenantKind.ANONYMOUS, key=session.tenant_scope)
    identity = CodexSessionIdentity(
        tenant_scope=scope,
        root_session_id=root_id,
        thread_id=root_id,
        turn_id=root_id,
    )
    return identity.policy_key == session.root_identity_key


@dataclass(frozen=True)
class _MergedThreadEvidence:
    status: ProcessActivityStatus
    observed_at: datetime | None
    last_seen_at: datetime


def _canonical_session_activity(
    activity: CodexLogicalActivitySnapshot,
    *,
    runtime_threads: list[RuntimeThreadSnapshot],
) -> ProcessActivity:
    session = activity.session
    canonical_threads = list(activity.threads)
    root_thread = _canonical_root_thread(canonical_threads)
    activity_id = _canonical_session_activity_id(activity, runtime_threads=runtime_threads)
    risk_status = _canonical_risk_status(activity.latest_decision)
    kyc_routing = _canonical_kyc_routing(session, risk_status=risk_status)

    runtime_by_thread_key: dict[str, RuntimeThreadSnapshot] = {}
    for runtime_thread in runtime_threads:
        identity = _runtime_codex_identity(runtime_thread, tenant_scope=session.tenant_scope)
        existing = runtime_by_thread_key.get(identity.thread_alias_key)
        if existing is None or existing.last_seen_at < runtime_thread.last_seen_at:
            runtime_by_thread_key[identity.thread_alias_key] = runtime_thread

    evidence_by_thread_id = {
        thread.id: _merge_thread_evidence(
            thread,
            runtime_by_thread_key.get(thread.thread_identity_key),
        )
        for thread in canonical_threads
    }
    canonical_thread_keys = {thread.thread_identity_key for thread in canonical_threads}
    extra_runtime_threads = [
        thread
        for thread in runtime_threads
        if _runtime_codex_identity(thread, tenant_scope=session.tenant_scope).thread_alias_key
        not in canonical_thread_keys
    ]
    all_evidence = list(evidence_by_thread_id.values()) + [
        _MergedThreadEvidence(
            status=thread.activity_status,
            observed_at=thread.status_observed_at,
            last_seen_at=thread.last_seen_at,
        )
        for thread in extra_runtime_threads
    ]
    if all_evidence:
        activity_status = _aggregate_activity_status_values(item.status for item in all_evidence)
        status_observed_at = _latest_datetime(
            item.observed_at for item in all_evidence if item.status == activity_status
        )
    else:
        activity_status = _canonical_activity_status(activity.status)
        status_observed_at = activity.status_observed_at

    activity_id_by_thread_key = {
        thread.thread_identity_key: (
            activity_id if root_thread is not None and thread.id == root_thread.id else f"thread_{thread.id}"
        )
        for thread in canonical_threads
    }
    extra_activity_id_by_thread_key: dict[str, str] = {}
    for thread in extra_runtime_threads:
        identity = _runtime_codex_identity(thread, tenant_scope=session.tenant_scope)
        extra_activity_id_by_thread_key[identity.thread_alias_key] = _opaque_activity_id(
            "thread",
            identity.thread_alias_key,
        )
    activity_id_by_thread_key.update(extra_activity_id_by_thread_key)

    child_threads = [
        _canonical_thread_activity(
            thread,
            evidence=evidence_by_thread_id[thread.id],
            root_activity_id=activity_id,
            activity_id_by_thread_key=activity_id_by_thread_key,
        )
        for thread in sorted(canonical_threads, key=lambda item: item.created_at)
        if root_thread is None or thread.id != root_thread.id
    ]
    child_threads.extend(
        _runtime_thread_activity_for_canonical_session(
            thread,
            tenant_scope=session.tenant_scope,
            root_activity_id=activity_id,
            activity_id_by_thread_key=activity_id_by_thread_key,
        )
        for thread in sorted(extra_runtime_threads, key=lambda item: item.started_at or item.last_seen_at)
        if thread.thread_id != thread.root_session_id
    )

    runtime_root = next(
        (thread for thread in runtime_threads if thread.thread_id == thread.root_session_id),
        None,
    )
    runtime_representative = runtime_root
    if runtime_representative is None and runtime_threads:
        runtime_representative = min(
            runtime_threads,
            key=lambda thread: thread.started_at or thread.last_seen_at,
        )
    workspace_label = _safe_workspace_label(runtime_representative.cwd if runtime_representative is not None else None)
    operator_label = _runtime_operator_label(runtime_threads)
    last_seen_at = (
        _latest_datetime(
            [
                session.last_seen_at,
                *(thread.last_seen_at for thread in canonical_threads),
                *(thread.last_seen_at for thread in runtime_threads),
            ]
        )
        or session.last_seen_at
    )
    surface = (
        "exec"
        if (root_thread is not None and root_thread.thread_source == "exec")
        or (runtime_representative is not None and runtime_representative.source_kind == "exec")
        else "vscode"
    )
    return ProcessActivity(
        activity_id=activity_id,
        activity_kind="codex_session",
        surface=surface,
        display_label=_session_display_label(workspace_label, activity_id, operator_label=operator_label),
        workspace_label=workspace_label,
        activity_status=activity_status,
        status_observed_at=status_observed_at or session.updated_at,
        last_seen_at=last_seen_at,
        lifecycle_status="ended" if session.ended_at is not None else "running",
        started_at=session.created_at,
        ended_at=session.ended_at,
        kyc_routing=kyc_routing,
        risk_status=risk_status,
        new_session_required=(
            session.routing_class == CodexSessionRoutingClass.NON_KYC and risk_status in {"risky", "indeterminate"}
        ),
        policy_updated_at=session.updated_at,
        threads=child_threads,
    )


def _runtime_codex_identity(
    thread: RuntimeThreadSnapshot,
    *,
    tenant_scope: str,
) -> CodexSessionIdentity:
    scope = CodexTenantScope(kind=CodexTenantKind.ANONYMOUS, key=tenant_scope)
    return CodexSessionIdentity(
        tenant_scope=scope,
        root_session_id=UUID(thread.root_session_id),
        thread_id=UUID(thread.thread_id),
        turn_id=UUID(thread.thread_id),
        parent_thread_id=UUID(thread.parent_thread_id) if thread.parent_thread_id is not None else None,
        thread_source=thread.source_kind,
    )


def _merge_thread_evidence(
    thread: CodexThreadActivitySnapshot,
    runtime: RuntimeThreadSnapshot | None,
) -> _MergedThreadEvidence:
    canonical_status = _canonical_activity_status(thread.status)
    if runtime is None:
        return _MergedThreadEvidence(
            status=canonical_status,
            observed_at=thread.status_observed_at,
            last_seen_at=thread.last_seen_at,
        )

    runtime_observed_at = runtime.status_observed_at or runtime.last_seen_at
    runtime_is_newer = to_utc_naive(runtime_observed_at) > to_utc_naive(thread.status_observed_at)
    if runtime_is_newer and runtime.lifecycle_event is not None:
        status = runtime.activity_status
        observed_at = runtime_observed_at
    elif runtime_is_newer and canonical_status != "inference_active" and runtime.activity_status == "recently_seen":
        status = "recently_seen"
        observed_at = runtime_observed_at
    else:
        status = canonical_status
        observed_at = thread.status_observed_at
    return _MergedThreadEvidence(
        status=status,
        observed_at=observed_at,
        last_seen_at=_latest_datetime([thread.last_seen_at, runtime.last_seen_at]) or thread.last_seen_at,
    )


def _canonical_root_thread(
    threads: list[CodexThreadActivitySnapshot],
) -> CodexThreadActivitySnapshot | None:
    root_candidates = [thread for thread in threads if thread.parent_thread_identity_key is None]
    if root_candidates:
        return min(root_candidates, key=lambda thread: thread.created_at)
    return None


def _canonical_session_activity_id(
    activity: CodexLogicalActivitySnapshot,
    *,
    runtime_threads: list[RuntimeThreadSnapshot],
) -> str:
    mapped_activity_id = _CANONICAL_LOGICAL_SESSION_ACTIVITY_IDS.get(activity.session.root_identity_key)
    if mapped_activity_id is not None:
        return mapped_activity_id

    canonical_activity_id = f"session_{activity.activity_id}"
    if canonical_activity_id in _LOGICAL_SESSION_CACHE:
        return canonical_activity_id

    if runtime_threads:
        runtime_activity_id = _opaque_activity_id(
            "session",
            runtime_threads[0].root_session_id,
        )
        if runtime_activity_id in _LOGICAL_SESSION_CACHE:
            _CANONICAL_LOGICAL_SESSION_ACTIVITY_IDS[activity.session.root_identity_key] = runtime_activity_id
            return runtime_activity_id

    return canonical_activity_id


def _canonical_activity_status(status: CodexThreadActivityStatus) -> ProcessActivityStatus:
    if status == CodexThreadActivityStatus.INFERENCE_ACTIVE:
        return "inference_active"
    if status == CodexThreadActivityStatus.RECENTLY_SEEN:
        return "recently_seen"
    return "unknown"


def _canonical_thread_activity(
    thread: CodexThreadActivitySnapshot,
    *,
    evidence: _MergedThreadEvidence,
    root_activity_id: str,
    activity_id_by_thread_key: dict[str, str],
) -> LogicalSessionThreadActivity:
    activity_id = f"thread_{thread.id}"
    parent_activity_id = root_activity_id
    if thread.parent_thread_identity_key is not None:
        parent_activity_id = activity_id_by_thread_key.get(thread.parent_thread_identity_key, root_activity_id)
    return LogicalSessionThreadActivity(
        activity_id=activity_id,
        parent_activity_id=parent_activity_id,
        display_label=f"Agent · {thread.id[-8:]}",
        activity_status=evidence.status,
        status_observed_at=evidence.observed_at,
        last_seen_at=evidence.last_seen_at,
    )


def _runtime_thread_activity_for_canonical_session(
    thread: RuntimeThreadSnapshot,
    *,
    tenant_scope: str,
    root_activity_id: str,
    activity_id_by_thread_key: dict[str, str],
) -> LogicalSessionThreadActivity:
    identity = _runtime_codex_identity(thread, tenant_scope=tenant_scope)
    activity_id = activity_id_by_thread_key[identity.thread_alias_key]
    parent_activity_id = root_activity_id
    if identity.parent_thread_alias_key is not None:
        parent_activity_id = activity_id_by_thread_key.get(identity.parent_thread_alias_key, root_activity_id)
    return LogicalSessionThreadActivity(
        activity_id=activity_id,
        parent_activity_id=parent_activity_id,
        display_label=f"Agent · {activity_id[-8:]}",
        activity_status=thread.activity_status,
        status_observed_at=thread.status_observed_at,
        last_seen_at=thread.last_seen_at,
    )


def _canonical_risk_status(decision: CodexTurnDecisionSnapshot | None) -> ProcessRiskStatus:
    if decision is None:
        return "unknown"
    if decision.state == CodexTurnDecisionState.PENDING:
        return "pending"
    if decision.verdict is None:
        return "failed"
    return cast(ProcessRiskStatus, decision.verdict.value)


def _canonical_kyc_routing(
    session: CodexSessionSnapshot,
    *,
    risk_status: ProcessRiskStatus,
) -> ProcessKycRouting:
    if session.routing_class == CodexSessionRoutingClass.KYC:
        return "required"
    if session.codex_risk_routing_mode == CodexRiskRoutingMode.REACTIVE_NON_KYC:
        return "reactive_non_kyc"
    if risk_status in {"risky", "indeterminate", "pending", "failed"}:
        return "required"
    if risk_status == "ordinary":
        return "non_kyc_preferred"
    return "unknown"


def _build_logical_session_activities(threads: list[RuntimeThreadSnapshot]) -> list[ProcessActivity]:
    threads_by_root: dict[str, dict[str, RuntimeThreadSnapshot]] = defaultdict(dict)
    for thread in threads:
        existing = threads_by_root[thread.root_session_id].get(thread.thread_id)
        if existing is None or existing.last_seen_at < thread.last_seen_at:
            threads_by_root[thread.root_session_id][thread.thread_id] = thread

    activities: list[ProcessActivity] = []
    for root_session_id, thread_map in threads_by_root.items():
        group = list(thread_map.values())
        root = thread_map.get(root_session_id)
        representative = root or min(group, key=lambda item: item.started_at or item.last_seen_at)
        activity_id = _opaque_activity_id("session", root_session_id)
        workspace_label = _safe_workspace_label(representative.cwd)
        operator_label = _runtime_operator_label(group)
        activity_status = _aggregate_activity_status(group)
        status_observed_at = _latest_datetime(
            thread.status_observed_at for thread in group if thread.activity_status == activity_status
        )
        child_threads = [
            _logical_thread_activity(thread, root_session_id=root_session_id, root_activity_id=activity_id)
            for thread in sorted(group, key=lambda item: item.started_at or item.last_seen_at)
            if root is None or thread.thread_id != root.thread_id
        ]
        activities.append(
            ProcessActivity(
                activity_id=activity_id,
                activity_kind="codex_session",
                surface="exec" if representative.source_kind == "exec" else "vscode",
                display_label=_session_display_label(
                    workspace_label,
                    activity_id,
                    operator_label=operator_label,
                ),
                workspace_label=workspace_label,
                activity_status=activity_status,
                status_observed_at=status_observed_at,
                last_seen_at=max(thread.last_seen_at for thread in group),
                started_at=_earliest_datetime(thread.started_at for thread in group),
                threads=child_threads,
            )
        )
    return activities


def _aggregate_activity_status(threads: list[RuntimeThreadSnapshot]) -> ProcessActivityStatus:
    return _aggregate_activity_status_values(thread.activity_status for thread in threads)


def _aggregate_activity_status_values(statuses: Iterable[ProcessActivityStatus]) -> ProcessActivityStatus:
    observed = set(statuses)
    if "inference_active" in observed:
        return "inference_active"
    if "recently_seen" in observed:
        return "recently_seen"
    return "unknown"


def _logical_thread_activity(
    thread: RuntimeThreadSnapshot,
    *,
    root_session_id: str,
    root_activity_id: str,
) -> LogicalSessionThreadActivity:
    thread_activity_id = _opaque_activity_id("thread", thread.thread_id)
    if thread.parent_thread_id is None or thread.parent_thread_id == root_session_id:
        parent_activity_id = root_activity_id
    else:
        parent_activity_id = _opaque_activity_id("thread", thread.parent_thread_id)
    return LogicalSessionThreadActivity(
        activity_id=thread_activity_id,
        parent_activity_id=parent_activity_id,
        display_label=f"Agent · {thread_activity_id[-8:]}",
        activity_status=thread.activity_status,
        status_observed_at=thread.status_observed_at,
        last_seen_at=thread.last_seen_at,
    )


def _merge_retained_logical_sessions(
    live_activities: list[ProcessActivity],
    now: datetime,
) -> list[ProcessActivity]:
    live_ids = {activity.activity_id for activity in live_activities}
    visible_activities: list[ProcessActivity] = []
    for activity in live_activities:
        terminal_at = activity.ended_at if activity.lifecycle_status == "ended" else None
        if (
            terminal_at is not None
            and (to_utc_naive(now) - to_utc_naive(terminal_at)).total_seconds()
            >= LOGICAL_SESSION_ENDED_RETENTION_SECONDS
        ):
            _LOGICAL_SESSION_CACHE.pop(activity.activity_id, None)
            continue
        previous = _LOGICAL_SESSION_CACHE.get(activity.activity_id)
        same_terminal = (
            previous is not None
            and previous.ended_at is not None
            and terminal_at is not None
            and to_utc_naive(previous.ended_at) == to_utc_naive(terminal_at)
        )
        read_at = previous.read_at if previous is not None and same_terminal else None
        activity = activity.model_copy(update={"read_at": read_at})
        retained = RetainedLogicalSession(
            activity=activity,
            ended_at=terminal_at,
            read_at=read_at,
            dismissed=previous.dismissed if previous is not None and same_terminal else False,
        )
        _LOGICAL_SESSION_CACHE[activity.activity_id] = retained
        if not retained.dismissed:
            visible_activities.append(activity)

    for activity_id, retained in list(_LOGICAL_SESSION_CACHE.items()):
        if activity_id in live_ids:
            continue
        if retained.ended_at is not None:
            terminal_expired = (
                to_utc_naive(now) - to_utc_naive(retained.ended_at)
            ).total_seconds() >= LOGICAL_SESSION_ENDED_RETENTION_SECONDS
            read_retention_expired = (
                retained.read_at is not None
                and (to_utc_naive(now) - to_utc_naive(retained.read_at)).total_seconds() >= ENDED_TREE_RETENTION_SECONDS
            )
            if terminal_expired or read_retention_expired:
                del _LOGICAL_SESSION_CACHE[activity_id]
            continue
        if retained.missing_since is None:
            retained.missing_since = now
            retained.activity = retained.activity.model_copy(
                update={
                    "activity_status": "unknown",
                    "status_observed_at": now,
                    "lifecycle_status": "running",
                    "ended_at": None,
                    "read_at": None,
                }
            )
        if (now - retained.missing_since).total_seconds() >= LOGICAL_SESSION_MISSING_GRACE_SECONDS:
            del _LOGICAL_SESSION_CACHE[activity_id]

    retained_missing_or_ended = [
        retained.activity
        for activity_id, retained in _LOGICAL_SESSION_CACHE.items()
        if activity_id not in live_ids
        and not retained.dismissed
        and (retained.missing_since is not None or retained.ended_at is not None)
    ]
    return visible_activities + sorted(
        retained_missing_or_ended,
        key=lambda activity: to_utc_naive(activity.ended_at or activity.last_seen_at),
    )


def _process_tree_activity(tree: ProcessTreeNode, now: datetime) -> ProcessActivity:
    activity_id = _process_activity_id(tree)
    path = tree.repo_path or tree.cwd
    workspace_label = _safe_workspace_label(path)
    lifecycle_status: ProcessActivityLifecycle = "running" if tree.lifecycle_status == "running" else "ended"
    return ProcessActivity(
        activity_id=activity_id,
        activity_kind="process_tree",
        surface="exec",
        display_label=tree.task_label or tree.role,
        workspace_label=workspace_label,
        activity_status="recently_seen" if tree.lifecycle_status == "running" else "unknown",
        status_observed_at=now if tree.lifecycle_status == "running" else tree.ended_at,
        last_seen_at=tree.ended_at or now,
        lifecycle_status=lifecycle_status,
        started_at=tree.started_at,
        ended_at=tree.ended_at,
        read_at=tree.read_at,
        threads=[],
        process_tree=tree,
    )


def _process_activity_id(tree: ProcessTreeNode) -> str:
    started_at = tree.started_at.isoformat() if tree.started_at is not None else "unknown"
    return _opaque_activity_id("process", f"{tree.pid}:{started_at}:{tree.command_kind}")


def _opaque_activity_id(kind: str, source: str) -> str:
    digest = hashlib.sha256(f"codex-lb:{kind}:{source}".encode()).hexdigest()[:24]
    return f"{kind}_{digest}"


def _safe_workspace_label(path: str | None) -> str | None:
    if path is None or _looks_sensitive(path):
        return None
    label = Path(path).name.strip()
    if not label or any(ord(character) < 32 for character in label):
        return None
    return label[:64]


def _runtime_operator_label(threads: Iterable[RuntimeThreadSnapshot]) -> str | None:
    for thread in threads:
        label = _safe_operator_label(thread.operator_label)
        if label is not None:
            return label
    return None


def _safe_operator_label(value: str | None) -> str | None:
    if value is None or SAFE_OPERATOR_LABEL_PATTERN.fullmatch(value) is None:
        return None
    return value


def _session_display_label(
    workspace_label: str | None,
    activity_id: str,
    *,
    operator_label: str | None = None,
) -> str:
    prefix = _safe_operator_label(operator_label) or workspace_label or "Codex session"
    return f"{prefix} · {activity_id[-8:]}"


def _latest_datetime(values: Iterable[datetime | None]) -> datetime | None:
    present = [value for value in values if value is not None]
    return max(present, key=to_utc_naive) if present else None


def _earliest_datetime(values: Iterable[datetime | None]) -> datetime | None:
    present = [value for value in values if value is not None]
    return min(present, key=to_utc_naive) if present else None


def _activity_sort_key(activity: ProcessActivity) -> tuple[int, int, str]:
    lifecycle_order = 1 if activity.lifecycle_status == "ended" else 0
    status_order = {"inference_active": 0, "recently_seen": 1, "unknown": 2}[activity.activity_status]
    return lifecycle_order, status_order, activity.display_label.lower()


def _merge_retained_trees(live_trees: list[ProcessTreeNode], now: datetime) -> list[ProcessTreeNode]:
    live_pids = {tree.pid for tree in live_trees}
    for tree in live_trees:
        _PROCESS_TREE_CACHE[tree.pid] = RetainedProcessTree(
            tree=_with_lifecycle(tree, lifecycle_status="running", ended_at=None, read_at=None),
        )

    for pid, retained in list(_PROCESS_TREE_CACHE.items()):
        if pid in live_pids:
            continue
        if retained.ended_at is None:
            retained.ended_at = now
            retained.tree = _with_lifecycle(
                retained.tree,
                lifecycle_status="ended",
                ended_at=now,
                read_at=None,
            )
        if retained.read_at is not None and (now - retained.read_at).total_seconds() >= ENDED_TREE_RETENTION_SECONDS:
            del _PROCESS_TREE_CACHE[pid]

    retained_ended = [
        retained.tree
        for pid, retained in _PROCESS_TREE_CACHE.items()
        if pid not in live_pids and retained.ended_at is not None
    ]
    return live_trees + sorted(retained_ended, key=lambda tree: tree.ended_at or now)


def _with_lifecycle(
    node: ProcessTreeNode,
    *,
    lifecycle_status: str,
    ended_at: datetime | None,
    read_at: datetime | None,
) -> ProcessTreeNode:
    is_ended = lifecycle_status == "ended"
    return node.model_copy(
        update={
            "lifecycle_status": lifecycle_status,
            "ended_at": ended_at,
            "read_at": read_at,
            "state": "X" if is_ended else node.state,
            "status_label": "Ended" if is_ended else node.status_label,
            "children": [
                _with_lifecycle(
                    child,
                    lifecycle_status=lifecycle_status,
                    ended_at=ended_at,
                    read_at=read_at,
                )
                for child in node.children
            ],
        }
    )


def _reset_process_tree_cache_for_tests() -> None:
    _PROCESS_TREE_CACHE.clear()
    _LOGICAL_SESSION_CACHE.clear()
    _CANONICAL_LOGICAL_SESSION_ACTIVITY_IDS.clear()
    global _DOCKER_LINEAGE_CACHE
    _DOCKER_LINEAGE_CACHE = None


def _scan_processes(now: datetime) -> dict[int, ProcessSnapshot]:
    boot_time = _read_boot_time()
    clock_ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    snapshots: dict[int, ProcessSnapshot] = {}
    for entry in PROC_ROOT.iterdir():
        if not entry.name.isdecimal():
            continue
        snapshot = _read_process_snapshot(entry, now=now, boot_time=boot_time, clock_ticks=clock_ticks)
        if snapshot is not None:
            snapshots[snapshot.pid] = snapshot
    return snapshots


def _read_boot_time() -> int | None:
    try:
        with (PROC_ROOT / "stat").open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def _read_process_snapshot(
    proc_dir: Path,
    *,
    now: datetime,
    boot_time: int | None,
    clock_ticks: int,
) -> ProcessSnapshot | None:
    pid = int(proc_dir.name)
    try:
        stat_text = (proc_dir / "stat").read_text(encoding="utf-8")
        stat = _parse_stat(pid, stat_text)
    except (OSError, ValueError):
        return None

    args = _read_cmdline(proc_dir)
    command_name = _command_name(args=args, comm=stat.command_name)
    cwd = _read_cwd(proc_dir)
    container_id = _read_container_id(proc_dir)
    started_at = _started_at(boot_time=boot_time, start_ticks=stat.start_ticks, clock_ticks=clock_ticks)
    elapsed_seconds = None if started_at is None else max(0, int((now - started_at).total_seconds()))
    return ProcessSnapshot(
        pid=pid,
        ppid=stat.ppid,
        pgid=stat.pgid,
        sid=stat.sid,
        state=stat.state,
        started_at=started_at,
        elapsed_seconds=elapsed_seconds,
        command_name=command_name,
        args=args,
        cwd=cwd,
        container_id=container_id,
    )


@dataclass(frozen=True)
class _StatFields:
    command_name: str
    state: str
    ppid: int
    pgid: int
    sid: int
    start_ticks: int


def _parse_stat(pid: int, stat_text: str) -> _StatFields:
    prefix = f"{pid} ("
    if not stat_text.startswith(prefix):
        raise ValueError("unexpected stat prefix")
    command_end = stat_text.rfind(")")
    if command_end < len(prefix):
        raise ValueError("unexpected stat command")
    command_name = stat_text[len(prefix) : command_end]
    fields = stat_text[command_end + 2 :].split()
    if len(fields) <= 19:
        raise ValueError("stat payload is too short")
    return _StatFields(
        command_name=command_name,
        state=fields[0],
        ppid=int(fields[1]),
        pgid=int(fields[2]),
        sid=int(fields[3]),
        start_ticks=int(fields[19]),
    )


def _read_cmdline(proc_dir: Path) -> tuple[str, ...]:
    try:
        raw = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return ()
    return tuple(part.decode("utf-8", errors="replace") for part in raw.rstrip(b"\0").split(b"\0") if part)


def _read_cwd(proc_dir: Path) -> str | None:
    try:
        return os.readlink(proc_dir / "cwd")
    except OSError:
        return None


def _read_container_id(proc_dir: Path) -> str | None:
    try:
        cgroup = (proc_dir / "cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    for match in DOCKER_CONTAINER_ID_PATTERN.finditer(cgroup):
        container_id = match.group(1)
        if len(container_id) == 64:
            return container_id
    return None


def _started_at(*, boot_time: int | None, start_ticks: int, clock_ticks: int) -> datetime | None:
    if boot_time is None or clock_ticks <= 0:
        return None
    return datetime.fromtimestamp(boot_time + (start_ticks / clock_ticks), tz=UTC)


def _command_name(*, args: tuple[str, ...], comm: str) -> str:
    if args:
        return Path(args[0]).name
    return comm


def _docker_lineage_by_container_id(
    snapshots: dict[int, ProcessSnapshot],
    now: datetime,
) -> dict[str, DockerContainerLineage]:
    container_ids = {process.container_id for process in snapshots.values() if process.container_id}
    if not container_ids:
        return {}

    global _DOCKER_LINEAGE_CACHE
    if _DOCKER_LINEAGE_CACHE is not None and _DOCKER_LINEAGE_CACHE.expires_at > now:
        return {
            container_id: lineage
            for container_id, lineage in _DOCKER_LINEAGE_CACHE.lineage_by_container_id.items()
            if container_id in container_ids
        }

    lineage_by_container_id = _read_docker_lineage(container_ids)
    _DOCKER_LINEAGE_CACHE = DockerLineageCache(
        expires_at=now + timedelta(seconds=DOCKER_LINEAGE_CACHE_SECONDS),
        lineage_by_container_id=lineage_by_container_id,
    )
    return lineage_by_container_id


def _read_docker_lineage(container_ids: set[str]) -> dict[str, DockerContainerLineage]:
    try:
        completed = subprocess.run(
            ["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if completed.returncode != 0:
        return {}

    lineage_by_container_id: dict[str, DockerContainerLineage] = {}
    for line in completed.stdout.splitlines():
        container_id, separator, name = line.partition("\t")
        if not separator or container_id not in container_ids:
            continue
        lineage_by_container_id[container_id] = DockerContainerLineage(
            container_id=container_id,
            name=name,
            launcher_pid=_extract_launcher_pid_from_container_name(name),
        )
    return lineage_by_container_id


def _extract_launcher_pid_from_container_name(name: str) -> int | None:
    match = DOCKER_LAUNCHER_PID_PATTERN.search(name)
    if match is None:
        return None
    try:
        return int(match.group("pid"))
    except ValueError:
        return None


def _build_child_index(
    snapshots: dict[int, ProcessSnapshot],
    docker_lineage_by_container_id: dict[str, DockerContainerLineage],
) -> dict[int, list[int]]:
    children_by_parent: dict[int, list[int]] = defaultdict(list)
    for process in snapshots.values():
        children_by_parent[process.ppid].append(process.pid)
    _add_docker_lineage_edges(children_by_parent, snapshots, docker_lineage_by_container_id)
    for children in children_by_parent.values():
        children[:] = sorted(set(children))
    return children_by_parent


def _add_docker_lineage_edges(
    children_by_parent: dict[int, list[int]],
    snapshots: dict[int, ProcessSnapshot],
    docker_lineage_by_container_id: dict[str, DockerContainerLineage],
) -> None:
    container_root_pids_by_id = _container_root_pids_by_id(snapshots)
    for container_id, container_root_pids in container_root_pids_by_id.items():
        lineage = docker_lineage_by_container_id.get(container_id)
        if lineage is None:
            continue
        launcher_pid = _verified_docker_launcher_pid(lineage, snapshots)
        if launcher_pid is None:
            continue
        children_by_parent[launcher_pid].extend(container_root_pids)


def _container_root_pids_by_id(snapshots: dict[int, ProcessSnapshot]) -> dict[str, list[int]]:
    root_pids_by_container_id: dict[str, list[int]] = defaultdict(list)
    for process in snapshots.values():
        if process.container_id is None:
            continue
        parent = snapshots.get(process.ppid)
        if parent is not None and parent.container_id == process.container_id:
            continue
        root_pids_by_container_id[process.container_id].append(process.pid)
    return root_pids_by_container_id


def _find_codex_root_pids(
    snapshots: dict[int, ProcessSnapshot],
    docker_lineage_by_container_id: dict[str, DockerContainerLineage],
) -> list[int]:
    root_pids: set[int] = set()
    docker_launcher_pids = _verified_docker_launcher_pids(docker_lineage_by_container_id, snapshots)
    for process in snapshots.values():
        if not _is_codex_process(process):
            continue
        if process.pid in docker_launcher_pids:
            root_pids.add(_ancestor_root_pid(process.pid, snapshots))
            continue
        docker_root_pid = _docker_lineage_root_pid(process, snapshots, docker_lineage_by_container_id)
        if docker_root_pid is not None:
            root_pids.add(docker_root_pid)
            continue
        if _has_codex_ancestor(process, snapshots):
            continue
        root_pids.add(process.pid)
    return sorted(root_pids, key=lambda pid: snapshots[pid].started_at or datetime.min.replace(tzinfo=UTC))


def _has_codex_ancestor(
    process: ProcessSnapshot,
    snapshots: dict[int, ProcessSnapshot],
) -> bool:
    parent_pid = process.ppid
    seen: set[int] = set()
    while parent_pid not in seen:
        seen.add(parent_pid)
        parent = snapshots.get(parent_pid)
        if parent is None:
            return False
        if _is_codex_process(parent):
            return True
        if parent.ppid == parent.pid:
            return False
        parent_pid = parent.ppid
    return False


def _docker_lineage_root_pid(
    process: ProcessSnapshot,
    snapshots: dict[int, ProcessSnapshot],
    docker_lineage_by_container_id: dict[str, DockerContainerLineage],
) -> int | None:
    if process.container_id is None:
        return None
    lineage = docker_lineage_by_container_id.get(process.container_id)
    if lineage is None:
        return None
    launcher_pid = _verified_docker_launcher_pid(lineage, snapshots)
    if launcher_pid is None:
        return None
    return _ancestor_root_pid(launcher_pid, snapshots)


def _verified_docker_launcher_pid(
    lineage: DockerContainerLineage,
    snapshots: dict[int, ProcessSnapshot],
) -> int | None:
    docker_run_pid = _live_docker_run_pid(lineage, snapshots)
    if docker_run_pid is not None:
        return docker_run_pid

    launcher_pid = lineage.launcher_pid
    if launcher_pid is None or launcher_pid <= 1:
        return None
    launcher = snapshots.get(launcher_pid)
    if launcher is None or not _is_known_container_launcher(launcher, lineage.name):
        return None
    return launcher_pid


def _verified_docker_launcher_pids(
    docker_lineage_by_container_id: dict[str, DockerContainerLineage],
    snapshots: dict[int, ProcessSnapshot],
) -> set[int]:
    return {
        launcher_pid
        for lineage in docker_lineage_by_container_id.values()
        if (launcher_pid := _verified_docker_launcher_pid(lineage, snapshots)) is not None
    }


def _live_docker_run_pid(
    lineage: DockerContainerLineage,
    snapshots: dict[int, ProcessSnapshot],
) -> int | None:
    matching_pids = [
        process.pid for process in snapshots.values() if _is_docker_run_for_container(process, lineage.name)
    ]
    return min(matching_pids) if matching_pids else None


def _is_docker_run_for_container(process: ProcessSnapshot, container_name: str) -> bool:
    args = process.args
    if not args or Path(args[0]).name != "docker" or "run" not in args:
        return False
    for index, arg in enumerate(args):
        if arg == "--name" and index + 1 < len(args) and args[index + 1] == container_name:
            return True
        if arg == f"--name={container_name}":
            return True
    return False


def _is_known_container_launcher(process: ProcessSnapshot, container_name: str) -> bool:
    joined = " ".join(process.args).lower()
    if "run_codex_assertion_docker.sh" in joined:
        return True
    return _is_docker_run_for_container(process, container_name)


def _ancestor_root_pid(pid: int, snapshots: dict[int, ProcessSnapshot]) -> int:
    current = pid
    seen: set[int] = set()
    while current not in seen:
        seen.add(current)
        process = snapshots.get(current)
        if process is None:
            break
        parent = snapshots.get(process.ppid)
        if parent is None or process.ppid == 1:
            return current
        if _is_ancestor_boundary(parent, snapshots):
            return current
        current = process.ppid
    return pid


def _is_ancestor_boundary(process: ProcessSnapshot, snapshots: dict[int, ProcessSnapshot]) -> bool:
    if _is_sshd_boundary(process) or _is_vscode_remote_boundary(process):
        return True
    if not _is_shell_boundary_candidate(process):
        return False
    parent = snapshots.get(process.ppid)
    return parent is not None and (_is_sshd_boundary(parent) or _is_vscode_remote_boundary(parent))


def _is_sshd_boundary(process: ProcessSnapshot) -> bool:
    command_name = process.command_name.lower()
    joined = " ".join(process.args).lower()
    return command_name == "sshd" or joined.startswith("sshd:")


def _is_vscode_remote_boundary(process: ProcessSnapshot) -> bool:
    command_name = process.command_name.lower()
    joined = " ".join(process.args).lower()
    if command_name.startswith("code-") and "command-shell" in joined:
        return True
    return ".vscode-server" in joined and (
        "bootstrap-fork" in joined or "command-shell" in joined or "server-main.js" in joined
    )


def _is_shell_boundary_candidate(process: ProcessSnapshot) -> bool:
    return process.command_name.lower() in {"bash", "sh", "zsh", "fish"}


def _build_node(
    pid: int,
    snapshots: dict[int, ProcessSnapshot],
    children_by_parent: dict[int, list[int]],
) -> ProcessTreeNode:
    process = snapshots[pid]
    description = _describe_process(process)
    return ProcessTreeNode(
        pid=process.pid,
        ppid=process.ppid,
        pgid=process.pgid,
        sid=process.sid,
        state=process.state,
        status_label=STATE_LABELS.get(process.state, process.state),
        started_at=process.started_at,
        elapsed_seconds=process.elapsed_seconds,
        command_name=process.command_name,
        command_kind=description.command_kind,
        display_command=description.display_command,
        role=description.role,
        task_label=description.task_label,
        cwd=process.cwd,
        repo_path=description.repo_path,
        children=[
            _build_node(child_pid, snapshots, children_by_parent)
            for child_pid in children_by_parent.get(pid, [])
            if child_pid in snapshots
        ],
    )


def _count_nodes(node: ProcessTreeNode) -> int:
    return 1 + sum(_count_nodes(child) for child in node.children)


def _is_codex_process(process: ProcessSnapshot) -> bool:
    args = process.args
    joined = " ".join(args).lower()
    command_name = process.command_name.lower()
    if _is_codex_goal_supervisor(process):
        return True
    if command_name == "codex":
        return True
    if _arg_contains(args, "/codex") and (" exec" in joined or "app-server" in joined):
        return True
    if "codex-cli" in joined or "@openai/codex" in joined:
        return True
    return False


def _describe_process(process: ProcessSnapshot) -> ProcessDescription:
    args = process.args
    repo_path = _extract_repo_path(process)
    model = _flag_value(args, "-m", "--model")
    output_path = _flag_value(args, "-o", "--output-last-message")

    if _is_codex_goal_supervisor(process):
        operator_label = _safe_operator_label(_flag_value(args, "--label", "--label"))
        return ProcessDescription(
            command_kind="codex_supervisor",
            display_command="codex goal supervisor",
            role="Codex goal supervisor",
            task_label=operator_label or "Codex goal supervisor",
            repo_path=repo_path,
        )

    if _is_codex_app_server(process):
        return ProcessDescription(
            command_kind="codex_app_server",
            display_command="codex app-server",
            role="Vscode Codex APP",
            task_label="Vscode Codex APP",
            repo_path=repo_path,
        )

    if _is_codex_exec(process):
        command_parts = ["codex exec"]
        if repo_path:
            command_parts.append(f"-C {_safe_path_label(repo_path)}")
        if model:
            command_parts.append(f"-m {model}")
        if output_path:
            command_parts.append(f"-o {_safe_path_label(output_path)}")
        return ProcessDescription(
            command_kind="codex_exec",
            display_command=" ".join(command_parts),
            role="Codex exec root",
            task_label=_codex_exec_task_label(repo_path=repo_path, output_path=output_path),
            repo_path=repo_path,
        )

    command_kind, role = _classify_child_process(process)
    return ProcessDescription(
        command_kind=command_kind,
        display_command=_safe_display_command(process),
        role=role,
        task_label=role,
        repo_path=repo_path,
    )


def _is_codex_app_server(process: ProcessSnapshot) -> bool:
    return "app-server" in process.args


def _is_codex_goal_supervisor(process: ProcessSnapshot) -> bool:
    return (
        process.command_name.lower() in {"python", "python3"}
        and len(process.args) >= 2
        and process.args[1].endswith(CODEX_GOAL_SUPERVISOR_SCRIPT_SUFFIX)
    )


def _is_codex_exec(process: ProcessSnapshot) -> bool:
    return "exec" in process.args or " codex exec" in f" {' '.join(process.args).lower()}"


def _classify_child_process(process: ProcessSnapshot) -> tuple[str, str]:
    joined = " ".join(process.args).lower()
    command_name = process.command_name.lower()
    if "run_assertion_batch.py" in joined:
        return "workflow_runner", "Schwarz assertion batch"
    if "run_codex_assertion_docker.sh" in joined:
        return "docker_launcher", "Schwarz Docker worker launcher"
    if "run_codex_assertion.sh" in joined:
        return "docker_worker", "Schwarz Docker worker"
    if command_name in {"containerd-shim", "containerd-shim-runc-v2"}:
        return "container_runtime", "Container runtime"
    if command_name == "runuser":
        return "user_switch", "Worker user switch"
    if "url-fetcher" in joined:
        return "mcp_server", "URL fetcher MCP"
    if "google" in joined and "sheet" in joined:
        return "mcp_server", "Google Sheets MCP"
    if "notion" in joined:
        return "mcp_server", "Notion MCP"
    if "mcp" in joined:
        return "mcp_server", "MCP server"
    if command_name in {"bash", "sh", "zsh", "fish"}:
        return "shell", "Shell"
    if command_name in {"node", "bun", "npm", "npx"}:
        return "node", "Node runtime"
    if command_name in {"python", "python3"}:
        return "python", "Python runtime"
    return "process", process.command_name


def _extract_repo_path(process: ProcessSnapshot) -> str | None:
    explicit_path = _flag_value(process.args, "-C", "--cd")
    if explicit_path:
        return explicit_path
    return process.cwd


def _flag_value(args: tuple[str, ...], short_flag: str, long_flag: str) -> str | None:
    for index, arg in enumerate(args):
        if arg in {short_flag, long_flag} and index + 1 < len(args):
            return args[index + 1]
        for flag in (short_flag, long_flag):
            prefix = f"{flag}="
            if arg.startswith(prefix):
                return arg[len(prefix) :]
    return None


def _codex_exec_task_label(*, repo_path: str | None, output_path: str | None) -> str:
    if output_path:
        output = Path(output_path)
        run_name = output.parent.name if output.name else output.name
        if run_name and run_name not in {".", ""}:
            return f"Codex exec: {run_name}"
    if repo_path:
        return f"Codex exec in {Path(repo_path).name}"
    return "Codex exec"


def _safe_display_command(process: ProcessSnapshot) -> str:
    if not process.args:
        return process.command_name
    executable = Path(process.args[0]).name
    script = _first_non_sensitive_script(process.args[1:])
    if script:
        return f"{executable} {script}"
    return executable


def _first_non_sensitive_script(args: tuple[str, ...]) -> str | None:
    for arg in args:
        if not arg or arg.startswith("-"):
            continue
        if _looks_sensitive(arg):
            continue
        if not _looks_like_script_path(arg):
            continue
        name = Path(arg).name
        if name:
            return name
    return None


def _looks_like_script_path(value: str) -> bool:
    suffixes = (".cjs", ".js", ".mjs", ".py", ".sh", ".ts")
    return "/" in value or value.endswith(suffixes)


def _safe_path_label(path: str) -> str:
    if _looks_sensitive(path):
        return "[redacted]"
    return path


def _looks_sensitive(value: str) -> bool:
    lowered = value.lower()
    sensitive_markers = (
        "authorization",
        "bearer ",
        "x-access-token",
        "api_key",
        "apikey",
        "token=",
        "password",
        "secret",
    )
    return any(marker in lowered for marker in sensitive_markers)


def _arg_contains(args: tuple[str, ...], needle: str) -> bool:
    return any(needle in arg.lower() for arg in args)
