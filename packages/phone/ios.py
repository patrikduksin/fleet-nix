"""Own a single lease in x86Sim's local pool. Runtime files stay out of the store."""

import json
import os
import re
import subprocess as sp
import time
from pathlib import Path


def variables(cfg):
    return {
        "X86SIM_POOL": "fleet",
        "X86SIM_DATA": str(Path.home() / ".local/share/fleet-phone/ios"),
        "X86SIM_CACHE": str(Path.home() / ".cache/fleet-phone/ios"),
        "X86SIM_NO_AUTO_AOT": "1",
        "X86SIM_DARLING_MODE": "userns",
        "X86SIM_MAX_DEVICES": str(cfg["maxSessions"]),
        "X86SIM_MEM_MAX": cfg["memory"],
        "X86SIM_TOTAL_MEM_MAX": cfg["memoryTotal"],
        "X86SIM_MIN_FREE_MEM": cfg["minFree"],
    }


def environment(cfg):
    return {**os.environ, **variables(cfg)}


def sim(cfg, *args, timeout=60):
    proc = sp.run(
        ["x86sim", *args],
        env=environment(cfg),
        stdin=sp.DEVNULL,
        capture_output=True,
        timeout=timeout,
        text=True,
        errors="replace",
        check=False,
    )
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "x86Sim failed")[-1800:])
    return proc.stdout.strip()


def members(cfg):
    """Inspect the pinned launcher's atomic state file. 'pool status' can start resets."""
    path = Path(variables(cfg)["X86SIM_DATA"]) / "var/pool/fleet.json"
    try:
        return json.loads(path.read_text())["members"]
    except FileNotFoundError:
        return {}


def check_template(cfg):
    root = Path(variables(cfg)["X86SIM_DATA"])
    template = root / "var/device-a64-fleet-template"
    runtime = f"ios-{cfg['os']}-{cfg['runtime']}-arm64"
    if not (root / "runtimes" / runtime / "RuntimeRoot").is_dir():
        raise RuntimeError(
            "run fleet-phone prepare ios to install the configured runtime"
        )
    if not template.is_dir():
        raise RuntimeError("run fleet-phone prepare ios to create the template")
    if (template / "runtime").read_text().strip() != runtime or (
        template / "model"
    ).read_text().strip() != cfg["model"]:
        raise RuntimeError(
            "the iPhone template does not match the configured model and runtime"
        )


def wait_for_erase(cfg, member):
    # The reset runs in the caller's cgroup. Let it finish before systemd
    # collects any remaining namespace helpers from this service.
    deadline = time.monotonic() + 240
    while members(cfg).get(member, {}).get("state") == "resetting":
        if time.monotonic() > deadline:
            raise TimeoutError("iOS reset did not finish")
        time.sleep(0.5)


def reap_worker(cfg, name):
    # A worker killed without a finally block cannot release its lease.
    # x86Sim verifies the holder's PID and start time under its own pool lock.
    for member, row in members(cfg).items():
        if (row.get("lease") or {}).get("holder") == name:
            sim(cfg, "pool", "status", "--json")
            wait_for_erase(cfg, member)


def mark_clean_clone(cfg, phone):
    # A failed or interrupted pool reset can leave a bootable device behind.
    # Erasing recreates the entire directory from the unused template. Never
    # hand the previous app and its data to a second agent.
    if not re.fullmatch(r"fleet-[0-9]+", phone):
        raise ValueError("unexpected iOS pool member")
    data = (
        Path(variables(cfg)["X86SIM_DATA"]) / "var" / ("device-a64-" + phone) / "data"
    )
    try:
        (data / ".fleet-phone-leased").touch(mode=0o600, exist_ok=False)
    except FileExistsError as exc:
        raise RuntimeError("iOS erase was interrupted, recycling this clone") from exc


def administer(cfg, action, count=None):
    env = {"PATH": os.environ["PATH"], **variables(cfg)}
    root = Path(env["X86SIM_DATA"]) / "runtimes"

    def run(*args):
        # AppRun can leave a user-namespace helper behind. Confine setup work
        # to a short-lived unit. Active phones live in x86Sim's own scopes.
        sp.run(
            [
                "systemd-run",
                "--user",
                "--pipe",
                "--wait",
                "--collect",
                "--quiet",
                "-p",
                "NoNewPrivileges=yes",
                "-p",
                "UnsetEnvironment=DISPLAY WAYLAND_DISPLAY XAUTHORITY",
                *["--setenv=" + k + "=" + v for k, v in env.items()],
                "--",
                "x86sim",
                *args,
            ],
            check=True,
        )

    if action == "park":
        run("pool", "down")
        return
    if count is None:
        count = cfg["maxSessions"]
    if not 1 <= count <= cfg["maxSessions"]:
        raise ValueError("number of warm phones exceeds the host limit")
    if action == "prepare":
        if any(m["state"] in ("leased", "resetting") for m in members(cfg).values()):
            raise RuntimeError(
                "wait for active iOS sessions and resets to finish before preparing"
            )
        if not any(root.glob(f"ios-*-{cfg['runtime']}-arm64/RuntimeRoot")):
            run("runtime", "fetch", cfg["runtime"])
        run("aot", "update")
    run(
        "pool",
        "up",
        str(count),
        "--model",
        cfg["model"],
        "--os",
        cfg["os"],
        *(["--no-boot"] if action == "prepare" else []),
    )
    check_template(cfg)


