import json
import os
import sqlite3
import subprocess as sp
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import doctor
import update_apply
import watchdog
from reserve import MIB, Reserve


class TestReserve(unittest.TestCase):
    def test_release_and_rearm_without_touching_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            reserve = Reserve(tmp, MIB, MIB)
            self.addCleanup(reserve.close)
            self.assertEqual(reserve.check(2 * MIB), "released")
            self.assertEqual(reserve.check(3 * MIB), "armed")
            f = reserve.file
            self.assertEqual(reserve.check(MIB), "armed")
            self.assertEqual(reserve.check(MIB - 1), "released")
            self.assertTrue(f.closed)
            self.assertEqual(reserve.check(2 * MIB), "released")
            self.assertEqual(reserve.check(4 * MIB), "armed")
            reserve.close()

    def test_allocation_failure_leaves_no_reserve(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("reserve.os.posix_fallocate", side_effect=OSError),
        ):
            reserve = Reserve(tmp, MIB, MIB)
            with self.assertRaises(OSError):
                reserve.check(10 * MIB)
            self.assertIsNone(reserve.file)


class TestNetwork(unittest.TestCase):
    def test_intentional_states(self):
        with patch("watchdog.active", return_value=True), patch("watchdog.run") as run:
            for state in ("Running", "Stopped", "NeedsLogin", "NeedsMachineAuth"):
                run.return_value = json.dumps({"BackendState": state})
                self.assertFalse(watchdog.tailscale_failed())
            run.side_effect = sp.TimeoutExpired("tailscale", 10)
            self.assertTrue(watchdog.tailscale_failed())
        with patch("watchdog.active", return_value=False):
            self.assertFalse(watchdog.tailscale_failed())

    def test_nonzero_login_response_is_left_alone(self):
        failure = sp.CalledProcessError(
            1, "tailscale", output=json.dumps({"BackendState": "NeedsLogin"})
        )
        with (
            patch("watchdog.active", return_value=True),
            patch("watchdog.run", side_effect=failure),
        ):
            self.assertFalse(watchdog.tailscale_failed())

    def test_local_failure_threshold_and_cooldown(self):
        with (
            patch("watchdog.default_link", return_value="eth0"),
            patch("watchdog.tailscale_failed", return_value=True) as failed,
        ):
            state = {}
            actions = [watchdog.check(state) for _ in range(18)]
            self.assertEqual([i for i, a in enumerate(actions) if a], [2, 17])
            self.assertEqual(
                actions[2], ["systemctl", "try-restart", "tailscaled.service"]
            )
            failed.return_value = False
            self.assertIsNone(watchdog.check(state))
            self.assertEqual(state["tailscale"], 0)

    def test_only_recover_a_known_managed_interface(self):
        with (
            patch("watchdog.default_link", return_value=None),
            patch("watchdog.active", return_value=True),
            patch("watchdog.run") as run,
        ):
            state = {}
            for _ in range(5):
                self.assertIsNone(watchdog.check(state))
            state["device"] = "eth0"
            link = {
                "NetworkFile": "wan.network",
                "AdministrativeState": "configured",
                "CarrierState": "no-carrier",
            }
            run.return_value = json.dumps(link)
            for _ in range(5):
                self.assertIsNone(watchdog.check(state))
            link["CarrierState"] = "carrier"
            run.return_value = json.dumps(link)
            self.assertIsNone(watchdog.check(state))
            self.assertIsNone(watchdog.check(state))
            self.assertEqual(
                watchdog.check(state), ["networkctl", "reconfigure", "eth0"]
            )


