"""Start the optional private, loopback-only account proxy listeners on Linux."""

import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / "var/account-mihomo"
CONFIG = HOME / "config.yaml"
PID = HOME / "pid"
BINARY = Path(os.environ.get("MIHOMO_BIN", "~/.local/opt/clash-verge-rev/usr/bin/verge-mihomo")).expanduser()


def ready(pid: int, ports: set[int]) -> bool:
    try:
        if not Path(f"/proc/{pid}/exe").samefile(BINARY):
            return False
    except FileNotFoundError:
        return False
    sockets = subprocess.check_output(["ss", "-H", "-lntp"], text=True)
    owned = {line.split()[3] for line in sockets.splitlines() if f"pid={pid}," in line}
    return all(f"127.0.0.1:{port}" in owned for port in ports)


def main() -> None:
    # JSON is a subset of YAML. Use it for this dedicated, machine-written configuration.
    config = json.loads(CONFIG.read_text())
    listeners = config["listeners"]
    ports = {item["port"] for item in listeners}
    if (
        not ports
        or len(ports) != len(listeners)
        or any(item["listen"] != "127.0.0.1" or item["type"] != "http" or not item["proxy"] for item in listeners)
    ):
        raise SystemExit("Invalid private account proxy listeners")
    bindings = json.loads(os.environ["CODEX_LB_ACCOUNT_PROXY_PORTS"])
    if not set(bindings.values()) <= ports:
        raise SystemExit("Missing listener for an account proxy binding")
    if PID.exists() and ready(int(PID.read_text()), ports):
        return

    os.umask(0o077)
    with (HOME / "mihomo.log").open("ab") as log:
        process = subprocess.Popen(
            [str(BINARY), "-d", str(HOME), "-f", str(CONFIG)],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        for _ in range(50):
            if process.poll() is not None:
                break
            if ready(process.pid, ports):
                PID.write_text(str(process.pid))
                return
            time.sleep(0.1)
        raise SystemExit("Account proxies failed to start. Check var/account-mihomo/mihomo.log")
    except BaseException:
        process.terminate()
        process.wait(timeout=5)
        raise


if __name__ == "__main__":
    main()
