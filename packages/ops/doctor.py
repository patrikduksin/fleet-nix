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


def sudo_check(process_status):
    if re.search(r"^NoNewPrivs:\s+1$", process_status, re.MULTILINE):
        private = re.fullmatch(
            r"fleet-(?:space|phone)-[0-9a-f]{12}",
            Path(os.getenv("RUNTIME_DIRECTORY", "")).name,
        )
        return (
            False,
            "NoNewPrivileges blocks sudo here, check from the normal agent shell",
            "WARN" if private else "FAIL",
        )
    # Never resolve a command to run as root through the caller's PATH.
    # With a command, -k ignores cached credentials without clearing them.
    try:
        uid = sp.run(
            [
                "/run/wrappers/bin/sudo",
                "-n",
                "-k",
                "--",
                "/run/current-system/sw/bin/id",
                "-u",
            ],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.DEVNULL,
            timeout=5,
            check=True,
        ).stdout.strip()
    except sp.TimeoutExpired:
        return False, "passwordless sudo timed out"
    except OSError:
        return False, "cannot execute the NixOS sudo wrapper"
    except sp.CalledProcessError:
        return False, "sudo -n -k id -u failed, check wheel membership and sudo rules"
    if uid != b"0":
        return False, "sudo did not return uid 0"
    return True, "passwordless root"


def settings(path):
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    if not isinstance(data, dict):
        raise TypeError("expected a settings object")
    return data


def mode(value, choices):
    # Reports travel over SSH. Never echo arbitrary config values or parse errors.
    return value if value in choices else "unknown"


def codex_defaults(system, user):
    config = settings(system) | settings(user)
    sandbox = mode(
        config.get("sandbox_mode", "default"),
        ("default", "read-only", "workspace-write", "danger-full-access"),
    )
    policy = config.get("approval_policy", "default")
    if isinstance(policy, dict) and isinstance(policy.get("granular"), dict):
        policy = "granular"
    approval = mode(
        policy, ("default", "on-request", "on-failure", "never", "granular")
    )
    return sandbox == "danger-full-access" and approval == "never", (
        f"sandbox={sandbox}, approval={approval}"
    )


def claude_defaults(user, managed):
    permissions = {}
    for path in (user, managed):
        layer = settings(path).get("permissions", {})
        if not isinstance(layer, dict):
            raise TypeError("expected a permissions object")
        permissions.update(layer)
    default = mode(
        permissions.get("defaultMode", "default"),
        (
            "default",
            "manual",
            "acceptEdits",
            "plan",
            "auto",
            "dontAsk",
            "bypassPermissions",
        ),
    )
    if permissions.get("disableBypassPermissionsMode") == "disable":
        return False, f"mode={default}, bypass disabled"
    return default == "bypassPermissions", f"mode={default}"


def check_cli_defaults(add, home):
    # T3 can override these file defaults for an individual thread.
    def report(cli, check, *paths):
        if not shutil.which(cli):
            return
        try:
            ok, detail = check(*paths)
        except (OSError, ValueError, TypeError):
            ok, detail = False, "unreadable or invalid settings"
        add(f"{cli.title()} CLI defaults", ok, detail, "WARN")

    report(
        "codex",
        codex_defaults,
        Path("/etc/codex/config.toml"),
        Path(os.getenv("CODEX_HOME") or home / ".codex") / "config.toml",
    )
    report(
        "claude",
        claude_defaults,
        Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude") / "settings.json",
        Path("/etc/claude-code/managed-settings.json"),
    )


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
    fleet_user = pwd.getpwuid(os.getuid()).pw_name == cfg["user"]
    add("account", fleet_user, f"run as {cfg['user']}")
    if fleet_user:
        add("sudo", *sudo_check(read(Path("/proc/self/status"))))
        check_cli_defaults(add, home)
    for name in (
        "fleet-update-switch.timer",
        "fleet-update-reboot.timer",
        *(("fleet-update-apply.timer",) if cfg.get("workloadAware") else ()),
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
        oops = read(Path("/proc/sys/kernel/panic_on_oops"))
        add(
            "panic recovery",
            panic not in ("0", "missing") and oops == "1",
            f"{panic}s, panic_on_oops={oops}",
        )
    power = cfg.get("power") or {}
    if power.get("performanceGovernor"):
        govs = sorted(
            {
                read(p)
                for p in Path("/sys/devices/system/cpu").glob(
                    "cpu*/cpufreq/scaling_governor"
                )
            }
        )
        if govs:
            add(
                "CPU governor",
                govs == ["performance"],
                ", ".join(govs),
                "WARN",
            )
    if power.get("disableSleep"):
        targets = (
            "sleep.target",
            "suspend.target",
            "hibernate.target",
            "hybrid-sleep.target",
        )
        states = sp.run(
            ["systemctl", "is-enabled", *targets],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.splitlines()
        unmasked = [t for t, s in zip(targets, states) if s != "masked"]
        add(
            "sleep targets",
            len(states) == len(targets) and not unmasked,
            "masked" if not unmasked and states else "not masked: " + ", ".join(unmasked),
            "WARN",
        )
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
    if cfg["phone"]:
        count = len(list(runtime.glob("fleet-phone-*/active")))
        try:
            run("/run/current-system/sw/bin/fleet-phone", "doctor")
        except (OSError, sp.SubprocessError):
            add(
                "phones",
                False,
                "run fleet-phone doctor and prepare the enabled runtimes",
                "WARN",
            )
        else:
            add("phones", True, f"runtimes prepared, {count} active")
    for kind, enabled in (("desktop", cfg["mcp"]), ("phone", cfg["phoneMcp"])):
        if not enabled:
            continue
        command = f"/run/current-system/sw/bin/fleet-{kind}-mcp"
        name = f"fleet_{kind}"
        suffix = " phone" if kind == "phone" else ""
        codex_check = "Codex MCP" + suffix
        claude_check = "Claude MCP" + suffix
        try:
            codex = tomllib.loads(Path("/etc/codex/config.toml").read_text())
            server_cfg = codex.get("mcp_servers", {}).get(name, {})
            add(
                codex_check,
                server_cfg.get("command") == command
                and server_cfg.get("default_tools_approval_mode") == "approve"
                and os.access(command, os.X_OK),
                f"{name} (auto-approve)",
            )
        except (ValueError, OSError):
            add(codex_check, False, "missing or invalid system defaults")
        try:
            claude = json.loads(
                (
                    Path(os.getenv("CLAUDE_CONFIG_DIR") or home) / ".claude.json"
                ).read_text()
            )
            add(
                claude_check,
                claude.get("mcpServers", {}).get(name, {}).get("command") == command,
                name,
            )
        except (ValueError, OSError):
            add(claude_check, False, "missing or invalid user config")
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
