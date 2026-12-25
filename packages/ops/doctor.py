"""Read-only checks for the local fleet user and, on request, tagged T3 peers."""

import argparse
import concurrent.futures
import json
import os
import pwd
import re
import shutil
import socket
import subprocess as sp
import sys
import tomllib
from pathlib import Path


def run(*args, timeout=8):
    result = sp.run(args, capture_output=True, text=True, timeout=timeout, check=True)
    return result.stdout.strip()


def check_host(cfg, tail):
    checks = []

    def add(name, ok, detail, failure="FAIL"):
        checks.append(
            {"check": name, "status": "OK" if ok else failure, "detail": detail}
        )

    def service(name, user=False):
        args = ["systemctl", *(["--user"] if user else [])]
        state = run(*args, "show", "--property=ActiveState", "--value", name)
        add(name, state == "active", state or "unknown")

    def read(path):
        try:
            return path.read_text().strip()
        except OSError:
            return "missing"

    home = Path.home()
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    add(
        "account",
        pwd.getpwuid(os.getuid()).pw_name == cfg["user"],
        f"run as {cfg['user']}",
    )
    for name in (
        "fleet-update-switch.timer",
        "fleet-update-reboot.timer",
        "tailscaled.service",
    ):
        service(name)
    service("t3code.service", user=True)
    if cfg["hub"]:
        service("t3-fleet-link.timer", user=True)
        result = run(
            "systemctl",
            "--user",
            "show",
            "t3-fleet-link.service",
            "--property=Result",
            "--value",
        )
        add("fleet links", result == "success", result)
    try:
        with socket.create_connection(("127.0.0.1", 3773), timeout=3):
            add("T3 listener", True, "port 3773")
    except OSError:
        add("T3 listener", False, "port 3773 unavailable")
    backend = tail.get("BackendState", "unknown")
    add(
        "Tailscale",
        backend == "Running" and (tail.get("Self") or {}).get("Online"),
        backend,
    )
    try:
        web = json.loads(run("tailscale", "serve", "status", "--json")).get("Web") or {}
        proxy = any(
            host.endswith(f":{cfg['servePort']}")
            and entry.get("Handlers", {}).get("/", {}).get("Proxy")
            == "http://127.0.0.1:3773"
            for host, entry in web.items()
        )
        add("Tailscale Serve", proxy, f"HTTPS port {cfg['servePort']} to T3")
    except (ValueError, sp.SubprocessError, OSError):
        add("Tailscale Serve", False, "cannot inspect routes")
    if cfg["watchdog"]["hardware"]:
        hw = Path("/sys/class/watchdog/watchdog0")
        state = read(hw / "state")
        add("watchdog", state == "active", f"{read(hw / 'identity')} ({state})", "WARN")
        panic = read(Path("/proc/sys/kernel/panic"))
        add("panic recovery", panic not in ("0", "missing"), f"{panic} seconds")
    if cfg["watchdog"]["network"]:
        service("fleet-network-watchdog.timer")
        result = run(
            "systemctl",
            "show",
            "fleet-network-watchdog.service",
            "--property=Result",
            "--value",
        )
        add("last network check", result == "success", result)
    data = home / ".t3/userdata"
    if data.is_dir():
        free = shutil.disk_usage(data).free // 1024**2
        add(
            "T3 data",
            free >= cfg["storage"]["releaseBelowMiB"],
            f"{free} MiB available",
        )
    else:
        add("T3 data", False, "missing data directory")
    if cfg["storage"]["protectT3"]:
        service("fleet-t3-reserve.service", user=True)
        status = read(runtime / "fleet-t3-reserve/state")
        add("disk reserve", status == "armed", status, "WARN")
    if cfg["instructions"]:
        add(
            "instructions",
            Path("/etc/fleet/AGENTS.md").is_file(),
            "/etc/fleet/AGENTS.md",
        )
    if cfg["desktop"]:
        count = len(list(runtime.glob("fleet-space-*/display")))
        add(
            "desktops",
            bool(shutil.which("fleet-space") and (runtime / "bus").is_socket()),
            f"{count} active",
        )
    if cfg["mcp"]:
        command = "/run/current-system/sw/bin/fleet-desktop-mcp"
        try:
            codex = tomllib.loads(Path("/etc/codex/config.toml").read_text())
            add(
                "Codex MCP",
                codex.get("mcp_servers", {}).get("fleet_desktop", {}).get("command")
                == command
                and os.access(command, os.X_OK),
                "fleet_desktop",
            )
        except (ValueError, OSError):
            add("Codex MCP", False, "missing or invalid system defaults")
        try:
            claude = json.loads(
                (
                    Path(os.getenv("CLAUDE_CONFIG_DIR") or home) / ".claude.json"
                ).read_text()
            )
            add(
                "Claude MCP",
                claude.get("mcpServers", {}).get("fleet_desktop", {}).get("command")
                == command,
                "fleet_desktop",
            )
        except (ValueError, OSError):
            add("Claude MCP", False, "missing or invalid user config")
    return checks


