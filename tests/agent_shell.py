"""Offline desktop integration. No model requests, tokens or user settings."""

import contextlib
import json
import os
import shlex
import shutil
import subprocess as sp
import sys
import tempfile
from pathlib import Path

from desktop import Client, eventually

RUNTIME = Path(os.environ["XDG_RUNTIME_DIR"])
HOOK = "/etc/fleet/agent-shell.sh"


def codex(work, env):
    # Exercise Codex's own MCP metadata, config loader and shell, without
    # sending a turn. Server notifications can arrive between RPC replies.
    server = sp.Popen(
        ["codex", "app-server", "-c", "check_for_update_on_startup=false"],
        cwd=work,
        env=dict(env, T3CODE_THREAD_ID="fixture-outer"),
        text=True,
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
    )
    seq = 0

    def rpc(method, **params):
        nonlocal seq
        seq += 1
        request = {"method": method, "params": params}
        if method != "initialized":
            request["id"] = seq
        server.stdin.write(json.dumps(request) + "\n")
        server.stdin.flush()
        if method == "initialized":
            return
        for line in server.stdout:
            response = json.loads(line)
            if response.get("id") == seq:
                assert "error" not in response, response.get("error")
                return response["result"]
        raise RuntimeError("Codex exited")

    def desktop(thread, tool):
        reply = rpc(
            "mcpServer/tool/call",
            threadId=thread,
            server="fleet_desktop",
            tool=tool,
            arguments={},
        )
        assert not reply.get("isError"), reply
        return reply["content"][0]["text"].split()[:2]

    def shell(thread):
        path = work / f"result-{seq}"
        probe = shlex.quote(shutil.which("xdpyinfo"))
        cmd = f"""
        check=none
        if [ -n "$DISPLAY" ]; then
            if {probe} >/dev/null 2>&1; then check=connected; else check=failed; fi
        fi
        printf '%s\\n' "$CODEX_THREAD_ID" "$DISPLAY" "$FLEET_SPACE_ID" "$XAUTHORITY" "$check" > {shlex.quote(str(path))}
        """
        rpc("thread/shellCommand", threadId=thread, command=cmd)
        eventually(lambda: path.is_file() and len(path.read_text().splitlines()) == 5)
        identity, display, key, auth, check = path.read_text().splitlines()
        assert identity == thread
        return display, key, auth, check

    try:
        rpc(
            "initialize",
            clientInfo={"name": "fleet_test", "version": "1", "title": "Fleet test"},
            capabilities={"experimentalApi": True},
        )
        rpc("initialized")
        config = rpc("config/read")["config"]
        assert config["features"]["shell_snapshot"] is False
        assert config["shell_environment_policy"]["set"]["BASH_ENV"] == HOOK
        assert (
            config["mcp_servers"]["fleet_desktop"]["default_tools_approval_mode"]
            == "approve"
        )
        a, b = [
            rpc("thread/start", ephemeral=True, cwd=str(work))["thread"]["id"]
            for _ in range(2)
        ]
        blank = ("", "", "", "none")
        assert shell(a) == blank
        wanted = {}
        for thread in (a, b):
            sid, tag = desktop(thread, "screen_info")
            assert tag.startswith("DISPLAY=:1")
            auth = RUNTIME / ("fleet-space-" + sid) / "Xauthority"
            wanted[thread] = (tag.split("=")[1], sid, str(auth), "connected")
            assert shell(thread) == wanted[thread]
            if thread == a:
                assert shell(b) == blank
        assert wanted[a][0] != wanted[b][0]
        assert shell(a) == wanted[a]
        desktop(a, "close_screen")
        assert shell(a) == blank
        assert shell(b) == wanted[b]
        desktop(b, "close_screen")
        assert shell(b) == blank
    finally:
        server.stdin.close()
        try:
            server.wait(timeout=5)
        except sp.TimeoutExpired:
            server.terminate()
            server.wait(timeout=5)


def claude_start(work, env):
    # Initialize the real CLI with no prompt. Capture only the three fields
    # passed to its MCP child, then exercise the actual SessionStart file.
    command = """
        printf '%s\\n' "$CLAUDE_CODE_SESSION_ID" "$BASH_ENV" "$FLEET_AGENT" > "$HOME/identity"
        exec fleet-desktop-mcp
    """
    server = {"command": "sh", "args": ["-c", command]}
    cmd = shlex.split(
        "claude -p --no-session-persistence --no-chrome --verbose "
        "--input-format stream-json --output-format stream-json --strict-mcp-config"
    )
    cmd += ["--mcp-config", json.dumps({"mcpServers": {"fixture": server}})]
    sp.run(
        cmd,
        cwd=work,
        text=True,
        timeout=30,
        check=True,
        stdout=sp.DEVNULL,
        input='{"type":"control_request","request_id":"test","request":{"subtype":"initialize"}}\n',
        env=dict(
            env,
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
            ANTHROPIC_BASE_URL="http://127.0.0.1:1",
        ),
    )
    sid, hook, provider = (work / "identity").read_text().splitlines()
    assert sid and hook == HOOK and provider == "claude"
    folder = work / ".claude" / "session-env" / sid
    session = next(
        p for p in folder.glob("sessionstart-hook-*.sh") if HOOK in p.read_text()
    )
    claude = dict(env, CLAUDE_CODE_SESSION_ID=sid, BASH_ENV=hook, FLEET_AGENT=provider)
    return claude, session


