"""Stdio MCP for fleet-space. Starting or listing tools never starts X."""

import base64
import inspect
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

from space import Space, info, spawn

TOOLS = {}
SHELL_INTEGRATION = os.getenv("FLEET_SHELL_INTEGRATION") == "true"
BUTTONS = {"left": "1", "middle": "2", "right": "3"}
WHEEL = {"up": "4", "down": "5", "left": "6", "right": "7"}


def tool(fn):
    params = list(inspect.signature(fn).parameters.values())[1:]
    TOOLS[fn.__name__] = (
        fn,
        {
            "name": fn.__name__,
            "description": inspect.cleandoc(fn.__doc__),
            "inputSchema": {
                "type": "object",
                "properties": {
                    p.name: {"type": {str: "string", int: "integer"}[p.annotation]}
                    for p in params
                },
                "required": [
                    p.name for p in params if p.default is inspect.Parameter.empty
                ],
                "additionalProperties": False,
            },
        },
    )
    return fn


@tool
def screen_info(space):
    """Start or locate this session's private desktop. Includes viewer and app launch instructions."""
    message = info(space.key)
    if (space.home / "agent").is_file():
        message += (
            '\nCheck echo "$DISPLAY" in a new Bash command. Use fleet-space run '
            "for managed apps or if the display doesn't match."
        )
    return message


@tool
def screenshot(space):
    """Return a PNG of this desktop. Coordinates start at the top left."""
    return space.run("magick", "import", "-window", "root", "-depth", "8", "png:-")


@tool
def windows(space):
    """List visible windows with titles and geometry."""
    ids = re.findall(rb"0x[0-9a-f]+", space.run("xprop", "-root", "_NET_CLIENT_LIST"))
    rows = []
    for wid in ids[:100]:
        try:
            title = (
                space.run("xdotool", "getwindowname", wid)
                .decode(errors="replace")
                .strip()
            )
            geo = (
                space.run("xdotool", "getwindowgeometry", "--shell", wid)
                .decode()
                .splitlines()
            )
            rows.append(" ".join([*geo, title]))
        except RuntimeError:
            continue  # a popup may have closed
    return "\n".join(rows) or "No windows"


@tool
def open_url(space, url: str):
    """Open an HTTP(S) URL in this screen's disposable Chromium profile."""
    uri = urlsplit(url)
    if (
        uri.scheme not in ("http", "https")
        or not uri.hostname
        or not url.lower().startswith(("http://", "https://"))
    ):
        raise ValueError("expected an HTTP(S) URL")
    spawn(
        space.key,
        [
            "chromium",
            "--ozone-platform=x11",
            "--no-first-run",
            "--disable-background-networking",
            "--no-default-browser-check",
            "--password-store=basic",
            "--user-data-dir=" + str(space.home / "chromium"),
            "--start-maximized",
            "--new-window",
            url,
        ],
    )
    return "Opening Chromium. Use screenshot after it loads."


def point(x, y):
    if not (0 <= x < 1440 and 0 <= y < 900):
        raise ValueError("outside the 1440x900 screen")
    return ["mousemove", str(x), str(y)]


@tool
def click(space, x: int, y: int, button: str = "left", count: int = 1):
    """Click left, middle or right at (x,y). Use count=2 for a double click."""
    if not 1 <= count <= 10:
        raise ValueError("expected 1 to 10 clicks")
    space.run("xdotool", *point(x, y), "click", "--repeat", str(count), BUTTONS[button])


@tool
def move(space, x: int, y: int):
    """Move the pointer without clicking."""
    space.run("xdotool", *point(x, y))


@tool
def drag(space, x1: int, y1: int, x2: int, y2: int):
    """Drag with the left mouse button."""
    # Openbox starts a drag on the first motion past its threshold. Give it
    # time to grab the pointer and receive further motion before releasing.
    args = [*point(x1, y1), "mousedown", "1"]
    steps = 10
    for i in range(1, steps + 1):
        x = x1 + (x2 - x1) * i // steps
        y = y1 + (y2 - y1) * i // steps
        args.extend(["sleep", "0.02", *point(x, y)])
    space.run("xdotool", *args, "sleep", "0.02", "mouseup", "1")


@tool
def scroll(space, x: int, y: int, direction: str = "down", amount: int = 3):
    """Scroll up, down, left or right by 1 to 100 steps."""
    if not 1 <= amount <= 100:
        raise ValueError("expected 1 to 100 steps")
    space.run(
        "xdotool", *point(x, y), "click", "--repeat", str(amount), WHEEL[direction]
    )


