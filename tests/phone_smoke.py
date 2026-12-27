"""Opt-in live tests using a trusted local app. No accounts, model requests or external viewers."""

import argparse
import base64
import json
import os
import subprocess as sp
import time
import urllib.error
import urllib.request
from pathlib import Path


class Client:
    def __init__(self):
        self.proc = sp.Popen(
            ["fleet-phone-mcp"], text=True, stdin=sp.PIPE, stdout=sp.PIPE
        )
        self.seq = 0

    def rpc(self, method, **params):
        self.seq += 1
        self.proc.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "method": method, "id": self.seq, "params": params}
            )
            + "\n"
        )
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline())
        assert reply["id"] == self.seq, reply
        return reply["result"]

    def call(self, name, who="mine", **kwargs):
        result = self.rpc(
            "tools/call", name=name, arguments=kwargs, _meta={"threadId": who}
        )
        item = result["content"][0]
        if result.get("isError"):
            raise RuntimeError(item["text"])
        if item["type"] == "image":
            assert item["mimeType"] == "image/png"
            return base64.b64decode(item["data"])
        return item["text"]

    def __enter__(self):
        assert self.rpc("initialize")["serverInfo"]["name"] == "fleet_phone"
        assert self.rpc("tools/list")["tools"]
        assert self.call("devices") == "[]"
        return self

    def __exit__(self, *_):
        self.proc.stdin.close()
        self.proc.wait(timeout=45)
        self.proc.stdout.close()


def wait_until(fn, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(0.25)
    raise TimeoutError("phone did not reach expected state")


def cli(*args):
    return sp.check_output(
        ["fleet-phone", *args],
        env=dict(os.environ, FLEET_AGENT="codex", CODEX_THREAD_ID="mine"),
    )


def check_viewer(key, client):
    with sp.Popen(
        ["fleet-phone", "view", key, "--control"], text=True, stdout=sp.PIPE
    ) as viewer:
        try:
            viewer.stdout.readline()
            url, token = viewer.stdout.readline().strip().split()[-1].split("#")

            def post(name, secret):
                req = urllib.request.Request(
                    url,
                    data=json.dumps([name, {}]).encode(),
                    headers={
                        "Origin": url.rstrip("/"),
                        "Authorization": "Bearer " + secret,
                        "Content-Type": "application/json",
                    },
                )
                with urllib.request.urlopen(req, timeout=15) as result:
                    return result.read()

            try:
                post("screenshot", "")
                raise AssertionError("an unauthenticated request succeeded")
            except urllib.error.HTTPError as error:
                assert error.code == 403
                error.close()
            assert post("screenshot", token).startswith(b"\x89PNG")
            for action in ("screenshot", "close"):
                try:
                    client.call(action)
                    raise AssertionError("MCP still had control")
                except RuntimeError as err:
                    assert "human" in str(err)
            post("hand_back", token)
            viewer.wait(timeout=5)
            assert client.call("screenshot").startswith(b"\x89PNG")
        finally:
            if viewer.poll() is None:
                viewer.terminate()


def check(platform, path, bundle):
    with Client() as c:
        info = json.loads(c.call("open_" + platform, app=str(path.resolve())))
        key = info["id"]
        assert info["platform"] == platform
        assert json.loads(c.call("devices")) == [info]
        assert c.call("devices", "other") == "[]"
        try:
            c.call("screenshot", "other", device=key)
            raise AssertionError("cross-thread access")
        except RuntimeError as e:
            assert "session" in str(e)
        if bundle:
            c.call("launch", bundle=bundle)
            wait_until(lambda: bundle in c.call("snapshot"), 60)
        assert cli("screenshot", platform).startswith(b"\x89PNG")
        assert c.call("snapshot")
        assert c.call("screenshot").startswith(b"\x89PNG")
        check_viewer(key, c)
        path_out = Path(c.call("record", action="start"))
        time.sleep(2)
        assert Path(c.call("record", action="stop")) == path_out
        assert path_out.read_bytes()[4:8] == b"ftyp"
        path_out.unlink()
        c.call("reset")
        if platform == "ios":
            (fresh,) = json.loads(c.call("devices"))
            assert fresh["id"] == key and not fresh["app"]
            assert bundle not in c.call("snapshot")
            c.call("install", app=str(path.resolve()))
            assert json.loads(c.call("devices"))[0]["app"] == path.name
        assert c.call("screenshot").startswith(b"\x89PNG")
        c.call("close")
        assert c.call("devices") == "[]"
        print(platform, "passed MCP, shell, viewer takeover and recording")


def check_cleanup(platform, path):
    for kill in ("mcp", "worker"):
        with Client() as c:
            info = json.loads(c.call("open_" + platform, app=str(path.resolve())))
            unit = "fleet-phone-" + info["id"]
            if platform == "ios":
                member = "device-a64-" + info["device"]
                root = Path.home() / ".local/share/fleet-phone/ios/var"
                marker = root / member / "data/.fleet-phone-leased"
                assert marker.is_file()
            if kill == "mcp":
                c.proc.kill()
            else:
                sp.run(
                    [
                        "systemctl",
                        "--user",
                        "kill",
                        "--kill-whom=main",
                        "--signal=KILL",
                        unit + ".service",
                    ],
                    check=True,
                )
            # Cleanup may need minutes to erase a phone. An agent should be
            # able to resolve its next phone as soon as the worker exits.
            wait_until(
                lambda unit=unit: (
                    not (Path(os.environ["XDG_RUNTIME_DIR"]) / unit / "ready").exists()
                ),
                timeout=15,
            )
            assert info["id"] not in [
                item["id"] for item in json.loads(cli("list", "--json"))
            ]
            wait_until(
                lambda unit=unit: (
                    not (Path(os.environ["XDG_RUNTIME_DIR"]) / unit).exists()
                ),
                timeout=330 if platform == "ios" else 30,
            )
            if platform == "ios":
                state = json.loads((root / "pool/fleet.json").read_text())["members"][
                    member
                ]
                assert (state.get("lease") or {}).get("holder") != unit
                if state["state"] == "free":
                    assert not marker.exists() and marker.parent.is_dir()
                assert state["state"] in ("free", "leased"), state["state"]
            else:
                wait_until(
                    lambda unit=unit: (
                        not sp.check_output(
                            [
                                "docker",
                                "ps",
                                "-aq",
                                "--filter",
                                "label=fleet.phone=" + unit,
                            ]
                        ).strip()
                    )
                )
            print(platform, "clean shutdown after killing", kill)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apk", type=Path)
    parser.add_argument("--ipa", type=Path)
    parser.add_argument("--bundle")
    args = parser.parse_args()
    if not (args.apk or args.ipa) or (args.ipa and not args.bundle):
        parser.error("supply --apk and/or --ipa with --bundle")
    if args.apk:
        check("android", args.apk, None)
        check_cleanup("android", args.apk)
    if args.ipa:
        check("ios", args.ipa, args.bundle)
        check_cleanup("ios", args.ipa)
