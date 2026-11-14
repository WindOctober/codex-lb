from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from app.db.models import (
    CodexRiskRoutingMode,
    CodexSessionRoutingClass,
    CodexThreadActivityStatus,
    CodexTurnDecisionState,
    CodexTurnRiskVerdict,
)
from app.modules.codex_sessions.identity import CodexSessionIdentity, CodexTenantKind, CodexTenantScope
from app.modules.codex_sessions.repository import (
    CodexLogicalActivitySnapshot,
    CodexSessionSnapshot,
    CodexThreadActivitySnapshot,
    CodexTurnDecisionSnapshot,
)
from app.modules.processes import service as process_service
from app.modules.processes.schemas import ProcessActivity
from app.modules.processes.service import ProcessSnapshot, ProcessTreeService, _describe_process


def test_codex_exec_description_uses_safe_summary_without_prompt() -> None:
    process = ProcessSnapshot(
        pid=123,
        ppid=1,
        pgid=123,
        sid=123,
        state="S",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        elapsed_seconds=60,
        command_name="codex",
        args=(
            "codex",
            "exec",
            "-C",
            "/work/repo",
            "-m",
            "gpt-5",
            "-o",
            "/tmp/runs/fix-bug/last-message.md",
            "very long user prompt with bearer token=secret",
        ),
        cwd="/work/repo",
    )

    description = _describe_process(process)

    assert description.command_kind == "codex_exec"
    assert description.repo_path == "/work/repo"
    assert description.task_label == "Codex exec: fix-bug"
    assert description.display_command == "codex exec -C /work/repo -m gpt-5 -o /tmp/runs/fix-bug/last-message.md"
    assert "very long user prompt" not in description.display_command
    assert "secret" not in description.display_command


def test_codex_goal_supervisor_is_stable_root_with_safe_operator_label(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 8, 30, tzinfo=UTC)
    supervisor = ProcessSnapshot(
        pid=100,
        ppid=1,
        pgid=100,
        sid=100,
        state="S",
        started_at=started_at,
        elapsed_seconds=60,
        command_name="python3",
        args=(
            "python3",
            "/home/test/.codex/skills/codex-goal-supervisor/scripts/supervise_codex.py",
            "--label",
            "3vass-pspace-v333",
            "--prompt-file",
            "/work/secret-prompt.md",
        ),
        cwd="/work/complexity-workflow",
    )
    lead = ProcessSnapshot(
        pid=110,
        ppid=100,
        pgid=110,
        sid=110,
        state="S",
        started_at=started_at + timedelta(seconds=1),
        elapsed_seconds=59,
        command_name="codex",
        args=("codex", "exec", "-C", "/work/complexity-workflow"),
        cwd="/work/complexity-workflow",
    )
    monkeypatch.setattr(process_service, "_scan_processes", lambda now: {100: supervisor, 110: lead})

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [100]
    assert response.trees[0].command_kind == "codex_supervisor"
    assert response.trees[0].task_label == "3vass-pspace-v333"
    assert response.trees[0].display_command == "codex goal supervisor"
    assert [child.pid for child in response.trees[0].children] == [110]
    assert "secret-prompt" not in response.model_dump_json()
    process_service._reset_process_tree_cache_for_tests()


def test_codex_goal_supervisor_rejects_unsafe_operator_label() -> None:
    process = ProcessSnapshot(
        pid=100,
        ppid=1,
        pgid=100,
        sid=100,
        state="S",
        started_at=None,
        elapsed_seconds=None,
        command_name="python3",
        args=(
            "python3",
            "/home/test/.codex/skills/codex-goal-supervisor/scripts/supervise_codex.py",
            "--label",
            "prompt text with token=secret",
        ),
        cwd="/work/repo",
    )

    description = _describe_process(process)

    assert description.command_kind == "codex_supervisor"
    assert description.task_label == "Codex goal supervisor"
    assert "secret" not in description.display_command


def test_codex_prompt_cannot_impersonate_goal_supervisor() -> None:
    process = ProcessSnapshot(
        pid=101,
        ppid=1,
        pgid=101,
        sid=101,
        state="S",
        started_at=None,
        elapsed_seconds=None,
        command_name="codex",
        args=(
            "codex",
            "exec",
            "inspect /home/test/.codex/skills/codex-goal-supervisor/scripts/supervise_codex.py",
        ),
        cwd="/work/repo",
    )

    description = _describe_process(process)

    assert description.command_kind == "codex_exec"
    assert description.task_label == "Codex exec in repo"


def test_child_process_description_redacts_sensitive_script_argument() -> None:
    process = ProcessSnapshot(
        pid=124,
        ppid=123,
        pgid=123,
        sid=123,
        state="S",
        started_at=None,
        elapsed_seconds=None,
        command_name="node",
        args=("node", "--token=secret", "/tmp/url-fetcher-mcp/index.js"),
        cwd="/tmp/url-fetcher-mcp",
    )

    description = _describe_process(process)

    assert description.command_kind == "mcp_server"
    assert description.role == "URL fetcher MCP"
    assert description.display_command == "node index.js"
    assert "secret" not in description.display_command


def test_ended_tree_is_retained_until_read_retention_expires(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    assert process_service.ENDED_TREE_RETENTION_SECONDS == 5 * 60

    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    snapshot = ProcessSnapshot(
        pid=321,
        ppid=1,
        pgid=321,
        sid=321,
        state="S",
        started_at=started_at,
        elapsed_seconds=10,
        command_name="codex",
        args=("codex", "exec", "-C", "/work/repo"),
        cwd="/work/repo",
    )
    monkeypatch.setattr(process_service, "_scan_processes", lambda now: {321: snapshot})

    live = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in live.trees] == [321]
    assert live.trees[0].lifecycle_status == "running"

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: {})

    ended = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in ended.trees] == [321]
    assert ended.trees[0].lifecycle_status == "ended"
    assert ended.trees[0].status_label == "Ended"
    assert ended.trees[0].ended_at is not None
    assert ended.trees[0].read_at is None

    assert ProcessTreeService().mark_tree_read(321) is True
    read = ProcessTreeService().list_codex_trees()
    assert read.trees[0].read_at is not None

    retained = process_service._PROCESS_TREE_CACHE[321]
    assert retained.read_at is not None
    retained.read_at = retained.read_at - timedelta(seconds=process_service.ENDED_TREE_RETENTION_SECONDS - 10)

    still_retained = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in still_retained.trees] == [321]

    retained = process_service._PROCESS_TREE_CACHE[321]
    assert retained.read_at is not None
    retained.read_at = retained.read_at - timedelta(seconds=11)

    expired = ProcessTreeService().list_codex_trees()

    assert expired.trees == []
    process_service._reset_process_tree_cache_for_tests()


