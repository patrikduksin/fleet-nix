"""One transient systemd user service per desktop. The owning pipe is its lease."""

import argparse
import contextlib
import fcntl
import json
import os
import pwd
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess as sp
import sys
import time
from pathlib import Path

PREFIX = "fleet-space-"
PROTECTED_COMMS = frozenset(
    {"claude", "codex", "agy", "t3", "sshd", "systemd", "fleet-desktop-mcp", "fleet-space"}
)
SESSION_ENV_VARS = {
    "claude": "CLAUDE_CODE_SESSION_ID",
    "codex": "CODEX_THREAD_ID",
    "t3": "T3CODE_THREAD_ID",
}


def runtime():
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))


def directory(key):
    if not re.fullmatch("[0-9a-f]{12}", key):
        raise ValueError("use the ID from fleet-space list")
    return runtime() / (PREFIX + key)


def allocate():
    # Keep the lock until the worker exits. The X server also checks for
    # collisions with displays owned by other users.
    for n in range(101, 101 + int(os.environ["FLEET_MAX_SPACES"])):
        lock = (runtime() / f"fleet-display-{n}.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not Path(f"/tmp/.X11-unix/X{n}").exists():
                return f":{n}", lock
        except BlockingIOError:
            pass
        lock.close()
    raise RuntimeError("no free agent displays, check fleet-space list")


def start(argv, cwd=None):
    executable = Path(cwd or ".") / argv[0] if "/" in argv[0] else shutil.which(argv[0])
    if not executable or not os.access(executable, os.X_OK):
        raise FileNotFoundError(f"cannot execute {argv[0]}")
    return sp.Popen(
        ["systemd-cat", "--", *argv], cwd=cwd, stdin=sp.DEVNULL, stdout=sys.stderr
    )


def wait_for(process, probe):
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError(
                f"{process.args[2]} exited with code {process.returncode}"
            )
        if probe():
            return
        time.sleep(0.05)
    raise RuntimeError(f"{process.args[2]} did not become ready")


def launch(conn):
    """Only the owning Unix user can reach this socket. No shell expansion."""
    conn.settimeout(3)
    try:
        request = json.loads(conn.recv(65536))
        argv = request["argv"]
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(s, str) for s in argv)
        ):
            raise ValueError("expected an argument list")
        process = start(argv, request["cwd"])
        reply = {"pid": process.pid}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        reply = {"error": str(exc)}
    with contextlib.suppress(OSError):
        conn.sendall(json.dumps(reply).encode())


@contextlib.contextmanager
def viewer(path):
    # Xvnc slows its frame clock when nobody is watching. Keep one shared,
    # passive RFB client on the owner-only socket. Never request pixel data.
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(3)
        conn.connect(str(path))
        with conn.makefile("rb") as stream:
            if stream.read(12) != b"RFB 003.008\n":
                raise RuntimeError("unexpected TigerVNC version")
            conn.sendall(b"RFB 003.008\n")
            if stream.read(2) != b"\x01\x01":
                raise RuntimeError("unexpected TigerVNC security mode")
            conn.sendall(b"\x01")
            if stream.read(4) != bytes(4):
                raise RuntimeError("TigerVNC connection failed")
            conn.sendall(b"\x01")
            yield


def render_node():
    for path in sorted(Path("/dev/dri").glob("renderD*")):
        if os.access(path, os.R_OK | os.W_OK):
            return str(path)
    return None


def proc_stat(pid):
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    return int(fields[1]), fields[19]


def ancestors(pid):
    seen = {pid}
    current = pid
    while current > 1:
        try:
            parent, _ = proc_stat(current)
        except (OSError, ValueError, IndexError):
            break
        if parent <= 1 or parent in seen:
            break
        seen.add(parent)
        current = parent
    return seen


def session_marker(home):
    try:
        raw = (home / "agent").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    provider, sep, value = raw.partition(":")
    if sep and value and provider in SESSION_ENV_VARS:
        return f"{SESSION_ENV_VARS[provider]}={value}".encode()
    return None


def external_display_procs(display, home):
    """UID-owned processes outside this space's cgroup targeting its DISPLAY or space ID."""
    uid = os.getuid()
    key = home.name.removeprefix(PREFIX)
    cgroup_tag = f"/{home.name}.service"
    want = {
        f"DISPLAY={display}".encode(),
        f"DISPLAY={display}.0".encode(),
        f"FLEET_SPACE_ID={key}".encode(),
    }
    mark = {f"FLEET_SPACE_ID={key}".encode()}
    if marker := session_marker(home):
        mark.add(marker)
    skip = ancestors(os.getpid())
    envs = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in skip:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                envs[pid] = set(f.read().split(b"\0"))
        except OSError:
            continue
    found = {}
    for pid, env in envs.items():
        if want.isdisjoint(env):
            continue
        try:
            with open(f"/proc/{pid}/cgroup", encoding="utf-8", errors="replace") as f:
                if cgroup_tag in f.read():
                    continue
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
                if f.read().strip() in PROTECTED_COMMS:
                    continue
            parent, found[pid] = proc_stat(pid)
            while parent not in skip and not mark.isdisjoint(envs.get(parent, ())):
                with open(f"/proc/{parent}/comm", encoding="utf-8", errors="replace") as f:
                    if f.read().strip() in PROTECTED_COMMS:
                        break
                with open(f"/proc/{parent}/cgroup", encoding="utf-8", errors="replace") as f:
                    if cgroup_tag in f.read():
                        break
                grand, found[parent] = proc_stat(parent)
                if grand == parent:
                    break
                parent = grand
        except (OSError, ValueError, IndexError):
            continue
    return found