def validate_app(app):
    path = Path(app)
    if not path.is_absolute() or not (
        (path.suffix == ".app" and path.is_dir())
        or (path.suffix == ".ipa" and path.is_file())
    ):
        raise ValueError("expected an absolute path to a local .ipa or .app")
    return path


class Recorder:
    def __init__(self, ios, path):
        self.ios = ios
        ios.command("record", "start", str(path), "--max", "300")

    def stop(self):
        self.ios.command("record", "stop")


class IOS:
    def __init__(self, home, cfg):
        self.home = home
        self.cfg = cfg
        self.phone = None
        self.bundle = ""

    def open(self, app):
        if app:
            validate_app(app)
        check_template(self.cfg)
        if not members(self.cfg):
            raise RuntimeError("run fleet-phone prepare ios first")
        # The worker survives the short-lived launcher command. Bind to its PID.
        lease = json.loads(
            sim(
                self.cfg,
                "pool",
                "take",
                "--pid",
                str(os.getpid()),
                "--holder",
                self.home.name,
                "--ttl",
                "600",
                "--wait",
                "270",
                "--reset",
                "erase",
                "--json",
                timeout=300,
            )
        )
        self.phone = lease["phone"]
        self.renewed = time.monotonic()
        try:
            mark_clean_clone(self.cfg, self.phone)
        except (OSError, ValueError, RuntimeError):
            self.close()
            raise
        if app:
            self.install(app)
        return self.phone

    def owns(self):
        row = members(self.cfg).get("device-a64-" + self.phone, {})
        lease = row.get("lease") or {}
        return (
            row.get("state") == "leased"
            and lease.get("holder") == self.home.name
            and lease.get("holder_pid") == os.getpid()
        )

    def alive(self):
        if not self.phone or time.monotonic() - self.renewed >= 500 or not self.owns():
            return False
        sim(self.cfg, "pool", "renew", self.phone, "--ttl", "600")
        self.renewed = time.monotonic()
        return True

    def command(self, *args, timeout=45):
        if not self.phone or time.monotonic() - self.renewed >= 500 or not self.owns():
            raise RuntimeError("iOS lease expired")
        return sim(self.cfg, "--phone", self.phone, *args, timeout=timeout)

    def install(self, app):
        return self.command("install", str(validate_app(app)), timeout=180)

    def launch(self, bundle):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,255}", bundle):
            raise ValueError("supply the installed app's bundle ID")
        result = self.command("launch", bundle)
        self.bundle = bundle
        return result

    def screenshot(self):
        file = self.home / "screen.png"
        self.command("screenshot", str(file))
        try:
            return file.read_bytes()
        finally:
            file.unlink(missing_ok=True)

    def snapshot(self):
        return self.command("snapshot")[:32000]

    def tap(self, x, y):
        return self.command("tap", str(x), str(y))

    def swipe(self, x, y, to_x, to_y, ms):
        return self.command("swipe", str(x), str(y), str(to_x), str(to_y), str(ms))

    def select(self, target):
        return self.command("tap", target)

    def press(self, key):
        if key == "back":
            return self.command("swipe", "back")
        if key in ("home", "lock", "side", "volup", "voldown"):
            return self.command("button", key)
        return self.command("key", "return" if key == "enter" else key)

    def type_text(self, text):
        return self.command("type", text)

    def configure(self, appearance):
        return self.command("ui", "appearance", appearance)

    def open_url(self, url):
        return self.command("openurl", url)

    def logs(self):
        if not self.bundle:
            raise ValueError("launch an app by bundle ID before reading its logs")
        return self.command("logs", self.bundle, "--lines", "100")[-16000:]

    def record(self, path):
        return Recorder(self, path)

    def reset(self):
        self.close()
        self.bundle = ""
        return self.open("")

    def close(self):
        try:
            if self.phone and self.owns():
                sim(self.cfg, "pool", "release", self.phone, "--reset", "erase")
                wait_for_erase(self.cfg, "device-a64-" + self.phone)
        finally:
            self.phone = None
