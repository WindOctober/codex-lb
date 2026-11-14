from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="Bash launcher checks")


def _function(path: str, name: str) -> str:
    source = (ROOT / path).read_text()
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}", source, re.MULTILINE | re.DOTALL)
    assert match is not None
    return match.group()


@pytest.mark.parametrize("controller_status", [0, 22])
def test_route_selection_encodes_names_and_propagates_rejection(tmp_path: Path, controller_status: int) -> None:
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    selection = 'Taiwan "quoted" \\ route 台灣\nsecond line'
    script = (
        _function("scripts/ensure-mihomo-proxy.sh", "select_openai_route")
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
select_openai_route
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
