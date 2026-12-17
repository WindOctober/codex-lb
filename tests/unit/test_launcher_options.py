from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="Bash launcher checks")


def _function(path: str, name: str) -> str:
    source = (ROOT / path).read_text()
    closing = r"^PY\n}" if name == "write_runtime_config" else r"^}"
    match = re.search(rf"^{name}\(\) \{{\n.*?{closing}", source, re.MULTILINE | re.DOTALL)
    assert match is not None
    return match.group()


@pytest.mark.parametrize("controller_status", [0, 22])
def test_route_selection_encodes_names_and_propagates_rejection(tmp_path: Path, controller_status: int) -> None:
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    selection = 'Taiwan "quoted" \\ route 台灣\nsecond line'
    script = (
        _function("scripts/ensure-mihomo-proxy.sh", "select_route")
        + """
controller_secret() { printf '' ; }
curl() {
  while (( $# )); do
    if [[ "$1" == "--data" ]]; then
      printf '%s' "$2" >&2
      break
    fi
    shift
  done
  return "$CONTROLLER_STATUS"
}
select_route OpenAI "$OPENAI_SELECTION"
"""
    )
    result = subprocess.run(
        ["bash", "-eu", "-c", script],
        env={
            **os.environ,
            "ROOT_DIR": str(tmp_path),
            "OPENAI_SELECTION": selection,
            "CONTROLLER_URL": "http://invalid.example",
            "CONTROLLER_STATUS": str(controller_status),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == controller_status
    assert json.loads(result.stderr) == {"name": selection}


@pytest.mark.parametrize(
    ("action", "allowed", "expected"), [("start", "false", 0), ("stop", "false", 2), ("stop", "true", 0)]
)
def test_primary_stop_guard_is_strict_only_for_stop(action: str, allowed: str, expected: int) -> None:
    script = _function("switch-codex-lb-caddy.sh", "require_primary_stop_confirmation")
    result = subprocess.run(
        ["bash", "-eu", "-c", script + "\nrequire_primary_stop_confirmation"],
        env={
            **os.environ,
            "ACTION": action,
            "ALLOW_PRIMARY_STOP": allowed,
            "GATEWAY_PORT": "2455",
            "PRIMARY_GATEWAY_PORT": "2455",
            "BACKEND_PORT": "2456",
            "PRIMARY_BACKEND_PORT": "2456",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected


@pytest.mark.parametrize(
    ("group", "status", "calls"),
    [("", 0, []), ("A/B", 0, ["A%2FB", "Google"]), ("A/B", 22, ["A%2FB"])],
)
def test_optional_google_selection(tmp_path: Path, group: str, status: int, calls: list[str]) -> None:
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    launcher = "scripts/ensure-mihomo-proxy.sh"
    script = "\n".join([_function(launcher, "select_route"), _function(launcher, "select_google_route")])
    script += """
controller_secret() { printf ''; }
curl() { echo "${!#}" >&2; return "$STATUS"; }
select_google_route
"""
    result = subprocess.run(
        ["bash", "-eu", "-c", script],
        env={
            **os.environ,
            "ROOT_DIR": str(tmp_path),
            "CONTROLLER_URL": "http://invalid.example",
            "GOOGLE_GROUP_SELECTION": group,
            "GOOGLE_NODE_SELECTION": "example",
            "STATUS": str(status),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (status == 0)
    assert result.stderr.splitlines() == [f"http://invalid.example/proxies/{name}" for name in calls]


@pytest.mark.parametrize("nameserver", ["", "udp://192.0.2.1:53"])
def test_proxy_dns_override_is_optional(tmp_path: Path, nameserver: str) -> None:
    source = tmp_path / "source.yaml"
    target = tmp_path / "runtime.yaml"
    source.write_text("dns:\n  proxy-server-nameserver: [original]\nproxies:\n  - name: mock\n")
    script = _function("scripts/ensure-mihomo-proxy.sh", "write_runtime_config")
    script = script.replace('"$ROOT_DIR/.venv/bin/python"', shlex.quote(sys.executable))
    subprocess.run(
        ["bash", "-eu", "-c", script + "\nwrite_runtime_config"],
        env={
            **os.environ,
            "ROOT_DIR": str(tmp_path),
            "SOURCE_CONFIG": str(source),
            "RUNTIME_CONFIG": str(target),
            "OPENAI_PROBE_URL": "https://invalid.example",
            "MIHOMO_PROXY_SERVER_NAMESERVER": nameserver,
        },
        check=True,
    )
    assert (nameserver or "original") in target.read_text()
