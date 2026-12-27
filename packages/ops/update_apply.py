"""Workload-aware application of pending T3 Code restarts and NixOS kernel reboots.

Only reboots when the booted kernel/initrd/modules actually differ from the
current system profile, and only restarts T3 Code or reboots when no agent
turns, active workflows, private desktops, phones or shutdown inhibitors are active.
"""

import argparse
import json
import os
import pwd
import sqlite3
import subprocess as sp
import sys
from pathlib import Path

BOOT_COMPONENTS = ("kernel", "initrd", "kernel-modules")
ACTIVE_RUN_STATUSES = ("queued", "preparing", "starting", "running", "waiting")


def user_systemctl(user, *args):
    pw = pwd.getpwnam(user)
    runtime = f"/run/user/{pw.pw_uid}"
    env = {
        "PATH": os.environ.get("PATH", "/run/current-system/sw/bin"),
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }
    kwargs = {
        "env": env,
        "capture_output": True,
        "text": True,
        "timeout": 20,
        "check": False,
    }
    if os.geteuid() != pw.pw_uid:
        kwargs["user"] = pw.pw_uid
        kwargs["group"] = pw.pw_gid
        kwargs["extra_groups"] = []
    return sp.run(["systemctl", "--user", *args], **kwargs)


def reboot_changes(
    booted=Path("/run/booted-system"),
    target=Path("/nix/var/nix/profiles/system"),
    fallback=Path("/run/current-system"),
):
    """Return boot components that differ between the booted system and target generation."""
    booted = Path(booted)
    target = Path(target)
    if not target.exists():
        target = Path(fallback)
    if not booted.exists() or not target.exists():
        return []
    changed = []
    for name in BOOT_COMPONENTS:
        b = booted / name
        t = target / name
        if b.exists() and t.exists() and os.path.realpath(b) != os.path.realpath(t):
            changed.append(name)
    return changed


def t3_exe_status(user, installed=Path("/run/current-system/sw/bin/t3")):
    """Return (outdated, running_exe, installed_exe) for the fleet user's t3code.service."""
    result = user_systemctl(
        user, "show", "t3code.service", "-p", "ActiveState", "-p", "MainPID"
    )
    if result.returncode != 0:
        return False, "", ""
    props = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value.strip()
    if props.get("ActiveState") != "active":
        return False, "", ""
    try:
        pid = int(props.get("MainPID", "0"))
    except ValueError:
        return False, "", ""
    if pid <= 0:
        return False, "", ""
    try:
        running = os.path.realpath(f"/proc/{pid}/exe")
    except OSError:
        return False, "", ""
    if not Path(installed).exists():
        return False, running, ""
    target = os.path.realpath(installed)
    return bool(running and target and running != target), running, target