@tool
def type_text(space, text: str):
    """Type up to 4096 characters into the focused window."""
    if len(text) > 4096:
        raise ValueError("type at most 4096 characters at a time")
    space.run("xdotool", "type", "--delay", "5", "--file", "-", input=text.encode())


@tool
def key(space, keys: str):
    """Press a key or shortcut such as Return, ctrl+l or alt+Tab."""
    if not keys or any(not (c.isalnum() or c in "_+") for c in keys):
        raise ValueError("send one key combination at a time")
    space.run("xdotool", "key", "--", keys)


@tool
def launch(space, app: str):
    """Open a terminal or a blank browser. For other programs use fleet-space run from the shell."""
    if app == "terminal":
        argv = ["xterm", "-fa", "DejaVu Sans Mono", "-fs", "12"]
    elif app == "browser":
        argv = [
            "chromium",
            "--ozone-platform=x11",
            "--no-first-run",
            "--user-data-dir=" + str(space.home / "chromium"),
            "--new-window",
            "about:blank",
        ]
    else:
        raise ValueError("choose terminal or browser")
    return f"Started {app} (PID {spawn(space.key, argv)})"


@tool
def close_screen(space):
    """Close this session's screen and all its applications, discarding the browser profile."""
    if space:
        space.close()
    return "Screen closed"


def session_key(params):
    # Codex sends the native thread on each call, even when a single stdio
    # process serves multiple threads. Never guess from a PID, cwd or screen.
    meta = params.get("_meta", {})
    if not isinstance(meta, dict):
        raise TypeError("invalid MCP metadata")
    thread = meta.get("threadId")
    if thread is not None:
        if not isinstance(thread, str) or not thread:
            raise ValueError("invalid MCP thread ID")
        return "codex:" + thread
    # Match the shell's choice when a nested CLI inherits its parent's IDs.
    active = os.getenv("FLEET_AGENT")
    for provider, name in (
        ("claude", "CLAUDE_CODE_SESSION_ID"),
        ("codex", "CODEX_THREAD_ID"),
        ("t3", "T3CODE_THREAD_ID"),
    ):
        if (not active or active == provider) and (value := os.getenv(name)):
            return f"{provider}:{value}"
    return None  # anonymous stdio clients still get their own manual desktop


def call(sessions, params):
    try:
        fn, _schema = TOOLS[params["name"]]
        args = params.get("arguments") or {}
        inspect.signature(fn).bind(None, **args)
        for k, v in args.items():
            if type(v) is not fn.__annotations__[k]:
                raise ValueError(f"wrong type for {k}")
        sid = session_key(params)
        if fn is close_screen:
            result = fn(sessions.pop(sid, None))
        else:
            if sid in sessions and sessions[sid].process.poll() is not None:
                sessions.pop(sid).close()
                raise RuntimeError(
                    "This desktop stopped. Use screen_info to start a new one."
                )
            if sid not in sessions:
                sessions[sid] = Space(sid if SHELL_INTEGRATION else None)
            result = fn(sessions[sid], **args)
        if isinstance(result, bytes):
            item = {
                "type": "image",
                "data": base64.b64encode(result).decode(),
                "mimeType": "image/png",
            }
        else:
            item = {"type": "text", "text": result or "ok"}
        return {"content": [item]}
    except (
        KeyError,
        ValueError,
        TypeError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        return {
            "isError": True,
            "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
        }


def serve():
    sessions = {}
    try:
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
                continue
            out = {"jsonrpc": "2.0", "id": msg["id"]}
            method = msg["method"]
            params = msg.get("params") or {}
            if method == "initialize":
                out["result"] = {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "serverInfo": {"name": "fleet_desktop", "version": "1.0"},
                    "capabilities": {"tools": {}},
                    "instructions": "Call screen_info before GUI work. Use fleet-space run ID for managed apps. Close the screen when done.",
                }
            elif method == "ping":
                out["result"] = {}
            elif method == "tools/list":
                out["result"] = {"tools": [schema for _, schema in TOOLS.values()]}
            elif method == "tools/call":
                out["result"] = call(sessions, params)
            else:
                out["error"] = {"code": -32601, "message": "Method not found"}
            print(json.dumps(out), flush=True)
    finally:
        for space in sessions.values():
            space.close()


if __name__ == "__main__":
    serve()
