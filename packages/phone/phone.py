"""One device API shared by the shell and the thread-scoped MCP."""

import argparse
import base64
import contextlib
import json
import re
import select
import subprocess as sp
import sys
from pathlib import Path

from agent_session import session_key
from android import docker
from ios import administer, check_template, members
from session import Lease, configuration, directory, phones, request

# Positional arguments in the CLI, named arguments in MCP. '?' means optional.
ACTIONS = {
    "screenshot": (
        "",
        "Read the current phone screen as a PNG. Tap using screenshot pixels.",
    ),
    "snapshot": (
        "",
        "Read visible UI elements. iOS labels and @refs work with select.",
    ),
    "tap": ("x y", "Tap a pixel in the portrait screenshot."),
    "select": ("target", "Tap a visible label, or an iOS @ref from snapshot."),
    "swipe": (
        "x y to_x to_y ms?",
        "Swipe between portrait screenshot pixels over 1–5000 ms.",
    ),
    "type_text": ("text", "Enter a line in the focused field."),
    "press": ("key", "Press a key, e.g. home, back or enter."),
    "open_url": (
        "url",
        "Open a URL or deep link handled by the device or running APK.",
    ),
    "configure": ("appearance", "Set light or dark appearance."),
    "install": (
        "app",
        "Install a local .ipa or .app, or replace the Android session with a fresh APK.",
    ),
    "launch": (
        "bundle?",
        "Launch an iOS bundle ID, or omit bundle to restart the Android APK.",
    ),
    "logs": ("", "Read recent app logs. These may contain sensitive data."),
    "record": (
        "action",
        "Use start then stop for an MP4 under ~/Videos/fleet-phone. Limit 5 minutes.",
    ),
    "reset": (
        "",
        "Discard this phone's app data and obtain a clean device. Reinstalls the Android APK.",
    ),
    "close": ("", "Release this phone and discard its state."),
}
NUMBERS = {"x", "y", "to_x", "to_y", "ms"}
START = {
    "open_ios": (
        "app?",
        "Lease an iPhone. Optionally install a local .ipa or .app. Use launch next.",
    ),
    "open_android": (
        "app",
        "Open an APK in a private apksim. Native libraries must include x86_64.",
    ),
    "devices": (
        "",
        "List only this agent's phones. Returns IDs for the optional device argument.",
    ),
}
TOOLS = {**START, **ACTIONS}


def schema(name):
    fields, desc = TOOLS[name]
    args = fields.split()
    if name in ACTIONS:
        args.append("device?")
    props = {}
    for arg in args:
        key = arg.rstrip("?")
        props[key] = {"type": "integer" if key in NUMBERS else "string"}
    if "device" in props:
        props["device"]["description"] = (
            "Session phone ID or platform. Optional with one phone."
        )
    if "app" in props:
        props["app"]["description"] = "Absolute path on this host."
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": props,
            "additionalProperties": False,
            "required": [a for a in args if not a.endswith("?")],
        },
    }


def arguments(name, given):
    spec = schema(name)["inputSchema"]
    if not isinstance(given, dict) or set(given) - spec["properties"].keys():
        raise ValueError(f"unknown arguments for {name}")
    args = given.copy()
    for key in spec["required"]:
        if key not in args:
            raise ValueError("missing " + key)
    for k, v in args.items():
        if type(v) is not (int if k in NUMBERS else str):
            raise TypeError("invalid " + k)
    if name == "swipe":
        args.setdefault("ms", 300)
    if name == "launch":
        args.setdefault("bundle", "")
    if "app" in args and not Path(args["app"]).is_absolute():
        raise ValueError("app must be an absolute path")
    return args


def choose(devices, selector):
    matches = [
        d for d in devices if not selector or selector in (d["id"], d["platform"])
    ]
    if len(matches) != 1:
        raise ValueError("select exactly one of this session's phones by ID")
    return matches[0]["id"]


class Client:
    def __init__(self):
        self.sessions = {}

    def call(self, params):
        agent = session_key(params)
        if agent and not re.fullmatch(r"[a-z0-9]+:[a-zA-Z0-9._:%-]{1,512}", agent):
            raise ValueError("invalid agent identity")
        leases = self.sessions.setdefault(agent, {})
        name = params["name"]
        args = arguments(name, params.get("arguments", {}))
        for key in list(leases):
            if (
                leases[key].proc.poll() is not None
                or not (directory(key) / "ready").exists()
            ):
                leases.pop(key).close()
        if name == "devices":
            return [
                json.loads((directory(key) / "ready").read_text()) for key in leases
            ]
        if name in START:
            lease = Lease(name[5:], args.get("app", ""), agent)
            leases[lease.key] = lease
            return lease.info
        key = choose([lease.info for lease in leases.values()], args.pop("device", ""))
        if name == "close":
            request(key, "close")
            leases.pop(key).close()
            return "closed"
        return request(key, name, args)

    def close(self):
        for phones_by_id in self.sessions.values():
            for lease in phones_by_id.values():
                lease.close()


def reply(client, method, params):
    if method == "initialize":
        cfg = configuration()
        starters = [f"open_{p}" for p in ("ios", "android") if cfg[p]["enable"]]
        return {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "serverInfo": {"name": "fleet_phone", "version": "1.0"},
            "capabilities": {"tools": {}},
            "instructions": (
                f"Open a private phone with {' or '.join(starters)}. "
                "Use devices for IDs. Close it when done."
            ),
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        cfg = configuration()
        return {
            "tools": [
                schema(n)
                for n in TOOLS
                if not n.startswith("open_") or n == "open_url" or cfg[n[5:]]["enable"]
            ]
        }
    if method == "tools/call":
        try:
            result = client.call(params)
            if isinstance(result, bytes):
                item = {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": base64.b64encode(result).decode(),
                }
            else:
                item = {
                    "type": "text",
                    "text": result if isinstance(result, str) else json.dumps(result),
                }
            return {"content": [item]}
        except (
            OSError,
            EOFError,
            ValueError,
            TypeError,
            RuntimeError,
            KeyError,
            sp.SubprocessError,
        ) as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)[:1800]}],
            }
    return None