class TestDoctor(unittest.TestCase):
    def test_sudo_uses_no_password_cache_stdin_or_path_lookup(self):
        with patch("doctor.sp.run") as run:
            run.return_value.stdout = b"0\n"
            self.assertTrue(doctor.sudo_check("NoNewPrivs:\t0")[0])
            self.assertEqual(
                run.call_args.args[0],
                [
                    "/run/wrappers/bin/sudo",
                    "-n",
                    "-k",
                    "--",
                    "/run/current-system/sw/bin/id",
                    "-u",
                ],
            )
            self.assertEqual(run.call_args.kwargs["stdin"], sp.DEVNULL)
            run.return_value.stdout = b"1000\n"
            self.assertFalse(doctor.sudo_check("")[0])
            for error in (
                FileNotFoundError(),
                sp.TimeoutExpired("sudo", 5),
                sp.CalledProcessError(1, "sudo"),
            ):
                run.side_effect = error
                self.assertFalse(doctor.sudo_check("")[0])

    def test_only_private_sessions_expect_no_new_privileges(self):
        with (
            patch.dict(os.environ, RUNTIME_DIRECTORY=""),
            patch("doctor.sp.run") as run,
        ):
            status = "Name:\tpython\nNoNewPrivs:\t1\nSeccomp:\t0"
            self.assertEqual(doctor.sudo_check(status)[2], "FAIL")
            os.environ["RUNTIME_DIRECTORY"] = "/run/user/1000/fleet-space-123456abcdef"
            self.assertEqual(doctor.sudo_check(status)[2], "WARN")
            os.environ["RUNTIME_DIRECTORY"] = "/run/user/1000/fleet-phone-123456abcdef"
            self.assertEqual(doctor.sudo_check(status)[2], "WARN")
            run.assert_not_called()

    def test_codex_user_overrides_only_the_configured_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            system, user = Path(tmp) / "system.toml", Path(tmp) / "user.toml"
            self.assertFalse(doctor.codex_defaults(system, user)[0])
            system.write_text(
                'sandbox_mode = "danger-full-access"\napproval_policy = "on-request"'
            )
            self.assertFalse(doctor.codex_defaults(system, user)[0])
            user.write_text('approval_policy = "never"')
            self.assertTrue(doctor.codex_defaults(system, user)[0])
            user.write_text("[approval_policy.granular]\nrules = false")
            self.assertIn("approval=granular", doctor.codex_defaults(system, user)[1])
            user.write_text(
                'approval_policy = "never"\nsandbox_mode = "workspace-write"'
            )
            self.assertFalse(doctor.codex_defaults(system, user)[0])

    def test_claude_managed_settings_override_user_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            user, managed = Path(tmp) / "user.json", Path(tmp) / "managed.json"
            self.assertFalse(doctor.claude_defaults(user, managed)[0])
            user.write_text('{"permissions":{"defaultMode":"bypassPermissions"}}')
            self.assertTrue(doctor.claude_defaults(user, managed)[0])
            managed.write_text('{"permissions":{"defaultMode":"plan"}}')
            self.assertEqual(
                doctor.claude_defaults(user, managed), (False, "mode=plan")
            )
            managed.write_text(
                '{"permissions":{"disableBypassPermissionsMode":"disable"}}'
            )
            self.assertFalse(doctor.claude_defaults(user, managed)[0])

    def test_invalid_cli_config_cannot_leak_into_reports_or_abort_other_checks(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, CODEX_HOME=tmp, CLAUDE_CONFIG_DIR=tmp),
            patch("doctor.shutil.which", return_value="/bin/agent"),
        ):
            config = Path(tmp) / "config.toml"
            settings = Path(tmp) / "settings.json"
            rows = []
            for expected, codex, claude in (
                (
                    "unknown",
                    'approval_policy = "private-value"',
                    '{"permissions":{"defaultMode":"private-value"}}',
                ),
                (
                    "invalid",
                    'approval_policy = "private-value',
                    '{"permissions":["private-value"]}',
                ),
            ):
                config.write_text(codex)
                settings.write_text(claude)
                rows.clear()
                doctor.check_cli_defaults(lambda *row: rows.append(row), Path(tmp))
                self.assertEqual(len(rows), 2)
                for _, ok, detail, failure in rows:
                    self.assertFalse(ok)
                    self.assertEqual(failure, "WARN")
                    self.assertNotIn("private-value", detail)
                    self.assertIn(expected, detail)

    def test_skip_offline_or_invalid_remote(self):
        with patch("doctor.sp.run") as run:
            self.assertEqual(doctor.peer_report({"Online": False})[0]["status"], "WARN")
            self.assertEqual(
                doctor.peer_report({"Online": True, "DNSName": "-option"})[0]["status"],
                "FAIL",
            )
            run.assert_not_called()

    def test_remote_failure_is_reported(self):
        peer = {"Online": True, "DNSName": "peer.test."}
        rows = [{"status": "FAIL", "check": "T3", "detail": "down"}]
        with patch(
            "doctor.sp.run",
            return_value=sp.CompletedProcess([], 1, json.dumps({"peer": rows})),
        ):
            self.assertEqual(doctor.peer_report(peer), rows)