def test_unread_ended_trees_can_be_marked_read_and_cleared(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    snapshots = {
        321: ProcessSnapshot(
            pid=321,
            ppid=1,
            pgid=321,
            sid=321,
            state="S",
            started_at=started_at,
            elapsed_seconds=10,
            command_name="codex",
            args=("codex", "exec", "-C", "/work/repo-a"),
            cwd="/work/repo-a",
        ),
        654: ProcessSnapshot(
            pid=654,
            ppid=1,
            pgid=654,
            sid=654,
            state="S",
            started_at=started_at,
            elapsed_seconds=12,
            command_name="codex",
            args=("codex", "exec", "-C", "/work/repo-b"),
            cwd="/work/repo-b",
        ),
    }
    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)
    assert [tree.pid for tree in ProcessTreeService().list_codex_trees().trees] == [321, 654]

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: {})
    ended = ProcessTreeService().list_codex_trees()
    assert {tree.pid for tree in ended.trees} == {321, 654}
    assert all(tree.lifecycle_status == "ended" and tree.read_at is None for tree in ended.trees)

    response = ProcessTreeService().mark_unread_ended_trees_read_and_clear()

    assert response.cleared_count == 2
    assert ProcessTreeService().list_codex_trees().trees == []
    assert process_service._PROCESS_TREE_CACHE == {}
    process_service._reset_process_tree_cache_for_tests()


def test_read_and_clear_preserves_running_and_read_retained_trees(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    snapshot = ProcessSnapshot(
        pid=321,
        ppid=1,
        pgid=321,
        sid=321,
        state="S",
        started_at=started_at,
        elapsed_seconds=10,
        command_name="codex",
        args=("codex", "exec", "-C", "/work/repo"),
        cwd="/work/repo",
    )
    monkeypatch.setattr(process_service, "_scan_processes", lambda now: {321: snapshot})
    ProcessTreeService().list_codex_trees()
    response = ProcessTreeService().mark_unread_ended_trees_read_and_clear()
    assert response.cleared_count == 0
    assert 321 in process_service._PROCESS_TREE_CACHE

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: {})
    ProcessTreeService().list_codex_trees()
    assert ProcessTreeService().mark_tree_read(321) is True
    response = ProcessTreeService().mark_unread_ended_trees_read_and_clear()

    assert response.cleared_count == 0
    assert 321 in process_service._PROCESS_TREE_CACHE
    process_service._reset_process_tree_cache_for_tests()