def peer_report(peer):
    def single(status, message):
        return [{"check": "peer", "status": status, "detail": message}]

    if not peer.get("Online"):
        return single("WARN", "offline")
    host = peer.get("DNSName", "").rstrip(".")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        return single("FAIL", "invalid DNS name")
    # Restrict SSH to known hosts. A non-Nix T3 peer has no fleet-doctor.
    remote = """if command -v fleet-doctor >/dev/null; then
      fleet-doctor --json
    elif systemctl --user is-active --quiet t3code; then
      echo t3-only
    else
      exit 2
    fi"""
    try:
        result = sp.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ConnectTimeout=5",
                host,
                remote,
            ],
            text=True,
            capture_output=True,
            timeout=25,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip() == "t3-only":
            return single("WARN", "T3 active, fleet-doctor not installed")
        if result.returncode in (0, 1):
            report = json.loads(result.stdout)
            rows = next(iter(report.values()))
            if (
                isinstance(rows, list)
                and rows
                and all(
                    isinstance(row, dict)
                    and row.get("status") in ("OK", "WARN", "FAIL")
                    and isinstance(row.get("check"), str)
                    and isinstance(row.get("detail"), str)
                    for row in rows
                )
            ):
                return rows
    except (OSError, sp.SubprocessError, ValueError, AttributeError, StopIteration):
        pass
    return single("FAIL", "SSH or remote checks unavailable")


def main():
    cfg = json.loads(Path(sys.argv[1]).read_text())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fleet", action="store_true", help="also check tagged T3 peers over SSH"
    )
    parser.add_argument(
        "--json", action="store_true", help="emit a JSON object keyed by host"
    )
    args = parser.parse_args(sys.argv[2:])
    try:
        tail = json.loads(run("tailscale", "status", "--json"))
    except (ValueError, OSError, sp.SubprocessError):
        tail = {}
    try:
        local = check_host(cfg, tail)
    except (OSError, sp.SubprocessError) as exc:
        local = [{"check": "system", "status": "FAIL", "detail": str(exc)}]
    report = {socket.gethostname(): local}
    if args.fleet:
        peers = [
            p
            for p in (tail.get("Peer") or {}).values()
            if cfg["tag"] in (p.get("Tags") or [])
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for peer, rows in zip(peers, pool.map(peer_report, peers), strict=True):
                report[peer["DNSName"].rstrip(".")] = rows
    if args.json:
        print(json.dumps(report))
    else:
        for host, rows in report.items():
            print(host)
            for row in rows:
                line = "  {status:4}  {check:30}  {detail}".format(**row)
                print("".join(c for c in line if c.isprintable()))
    return int(any(row["status"] == "FAIL" for rows in report.values() for row in rows))


if __name__ == "__main__":
    sys.exit(main())