def inhibitor_reasons():
    """Return busy reasons from systemd-logind block inhibitors (T3 Code or shutdown)."""
    try:
        result = sp.run(
            [
                "busctl",
                "--json=short",
                "call",
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "ListInhibitors",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        entries = json.loads(result.stdout).get("data", [[]])[0]
    except (OSError, sp.SubprocessError, ValueError, IndexError, TypeError):
        return []
    reasons = []
    for item in entries:
        if not isinstance(item, list) or len(item) < 4:
            continue
        what, who, why, mode = item[:4]
        if mode != "block":
            continue
        whats = set(str(what).split(":"))
        if who == "T3 Code" or "shutdown" in whats:
            detail = f"{who} ({why})" if why else str(who)
            reasons.append(f"inhibitor: {detail}")
    return reasons


def sqlite_busy_reasons(db_path):
    """Return busy reasons from active T3 runs or workflows via read-only SQLite lookup."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return []
    reasons = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return ["T3 database busy"]
        return []
    try:
        placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
        for label, query, params in (
            (
                "active T3 run",
                f"SELECT count(*) FROM orchestration_v2_projection_runs WHERE status IN ({placeholders})",
                ACTIVE_RUN_STATUSES,
            ),
            (
                "running T3 workflow",
                "SELECT count(*) FROM workflow_runs WHERE status = 'running'",
                (),
            ),
        ):
            try:
                count = conn.execute(query, params).fetchone()[0]
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "no such table" in msg or "no such column" in msg:
                    continue
                if "locked" in msg or "busy" in msg:
                    reasons.append("T3 database busy")
                continue
            if count:
                suffix = "" if count == 1 else "s"
                reasons.append(f"{count} {label}{suffix}")
    finally:
        conn.close()
    return reasons


def session_busy_reasons(runtime_dir):
    runtime_dir = Path(runtime_dir)
    if not runtime_dir.is_dir():
        return []
    reasons = []
    for pattern, kind in (
        ("fleet-space-*/display", "desktop"),
        ("fleet-phone-*/active", "phone"),
    ):
        try:
            count = len(list(runtime_dir.glob(pattern)))
        except OSError:
            continue
        if count:
            suffix = "" if count == 1 else "s"
            reasons.append(f"{count} active private {kind}{suffix}")
    return reasons


def collect_busy_reasons(user):
    pw = pwd.getpwnam(user)
    reasons = []
    reasons.extend(inhibitor_reasons())
    reasons.extend(sqlite_busy_reasons(Path(pw.pw_dir) / ".t3/userdata/statev2.sqlite"))
    reasons.extend(session_busy_reasons(Path(f"/run/user/{pw.pw_uid}")))
    return reasons


def decide(changed_boot, t3_outdated, busy, allow_reboot=True):
    """Choose the next action given pending changes, workload state and reboot policy."""
    if changed_boot and allow_reboot:
        items = ", ".join(changed_boot)
        if busy:
            return "defer-reboot", f"kernel/boot changed ({items}); busy: {'; '.join(busy)}"
        return "reboot", f"kernel/boot changed ({items}); host is idle"
    if t3_outdated:
        if busy:
            return "defer-t3-restart", f"T3 Code updated; busy: {'; '.join(busy)}"
        return "restart-t3", "T3 Code binary updated; host is idle"
    if changed_boot:
        return "reboot-pending", f"kernel/boot changed ({', '.join(changed_boot)}); reboot disabled"
    return "noop", "running kernel and T3 Code match the current system"


def apply_action(user, action):
    if action == "restart-t3":
        user_systemctl(user, "daemon-reload")
        result = user_systemctl(user, "restart", "t3code.service")
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "failed to restart t3code.service")
    elif action == "reboot":
        sp.run(["systemctl", "reboot"], check=True, timeout=30)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True, help="fleet login user owning t3code.service")
    parser.add_argument(
        "--no-reboot",
        action="store_true",
        help="only restart T3 Code if outdated; never trigger a system reboot",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="evaluate pending updates and workload state without restarting or rebooting",
    )
    parser.add_argument("--json", action="store_true", help="print result as JSON")
    args = parser.parse_args(argv)

    changed_boot = reboot_changes()
    t3_outdated, running_t3, installed_t3 = t3_exe_status(args.user)
    busy = collect_busy_reasons(args.user)
    action, detail = decide(
        changed_boot, t3_outdated, busy, allow_reboot=not args.no_reboot
    )

    payload = {
        "action": action,
        "detail": detail,
        "dryRun": args.dry_run,
        "bootChanged": changed_boot,
        "t3Outdated": t3_outdated,
        "runningT3": running_t3,
        "installedT3": installed_t3,
        "busy": busy,
    }
    if args.json:
        print(json.dumps(payload))
    else:
        prefix = "[dry-run] " if args.dry_run else ""
        print(f"{prefix}{action}: {detail}", flush=True)

    if not args.dry_run and action in ("restart-t3", "reboot"):
        apply_action(args.user, action)
    return 0


if __name__ == "__main__":
    sys.exit(main())