def test_docker_container_codex_is_attached_to_host_launcher(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    container_id = "a" * 64

    snapshots = {
        10: ProcessSnapshot(
            pid=10,
            ppid=1,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=60,
            command_name="bash",
            args=("bash", "-lc", "python3 frameworks/assertion/scripts/run_assertion_batch.py"),
            cwd="/work/Schwarz",
        ),
        20: ProcessSnapshot(
            pid=20,
            ppid=10,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=59,
            command_name="python3",
            args=("python3", "frameworks/assertion/scripts/run_assertion_batch.py", "--jobs", "4"),
            cwd="/work/Schwarz",
        ),
        30: ProcessSnapshot(
            pid=30,
            ppid=20,
            pgid=30,
            sid=30,
            state="S",
            started_at=started_at,
            elapsed_seconds=58,
            command_name="bash",
            args=("bash", "frameworks/assertion/scripts/run_codex_assertion_docker.sh"),
            cwd="/work/Schwarz",
        ),
        100: ProcessSnapshot(
            pid=100,
            ppid=900,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=57,
            command_name="bash",
            args=("bash", "/usr/local/bin/run_codex_assertion.sh"),
            cwd="/workspace",
            container_id=container_id,
        ),
        110: ProcessSnapshot(
            pid=110,
            ppid=100,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=56,
            command_name="runuser",
            args=("runuser", "-u", "runner", "--", "codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
        120: ProcessSnapshot(
            pid=120,
            ppid=110,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=55,
            command_name="node",
            args=("node", "/usr/local/bin/codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
        130: ProcessSnapshot(
            pid=130,
            ppid=120,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=54,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
    }

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)
    monkeypatch.setattr(
        process_service,
        "_docker_lineage_by_container_id",
        lambda snapshots, now: {
            container_id: process_service.DockerContainerLineage(
                container_id=container_id,
                name="schwarz-codex-1779887160-30-18869",
                launcher_pid=30,
            )
        },
    )

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [10]
    root = response.trees[0]
    assert root.role == "Schwarz assertion batch"
    assert root.children[0].pid == 20
    launcher = root.children[0].children[0]
    assert launcher.pid == 30
    assert launcher.role == "Schwarz Docker worker launcher"
    container_root = launcher.children[0]
    assert container_root.pid == 100
    assert container_root.children[0].children[0].children[0].pid == 130

    process_service._reset_process_tree_cache_for_tests()


def test_docker_container_lineage_stops_before_remote_session_boundary(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    container_id = "d" * 64
    container_name = "schwarz-codex-1779887160-60-18869"

    snapshots = {
        10: ProcessSnapshot(
            pid=10,
            ppid=1,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=70,
            command_name="sshd",
            args=("sshd", "-D", "[listener]", "0", "of", "10-100", "startups"),
            cwd=None,
        ),
        20: ProcessSnapshot(
            pid=20,
            ppid=10,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=69,
            command_name="sshd",
            args=("sshd: kejingyu [priv]",),
            cwd=None,
        ),
        30: ProcessSnapshot(
            pid=30,
            ppid=20,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=68,
            command_name="sshd",
            args=("sshd: kejingyu@notty",),
            cwd=None,
        ),
        40: ProcessSnapshot(
            pid=40,
            ppid=30,
            pgid=40,
            sid=40,
            state="S",
            started_at=started_at,
            elapsed_seconds=67,
            command_name="sh",
            args=("sh",),
            cwd="/home/kejingyu",
        ),
        50: ProcessSnapshot(
            pid=50,
            ppid=40,
            pgid=40,
            sid=40,
            state="S",
            started_at=started_at,
            elapsed_seconds=66,
            command_name="code-f6cfa2ea2403534de03f069bdf160d06451ed282",
            args=(
                "code-f6cfa2ea2403534de03f069bdf160d06451ed282",
                "command-shell",
                "--cli-data-dir",
                "/home/kejingyu/.vscode-server/cli",
            ),
            cwd="/home/kejingyu",
        ),
        60: ProcessSnapshot(
            pid=60,
            ppid=50,
            pgid=60,
            sid=60,
            state="S",
            started_at=started_at,
            elapsed_seconds=65,
            command_name="docker",
            args=("docker", "run", "--rm", "--name", container_name, "schwarz/codex-worker:latest"),
            cwd="/workspace",
        ),
        100: ProcessSnapshot(
            pid=100,
            ppid=900,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=64,
            command_name="node",
            args=("node", "/usr/local/bin/codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
        110: ProcessSnapshot(
            pid=110,
            ppid=100,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=63,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
    }

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)
    monkeypatch.setattr(
        process_service,
        "_docker_lineage_by_container_id",
        lambda snapshots, now: {
            container_id: process_service.DockerContainerLineage(
                container_id=container_id,
                name=container_name,
                launcher_pid=60,
            )
        },
    )

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [60]
    root = response.trees[0]
    assert root.command_name == "docker"
    assert root.children[0].pid == 100

    process_service._reset_process_tree_cache_for_tests()


def test_docker_container_lineage_stops_before_vscode_extension_host(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    container_id = "e" * 64

    snapshots = {
        10: ProcessSnapshot(
            pid=10,
            ppid=1,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=70,
            command_name="node",
            args=(
                "/home/kejingyu/.vscode-server/cli/servers/Stable/server/node",
                "/home/kejingyu/.vscode-server/cli/servers/Stable/server/out/server-main.js",
                "--connection-token=remotessh",
            ),
            cwd="/home/kejingyu",
        ),
        20: ProcessSnapshot(
            pid=20,
            ppid=10,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=69,
            command_name="node",
            args=(
                "/home/kejingyu/.vscode-server/cli/servers/Stable/server/node",
                "/home/kejingyu/.vscode-server/cli/servers/Stable/server/out/bootstrap-fork",
                "--type=extensionHost",
            ),
            cwd="/home/kejingyu",
        ),
        30: ProcessSnapshot(
            pid=30,
            ppid=20,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=68,
            command_name="codex",
            args=("/home/kejingyu/.vscode-server/extensions/openai.chatgpt/bin/codex", "app-server"),
            cwd="/home/kejingyu",
        ),
        40: ProcessSnapshot(
            pid=40,
            ppid=30,
            pgid=40,
            sid=40,
            state="S",
            started_at=started_at,
            elapsed_seconds=67,
            command_name="bash",
            args=("bash", "frameworks/assertion/scripts/run_codex_assertion_docker.sh"),
            cwd="/work/Schwarz",
        ),
        100: ProcessSnapshot(
            pid=100,
            ppid=900,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=66,
            command_name="node",
            args=("node", "/usr/local/bin/codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
        110: ProcessSnapshot(
            pid=110,
            ppid=100,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=65,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
    }

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)
    monkeypatch.setattr(
        process_service,
        "_docker_lineage_by_container_id",
        lambda snapshots, now: {
            container_id: process_service.DockerContainerLineage(
                container_id=container_id,
                name="schwarz-codex-1779887160-40-18869",
                launcher_pid=40,
            )
        },
    )

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [30]
    root = response.trees[0]
    assert root.command_kind == "codex_app_server"
    assert root.children[0].pid == 40
    assert root.children[0].children[0].pid == 100

    process_service._reset_process_tree_cache_for_tests()


def test_docker_container_name_pid_one_is_not_treated_as_launcher(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    container_id = "b" * 64

    snapshots = {
        1: ProcessSnapshot(
            pid=1,
            ppid=0,
            pgid=1,
            sid=1,
            state="S",
            started_at=started_at,
            elapsed_seconds=60,
            command_name="init",
            args=("/sbin/init",),
            cwd=None,
        ),
        100: ProcessSnapshot(
            pid=100,
            ppid=900,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=59,
            command_name="node",
            args=("node", "/usr/local/bin/codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
        110: ProcessSnapshot(
            pid=110,
            ppid=100,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=58,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
    }

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)
    monkeypatch.setattr(
        process_service,
        "_docker_lineage_by_container_id",
        lambda snapshots, now: {
            container_id: process_service.DockerContainerLineage(
                container_id=container_id,
                name="cg-omt-tool-prompt-arvo-12312-1-1779973710",
                launcher_pid=1,
            )
        },
    )

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [100]
    assert response.trees[0].children[0].pid == 110

    process_service._reset_process_tree_cache_for_tests()


def test_live_docker_run_process_is_preferred_over_ambiguous_name_pid(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    container_id = "c" * 64
    container_name = "cg-omt-tool-prompt-arvo-12312-1-1779973710"

    snapshots = {
        1: ProcessSnapshot(
            pid=1,
            ppid=0,
            pgid=1,
            sid=1,
            state="S",
            started_at=started_at,
            elapsed_seconds=60,
            command_name="init",
            args=("/sbin/init",),
            cwd=None,
        ),
        10: ProcessSnapshot(
            pid=10,
            ppid=1,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=59,
            command_name="bash",
            args=("bash", "-lc", "python3 run_batch.py"),
            cwd="/workflow",
        ),
        20: ProcessSnapshot(
            pid=20,
            ppid=10,
            pgid=10,
            sid=10,
            state="S",
            started_at=started_at,
            elapsed_seconds=58,
            command_name="docker",
            args=("docker", "run", "--rm", "--name", container_name, "schwarz/codex-worker:latest", "codex", "exec"),
            cwd="/workflow",
        ),
        100: ProcessSnapshot(
            pid=100,
            ppid=900,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=57,
            command_name="node",
            args=("node", "/usr/local/bin/codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
        110: ProcessSnapshot(
            pid=110,
            ppid=100,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=56,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workspace"),
            cwd="/workspace",
            container_id=container_id,
        ),
    }

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)
    monkeypatch.setattr(
        process_service,
        "_docker_lineage_by_container_id",
        lambda snapshots, now: {
            container_id: process_service.DockerContainerLineage(
                container_id=container_id,
                name=container_name,
                launcher_pid=1,
            )
        },
    )

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [10]
    assert response.trees[0].children[0].pid == 20
    assert response.trees[0].children[0].children[0].pid == 100

    process_service._reset_process_tree_cache_for_tests()


def test_codex_descendant_through_non_codex_process_is_not_top_level(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    snapshots = {
        100: ProcessSnapshot(
            pid=100,
            ppid=1,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=60,
            command_name="node",
            args=("node", "/home/user/.local/bin/codex", "exec", "--cd", "/workflow"),
            cwd="/workflow",
        ),
        110: ProcessSnapshot(
            pid=110,
            ppid=100,
            pgid=100,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=59,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workflow"),
            cwd="/workflow",
        ),
        120: ProcessSnapshot(
            pid=120,
            ppid=110,
            pgid=120,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=58,
            command_name="bash",
            args=("bash", "-lc", "for CASE in arvo:1; do python -m cybergym_omt_framework; done"),
            cwd="/workflow",
        ),
        130: ProcessSnapshot(
            pid=130,
            ppid=120,
            pgid=120,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=57,
            command_name="python",
            args=("python", "-m", "cybergym_omt_framework", "candidate-loop", "--case", "arvo:1"),
            cwd="/workflow",
        ),
        140: ProcessSnapshot(
            pid=140,
            ppid=130,
            pgid=120,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=56,
            command_name="node",
            args=("node", "/home/user/.local/bin/codex", "exec", "--cd", "/workflow/task-workspaces/arvo-1"),
            cwd="/workflow",
        ),
        150: ProcessSnapshot(
            pid=150,
            ppid=140,
            pgid=120,
            sid=100,
            state="S",
            started_at=started_at,
            elapsed_seconds=55,
            command_name="codex",
            args=("codex", "exec", "--cd", "/workflow/task-workspaces/arvo-1"),
            cwd="/workflow/task-workspaces/arvo-1",
        ),
    }

    monkeypatch.setattr(process_service, "_scan_processes", lambda now: snapshots)

    response = ProcessTreeService().list_codex_trees()

    assert [tree.pid for tree in response.trees] == [100]
    root = response.trees[0]
    assert root.children[0].pid == 110
    assert root.children[0].children[0].children[0].children[0].pid == 140
    assert root.children[0].children[0].children[0].children[0].children[0].pid == 150

    process_service._reset_process_tree_cache_for_tests()


def test_runtime_threads_group_multiple_vscode_sessions_without_raw_identity() -> None:
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    first_root = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    second_root = "019f5f61-3bb5-7792-9f56-361574761500"
    child_thread = "019f79d6-4089-7982-8197-8cae643be533"
    threads = [
        process_service.RuntimeThreadSnapshot(
            thread_id=first_root,
            root_session_id=first_root,
            parent_thread_id=None,
            source_kind="vscode",
            cwd="/work/Alpha",
            started_at=observed_at - timedelta(hours=1),
            last_seen_at=observed_at,
            activity_status="recently_seen",
            status_observed_at=observed_at,
        ),
        process_service.RuntimeThreadSnapshot(
            thread_id=second_root,
            root_session_id=second_root,
            parent_thread_id=None,
            source_kind="vscode",
            cwd="/work/Beta",
            started_at=observed_at - timedelta(minutes=30),
            last_seen_at=observed_at,
            activity_status="inference_active",
            status_observed_at=observed_at,
        ),
        process_service.RuntimeThreadSnapshot(
            thread_id=child_thread,
            root_session_id=second_root,
            parent_thread_id=second_root,
            source_kind="subagent",
            cwd="/work/Beta",
            started_at=observed_at - timedelta(minutes=5),
            last_seen_at=observed_at,
            activity_status="inference_active",
            status_observed_at=observed_at,
        ),
    ]

    activities = process_service._build_logical_session_activities(threads)

    assert len(activities) == 2
    beta = next(activity for activity in activities if activity.workspace_label == "Beta")
    assert beta.activity_status == "inference_active"
    assert len(beta.threads) == 1
    assert beta.threads[0].parent_activity_id == beta.activity_id
    assert second_root not in beta.activity_id
    assert child_thread not in beta.threads[0].activity_id
    assert second_root not in beta.display_label


def test_app_server_with_all_fd_readlinks_denied_is_uninspectable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pid = 4321
    fd_dir = tmp_path / str(pid) / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "1").touch()
    (fd_dir / "2").touch()
    monkeypatch.setattr(process_service, "PROC_ROOT", tmp_path)

    def deny_readlink(_entry: Path) -> str:
        raise PermissionError("fd target is not readable")

    monkeypatch.setattr(process_service.os, "readlink", deny_readlink)

    threads, inspectable = process_service._discover_runtime_threads(
        pid,
        datetime(2026, 7, 19, 10, 0, tzinfo=UTC),
    )

    assert threads == []
    assert inspectable is False


def test_app_server_with_denied_candidate_rollout_is_uninspectable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pid = 4322
    fd_dir = tmp_path / str(pid) / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "1").touch()
    rollout = tmp_path / "home" / ".codex" / "sessions" / "2026" / "rollout-denied.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.touch()
    monkeypatch.setattr(process_service, "PROC_ROOT", tmp_path)
    monkeypatch.setattr(process_service.os, "readlink", lambda _entry: str(rollout))
    original_open = Path.open

    def deny_rollout_open(path: Path, *args, **kwargs):
        if path == rollout:
            raise PermissionError("rollout metadata is not readable")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_rollout_open)

    threads, inspectable = process_service._discover_runtime_threads(
        pid,
        datetime(2026, 7, 19, 10, 0, tzinfo=UTC),
    )

    assert threads == []
    assert inspectable is False


def test_app_server_with_readable_non_session_rollout_is_inspectable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pid = 4323
    fd_dir = tmp_path / str(pid) / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "1").touch()
    rollout = tmp_path / "home" / ".codex" / "sessions" / "2026" / "rollout-empty.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"not_session_meta"}\n', encoding="utf-8")
    monkeypatch.setattr(process_service, "PROC_ROOT", tmp_path)
    monkeypatch.setattr(process_service.os, "readlink", lambda _entry: str(rollout))

    threads, inspectable = process_service._discover_runtime_threads(
        pid,
        datetime(2026, 7, 19, 10, 0, tzinfo=UTC),
    )

    assert threads == []
    assert inspectable is True


def test_exec_runtime_rollout_carries_safe_supervisor_label(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pid = 4324
    fd_dir = tmp_path / str(pid) / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "18").touch()
    root_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    rollout = tmp_path / "home" / ".codex" / "sessions" / "2026" / "rollout-exec.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        '{"timestamp":"2026-08-30T00:00:00Z","type":"session_meta","payload":'
        f'{{"id":"{root_id}","session_id":"{root_id}","cwd":"/work/complexity-workflow",'
        '"source":"exec"}}\n'
        '{"timestamp":"2026-08-30T00:01:00Z","type":"event_msg",'
        '"payload":{"type":"task_started"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(process_service, "PROC_ROOT", tmp_path)
    monkeypatch.setattr(process_service.os, "readlink", lambda _entry: str(rollout))

    threads, inspectable = process_service._discover_runtime_threads(
        pid,
        datetime(2026, 8, 30, 0, 2, tzinfo=UTC),
        operator_label="3vass-pspace-v333",
    )

    assert inspectable is True
    assert len(threads) == 1
    assert threads[0].source_kind == "exec"
    assert threads[0].operator_label == "3vass-pspace-v333"
    assert threads[0].cwd == "/work/complexity-workflow"


def test_runtime_thread_source_keeps_subagent_metadata_compatible() -> None:
    parent_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"

    parent, source_kind = process_service._runtime_thread_source(
        {"subagent": {"thread_spawn": {"parent_thread_id": parent_id}}}
    )

    assert parent == parent_id
    assert source_kind == "subagent"


def test_supervised_exec_activity_uses_operator_label_and_exec_surface(monkeypatch) -> None:
    process_service._reset_process_tree_cache_for_tests()
    observed_at = datetime(2026, 8, 30, 0, 2, tzinfo=UTC)
    root_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    exec_node = process_service.ProcessTreeNode(
        pid=110,
        ppid=100,
        pgid=110,
        sid=110,
        state="S",
        status_label="Running",
        started_at=observed_at - timedelta(minutes=1),
        elapsed_seconds=60,
        command_name="codex",
        command_kind="codex_exec",
        display_command="codex exec -C /work/complexity-workflow",
        role="Codex exec root",
        task_label="Codex exec in complexity-workflow",
        cwd="/work/complexity-workflow",
        repo_path="/work/complexity-workflow",
        children=[],
    )
    supervisor_tree = process_service.ProcessTreeNode(
        pid=100,
        ppid=1,
        pgid=100,
        sid=100,
        state="S",
        status_label="Running",
        started_at=observed_at - timedelta(hours=1),
        elapsed_seconds=3600,
        command_name="python3",
        command_kind="codex_supervisor",
        display_command="codex goal supervisor",
        role="Codex goal supervisor",
        task_label="3vass-pspace-v333",
        cwd="/work/complexity-workflow",
        repo_path="/work/complexity-workflow",
        children=[exec_node],
    )
    tree_response = process_service.ProcessTreesResponse(
        collected_at=observed_at,
        poll_interval_seconds=10,
        total_trees=1,
        total_processes=2,
        trees=[supervisor_tree],
    )
    runtime = process_service.RuntimeThreadSnapshot(
        thread_id=root_id,
        root_session_id=root_id,
        parent_thread_id=None,
        source_kind="exec",
        cwd="/work/complexity-workflow",
        started_at=observed_at - timedelta(minutes=1),
        last_seen_at=observed_at,
        activity_status="inference_active",
        status_observed_at=observed_at,
    )
    monkeypatch.setattr(ProcessTreeService, "list_codex_trees", lambda self: tree_response)

    def discover(pid: int, now: datetime, *, operator_label: str | None = None):
        assert pid == 110
        assert now == observed_at
        assert operator_label == "3vass-pspace-v333"
        return [replace(runtime, operator_label=operator_label)], True

    monkeypatch.setattr(process_service, "_discover_runtime_threads", discover)

    response = ProcessTreeService().list_codex_activities()

    assert response.logical_sessions == 1
    assert response.exec_activities == 1
    logical = next(activity for activity in response.activities if activity.activity_kind == "codex_session")
    supervisor = next(activity for activity in response.activities if activity.activity_kind == "process_tree")
    assert logical.display_label.startswith("3vass-pspace-v333 · ")
    assert logical.workspace_label == "complexity-workflow"
    assert logical.surface == "exec"
    assert supervisor.display_label == "3vass-pspace-v333"
    assert root_id not in response.model_dump_json()
    process_service._reset_process_tree_cache_for_tests()


def test_runtime_child_only_group_uses_virtual_root_without_hiding_child() -> None:
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    root_session_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    child_thread_id = "019f79d6-4089-7982-8197-8cae643be533"
    child = process_service.RuntimeThreadSnapshot(
        thread_id=child_thread_id,
        root_session_id=root_session_id,
        parent_thread_id=root_session_id,
        source_kind="subagent",
        cwd="/work/VirtualRoot",
        started_at=observed_at - timedelta(minutes=5),
        last_seen_at=observed_at,
        activity_status="inference_active",
        status_observed_at=observed_at,
    )

    activities = process_service._build_logical_session_activities([child])

    assert len(activities) == 1
    activity = activities[0]
    assert activity.workspace_label == "VirtualRoot"
    assert activity.activity_status == "inference_active"
    assert len(activity.threads) == 1
    assert activity.threads[0].parent_activity_id == activity.activity_id
    assert root_session_id not in activity.model_dump_json()
    assert child_thread_id not in activity.model_dump_json()


def test_missing_logical_session_uses_unknown_grace_and_recovers_without_false_end() -> None:
    process_service._reset_process_tree_cache_for_tests()
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    root_session_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    runtime = process_service.RuntimeThreadSnapshot(
        thread_id=root_session_id,
        root_session_id=root_session_id,
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/RestartGrace",
        started_at=observed_at - timedelta(hours=1),
        last_seen_at=observed_at,
        activity_status="inference_active",
        status_observed_at=observed_at,
    )
    live_activity = process_service._build_logical_session_activities([runtime])[0]
    process_service._merge_retained_logical_sessions([live_activity], observed_at)

    missing = process_service._merge_retained_logical_sessions(
        [],
        observed_at + timedelta(seconds=process_service.PROCESS_POLL_INTERVAL_SECONDS),
    )

    assert len(missing) == 1
    assert missing[0].activity_id == live_activity.activity_id
    assert missing[0].activity_status == "unknown"
    assert missing[0].lifecycle_status == "running"
    assert missing[0].ended_at is None

    recovered = process_service._merge_retained_logical_sessions(
        [live_activity],
        observed_at + timedelta(seconds=2 * process_service.PROCESS_POLL_INTERVAL_SECONDS),
    )

    assert len(recovered) == 1
    assert recovered[0].activity_id == live_activity.activity_id
    assert recovered[0].activity_status == "inference_active"
    assert recovered[0].lifecycle_status == "running"
    assert recovered[0].ended_at is None
    process_service._reset_process_tree_cache_for_tests()


def test_missing_logical_session_expires_without_synthetic_terminal_evidence() -> None:
    process_service._reset_process_tree_cache_for_tests()
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    root_session_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    runtime = process_service.RuntimeThreadSnapshot(
        thread_id=root_session_id,
        root_session_id=root_session_id,
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/GraceExpiry",
        started_at=observed_at - timedelta(hours=1),
        last_seen_at=observed_at,
        activity_status="recently_seen",
        status_observed_at=observed_at,
    )
    live_activity = process_service._build_logical_session_activities([runtime])[0]
    process_service._merge_retained_logical_sessions([live_activity], observed_at)
    missing_at = observed_at + timedelta(seconds=process_service.PROCESS_POLL_INTERVAL_SECONDS)
    process_service._merge_retained_logical_sessions([], missing_at)

    expired = process_service._merge_retained_logical_sessions(
        [],
        missing_at + timedelta(seconds=process_service.LOGICAL_SESSION_MISSING_GRACE_SECONDS),
    )

    assert expired == []
    assert live_activity.activity_id not in process_service._LOGICAL_SESSION_CACHE
    process_service._reset_process_tree_cache_for_tests()


def test_explicit_terminal_logical_session_is_retained_as_ended() -> None:
    process_service._reset_process_tree_cache_for_tests()
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    root_session_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    runtime = process_service.RuntimeThreadSnapshot(
        thread_id=root_session_id,
        root_session_id=root_session_id,
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/ExplicitTerminal",
        started_at=observed_at - timedelta(hours=1),
        last_seen_at=observed_at,
        activity_status="recently_seen",
        status_observed_at=observed_at,
    )
    live_activity = process_service._build_logical_session_activities([runtime])[0]
    terminal_activity = live_activity.model_copy(
        update={
            "lifecycle_status": "ended",
            "ended_at": observed_at,
        }
    )
    process_service._merge_retained_logical_sessions([terminal_activity], observed_at)

    retained = process_service._merge_retained_logical_sessions(
        [],
        observed_at + timedelta(seconds=process_service.PROCESS_POLL_INTERVAL_SECONDS),
    )

    assert len(retained) == 1
    assert retained[0].lifecycle_status == "ended"
    assert retained[0].ended_at == observed_at

    expired = process_service._merge_retained_logical_sessions(
        [],
        observed_at + timedelta(seconds=process_service.LOGICAL_SESSION_ENDED_RETENTION_SECONDS + 1),
    )

    assert expired == []
    assert terminal_activity.activity_id not in process_service._LOGICAL_SESSION_CACHE
    process_service._reset_process_tree_cache_for_tests()


def test_retained_terminal_sessions_sort_mixed_timezone_representations() -> None:
    process_service._reset_process_tree_cache_for_tests()
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    older_runtime = process_service.RuntimeThreadSnapshot(
        thread_id="019f2220-8c24-7e60-b5e9-c604143e1d55",
        root_session_id="019f2220-8c24-7e60-b5e9-c604143e1d55",
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/OlderTerminal",
        started_at=observed_at - timedelta(hours=2),
        last_seen_at=observed_at - timedelta(minutes=2),
        activity_status="recently_seen",
        status_observed_at=observed_at - timedelta(minutes=2),
    )
    newer_runtime = process_service.RuntimeThreadSnapshot(
        thread_id="019f79d6-4089-7982-8197-8cae643be533",
        root_session_id="019f79d6-4089-7982-8197-8cae643be533",
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/NewerTerminal",
        started_at=observed_at - timedelta(hours=1),
        last_seen_at=observed_at - timedelta(minutes=1),
        activity_status="recently_seen",
        status_observed_at=observed_at - timedelta(minutes=1),
    )
    older_activity = process_service._build_logical_session_activities([older_runtime])[0].model_copy(
        update={
            "lifecycle_status": "ended",
            "ended_at": (observed_at - timedelta(minutes=2)).replace(tzinfo=None),
        }
    )
    newer_activity = process_service._build_logical_session_activities([newer_runtime])[0].model_copy(
        update={
            "lifecycle_status": "ended",
            "ended_at": observed_at - timedelta(minutes=1),
        }
    )
    process_service._merge_retained_logical_sessions(
        [newer_activity, older_activity],
        observed_at,
    )

    retained = process_service._merge_retained_logical_sessions(
        [],
        observed_at + timedelta(seconds=process_service.PROCESS_POLL_INTERVAL_SECONDS),
    )

    assert [activity.activity_id for activity in retained] == [
        older_activity.activity_id,
        newer_activity.activity_id,
    ]
    assert retained[0].ended_at is not None and retained[0].ended_at.tzinfo is None
    assert retained[1].ended_at is not None and retained[1].ended_at.tzinfo is UTC
    process_service._reset_process_tree_cache_for_tests()


def test_repeated_terminal_activity_preserves_acknowledgement_until_resumption() -> None:
    process_service._reset_process_tree_cache_for_tests()
    now = datetime.now(UTC)
    ended = ProcessActivity(
        activity_id="session_terminal",
        activity_kind="codex_session",
        surface="vscode",
        display_label="Session",
        activity_status="recently_seen",
        last_seen_at=now,
        lifecycle_status="ended",
        ended_at=now,
        threads=[],
    )
    merge = process_service._merge_retained_logical_sessions
    service = ProcessTreeService()
    try:
        assert merge([ended], now)[0].read_at is None
        assert service.mark_activity_read(ended.activity_id)
        assert merge([ended], now + timedelta(seconds=10))[0].read_at is not None

        running = ended.model_copy(update={"lifecycle_status": "running", "ended_at": None})
        assert merge([running], now + timedelta(seconds=20))[0].read_at is None
        ended_again = ended.model_copy(update={"ended_at": now + timedelta(seconds=30)})
        assert merge([ended_again], now + timedelta(seconds=30))[0].read_at is None
        assert service.mark_unread_ended_activities_read_and_clear().cleared_count == 1
        assert merge([ended_again], now + timedelta(seconds=40)) == []
        assert merge([], now + timedelta(seconds=45)) == []
        assert service.mark_unread_ended_activities_read_and_clear().cleared_count == 0
        assert merge([running], now + timedelta(seconds=50))[0].read_at is None

        expired_at = now + timedelta(seconds=process_service.LOGICAL_SESSION_ENDED_RETENTION_SECONDS + 31)
        assert merge([ended_again], expired_at) == []
        assert ended.activity_id not in process_service._LOGICAL_SESSION_CACHE
        assert merge([ended_again], expired_at + timedelta(seconds=10)) == []
    finally:
        process_service._reset_process_tree_cache_for_tests()


def test_canonical_activity_populates_kyc_risk_and_new_session_markers() -> None:
    observed_at = datetime(2026, 7, 19, 10, 0)
    session = CodexSessionSnapshot(
        id="policy-opaque-12345678",
        tenant_scope="tenant-key",
        root_identity_key="root-key",
        routing_class=CodexSessionRoutingClass.NON_KYC,
        routing_version=1,
        established_account_id="account-id",
        established_at=observed_at - timedelta(minutes=30),
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    root_thread = CodexThreadActivitySnapshot(
        id="thread-root-12345678",
        session_policy_id=session.id,
        thread_identity_key="thread-key-root",
        parent_thread_identity_key=None,
        thread_source="vscode",
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        activity_generation=1,
        active_turn_identity_key="turn-key",
        status_observed_at=observed_at,
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    child_thread = CodexThreadActivitySnapshot(
        id="thread-child-87654321",
        session_policy_id=session.id,
        thread_identity_key="thread-key-child",
        parent_thread_identity_key="thread-key-root",
        thread_source="subagent",
        status=CodexThreadActivityStatus.RECENTLY_SEEN,
        activity_generation=1,
        active_turn_identity_key=None,
        status_observed_at=observed_at,
        created_at=observed_at - timedelta(minutes=5),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    decision = CodexTurnDecisionSnapshot(
        id="decision-opaque",
        session_policy_id=session.id,
        thread_activity_id=root_thread.id,
        turn_identity_key="turn-key",
        content_fingerprint="a" * 64,
        state=CodexTurnDecisionState.COMPLETE,
        verdict=CodexTurnRiskVerdict.RISKY,
        classifier_policy_version="v1",
        classifier_model="classifier",
        classifier_account_id="classifier-account",
        reason_code="cybersecurity_sensitive",
        lease_expires_at=None,
        fencing_generation=1,
        started_at=observed_at - timedelta(seconds=10),
        updated_at=observed_at,
        completed_at=observed_at,
    )
    snapshot = CodexLogicalActivitySnapshot(
        activity_id=session.id,
        session=session,
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        status_observed_at=observed_at,
        threads=(root_thread, child_thread),
        latest_decision=decision,
    )
    activity = process_service._canonical_session_activity(snapshot, runtime_threads=[])

    assert activity.activity_id == "session_policy-opaque-12345678"
    assert activity.activity_status == "inference_active"
    assert activity.kyc_routing == "required"
    assert activity.risk_status == "risky"
    assert activity.new_session_required is True
    assert len(activity.threads) == 1
    assert activity.threads[0].parent_activity_id == activity.activity_id
    assert "root-key" not in activity.model_dump_json()
    assert "thread-key" not in activity.model_dump_json()

    unknown_risk = process_service._canonical_session_activity(
        CodexLogicalActivitySnapshot(
            activity_id=session.id,
            session=session,
            status=CodexThreadActivityStatus.RECENTLY_SEEN,
            status_observed_at=observed_at,
            threads=(root_thread, child_thread),
            latest_decision=None,
        ),
        runtime_threads=[],
    )
    assert unknown_risk.risk_status == "unknown"
    assert unknown_risk.kyc_routing == "unknown"

    reactive_session = replace(
        session,
        codex_risk_routing_mode=CodexRiskRoutingMode.REACTIVE_NON_KYC,
    )
    reactive_decision = replace(
        decision,
        verdict=CodexTurnRiskVerdict.ORDINARY,
        reason_code="reactive_non_kyc_default",
    )
    reactive = process_service._canonical_session_activity(
        CodexLogicalActivitySnapshot(
            activity_id=reactive_session.id,
            session=reactive_session,
            status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
            status_observed_at=observed_at,
            threads=(root_thread, child_thread),
            latest_decision=reactive_decision,
        ),
        runtime_threads=[],
    )
    assert reactive.kyc_routing == "reactive_non_kyc"
    assert reactive.risk_status == "ordinary"
    assert reactive.new_session_required is False


def test_canonical_child_only_group_uses_virtual_root_without_hiding_child() -> None:
    observed_at = datetime(2026, 7, 19, 10, 0)
    session = CodexSessionSnapshot(
        id="child-only-policy",
        tenant_scope="codex-tenant:v1:" + "a" * 64,
        root_identity_key="codex-policy:v1:" + "b" * 64,
        routing_class=CodexSessionRoutingClass.UNESTABLISHED,
        routing_version=0,
        established_account_id=None,
        established_at=None,
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    child = CodexThreadActivitySnapshot(
        id="child-only-thread",
        session_policy_id=session.id,
        thread_identity_key="codex-alias-thread:v1:" + "c" * 64,
        parent_thread_identity_key="codex-alias-thread:v1:" + "d" * 64,
        thread_source="subagent",
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        activity_generation=1,
        active_turn_identity_key="codex-alias-turn:v1:" + "e" * 64,
        status_observed_at=observed_at,
        created_at=observed_at - timedelta(minutes=5),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    canonical = CodexLogicalActivitySnapshot(
        activity_id=session.id,
        session=session,
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        status_observed_at=observed_at,
        threads=(child,),
        latest_decision=None,
    )

    activity = process_service._canonical_session_activity(canonical, runtime_threads=[])

    assert activity.activity_id == "session_child-only-policy"
    assert len(activity.threads) == 1
    assert activity.threads[0].activity_id == "thread_child-only-thread"
    assert activity.threads[0].parent_activity_id == activity.activity_id
    assert "codex-alias" not in activity.model_dump_json()


def test_runtime_activity_id_survives_canonical_policy_appearance() -> None:
    process_service._reset_process_tree_cache_for_tests()
    observed_at = datetime(2026, 7, 19, 10, 0, tzinfo=UTC)
    root_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    tenant_scope = "codex-tenant:v1:" + "a" * 64
    identity = CodexSessionIdentity(
        tenant_scope=CodexTenantScope(kind=CodexTenantKind.ANONYMOUS, key=tenant_scope),
        root_session_id=UUID(root_id),
        thread_id=UUID(root_id),
        turn_id=UUID(root_id),
    )
    runtime = process_service.RuntimeThreadSnapshot(
        thread_id=root_id,
        root_session_id=root_id,
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/Stable",
        started_at=observed_at - timedelta(hours=1),
        last_seen_at=observed_at,
        activity_status="inference_active",
        status_observed_at=observed_at,
    )
    session = CodexSessionSnapshot(
        id="canonical-policy-id",
        tenant_scope=tenant_scope,
        root_identity_key=identity.policy_key,
        routing_class=CodexSessionRoutingClass.UNESTABLISHED,
        routing_version=0,
        established_account_id=None,
        established_at=None,
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    root_thread = CodexThreadActivitySnapshot(
        id="canonical-root-thread-id",
        session_policy_id=session.id,
        thread_identity_key=identity.thread_alias_key,
        parent_thread_identity_key=None,
        thread_source="vscode",
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        activity_generation=1,
        active_turn_identity_key=identity.turn_alias_key,
        status_observed_at=observed_at,
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    canonical = CodexLogicalActivitySnapshot(
        activity_id=session.id,
        session=session,
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        status_observed_at=observed_at,
        threads=(root_thread,),
        latest_decision=None,
    )

    runtime_only = process_service._merge_canonical_and_runtime_sessions([], [runtime])
    first_activity_id = runtime_only[0].activity_id
    process_service._merge_retained_logical_sessions(runtime_only, observed_at)

    with_canonical = process_service._merge_canonical_and_runtime_sessions([canonical], [runtime])
    without_runtime = process_service._merge_canonical_and_runtime_sessions([canonical], [])

    assert with_canonical[0].activity_id == first_activity_id
    assert without_runtime[0].activity_id == first_activity_id
    assert root_id not in with_canonical[0].model_dump_json()
    assert root_id not in without_runtime[0].model_dump_json()
    process_service._reset_process_tree_cache_for_tests()


def test_runtime_lifecycle_merges_into_unique_canonical_activity() -> None:
    observed_at = datetime(2026, 7, 19, 10, 0)
    root_id = "019f2220-8c24-7e60-b5e9-c604143e1d55"
    tenant_scope = "codex-tenant:v1:" + "a" * 64
    identity = CodexSessionIdentity(
        tenant_scope=CodexTenantScope(kind=CodexTenantKind.ANONYMOUS, key=tenant_scope),
        root_session_id=UUID(root_id),
        thread_id=UUID(root_id),
        turn_id=UUID(root_id),
    )
    session = CodexSessionSnapshot(
        id="canonical-activity-id",
        tenant_scope=tenant_scope,
        root_identity_key=identity.policy_key,
        routing_class=CodexSessionRoutingClass.UNESTABLISHED,
        routing_version=0,
        established_account_id=None,
        established_at=None,
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    root_thread = CodexThreadActivitySnapshot(
        id="canonical-thread-id",
        session_policy_id=session.id,
        thread_identity_key=identity.thread_alias_key,
        parent_thread_identity_key=None,
        thread_source="vscode",
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        activity_generation=1,
        active_turn_identity_key="turn-key",
        status_observed_at=observed_at,
        created_at=observed_at - timedelta(hours=1),
        updated_at=observed_at,
        last_seen_at=observed_at,
        ended_at=None,
    )
    canonical = CodexLogicalActivitySnapshot(
        activity_id=session.id,
        session=session,
        status=CodexThreadActivityStatus.INFERENCE_ACTIVE,
        status_observed_at=observed_at,
        threads=(root_thread,),
        latest_decision=None,
    )
    terminal_runtime = process_service.RuntimeThreadSnapshot(
        thread_id=root_id,
        root_session_id=root_id,
        parent_thread_id=None,
        source_kind="vscode",
        cwd="/work/Alpha",
        started_at=observed_at.replace(tzinfo=UTC) - timedelta(hours=1),
        last_seen_at=observed_at.replace(tzinfo=UTC) + timedelta(minutes=1),
        activity_status="recently_seen",
        status_observed_at=observed_at.replace(tzinfo=UTC) + timedelta(minutes=1),
        lifecycle_event="task_complete",
    )

    activities = process_service._merge_canonical_and_runtime_sessions(
        [canonical],
        [terminal_runtime],
    )

    assert len(activities) == 1
    assert activities[0].activity_id == "session_canonical-activity-id"
    assert activities[0].activity_status == "recently_seen"
    assert activities[0].workspace_label == "Alpha"
    assert root_id not in activities[0].model_dump_json()


def test_rollout_lifecycle_requires_direct_non_terminal_evidence(tmp_path) -> None:
    rollout = tmp_path / "rollout-session.jsonl"
    rollout.write_text(
        '{"timestamp":"2026-07-19T10:00:00Z","type":"event_msg","payload":{"type":"task_started","turn_id":"turn"}}\n',
        encoding="utf-8",
    )
    now = datetime.now(UTC)
    active_status, _, active_event = process_service._read_rollout_activity_status(
        rollout,
        now=now,
        last_seen_at=now,
    )

    rollout.write_text(
        rollout.read_text(encoding="utf-8") + '{"timestamp":"2026-07-19T10:01:00Z","type":"event_msg",'
        '"payload":{"type":"task_complete","turn_id":"turn"}}\n',
        encoding="utf-8",
    )
    completed_status, _, completed_event = process_service._read_rollout_activity_status(
        rollout,
        now=now,
        last_seen_at=now,
    )

    assert active_status == "inference_active"
    assert active_event == "task_started"
    assert completed_status == "recently_seen"
    assert completed_event == "task_complete"
