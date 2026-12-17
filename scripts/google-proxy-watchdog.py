#!/usr/bin/env python3
"""Continuous Google (Antigravity) proxy health & idle-keepalive watchdog for Mihomo.

Monitors `daily-cloudcode-pa.googleapis.com` over the active Mihomo `Google` route using
a single persistent raw TLS socket across real silent intervals (45s / 70s) to detect
intermediate NAT/Trojan idle drops (`EOF`) and half-open zombie stalls (`TimeoutError`)
that short Clash url-tests miss. On repeated failure, hot-switches the `Google` route
to the healthiest verified Taiwan/Singapore/US candidate without touching `OpenAI`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import signal
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

import yaml

DEFAULT_RUNTIME_CFG = pathlib.Path("/tmp/codex-lb-mihomo.yaml")
DEFAULT_CONTROLLER_URL = "http://127.0.0.1:9097"
DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 7897
DEFAULT_TARGET_HOST = "daily-cloudcode-pa.googleapis.com"
DEFAULT_TARGET_URL = f"https://{DEFAULT_TARGET_HOST}/"

# Priority-ordered Google-compatible candidates (verified against 95s idle keep-alive;
# excludes HK due to Google AI geo-restrictions and JP/US 01-03 due to <65s idle drops).
DEFAULT_CANDIDATES: list[tuple[str, str]] = [
    ("TW", "🇨🇳 Taiwan | 02"),
    ("TW", "🇨🇳 Taiwan | 06"),
    ("TW", "🇨🇳 Taiwan | 01"),
    ("SG", "🇸🇬 Singapore | 01"),
    ("SG", "🇸🇬 Singapore | 02"),
    ("SG", "🇸🇬 Singapore | 03"),
    ("SG", "🇸🇬 Singapore | 06"),
    ("TW", "🇨🇳 Taiwan | 04"),
    ("TW", "🇨🇳 Taiwan | 05"),
    ("TW", "🇨🇳 Taiwan | 07"),
    ("TW", "🇨🇳 Taiwan | 08"),
    ("TW", "🇨🇳 Taiwan | 03"),
    ("SG", "🇸🇬 Singapore | 04"),
    ("SG", "🇸🇬 Singapore | 05"),
    ("SG", "🇸🇬 Singapore | 07"),
    ("SG", "🇸🇬 Singapore | 08"),
    ("US", "🇺🇸 United States | 06"),
]

IDLE_SCHEDULE_SECONDS = (45, 70)
FAIL_THRESHOLD = 2
SWITCH_COOLDOWN_SECONDS = 180.0
QUARANTINE_SECONDS = 900.0
MAX_ACCEPTABLE_MS = 3000.0
READ_TIMEOUT_SECONDS = 12.0

logger = logging.getLogger("google-proxy-watchdog")


@dataclass(frozen=True)
class MihomoClient:
    controller_url: str
    secret: str
    proxy_host: str = DEFAULT_PROXY_HOST
    proxy_port: int = DEFAULT_PROXY_PORT

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        return headers

    def _request_json(self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 8.0) -> Any:
        url = f"{self.controller_url.rstrip('/')}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else None

    def get_proxies(self) -> dict[str, Any]:
        payload = self._request_json("GET", "/proxies")
        return payload.get("proxies", {}) if isinstance(payload, dict) else {}

    def select_proxy(self, group: str, target: str) -> None:
        encoded = urllib.parse.quote(group, safe="")
        self._request_json("PUT", f"/proxies/{encoded}", {"name": target})

    def test_node_delay(self, node: str, *, url: str = DEFAULT_TARGET_URL, timeout_ms: int = 5000) -> int | None:
        encoded = urllib.parse.quote(node, safe="")
        qs = urllib.parse.urlencode({"url": url, "timeout": str(timeout_ms)})
        try:
            payload = self._request_json("GET", f"/proxies/{encoded}/delay?{qs}", timeout=(timeout_ms / 1000.0) + 3.0)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return None
        if isinstance(payload, dict) and isinstance(payload.get("delay"), (int, float)) and payload["delay"] > 0:
            return int(payload["delay"])
        return None

    def resolve_google_route(self, proxies: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
        table = proxies if proxies is not None else self.get_proxies()
        google = table.get("Google")
        if not isinstance(google, dict):
            return None, None
        first_hop = google.get("now")
        current = first_hop
        seen: set[str] = set()
        while isinstance(current, str) and current not in seen:
            seen.add(current)
            entry = table.get(current)
            if isinstance(entry, dict) and isinstance(entry.get("now"), str):
                current = entry["now"]
            else:
                break
        return first_hop if isinstance(first_hop, str) else None, current if isinstance(current, str) else None

    def switch_google_to(self, group: str, node: str) -> None:
        table = self.get_proxies()
        google_all = (table.get("Google") or {}).get("all") or []
        if node in google_all:
            self.select_proxy("Google", node)
            return
        group_entry = table.get(group)
        if isinstance(group_entry, dict) and node in (group_entry.get("all") or []):
            self.select_proxy(group, node)
            if group in google_all:
                self.select_proxy("Google", group)
                return
        raise RuntimeError(f"Cannot route Google to ({group}, {node}): unavailable in Mihomo proxy groups")


def load_controller_secret(runtime_cfg: pathlib.Path) -> str:
    if not runtime_cfg.exists():
        return ""
    data = yaml.safe_load(runtime_cfg.read_text(errors="replace")) or {}
    secret = data.get("secret")
    return str(secret) if secret else ""


async def open_proxy_tls_socket(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(proxy_host, proxy_port), timeout=6.0)
    try:
        connect_req = f"CONNECT {target_host}:443 HTTP/1.1\r\nHost: {target_host}:443\r\n\r\n".encode("ascii")
        writer.write(connect_req)
        await asyncio.wait_for(writer.drain(), timeout=6.0)
        resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        first_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 200 " not in first_line:
            raise RuntimeError(f"CONNECT failed: {first_line}")
        ssl_ctx = ssl.create_default_context()
        await asyncio.wait_for(writer.start_tls(ssl_ctx, server_hostname=target_host), timeout=10.0)
        return reader, writer
    except BaseException:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        raise


async def send_head_probe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    target_host: str,
) -> tuple[bool, float, str]:
    req = (
        f"HEAD / HTTP/1.1\r\nHost: {target_host}\r\nUser-Agent: google-proxy-watchdog/1.0\r\n"
        f"Connection: keep-alive\r\n\r\n"
    ).encode("ascii")
    t0 = time.monotonic()
    try:
        writer.write(req)
        await asyncio.wait_for(writer.drain(), timeout=8.0)
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=READ_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return False, (time.monotonic() - t0) * 1000.0, "ZOMBIE_TIMEOUT"
    except asyncio.IncompleteReadError:
        return False, (time.monotonic() - t0) * 1000.0, "EOF_DROPPED"
    except Exception as exc:
        return False, (time.monotonic() - t0) * 1000.0, f"{type(exc).__name__}:{str(exc)[:60]}"

    elapsed_ms = (time.monotonic() - t0) * 1000.0
    status_line = raw.split(b"\r\n", 1)[0].decode("iso-8859-1", errors="replace")
    parts = status_line.split()
    code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    if code not in (200, 401, 404):
        return False, elapsed_ms, f"HTTP_{code}"
    if elapsed_ms > MAX_ACCEPTABLE_MS:
        return False, elapsed_ms, f"SLOW_{int(elapsed_ms)}ms"
    return True, elapsed_ms, f"OK({code})"


def available_candidates(client: MihomoClient) -> list[tuple[str, str]]:
    table = client.get_proxies()
    google_all = set((table.get("Google") or {}).get("all") or [])
    result: list[tuple[str, str]] = []
    for group, node in DEFAULT_CANDIDATES:
        if node in google_all:
            result.append((group, node))
            continue
        group_all = set((table.get(group) or {}).get("all") or [])
        if group in google_all and node in group_all:
            result.append((group, node))
    return result


async def pick_best_candidate(
    client: MihomoClient,
    *,
    exclude_nodes: set[str],
) -> tuple[str, str, int] | None:
    candidates = [(g, n) for (g, n) in available_candidates(client) if n not in exclude_nodes]
    if not candidates:
        candidates = available_candidates(client)

    async def probe_candidate(idx: int, group: str, node: str) -> tuple[int, int, str, str] | None:
        delay = await asyncio.to_thread(client.test_node_delay, node)
        if delay is None:
            return None
        # Add mild tier bias (25ms per priority rank) so TW/SG verified nodes win over far regions
        score = delay + idx * 25
        return (score, delay, group, node)

    results = await asyncio.gather(*(probe_candidate(i, g, n) for i, (g, n) in enumerate(candidates)))
    valid = [r for r in results if r is not None]
    if not valid:
        return None
    valid.sort(key=lambda x: x[0])
    _, best_delay, best_group, best_node = valid[0]
    return best_group, best_node, best_delay


async def run_once(client: MihomoClient, target_host: str) -> int:
    hop, active_node = client.resolve_google_route()
    try:
        reader, writer = await open_proxy_tls_socket(client.proxy_host, client.proxy_port, target_host)
    except Exception as exc:
        print(f"Google route: {hop} -> {active_node} | CONNECT FAILED: {type(exc).__name__}: {exc}")
        return 1
    try:
        ok, ms, detail = await send_head_probe(reader, writer, target_host)
        print(f"Google route: {hop} -> {active_node} | probe={detail} latency={ms:.0f}ms")
        return 0 if ok else 1
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def run_watchdog(client: MihomoClient, target_host: str) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    quarantine_until: dict[str, float] = {}
    last_switch_at = 0.0
    consecutive_failures = 0
    schedule_idx = 0
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None

    async def close_socket() -> None:
        nonlocal reader, writer
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        reader = None
        writer = None

    hop, active_node = client.resolve_google_route()
    logger.info("Watchdog started | target=%s | active Google route=%s -> %s", target_host, hop, active_node)

    try:
        while not stop_event.is_set():
            now = time.monotonic()
            hop, active_node = client.resolve_google_route()
            need_fresh = writer is None or reader is None or writer.is_closing()

            if need_fresh:
                try:
                    reader, writer = await open_proxy_tls_socket(client.proxy_host, client.proxy_port, target_host)
                except Exception as exc:
                    consecutive_failures += 1
                    logger.warning(
                        "Connect failed | route=%s->%s | failures=%d/%d | err=%s:%s",
                        hop,
                        active_node,
                        consecutive_failures,
                        FAIL_THRESHOLD,
                        type(exc).__name__,
                        str(exc)[:80],
                    )
                    ok, ms, detail = False, 0.0, f"CONNECT:{type(exc).__name__}"
                else:
                    ok, ms, detail = await send_head_probe(reader, writer, target_host)
            else:
                assert reader is not None and writer is not None
                ok, ms, detail = await send_head_probe(reader, writer, target_host)

            if ok:
                if consecutive_failures > 0:
                    logger.info("Recovered | route=%s->%s | %s %.0fms", hop, active_node, detail, ms)
                else:
                    logger.info(
                        "Healthy | route=%s->%s | %s %.0fms | reused=%s",
                        hop,
                        active_node,
                        detail,
                        ms,
                        not need_fresh,
                    )
                consecutive_failures = 0
            else:
                await close_socket()
                if not need_fresh:
                    consecutive_failures += 1
                logger.warning(
                    "Probe failed | route=%s->%s | reused=%s | failures=%d/%d | detail=%s (%.0fms)",
                    hop,
                    active_node,
                    not need_fresh,
                    consecutive_failures,
                    FAIL_THRESHOLD,
                    detail,
                    ms,
                )

                if consecutive_failures >= FAIL_THRESHOLD:
                    since_switch = now - last_switch_at
                    if last_switch_at > 0 and since_switch < SWITCH_COOLDOWN_SECONDS:
                        logger.warning(
                            "Failover suppressed by cooldown (%.0fs < %.0fs)",
                            since_switch,
                            SWITCH_COOLDOWN_SECONDS,
                        )
                    else:
                        if active_node:
                            quarantine_until[active_node] = now + QUARANTINE_SECONDS
                        excluded = {n for n, until in quarantine_until.items() if until > now}
                        if active_node:
                            excluded.add(active_node)
                        best = await pick_best_candidate(client, exclude_nodes=excluded)
                        if best is not None:
                            best_group, best_node, best_delay = best
                            try:
                                client.switch_google_to(best_group, best_node)
                                last_switch_at = time.monotonic()
                                consecutive_failures = 0
                                logger.warning(
                                    "FAILOVER switched Google route: %s -> %s (%s, delay=%dms, reason=%s)",
                                    active_node,
                                    best_node,
                                    best_group,
                                    best_delay,
                                    detail,
                                )
                            except Exception as exc:
                                logger.error("Failover switch failed: %s", exc)
                        else:
                            logger.error("No healthy fallback candidate found for Google")

            # Wait for the next silent interval (alternating 45s / 70s when healthy, 15s when failing)
            if consecutive_failures > 0:
                sleep_s = 15.0
            else:
                sleep_s = float(IDLE_SCHEDULE_SECONDS[schedule_idx % len(IDLE_SCHEDULE_SECONDS)])
                schedule_idx += 1
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=sleep_s)
            except asyncio.TimeoutError:
                continue
    finally:
        await close_socket()
        logger.info("Watchdog stopped")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Continuous Google/Antigravity Mihomo proxy watchdog.")
    parser.add_argument("--runtime-config", type=pathlib.Path, default=DEFAULT_RUNTIME_CFG)
    parser.add_argument("--controller-url", default=os.environ.get("MIHOMO_CONTROLLER_URL", DEFAULT_CONTROLLER_URL))
    parser.add_argument("--proxy-host", default=DEFAULT_PROXY_HOST)
    parser.add_argument("--proxy-port", type=int, default=DEFAULT_PROXY_PORT)
    parser.add_argument("--target-host", default=DEFAULT_TARGET_HOST)
    parser.add_argument("--once", action="store_true", help="Run a single check and exit.")
    parser.add_argument("--status", action="store_true", help="Print current Google route and candidate delays.")
    parser.add_argument("--switch", nargs=2, metavar=("GROUP", "NODE"), help="Hot-switch Google route and exit.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    secret = load_controller_secret(args.runtime_config)
    client = MihomoClient(
        controller_url=args.controller_url,
        secret=secret,
        proxy_host=args.proxy_host,
        proxy_port=args.proxy_port,
    )

    if args.switch:
        group, node = args.switch
        old_hop, old_node = client.resolve_google_route()
        client.switch_google_to(group, node)
        new_hop, new_node = client.resolve_google_route()
        print(f"Switched Google route: {old_hop} ({old_node}) -> {new_hop} ({new_node})")
        return asyncio.run(run_once(client, args.target_host))

    if args.status:
        hop, node = client.resolve_google_route()
        print(f"Active Google route: {hop} -> {node}")
        for g, n in available_candidates(client)[:8]:
            d = client.test_node_delay(n)
            print(f"  {g:2s} | {n:24s} | delay={f'{d}ms' if d is not None else 'FAIL'}")
        return 0

    if args.once:
        return asyncio.run(run_once(client, args.target_host))

    asyncio.run(run_watchdog(client, args.target_host))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
