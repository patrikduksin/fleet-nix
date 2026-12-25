"""Bounded recovery for local failures. No external probes, reboots or global network restarts."""

import json
import os
import subprocess as sp
from pathlib import Path


def run(*argv):
    return sp.run(argv, capture_output=True, check=True, text=True, timeout=10).stdout


def active(service):
    try:
        return run("systemctl", "is-active", service).strip() == "active"
    except sp.CalledProcessError:
        return False


def tailscale_failed():
    if not active("tailscaled.service"):
        return False  # respect an explicit stop; systemd handles process exits
    try:
        output = run("tailscale", "status", "--json")
    except sp.TimeoutExpired:
        return True
    except sp.CalledProcessError as exc:
        # Some versions signal a logged-out backend with nonzero status.
        output = exc.stdout
    try:
        state = json.loads(output)["BackendState"]
    except (ValueError, KeyError, TypeError):
        return True
    # Running with a temporarily unreachable control plane is not a local fault.
    return state in ("NoState", "Starting")


def default_link():
    for family in ("-4", "-6"):
        for route in json.loads(run("ip", "-j", family, "route", "show", "default")):
            if "dev" in route:
                return route["dev"]
    return None


def recoverable(device):
    if not device or not active("systemd-networkd.service"):
        return False
    try:
        status = json.loads(run("networkctl", "--json=short", "status", device))
    except (sp.SubprocessError, ValueError):
        return False
    return (
        status.get("CarrierState") == "carrier"
        and status.get("NetworkFile")
        and status.get("AdministrativeState") in ("configured", "failed")
    )


def check(state):
    device = default_link()
    if device:
        state["device"] = device
        state["network"] = 0
        state["tailscale"] = state.get("tailscale", 0) + 1 if tailscale_failed() else 0
        # Three consecutive bad checks, then at most once per 30 minutes.
        if state["tailscale"] % 15 == 3:
            return ["systemctl", "try-restart", "tailscaled.service"]
    else:
        state["tailscale"] = 0
        old = state.get("device")
        state["network"] = state.get("network", 0) + 1 if recoverable(old) else 0
        if state["network"] % 15 == 3:
            return ["networkctl", "reconfigure", old]
    return None


def main():
    path = Path(os.environ["RUNTIME_DIRECTORY"]) / "status.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    action = check(state)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state))
    temp.replace(path)
    if action:
        print("Persistent local failure, running", *action, flush=True)
        sp.run(action, timeout=60, check=True)


if __name__ == "__main__":
    main()