class TestUpdateApply(unittest.TestCase):
    def test_decide_matrix(self):
        self.assertEqual(update_apply.decide([], False, [], True)[0], "noop")
        self.assertEqual(update_apply.decide([], True, [], True)[0], "restart-t3")
        self.assertEqual(
            update_apply.decide([], True, ["1 active T3 run"], True)[0],
            "defer-t3-restart",
        )
        self.assertEqual(
            update_apply.decide(["kernel"], True, [], True)[0], "reboot"
        )
        self.assertEqual(
            update_apply.decide(["kernel"], True, ["1 active T3 run"], True)[0],
            "defer-reboot",
        )
        self.assertEqual(
            update_apply.decide(["kernel"], True, [], False)[0], "restart-t3"
        )
        self.assertEqual(
            update_apply.decide(["kernel"], False, [], False)[0], "reboot-pending"
        )

    def test_reboot_changes_compares_realpaths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b = root / "gen-a", root / "gen-b"
            booted, target = root / "booted", root / "target"
            for d in (a, b, booted, target):
                d.mkdir()
            for name in update_apply.BOOT_COMPONENTS:
                (a / name).write_text("v1")
                (b / name).write_text("v2")
                (booted / name).symlink_to(a / name)
                (target / name).symlink_to(a / name)
            self.assertEqual(update_apply.reboot_changes(booted, target), [])
            (target / "kernel").unlink()
            (target / "kernel").symlink_to(b / "kernel")
            self.assertEqual(update_apply.reboot_changes(booted, target), ["kernel"])
            self.assertEqual(
                update_apply.reboot_changes(root / "missing", target), []
            )

    def test_sqlite_busy_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "statev2.sqlite"
            self.assertEqual(update_apply.sqlite_busy_reasons(db), [])
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, status TEXT)"
            )
            conn.execute("CREATE TABLE workflow_runs (run_id TEXT, status TEXT)")
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES ('r1', 'completed')"
            )
            conn.execute("INSERT INTO workflow_runs VALUES ('w1', 'completed')")
            conn.commit()
            self.assertEqual(update_apply.sqlite_busy_reasons(db), [])
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES ('r2', 'running')"
            )
            conn.execute("INSERT INTO workflow_runs VALUES ('w2', 'running')")
            conn.commit()
            conn.close()
            self.assertEqual(
                update_apply.sqlite_busy_reasons(db),
                ["1 active T3 run", "1 running T3 workflow"],
            )

    def test_session_busy_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp)
            self.assertEqual(update_apply.session_busy_reasons(rt), [])
            space = rt / "fleet-space-abcdef123456"
            space.mkdir()
            (space / "display").write_text(":101\n")
            self.assertEqual(
                update_apply.session_busy_reasons(rt), ["1 active private desktop"]
            )

            for suffix in ("a", "b"):
                phone = rt / ("fleet-phone-abcdef12345" + suffix)
                phone.mkdir()
                (phone / "active").write_text("ios")
            self.assertEqual(
                update_apply.session_busy_reasons(rt),
                ["1 active private desktop", "2 active private phones"],
            )

    def test_inhibitor_reasons_filters_relevant_blocks(self):
        payload = {
            "type": "a(ssssuu)",
            "data": [
                [
                    ["sleep", "UPower", "Pause", "delay", 0, 10],
                    ["handle-power-key", "xfce4-power-manager", "UI", "block", 1000, 20],
                    ["sleep", "T3 Code", "Agents are working", "block", 1000, 30],
                    ["shutdown", "backup", "Running backup", "block", 0, 40],
                ]
            ],
        }
        with patch(
            "update_apply.sp.run",
            return_value=sp.CompletedProcess([], 0, json.dumps(payload), ""),
        ):
            reasons = update_apply.inhibitor_reasons()
        self.assertEqual(
            reasons,
            [
                "inhibitor: T3 Code (Agents are working)",
                "inhibitor: backup (Running backup)",
            ],
        )


if __name__ == "__main__":
    unittest.main()
