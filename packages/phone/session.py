"""One transient service per phone. Closed stdin releases the lease, even on SIGKILL."""

import contextlib
import fcntl
import json
import os
import re
import secrets
import select
import signal
import socket
import subprocess as sp
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from android import Android, docker
from ios import IOS, reap_worker

PREFIX = "fleet-phone-"
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
BACKENDS = {"ios": IOS, "android": Android}


def configuration():
    return json.loads(Path(os.environ["FLEET_PHONE_CONFIG"]).read_text())


def directory(key):
    if not re.fullmatch("[0-9a-f]{12}", key):
        raise ValueError("use a phone ID from fleet-phone list")
    return RUNTIME / (PREFIX + key)


def phones():
    for path in sorted(RUNTIME.glob(PREFIX + "????????????/ready")):
        try:
            if path.with_name("control").is_socket():
                yield json.loads(path.read_text())
        except (OSError, ValueError):
            continue


def allocate(platform, count):
    for index in range(count):
        lock = (RUNTIME / f"fleet-{platform}-{index}.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            lock.close()
    raise RuntimeError(f"all {count} {platform} sessions are in use")


def request(key, operation, args=None, owner=None):
    """The socket never accepts shell commands, Docker options or arbitrary output paths."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(520)
        sock.connect(str(directory(key) / "control"))
        sock.sendall(json.dumps([operation, args or {}, owner]).encode() + b"\n")
        with sock.makefile("rb") as stream:
            reply = json.loads(stream.readline(256 * 1024))
            if "error" in reply:
                raise RuntimeError(reply["error"])
            if "png" in reply:
                data = stream.read(reply["png"])
                if len(data) != reply["png"]:
                    raise EOFError("incomplete screenshot")
                return data
            return reply["result"]


class Lease:
    def __init__(self, platform, app="", agent=None):
        if platform not in BACKENDS or not configuration()[platform]["enable"]:
            raise ValueError(f"{platform} disabled on this host")
        self.platform = platform
        self.key = secrets.token_hex(6)
        home = directory(self.key)
        self.unit = home.name + ".service"
        argv = [
            "systemd-run",
            "--user",
            "--quiet",
            "--collect",
            "--wait",
            "--pipe",
            "--service-type=exec",
            "--unit=" + self.unit,
            "-p",
            "RuntimeDirectory=" + home.name,
            "-p",
            "RuntimeDirectoryMode=0700",
            "-p",
            "UMask=0077",
            "-p",
            "NoNewPrivileges=yes",
            "-p",
            "TimeoutStopSec=315" if platform == "ios" else "TimeoutStopSec=30",
            "-p",
            "KillMode=control-group",
            "-p",
            "OOMPolicy=kill",
            "-p",
            "UnsetEnvironment=DISPLAY WAYLAND_DISPLAY XAUTHORITY SESSION_MANAGER",
            "--setenv=PATH=" + os.environ["PATH"],
            "--setenv=FLEET_PHONE_CONFIG=" + os.environ["FLEET_PHONE_CONFIG"],
        ]
        # Both backends outlive a killed worker. Clean up the matching
        # lease/container even if the Python finally block did not run.
        argv += [
            "-p",
            f"ExecStopPost={sys.executable} -Es {__file__} cleanup {self.key} {platform}",
        ]
        argv += ["--", sys.executable, "-Es", __file__, "worker", self.key, platform]
        self.proc = sp.Popen(argv, stdin=sp.PIPE, stdout=sp.PIPE)
        try:
            self.proc.stdin.write(json.dumps([app, agent]).encode() + b"\n")
            self.proc.stdin.flush()
            if not select.select([self.proc.stdout], [], [], 500)[0]:
                raise TimeoutError("phone startup timed out")
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(f"see journalctl --user -u {self.unit}")
            self.info = json.loads(line)
            if "error" in self.info:
                raise RuntimeError(self.info["error"])
        except BaseException:
            if self.proc.poll() is None and not hasattr(self, "info"):
                sp.run(
                    ["systemctl", "--user", "stop", "--no-block", self.unit],
                    check=False,
                )
            self.close()
            raise

    def close(self):
        self.proc.stdin.close()
        # An iOS release reboots a clean clone. Keep the service alive until its
        # reset finishes, but return to the client once it stops accepting input.
        deadline = time.monotonic() + 15
        while self.proc.poll() is None:
            if self.platform == "ios" and not (directory(self.key) / "ready").exists():
                break
            if time.monotonic() > deadline:
                sp.run(
                    ["systemctl", "--user", "stop", "--no-block", self.unit],
                    check=False,
                )
                break
            time.sleep(0.05)
        if self.proc.poll() is None:
            threading.Thread(target=self.proc.wait, daemon=True).start()
        self.proc.stdout.close()


class Service:
    def __init__(self, home, phone):
        self.home = home
        self.phone = phone
        self.recorder = None
        self.controller = None
        self.stopping = False
        self.last = time.monotonic()

    def record(self, action):
        if action == "start" and self.recorder is None:
            base = Path.home() / "Videos/fleet-phone"
            base.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.video = base / f"{self.home.name}-{time.time_ns()}.mp4"
            self.recorder = self.phone.record(self.video)
            self.started = time.monotonic()
        elif action == "stop" and self.recorder:
            rec, self.recorder = self.recorder, None
            rec.stop()
            if not self.video.is_file() or not self.video.stat().st_size:
                raise RuntimeError("no video received")
        else:
            raise ValueError("use start when idle, then stop when recording")
        return str(self.video)

    def call(self, operation, args, owner):
        self.last = time.monotonic()
        if self.controller and self.last - self.heartbeat > 12:
            self.controller = None
        if (
            owner
            and self.controller is None
            and operation not in ("take_control", "hand_back")
        ):
            raise RuntimeError("viewer control expired")
        if self.controller and self.controller != owner:
            raise RuntimeError("a human is controlling this phone")
        if operation == "take_control" and owner:
            if self.recorder:
                raise RuntimeError("stop recording before taking control")
            self.controller = owner
            self.heartbeat = self.last
            return "ok"
        if self.controller:
            self.heartbeat = self.last
        if operation == "hand_back":
            self.controller = None
            return "ok"
        if operation == "close":
            self.stopping = True
            return "closing"
        if operation == "record":
            return self.record(**args)
        if operation not in {
            "screenshot",
            "snapshot",
            "install",
            "launch",
            "open_url",
            "configure",
            "tap",
            "swipe",
            "select",
            "type_text",
            "press",
            "reset",
            "logs",
        }:
            raise ValueError("unknown phone operation")
        if self.recorder and operation in ("reset", "install"):
            raise ValueError("stop the recording first")
        for k, v in args.items():
            if k in ("x", "y", "to_x", "to_y", "ms"):
                if (
                    type(v) is not int
                    or not 0 <= v < 32768
                    or (k == "ms" and not 1 <= v <= 5000)
                ):
                    raise ValueError(f"invalid {k}")
            elif not isinstance(v, str) or len(v) > 8192 or "\0" in v:
                raise ValueError(f"invalid {k}")
        if operation == "open_url" and urlsplit(args["url"]).scheme in (
            "",
            "file",
            "content",
            "javascript",
            "data",
        ):
            raise ValueError("use an HTTP(S) or app deep link")
        if operation == "press" and not re.fullmatch(
            "[a-zA-Z0-9_+]{1,40}", args["key"]
        ):
            raise ValueError("invalid key")
        if operation == "configure" and args["appearance"] not in ("light", "dark"):
            raise ValueError("choose light or dark")
        if operation in ("select", "type_text") and any(
            v.startswith("-") for v in args.values()
        ):
            raise ValueError("text or target must not begin with a CLI option")
        result = getattr(self.phone, operation)(**args)
        if operation == "install":
            self.info["app"] = Path(args["app"]).name
            self.publish()
        elif operation == "reset" and self.info["platform"] == "ios":
            self.info.update(app="", device=result)
            self.publish()
        return result

    def publish(self):
        tmp = self.home / "ready.tmp"
        tmp.write_text(json.dumps(self.info))
        tmp.replace(self.home / "ready")

    def handle(self, conn):
        conn.settimeout(8)
        try:
            with conn.makefile("rb") as stream:
                result = self.call(*json.loads(stream.readline(64 * 1024)))
            if isinstance(result, bytes):
                conn.sendall(json.dumps({"png": len(result)}).encode() + b"\n" + result)
                return
            data = {"result": result}
        except (
            OSError,
            EOFError,
            ValueError,
            TypeError,
            RuntimeError,
            KeyError,
            sp.SubprocessError,
        ) as exc:
            data = {"error": str(exc)[:1800]}
        conn.sendall(json.dumps(data, ensure_ascii=False).encode() + b"\n")

    def run(self, info, agent, timeout):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.home / "control"))
            sock.listen(8)
            if agent:
                (self.home / "agent").write_text(agent + "\n")
            self.info = info
            self.publish()
            print(json.dumps(info), flush=True)
            self.last = check = time.monotonic()
            while not self.stopping:
                now = time.monotonic()
                if self.recorder and now - self.started >= 295:
                    self.record("stop")
                if now - self.last >= timeout:
                    break
                if now - check >= 30:
                    if not self.phone.alive():
                        break
                    check = now
                ready = select.select([sys.stdin, sock], [], [], 1)[0]
                if sys.stdin in ready:
                    break
                if sock in ready:
                    with sock.accept()[0] as conn, contextlib.suppress(OSError):
                        self.handle(conn)


def worker(key, platform):
    cfg = configuration()
    home = directory(key)
    app, agent = json.loads(sys.stdin.buffer.readline())
    with allocate(platform, cfg[platform]["maxSessions"]):
        phone = BACKENDS[platform](home, cfg[platform])
        service = Service(home, phone)

        def stop(*_):
            service.stopping = True

        signal.signal(signal.SIGTERM, stop)
        try:
            (home / "active").write_text(platform)
            model = phone.open(app)
            service.run(
                {
                    "id": key,
                    "platform": platform,
                    "device": model,
                    "app": Path(app).name,
                },
                agent,
                cfg["idleSeconds"],
            )
        finally:
            (home / "ready").unlink(missing_ok=True)
            try:
                if service.recorder:
                    service.record("stop")
            finally:
                phone.close()


def cleanup(key, platform):
    home = directory(key)
    # SIGKILL skips the worker's finally block. Stop advertising this phone
    # immediately, even when ExecStopPost still has to wait for a long erase.
    # Leave "active" in place to defer host updates through cleanup.
    (home / "ready").unlink(missing_ok=True)
    (home / "control").unlink(missing_ok=True)
    name = home.name
    if platform == "ios":
        return reap_worker(configuration()["ios"], name)
    # Match the label as well as the name before removing any orphan.
    result = docker(
        "ps",
        "-aq",
        "--no-trunc",
        "--filter",
        "label=fleet.phone=" + name,
        "--filter",
        "name=^/" + name + "$",
    )
    for container in result.splitlines():
        if re.fullmatch("[0-9a-f]{64}", container):
            docker("rm", "-f", container)


if __name__ == "__main__":
    if sys.argv[1] == "cleanup":
        cleanup(*sys.argv[2:])
    else:
        try:
            worker(*sys.argv[2:])
        except (
            OSError,
            EOFError,
            ValueError,
            TypeError,
            RuntimeError,
            KeyError,
            sp.SubprocessError,
        ) as exc:
            print(json.dumps({"error": str(exc)[:1800]}), flush=True)
            sys.exit(1)