def signal_if_same(pid, started, sig):
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return
    try:
        _, current = proc_stat(pid)
        if current == started:
            signal.pidfd_send_signal(fd, sig)
    except (OSError, ValueError, IndexError):
        pass
    finally:
        os.close(fd)


def sweep_display(display, home):
    """Stop shell-started apps targeting this display before Xvnc exits or the number is reused."""
    deadline = time.monotonic() + 2.5
    seen = {}
    while procs := external_display_procs(display, home):
        fresh = {pid: started for pid, started in procs.items() if seen.get(pid) != started}
        if fresh:
            for pid, started in fresh.items():
                signal_if_same(pid, started, signal.SIGTERM)
            seen.update(fresh)
        if time.monotonic() > deadline:
            for _ in range(2):
                for pid, started in external_display_procs(display, home).items():
                    signal_if_same(pid, started, signal.SIGKILL)
                time.sleep(0.1)
            return
        time.sleep(0.1)


def worker():
    os.umask(0o077)
    home = Path(os.environ["RUNTIME_DIRECTORY"])
    display, lock = allocate()
    stop = False

    def handle_stop(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, handle_stop)
    auth = home / "Xauthority"
    auth.touch(mode=0o600)
    os.environ.update(
        DISPLAY=display,
        XAUTHORITY=str(auth),
        XDG_SESSION_TYPE="x11",
        CHROME_USER_DATA_DIR=str(home / "chromium"),
        GDK_BACKEND="x11",
        QT_QPA_PLATFORM="xcb",
    )
    for name in (
        "WAYLAND_DISPLAY",
        "SESSION_MANAGER",
        "XDG_ACTIVATION_TOKEN",
        "DESKTOP_STARTUP_ID",
    ):
        os.environ.pop(name, None)
    # Update only our private bus. Never import these into the user manager.
    sp.run(
        [
            "dbus-update-activation-environment",
            "DISPLAY",
            "XAUTHORITY",
            "XDG_SESSION_TYPE",
        ],
        check=True,
        stdout=sys.stderr,
        timeout=5,
    )
    sp.run(
        ["xauth", "source", "-"],
        input=f"add {display} . {secrets.token_hex(16)}\n",
        text=True,
        check=True,
        stdout=sys.stderr,
    )
    gpu = render_node()
    server = start(
        [
            "Xvnc",
            display,
            "-geometry",
            "1440x900",
            "-depth",
            "24",
            "-auth",
            str(auth),
            "-nolisten",
            "tcp",
            "-noreset",
            "-rfbport",
            "-1",
            "-rfbunixpath",
            str(home / "vnc"),
            "-SecurityTypes",
            "None",
            "-AlwaysShared",
            "-desktop",
            home.name,
            *(["-rendernode", gpu] if gpu else []),
        ]
    )
    wait_for(
        server,
        lambda: (
            sp.run(["xdpyinfo"], check=False, capture_output=True, timeout=2).returncode
            == 0
        ),
    )
    wm = start(["openbox", "--sm-disable"])
    wait_for(
        wm,
        lambda: (
            b"window id"
            in sp.run(
                ["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"],
                check=False,
                capture_output=True,
                timeout=2,
            ).stdout
        ),
    )
    with (
        lock,
        viewer(home / "vnc"),
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener,
    ):
        listener.bind(str(home / "launch"))
        listener.listen()
        (home / "display").write_text(display + "\n")
        print(display, flush=True)
        try:
            while not stop and server.poll() is None and wm.poll() is None:
                try:
                    ready, _, _ = select.select([sys.stdin, listener], [], [], 1)
                except InterruptedError:
                    continue
                if sys.stdin in ready:  # EOF, including when a client gets SIGKILL
                    break
                if listener in ready:
                    with listener.accept()[0] as conn:
                        launch(conn)
        finally:
            # Remove the display marker so new agent commands stop attaching,
            # then sweep external shell-launched GUI apps while lock is still held.
            with contextlib.suppress(OSError):
                (home / "display").unlink()
            sweep_display(display, home)