def serve():
    client = Client()
    try:
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
                continue
            out = {"jsonrpc": "2.0", "id": msg["id"]}
            params = msg.get("params") or {}
            if not isinstance(params, dict):
                out["error"] = {"code": -32602, "message": "Expected named parameters"}
                print(json.dumps(out), flush=True)
                continue
            result = reply(client, msg["method"], params)
            if result is None:
                out["error"] = {"code": -32601, "message": "Method not found"}
            else:
                out["result"] = result
            print(json.dumps(out), flush=True)
    finally:
        client.close()


def resolve(selector):
    if selector not in ("android", "ios"):
        directory(selector)
        return selector
    agent = session_key({})
    if not agent:
        raise ValueError("use the ID from fleet-phone list outside an agent shell")
    mine = []
    for info in phones():
        with contextlib.suppress(OSError):
            if (directory(info["id"]) / "agent").read_text().strip() == agent:
                mine.append(info)
    return choose(mine, selector)


def cli():
    parser = argparse.ArgumentParser(
        description="Manage local x86Sim and apksim sessions."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List local phone IDs").add_argument(
        "--json", action="store_true"
    )
    for cmd in ("prepare", "hold"):
        sub = commands.add_parser(
            cmd,
            help="Prepare runtimes"
            if cmd == "prepare"
            else "Hold a phone until Enter or EOF",
        )
        sub.add_argument("platform", choices=("ios", "android"))
        if cmd == "hold":
            sub.add_argument("app", nargs="?")
    warm = commands.add_parser(
        "warm", help="Preboot up to COUNT iPhones for low-latency leases"
    )
    warm.add_argument("count", type=int, nargs="?")
    commands.add_parser("park", help="Stop an idle x86Sim pool and keep the template")
    view = commands.add_parser("view", help="View a live phone via loopback")
    view.add_argument("device")
    view.add_argument("--control", action="store_true")
    commands.add_parser("doctor", help="Check locally prepared runtimes")
    for name, (fields, desc) in ACTIONS.items():
        sub = commands.add_parser(name, help=desc)
        sub.add_argument("device")
        for field in fields.split():
            key = field.rstrip("?")
            sub.add_argument(
                key,
                type=int if key in NUMBERS else str,
                **({"nargs": "?"} if field.endswith("?") else {}),
            )
        if name == "screenshot":
            sub.add_argument("--out", type=Path)
    args = vars(parser.parse_args())
    cmd = args.pop("command")
    cfg = configuration()
    if cmd == "list":
        if args["json"]:
            print(json.dumps(list(phones())))
        else:
            for d in phones():
                print(
                    d["id"],
                    d["platform"],
                    d["device"],
                    d.get("app", ""),
                    "  fleet-phone view",
                    d["id"],
                )
    elif cmd == "doctor":
        if cfg["android"]["enable"]:
            try:
                docker("image", "inspect", "-f", "{{.Id}}", cfg["android"]["image"])
            except RuntimeError as err:
                raise RuntimeError(
                    "check Docker access and run fleet-phone prepare android"
                ) from err
            print("apksim image ready")
        if cfg["ios"]["enable"]:
            check_template(cfg["ios"])
            rows = members(cfg["ios"])
            if len(rows) < cfg["ios"]["maxSessions"] or any(
                m["state"] == "broken" for m in rows.values()
            ):
                raise RuntimeError("run fleet-phone prepare ios")
            print("x86Sim pool", len(rows), "devices")
    elif cmd in ("warm", "park"):
        if not cfg["ios"]["enable"]:
            raise ValueError("iOS disabled")
        administer(cfg["ios"], cmd, args.get("count"))
    elif cmd in ("prepare", "hold"):
        platform = args["platform"]
        if not cfg[platform]["enable"]:
            raise ValueError(f"{platform} disabled")
        if cmd == "hold":
            app = str(Path(args["app"]).resolve()) if args["app"] else ""
            lease = Lease(platform, app, session_key({}))
            try:
                print(json.dumps(lease.info), flush=True)
                while (
                    lease.proc.poll() is None
                    and (directory(lease.key) / "ready").exists()
                ):
                    if select.select([sys.stdin], [], [], 1)[0]:
                        break
            finally:
                lease.close()
        elif platform == "ios":
            administer(cfg["ios"], "prepare")
        else:
            sp.run(["docker", "pull", cfg["android"]["image"]], check=True)
    else:
        key = resolve(args.pop("device"))
        if cmd == "view":
            from viewer import view_phone

            return view_phone(key, args["control"])
        if cmd == "install":
            args["app"] = str(Path(args["app"]).resolve())
        out = args.pop("out", None)
        result = request(
            key, cmd, arguments(cmd, {k: v for k, v in args.items() if v is not None})
        )
        if isinstance(result, bytes):
            if out:
                out.write_bytes(result)
            elif sys.stdout.isatty():
                raise ValueError("use --out FILE or redirect the PNG")
            else:
                sys.stdout.buffer.write(result)
        else:
            print(result)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--mcp"]:
            serve()
        else:
            cli()
    except KeyboardInterrupt:
        pass
    except (
        ValueError,
        KeyError,
        OSError,
        RuntimeError,
        EOFError,
        sp.SubprocessError,
    ) as exc:
        sys.exit(f"fleet-phone: {exc}")