def other_shells(work, env):
    claude, session = claude_start(work, env)
    t3 = dict(env, T3CODE_THREAD_ID="thread:command%3A" + work.name)

    def shell(values, snippet="", login=False):
        result = sp.check_output(
            [
                "bash",
                # The NixOS login profile reads unset variables before the hook.
                "-lc" if login else "-euc",
                snippet
                + """printf '%s\\n' "${DISPLAY:-}" "${FLEET_SPACE_ID:-}" "${FLEET_SPACE_DISPLAY:-}" "${XAUTHORITY:-}" "${CHROME_USER_DATA_DIR:-}" """,
            ],
            env=values,
            cwd=work,
            stdin=sp.DEVNULL,
            text=True,
        )
        return dict(
            zip(
                (
                    "DISPLAY",
                    "FLEET_SPACE_ID",
                    "FLEET_SPACE_DISPLAY",
                    "XAUTHORITY",
                    "CHROME_USER_DATA_DIR",
                ),
                result.splitlines(),
                strict=True,
            )
        )

    def expected(info):
        key, d = info.split()[:2]
        home = RUNTIME / ("fleet-space-" + key)
        return {
            "DISPLAY": d.split("=")[1],
            "FLEET_SPACE_DISPLAY": d.split("=")[1],
            "FLEET_SPACE_ID": key,
            "XAUTHORITY": str(home / "Xauthority"),
            "CHROME_USER_DATA_DIR": str(home / "chromium"),
        }

    blank = shell(env)
    assert not any(blank.values())
    assert shell(dict(claude, DISPLAY=":0")) == blank
    assert shell(dict(env, BASH_ENV=HOOK, DISPLAY=":0"))["DISPLAY"] == ":0"
    with (
        contextlib.closing(Client(env=claude)) as a,
        contextlib.closing(Client(env=t3)) as b,
    ):
        first = expected(a.call("screen_info"))
        second = expected(b.call("screen_info"))
        assert first["DISPLAY"] != second["DISPLAY"]
        assert shell(claude) == first
        assert shell(t3, login=True) == second
        # A T3-only login must also protect non-login Bash children.
        for prefix in ("env -u DISPLAY", "env T3CODE_THREAD_ID=unrelated"):
            sp.run(
                [
                    "bash",
                    "-lc",
                    prefix
                    + """ bash -c 'test -z "$DISPLAY$XAUTHORITY$FLEET_SPACE_ID"'""",
                ],
                env=t3,
                cwd=work,
                check=True,
            )
        custom = work / "custom.sh"
        custom.write_text("export CUSTOM_HOOK=yes\n")
        sp.run(
            ["bash", "-lc", 'test "$CUSTOM_HOOK" = yes && test -n "$FLEET_SPACE_ID"'],
            env=dict(t3, BASH_ENV=str(custom)),
            cwd=work,
            check=True,
        )
        # Simulate the Claude heredoc path, where Bash can skip BASH_ENV.
        no_hook = {k: v for k, v in claude.items() if k != "BASH_ENV"}
        assert shell(no_hook, f". {shlex.quote(str(session))}; ") == first
        assert shell(dict(claude, **second)) == first
        assert shell(dict(claude, **first, FLEET_HEADLESS="1")) == blank
        removed = dict(claude, **first)
        del removed["DISPLAY"]
        assert shell(removed) == blank
        assert (
            shell(dict(claude, DISPLAY="localhost:10.0"))["DISPLAY"] == "localhost:10.0"
        )
        assert shell(dict(claude, DISPLAY=":462"))["DISPLAY"] == ":462"
        assert shell(dict(claude, CLAUDE_CODE_SESSION_ID="unrelated")) == blank
        nested = dict(claude, **first, FLEET_AGENT="codex", CODEX_THREAD_ID="inner")
        assert shell(nested) == blank
        # A detached app started from the agent's Bash shell (outside the
        # space cgroup) must be swept when the private desktop closes.
        stray_pid = int(
            sp.check_output(
                [
                    "bash",
                    "-c",
                    f"{shlex.quote(sys.executable)} -c "
                    '"import os, subprocess; '
                    "assert os.environ.get('DISPLAY'); "
                    "p = subprocess.Popen(['sleep', '300'], start_new_session=True, "
                    'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '
                    'print(p.pid)"',
                ],
                env=claude,
                cwd=work,
                text=True,
            ).strip()
        )
        assert Path(f"/proc/{stray_pid}").exists()
        a.proc.kill()
        eventually(lambda: not Path(first["XAUTHORITY"]).parent.exists())
        eventually(lambda: not Path(f"/proc/{stray_pid}").exists())
        assert shell(dict(claude, **first)) == blank
        # A second server claiming the same thread makes the mapping ambiguous.
        # It may also re-use the killed server's X display number.
        another = dict(t3, FLEET_AGENT="t3", CODEX_THREAD_ID="outer")
        with contextlib.closing(Client(env=another)) as duplicate:
            duplicate.call("screen_info")
            assert shell(t3, login=True) == blank
            assert shell(dict(claude, **first)) == blank
            duplicate.call("close_screen")
        assert shell(t3, login=True) == second
        b.call("close_screen")
        assert shell(t3, login=True) == blank
    with contextlib.closing(Client(env=env)) as anonymous:
        assert anonymous.request("tools/call", name="screen_info", _meta=[])["isError"]
        private = expected(anonymous.call("screen_info"))
        assert not Path(private["XAUTHORITY"]).with_name("agent").exists()
        assert shell(claude) == blank


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        clean = {
            "HOME": tmp,
            "CODEX_HOME": str(base / "codex"),
            "USER": os.environ["USER"],
            "PATH": os.environ["PATH"],
            "SHELL": shutil.which("bash"),
            "XDG_RUNTIME_DIR": str(RUNTIME),
        }
        (base / "codex").mkdir()
        codex(base, clean)
        other_shells(base, clean)
        print("agent display inheritance, isolation and cleanup passed", flush=True)
