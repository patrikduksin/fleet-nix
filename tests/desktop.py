"""Run as an ordinary user with a systemd user bus and the fleet commands in PATH."""

import base64
import contextlib
import json
import os
import socket
import stat
import struct
import subprocess as sp
import time
from pathlib import Path


def eventually(check):
    for _ in range(120):
        if check():
            return
        time.sleep(0.1)
    raise AssertionError(check)


class Client:
    def __init__(self, env=None):
        self.proc = sp.Popen(
            ["fleet-desktop-mcp"], text=True, stdin=sp.PIPE, stdout=sp.PIPE, env=env
        )
        self.n = 0

    def request(self, method, **params):
        self.n += 1
        self.proc.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}
            )
            + "\n"
        )
        self.proc.stdin.flush()
        result = json.loads(self.proc.stdout.readline())
        assert result["id"] == self.n, result
        return result["result"]

    def call(self, name, **args):
        reply = self.request("tools/call", name=name, arguments=args)
        assert not reply.get("isError"), reply
        item = reply["content"][0]
        if item["type"] == "image":
            return base64.b64decode(item["data"])
        return item["text"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=15)


def vnc(path):
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(4)
        conn.connect(str(path))
        version = conn.recv(12)
        assert version.startswith(b"RFB "), version
        conn.sendall(version)
        assert conn.recv(2) == b"\x01\x01"
        conn.sendall(b"\x01")
        assert conn.recv(4) == bytes(4)
        conn.sendall(b"\x01")
        assert struct.unpack(">HH", conn.recv(4)) == (1440, 900)


def main():
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    with contextlib.closing(Client()) as a, contextlib.closing(Client()) as b:
        before = set(runtime.glob("fleet-space-*/display"))
        assert (
            a.request("initialize", protocolVersion="2025-06-18")["serverInfo"]["name"]
            == "fleet_desktop"
        )
        assert len(a.request("tools/list")["tools"]) >= 10
        assert set(runtime.glob("fleet-space-*/display")) == before
        ids = [client.call("screen_info").split()[0] for client in (a, b)]
        dirs = [runtime / ("fleet-space-" + k) for k in ids]
        displays = [(d / "display").read_text().strip() for d in dirs]
        print(ids, displays, flush=True)
        assert len(set(displays)) == 2 and ":0" not in displays
        for home in dirs:
            assert stat.S_IMODE(home.stat().st_mode) == 0o700
            vnc(home / "vnc")
            assert (
                sp.check_output(
                    [
                        "systemctl",
                        "--user",
                        "show",
                        home.name + ".service",
                        "-p",
                        "MemoryMax",
                        "--value",
                    ]
                ).strip()
                != b"infinity"
            )
        assert a.call("screen_info").startswith(ids[0])
        # A private terminal cannot elevate. The doctor should explain why,
        # even though the same user can run sudo in a normal shell.
        sp.run(
            [
                "fleet-space",
                "run",
                ids[0],
                "sh",
                "-c",
                """
                /run/wrappers/bin/sudo -n -k -- /run/current-system/sw/bin/id -u
                echo "$?" > "$RUNTIME_DIRECTORY/sudo-status"
                fleet-doctor --json > "$RUNTIME_DIRECTORY/report.tmp"
                mv "$RUNTIME_DIRECTORY/report.tmp" "$RUNTIME_DIRECTORY/report"
                """,
            ],
            check=True,
        )
        eventually(lambda: (dirs[0] / "report").exists())
        assert (dirs[0] / "sudo-status").read_text().strip() == "1"
        report = json.loads((dirs[0] / "report").read_text())
        sudo = next(r for r in next(iter(report.values())) if r["check"] == "sudo")
        assert sudo["status"] == "WARN" and "NoNewPrivileges" in sudo["detail"], sudo
        if os.getenv("FLEET_TEST_MAX_TWO"):
            with contextlib.closing(Client()) as extra:
                assert extra.request("tools/call", name="screen_info")["isError"]
        for display in displays:
            # Even local users must present the per-space cookie.
            assert (
                sp.run(
                    ["env", "XAUTHORITY=/dev/null", "xdpyinfo", "-display", display],
                    check=False,
                    capture_output=True,
                ).returncode
                != 0
            )
            assert not sp.check_output(
                ["ss", "-Htln", "sport", "=", str(5900 + int(display[1:]))]
            )

        assert a.request("tools/call", name="open_url", arguments={"url": "--help"})[
            "isError"
        ]
        assert a.request(
            "tools/call", name="key", arguments={"keys": "Return exec sh"}
        )["isError"]
        assert a.request("tools/call", name="click", arguments={"x": 1440, "y": 100})[
            "isError"
        ]
        assert sp.run(["fleet-space", "run", "../bad", "true"], check=False).returncode
        sp.run(
            [
                "fleet-space",
                "run",
                ids[0],
                "xterm",
                "-fa",
                "DejaVu Sans Mono",
                "-geometry",
                "65x25+400+290",
                "-T",
                "agent-a",
                "-e",
                "sh",
                "-c",
                'read -r line && printf "%s" "$line" > "$RUNTIME_DIRECTORY/test-input"',
            ],
            check=True,
        )
        eventually(lambda: "agent-a" in a.call("windows"))
        assert "agent-a" not in b.call("windows")

        def terminal_position():
            row = next(
                s for s in a.call("windows").splitlines() if s.endswith(" agent-a")
            )
            fields = dict(item.split("=", 1) for item in row.split() if "=" in item)
            return int(fields["X"]), int(fields["Y"])

        # Drag the Openbox title bar and verify the actual window displacement.
        x, y = terminal_position()
        a.call("drag", x1=x + 150, y1=y - 10, x2=x + 30, y2=y + 50)
        eventually(lambda: terminal_position() == (x - 120, y + 60))
        a.call("type_text", text="typed from agent A")
        a.call("key", keys="Return")
        eventually(lambda: (dirs[0] / "test-input").exists())
        assert (dirs[0] / "test-input").read_text() == "typed from agent A"
        b.call("move", x=1, y=2)
        b.call("click", x=1, y=2)
        b.call("scroll", x=5, y=6)
        for c in (a, b):
            c.call("open_url", url="http://127.0.0.1:1/")
        for c, home in zip((a, b), dirs, strict=True):
            eventually(lambda home=home: (home / "chromium/Default").is_dir())
            eventually(lambda c=c: "Chromium" in c.call("windows"))
            png = c.call("screenshot")
            assert png.startswith(b"\x89PNG") and struct.unpack(">II", png[16:24]) == (
                1440,
                900,
            )
        # Exercise TigerVNC from another private display, never the main desktop.
        sp.run(
            ["fleet-space", "run", ids[0], "fleet-space", "view", ids[1]], check=True
        )
        eventually(lambda: ids[1] in a.call("windows"))
        a.proc.kill()
        eventually(lambda: not dirs[0].exists())
        assert b.call("screen_info").startswith(ids[1])
        b.call("close_screen")
        eventually(lambda: not dirs[1].exists())
        print(
            "private windows, input, browser profiles, VNC, PNG and cleanup passed",
            flush=True,
        )


if __name__ == "__main__":
    main()
