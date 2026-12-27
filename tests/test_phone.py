"""Offline tests. Real simulator exercises are in phone_smoke.py."""

import io
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import android
import ios
import phone
import session
import viewer
from agent_session import session_key


class Phones(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(session, "RUNTIME", self.root))
        self.key = "aabbcc112233"
        self.home = session.directory(self.key)
        self.home.mkdir()
        self.backend = Mock()
        self.service = session.Service(self.home, self.backend)

    def test_identity_matches_native_providers(self):
        with patch.dict(
            os.environ,
            {"CODEX_THREAD_ID": "outer", "CLAUDE_CODE_SESSION_ID": "inner"},
            clear=True,
        ):
            self.assertEqual(session_key({}), "claude:inner")
            os.environ["FLEET_AGENT"] = "codex"
            self.assertEqual(session_key({}), "codex:outer")
            self.assertEqual(
                session_key({"_meta": {"threadId": "active"}}), "codex:active"
            )
            with self.assertRaises(ValueError):
                session_key({"_meta": {"threadId": 2}})

    def test_session_limit_and_id(self):
        for bad in ("..", "F" * 12, self.key + "/socket"):
            with self.assertRaises(ValueError):
                session.directory(bad)
        with (
            session.allocate("ios", 1),
            session.allocate("android", 1),
            self.assertRaisesRegex(RuntimeError, "all 1 ios"),
        ):
            session.allocate("ios", 1)
        with session.allocate("ios", 1):
            pass

    def test_mcp_keeps_threads_separate_and_rejects_ambiguous_device(self):
        client = phone.Client()
        nextid = iter((self.key, "123456abcdef"))

        def create(platform, _, agent):
            key = next(nextid)
            info = {"platform": platform, "id": key}
            session.directory(key).mkdir(exist_ok=True)
            (session.directory(key) / "ready").write_text(json.dumps(info))
            lease = Mock(key=key, info=info)
            lease.proc.poll.return_value = None
            self.assertEqual(agent, "codex:mine")
            return lease

        def call(name, who="mine", **kwargs):
            return client.call(
                {"name": name, "_meta": {"threadId": who}, "arguments": kwargs}
            )

        with (
            patch("phone.Lease", create),
            patch("phone.request", return_value="ok") as request,
        ):
            call("open_android", app="/a.apk")
            self.assertEqual(call("devices", "other"), [])
            with self.assertRaises(ValueError):
                call("screenshot", "other", device=self.key)
            call("open_ios")
            with self.assertRaises(ValueError):
                call("snapshot")
            self.assertEqual(call("snapshot", device="android"), "ok")
            request.assert_called_once_with(self.key, "snapshot", {})
            call("close", device=self.key)
            self.assertEqual(len(call("devices")), 1)
            (self.root / "fleet-phone-123456abcdef/ready").unlink()
            self.assertEqual(call("devices"), [])

    def test_no_runtime_started_on_discovery(self):
        for enabled in ({"android"}, {"ios"}, {"android", "ios"}):
            cfg = {p: {"enable": p in enabled} for p in ("android", "ios")}
            with (
                self.subTest(enabled=enabled),
                patch("phone.configuration", return_value=cfg),
                patch("phone.Lease") as lease,
            ):
                client = phone.Client()
                intro = phone.reply(client, "initialize", {})["instructions"]
                tools = phone.reply(client, "tools/list", {})["tools"]
                names = [t["name"] for t in tools]
                for platform in cfg:
                    name = f"open_{platform}"
                    self.assertEqual(name in names, platform in enabled)
                    self.assertEqual(name in intro, platform in enabled)
                self.assertIn("open_url", names)
                lease.assert_not_called()

    def test_validated_inputs_and_defaults(self):
        for name, args in [
            ("tap", {"x": True, "y": 2}),
            ("tap", {"x": 1}),
            ("screenshot", {"out": "/etc/passwd"}),
            ("open_android", {"app": "./a.apk"}),
        ]:
            with self.assertRaises((ValueError, TypeError)):
                phone.arguments(name, args)
        self.assertEqual(phone.arguments("launch", {}), {"bundle": ""})
        self.assertEqual(
            phone.arguments("swipe", {"x": 0, "y": 0, "to_x": 4, "to_y": 5})["ms"], 300
        )
        for name, args in [
            ("tap", {"x": -1, "y": 3}),
            ("press", {"key": "--help"}),
            ("swipe", {"ms": 0}),
            ("open_url", {"url": "file:///etc/hosts"}),
            ("configure", {"appearance": "dim"}),
            ("select", {"target": "--phone"}),
            ("command", {"line": "shell"}),
        ]:
            with self.assertRaises(ValueError):
                self.service.call(name, args, None)
        self.assertFalse(self.backend.mock_calls)

    def test_lockout_and_handback(self):
        c = self.service.call
        c("take_control", {}, "viewer")
        for other in (None, "second"):
            for name in ("tap", "logs", "close", "record", "screenshot", "hand_back"):
                with self.assertRaisesRegex(RuntimeError, "human"):
                    c(name, {}, other)
        c("tap", {"x": 1, "y": 2}, "viewer")
        self.backend.tap.assert_called_once_with(x=1, y=2)
        c("hand_back", {}, "viewer")
        c("snapshot", {}, None)
        c("take_control", {}, "viewer")
        self.service.heartbeat = time.monotonic() - 13
        c("snapshot", {}, None)
        with self.assertRaisesRegex(RuntimeError, "expired"):
            c("screenshot", {}, "viewer")
        self.service.recorder = Mock()
        with self.assertRaisesRegex(RuntimeError, "recording"):
            c("take_control", {}, "viewer")
        with self.assertRaises(ValueError):
            c("reset", {}, None)

    def test_socket_transports_binary_image_and_errors(self):
        self.backend.screenshot.return_value = b"\x89PNG\n" + os.urandom(320000)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.home / "control"))
            server.listen()

            def answer():
                for _ in range(2):
                    with server.accept()[0] as conn:
                        self.service.handle(conn)

            worker = threading.Thread(target=answer, daemon=True)
            worker.start()
            self.assertEqual(
                session.request(self.key, "screenshot"),
                self.backend.screenshot.return_value,
            )
            with self.assertRaisesRegex(RuntimeError, "unknown phone"):
                session.request(self.key, "unsafe")
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def test_apk_abi_and_control_protocol(self):
        apk = self.root / "sample, one.apk"
        with zipfile.ZipFile(apk, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"")
        self.assertEqual(android.validate_apk(str(apk)), apk)
        with zipfile.ZipFile(apk, "a") as archive:
            archive.writestr("lib/arm64-v8a/liba.so", b"")
        with self.assertRaisesRegex(ValueError, "x86_64"):
            android.validate_apk(str(apk))
        with zipfile.ZipFile(apk, "a") as archive:
            archive.writestr("lib/x86_64/liba.so", b"")
        self.assertEqual(android.validate_apk(str(apk)), apk)
        self.assertIn('"src=', android.mount(apk, "/app.apk"))
        with self.assertRaises(ValueError):
            android.Android(self.home, {}).type_text("one\nrestart")
        jpg = b"\xff\xd8example"
        header = struct.pack(">IIIQI", 20 + len(jpg), 200, 320, 1000000, 0)
        self.assertEqual(android.frame(io.BytesIO(header + jpg)), jpg)
        for stream in (header[:4], header + jpg[:-1], bytes(24)):
            with self.assertRaises((ValueError, EOFError)):
                android.frame(io.BytesIO(stream))

    def test_ios_checks_the_installed_template_before_leasing(self):
        cfg = {"model": "iPhone 17 Pro", "os": "27.2", "runtime": "24B8117"}
        runtime = "ios-27.2-24B8117-arm64"
        template = self.root / "var/device-a64-fleet-template"
        with patch("ios.variables", return_value={"X86SIM_DATA": str(self.root)}):
            with self.assertRaisesRegex(RuntimeError, "runtime"):
                ios.check_template(cfg)
            (self.root / "runtimes" / runtime / "RuntimeRoot").mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, "template"):
                ios.check_template(cfg)
            template.mkdir(parents=True)
            (template / "runtime").write_text(runtime + "\n")
            (template / "model").write_text(cfg["model"])
            ios.check_template(cfg)
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                ios.check_template(dict(cfg, model="another iPhone"))

    def test_metadata_follows_reinstalled_app_and_reassigned_ios_clone(self):
        self.service.info = {
            "platform": "ios",
            "id": self.key,
            "device": "fleet-1",
            "app": "",
        }
        self.service.call("install", {"app": "/tmp/example.ipa"}, None)
        published = self.home / "ready"
        self.assertEqual(json.loads(published.read_text())["app"], "example.ipa")
        self.backend.reset.return_value = "fleet-2"
        self.service.call("reset", {}, None)
        info = json.loads(published.read_text())
        self.assertEqual(
            (info["app"], info["device"], info["id"]), ("", "fleet-2", self.key)
        )

    def test_ios_cannot_be_reused_after_interrupted_erase(self):
        data = self.root / "var/device-a64-fleet-1/data"
        data.mkdir(parents=True)
        with patch("ios.variables", return_value={"X86SIM_DATA": str(self.root)}):
            ios.mark_clean_clone({}, "fleet-1")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                ios.mark_clean_clone({}, "fleet-1")
            with self.assertRaises(ValueError):
                ios.mark_clean_clone({}, "../wrong")
            data.rename(data.with_name("old"))
            data.mkdir()
            ios.mark_clean_clone({}, "fleet-1")

    def test_killed_worker_disappears_before_erase(self):
        for marker in ("active", "ready", "control"):
            (self.home / marker).touch()

        def reaping(cfg, name):
            self.assertEqual(name, self.home.name)
            self.assertTrue((self.home / "active").exists())
            self.assertFalse((self.home / "ready").exists())
            self.assertFalse((self.home / "control").exists())

        with (
            patch("session.configuration", return_value={"ios": {}}),
            patch("session.reap_worker", side_effect=reaping) as reap,
        ):
            session.cleanup(self.key, "ios")
            reap.assert_called_once()

    def test_ios_killed_worker_reaps_only_its_own_lease(self):
        member = "device-a64-fleet-1"
        row = {"state": "leased", "lease": {"holder": self.home.name}}
        with (
            patch("ios.members", return_value={member: row}),
            patch("ios.sim") as command,
            patch("ios.wait_for_erase") as wait,
        ):
            ios.reap_worker({}, "other")
            command.assert_not_called()
            ios.reap_worker({}, self.home.name)
            command.assert_called_once_with({}, "pool", "status", "--json")
            wait.assert_called_once_with({}, member)

    def test_foreign_ios_lease_is_never_used_or_released(self):
        device = ios.IOS(self.home, {})
        device.phone = "fleet-1"
        device.renewed = time.monotonic()
        row = {
            "state": "leased",
            "lease": {"holder": self.home.name, "holder_pid": os.getpid()},
        }
        with (
            patch("ios.members", return_value={"device-a64-fleet-1": row}),
            patch("ios.sim") as command,
        ):
            self.assertTrue(device.owns())
            row["lease"]["holder"] = "other"
            with self.assertRaisesRegex(RuntimeError, "expired"):
                device.tap(1, 2)
            device.close()
            command.assert_not_called()

    def test_viewer_is_local_and_read_only_by_default(self):
        for control in (False, True):
            server, token, owner = viewer.viewer(self.key, control)
            self.assertEqual(server.server_address[0], "127.0.0.1")
            origin = f"http://127.0.0.1:{server.server_port}"

            def send(name, auth=token, source=origin, origin=origin):
                req = urllib.request.Request(
                    origin + "/",
                    data=json.dumps([name, {}]).encode(),
                    headers={"Origin": source, "Authorization": "Bearer " + auth},
                )
                try:
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        return resp.status, resp.read()
                except urllib.error.HTTPError as error:
                    error.close()
                    return error.code, b""

            with server, patch("viewer.request", return_value=b"frame") as req:
                t = threading.Thread(
                    target=server.serve_forever, args=(0.01,), daemon=True
                )
                t.start()
                try:
                    self.assertEqual(send("screenshot", auth="")[0], 403)
                    self.assertEqual(
                        send("screenshot", source="https://elsewhere")[0], 403
                    )
                    self.assertEqual(send("install")[0], 403)
                    req.assert_not_called()
                    self.assertEqual(send("screenshot"), (200, b"frame"))
                    self.assertEqual(send("press")[0], 200 if control else 403)
                    if control:
                        req.assert_any_call(self.key, "take_control", owner=owner)
                finally:
                    server.shutdown()
                    t.join(3)


if __name__ == "__main__":
    unittest.main()
