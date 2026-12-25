import json
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch

import doctor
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


if __name__ == "__main__":
    unittest.main()
