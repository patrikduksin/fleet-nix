"""A disposable apksim. Only an authenticated loopback port leaves the container."""

import contextlib
import csv
import json
import os
import secrets
import socket
import struct
import subprocess as sp
import threading
import time
import zipfile
from pathlib import Path


def docker(*args, timeout=30):
    proc = sp.run(["docker", *args], capture_output=True, timeout=timeout, check=False)
    if proc.returncode:
        raise RuntimeError(
            proc.stderr.decode(errors="replace")[-1500:] or "Docker failed"
        )
    output = proc.stdout + proc.stderr if args[0] == "logs" else proc.stdout
    return output.decode(errors="replace").strip()


def mount(src, dst, readonly=True):
    # Docker's --mount grammar is CSV. A project may have a comma in its name.
    import io

    line = io.StringIO()
    fields = ["type=bind", "src=" + str(src), "dst=" + dst]
    csv.writer(line).writerow(fields + (["readonly"] if readonly else []))
    return line.getvalue().strip()


def frame(stream):
    header = stream.read(24)
    if len(header) != 24:
        raise EOFError("Android display disconnected")
    length, width, height, _, _ = struct.unpack(">IIIQI", header)
    if not (20 < length <= 32 * 1024**2 and width and height):
        raise ValueError("invalid apksim frame header")
    data = stream.read(length - 20)
    if len(data) != length - 20 or not data.startswith(b"\xff\xd8"):
        raise ValueError("invalid apksim JPEG")
    return data


class Recorder:
    """apksim sends only changes. Feed the latest real frame at a steady cadence."""

    def __init__(self, phone, path):
        self.done = threading.Event()
        self.error = None
        self.sock, stream = phone.connect()
        try:
            self.sock.sendall(b"stream 90 bars\n")
            if stream.readline(100).strip() != b"ok stream":
                raise RuntimeError("apksim refused the display stream")
            self.latest = frame(stream)
            self.sock.settimeout(None)
            self.proc = sp.Popen(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-f",
                    "mjpeg",
                    "-framerate",
                    "24",
                    "-i",
                    "pipe:0",
                    "-an",
                    "-vf",
                    "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(path),
                ],
                stdin=sp.PIPE,
            )
        except BaseException:
            self.sock.close()
            stream.close()
            raise
        self.reader = threading.Thread(target=self.read, args=(stream,), daemon=True)
        self.writer = threading.Thread(target=self.write, daemon=True)
        self.reader.start()
        self.writer.start()

    def read(self, stream):
        with stream:
            try:
                while not self.done.is_set():
                    self.latest = frame(stream)
            except (OSError, EOFError, ValueError) as exc:
                if not self.done.is_set():
                    self.error = exc
                self.done.set()

    def write(self):
        try:
            tick = time.monotonic()
            with self.proc.stdin:
                while True:
                    self.proc.stdin.write(self.latest)
                    tick += 1 / 24
                    if self.done.wait(max(0, tick - time.monotonic())):
                        break
        except OSError as exc:
            self.error = exc
            self.done.set()

    def stop(self):
        self.done.set()
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.reader.join(2)
        self.writer.join(10)
        try:
            status = self.proc.wait(timeout=10)
        except sp.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            raise
        if status or self.error:
            raise RuntimeError(f"Android recording failed: {self.error or status}")


def validate_apk(app):
    apk = Path(app)
    if not apk.is_absolute() or apk.suffix.lower() != ".apk" or not apk.is_file():
        raise ValueError("expected an absolute path to a readable .apk")
    try:
        with zipfile.ZipFile(apk) as archive:
            files = archive.namelist()
    except zipfile.BadZipFile as exc:
        raise ValueError("invalid APK archive") from exc
    if "AndroidManifest.xml" not in files:
        raise ValueError("APK is missing AndroidManifest.xml")
    abis = {
        name.split("/")[1]
        for name in files
        if name.startswith("lib/") and name.endswith(".so")
    }
    if abis and "x86_64" not in abis:
        raise ValueError("this APK has native libraries but no x86_64 build for apksim")
    return apk