class Space:
    def __init__(self, session=None):
        self.key = secrets.token_hex(6)
        self.home = directory(self.key)
        self.unit = self.home.name + ".service"
        argv = [
            "systemd-run",
            "--user",
            "--pipe",
            "--quiet",
            "--collect",
            "--wait",
            "--service-type=exec",
            "--unit=" + self.unit,
            "-p",
            "RuntimeDirectory=" + self.home.name,
            "-p",
            "RuntimeDirectoryMode=0700",
            "-p",
            "MemoryMax=" + os.environ["FLEET_SPACE_MEMORY"],
            "-p",
            "MemorySwapMax=" + os.environ["FLEET_SPACE_SWAP"],
            "-p",
            "OOMPolicy=kill",
            "-p",
            "KillMode=control-group",
            "-p",
            "TimeoutStopSec=10",
            "-p",
            "NoNewPrivileges=yes",
            "-p",
            "UnsetEnvironment=DISPLAY WAYLAND_DISPLAY XAUTHORITY SESSION_MANAGER",
            "--setenv=XDG_CURRENT_DESKTOP=Openbox",
            "--setenv=XDG_CONFIG_DIRS=" + os.environ["FLEET_OPENBOX_CONFIG"],
            "--setenv=PATH=" + os.environ["PATH"],
            "--setenv=FLEET_MAX_SPACES=" + os.environ["FLEET_MAX_SPACES"],
            "--",
            "dbus-run-session",
            "--",
            sys.executable,
            "-Es",
            __file__,
            "_worker",
        ]
        env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime()))
        self.process = sp.Popen(argv, stdin=sp.PIPE, stdout=sp.PIPE, text=True, env=env)
        if select.select([self.process.stdout], [], [], 20)[0]:
            line = self.process.stdout.readline().strip()
            if re.fullmatch(r":[0-9]+", line):
                self.display = line
                # The worker's 0700 RuntimeDirectory is removed even on
                # SIGKILL. Never turn an external session ID into a pathname.
                if session and re.fullmatch(
                    r"[a-z0-9]+:[a-zA-Z0-9._:%-]{1,512}", session
                ):
                    try:
                        with (self.home / "agent").open("x") as marker:
                            marker.write(session + "\n")
                    except OSError:
                        self.close()
                        raise
                return
        self.close()
        raise RuntimeError(
            f"desktop startup failed, see journalctl --user -u {self.unit}"
        )

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=12)
        except sp.TimeoutExpired:
            sp.run(["systemctl", "--user", "stop", self.unit], check=False, timeout=15)
            self.process.wait(timeout=5)
        self.process.stdout.close()

    def run(self, *args, **options):
        env = dict(
            os.environ, DISPLAY=self.display, XAUTHORITY=str(self.home / "Xauthority")
        )
        result = sp.run(
            args, env=env, check=False, capture_output=True, timeout=30, **options
        )
        if result.returncode:
            raise RuntimeError(
                result.stderr.decode(errors="replace").strip() or f"{args[0]} failed"
            )
        return result.stdout


def spawn(key, argv):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(5)
        conn.connect(str(directory(key) / "launch"))
        conn.sendall(json.dumps({"argv": argv, "cwd": os.getcwd()}).encode())
        reply = json.loads(conn.recv(65536))
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["pid"]


def info(key):
    home = directory(key)
    display = (home / "display").read_text().strip()
    return (
        f"{key}  DISPLAY={display}  1440x900\n"
        f"View from XFCE: fleet-space view {key} (add --control for input).\n"
        f"Remote: ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:5901:{home}/vnc {pwd.getpwuid(os.getuid()).pw_name}@{socket.gethostname()} "
        f"then open vnc://127.0.0.1:5901.\n"
        f"Start an app: fleet-space run {key} command [args...]"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="show active screens and viewing instructions")
    sub.add_parser("hold", help="create a desktop until Enter or EOF")
    view = sub.add_parser("view", help="watch a desktop in TigerVNC")
    view.add_argument("id")
    view.add_argument(
        "--control", action="store_true", help="allow keyboard and mouse input"
    )
    run = sub.add_parser(
        "run", help="start an application inside the desktop's memory limit"
    )
    run.add_argument("id")
    run.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.cmd == "list":
        for path in sorted(runtime().glob(PREFIX + "*/display")):
            with contextlib.suppress(FileNotFoundError):
                print(info(path.parent.name.removeprefix(PREFIX)))
    elif args.cmd == "hold":
        with contextlib.closing(Space()) as space:
            print(info(space.key), flush=True)
            sys.stdin.readline()
    elif args.cmd == "view":
        os.execlp(
            "vncviewer",
            "vncviewer",
            f"-ViewOnly={int(not args.control)}",
            "-Shared",
            str(directory(args.id) / "vnc"),
        )
    elif args.cmd == "run":
        if not args.argv:
            parser.error("provide a command to launch")
        print(spawn(args.id, args.argv))


if __name__ == "__main__":
    if sys.argv[1:] == ["_worker"]:
        worker()
    else:
        try:
            main()
        except (OSError, RuntimeError, ValueError, sp.SubprocessError) as error:
            sys.exit(f"fleet-space: {error}")