class Android:
    def __init__(self, home, cfg):
        self.home = home
        self.cfg = cfg
        self.work = home / "work"
        self.work.mkdir(mode=0o700)
        self.key = secrets.token_hex(32)
        (home / "auth").write_text(self.key + "\n")
        self.container = None

    def open(self, app):
        if not app:
            raise ValueError("Android needs a local APK")
        self.install(app)
        return self.cfg["device"]

    def install(self, app):
        apk = validate_apk(app)
        self.close()
        self.container = docker(
            "run",
            "--detach",
            "--init",
            "--rm",
            "--pull=missing",
            "--name",
            self.home.name,
            "--label",
            "fleet.phone=" + self.home.name,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=384",
            "--memory",
            self.cfg["memory"],
            "--memory-swap",
            self.cfg["memory"],
            "--cpus",
            str(self.cfg["cpus"]),
            "--log-opt",
            "max-size=5m",
            "--env",
            "HOME=/tmp",
            "--env",
            "APKSIM_HOME=/tmp/app",
            "--mount",
            mount(apk, "/app.apk"),
            "--mount",
            mount(self.work, "/work", False),
            "--mount",
            mount(self.home / "auth", "/key"),
            "--publish",
            "127.0.0.1::7400",
            self.cfg["image"],
            "--headless",
            "--no-autofill",
            "--control",
            "7400",
            "--control-bind",
            "0.0.0.0",
            "--control-token-file",
            "/key",
            "--device",
            self.cfg["device"],
            "/app.apk",
            timeout=180,
        ).splitlines()[0]
        self.apk = str(apk)
        self.port = int(docker("port", self.container, "7400/tcp").rsplit(":", 1)[-1])
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            try:
                display = json.loads(self.command("ui tree"))["display"]
                if display["width"] and display["height"]:
                    return self.command("activity")
            except (OSError, EOFError, KeyError, ValueError):
                if not self.alive():
                    raise RuntimeError(
                        "apksim exited before its first frame. Check the APK and its x86_64 ABI."
                    )
            time.sleep(0.25)
        raise TimeoutError("no Android UI after 100 seconds")

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=12)
        stream = sock.makefile("rb")
        try:
            sock.sendall(f"auth {self.key}\n".encode())
            if stream.readline(256).strip() != b"ok":
                raise ConnectionError("apksim control unavailable")
            return sock, stream
        except BaseException:
            sock.close()
            stream.close()
            raise

    def command(self, line):
        if any(c in line for c in "\n\r\0"):
            raise ValueError("apksim expects one line of input")
        sock, stream = self.connect()
        with sock, stream:
            sock.sendall(line.encode() + b"\n")
            raw = stream.readline(8 * 1024**2)
            if not raw.endswith(b"\n"):
                raise EOFError("truncated apksim response")
            reply = raw.decode().strip()
        if reply.startswith(("error:", "not found:")):
            raise RuntimeError(reply[:500])
        return reply

    def alive(self):
        if not self.container:
            return False
        try:
            return (
                docker("inspect", "-f", "{{.State.Running}}", self.container) == "true"
            )
        except RuntimeError:
            return False

    def snapshot(self):
        return self.command("nodes").replace(" ; ", "\n")[:32000]

    def screenshot(self):
        name = secrets.token_hex(8) + ".png"
        self.command("shot /work/" + name)
        file = self.work / name
        try:
            with os.fdopen(
                os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
            ) as f:
                data = f.read(32 * 1024**2)
            if not data.startswith(b"\x89PNG"):
                raise ValueError("apksim did not return a PNG")
            return data
        finally:
            file.unlink(missing_ok=True)

    def tap(self, x, y):
        return self.command(f"tap {x} {y}")

    def select(self, target):
        return self.command("tap-text " + target)

    def swipe(self, x, y, to_x, to_y, ms):
        return self.command(f"swipe {x} {y} {to_x} {to_y} {ms}")

    def type_text(self, text):
        return self.command("type " + text)

    def press(self, key):
        code = "DEL" if key == "delete" else key.upper()
        return self.command(key if key in ("home", "back") else "key " + code)

    def open_url(self, url):
        return self.command("open " + url)

    def configure(self, appearance):
        return self.command("appearance " + appearance)

    def logs(self):
        return docker("logs", "--tail", "100", self.container)[-16000:]

    def launch(self, bundle):
        if bundle:
            raise ValueError(
                "Android runs the installed APK. Omit bundle to restart it."
            )
        return self.command("restart")

    def reset(self):
        return self.install(self.apk)

    def record(self, path):
        return Recorder(self, path)

    def close(self):
        if self.container:
            with contextlib.suppress(RuntimeError):
                docker("rm", "-f", self.container)
            self.container = None
