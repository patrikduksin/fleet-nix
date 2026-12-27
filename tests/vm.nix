{ pkgs, module }:
pkgs.testers.runNixOSTest {
  name = "fleet-workstation";
  node.pkgs = pkgs.lib.mkForce null;
  nodes.machine = { lib, ... }: {
    imports = [ module ];
    fleet = {
      user = "fleettest";
      sshKeys = [ ];
      storage = {
        reserveMiB = 16;
        releaseBelowMiB = 8;
      };
      desktop.maxSpaces = 2;
    };
    virtualisation = {
      memorySize = 4096;
      cores = 4;
      diskSize = 4096;
    };
    # Exercise real disk pressure on a small, isolated filesystem.
    virtualisation.fileSystems."/home/fleettest/.t3" = {
      fsType = "tmpfs";
      device = "tmpfs";
      options = [
        "size=128M"
        "uid=1000"
        "gid=100"
        "mode=0700"
      ];
    };
    # No fleet credentials or online updates in this VM.
    systemd.services.t3-tailscale-serve.wantedBy = lib.mkForce [ ];
    systemd.services.fleet-update-switch.startAt = lib.mkForce [ ];
    systemd.services.fleet-update-reboot.startAt = lib.mkForce [ ];
    systemd.services.fleet-update-apply.startAt = lib.mkForce [ ];
    environment.systemPackages = [
      pkgs.jq
      pkgs.xdpyinfo
    ];
    system.stateVersion = "26.11";
  };

  testScript = ''
    import json
    import shlex

    def as_user(cmd):
        return "su - fleettest -c " + shlex.quote("export XDG_RUNTIME_DIR=/run/user/1000; " + cmd)

    def doctor():
        # Tailscale is deliberately offline in this VM, so other checks can fail.
        report = json.loads(machine.succeed(as_user("fleet-doctor --json || test $? = 1")))
        return {r["check"]: r for r in report["machine"]}

    machine.start()
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_unit("user@1000.service")
    machine.wait_until_succeeds(as_user("systemctl --user is-active t3code"), timeout=60)
    machine.wait_until_succeeds(as_user("grep -x armed $XDG_RUNTIME_DIR/fleet-t3-reserve/state"), timeout=60)
    machine.succeed(as_user("fleet-t3 --version"))
    machine.succeed("grep -x 10 /proc/sys/kernel/panic")
    machine.succeed("grep -x 1 /proc/sys/kernel/panic_on_oops")
    for target in ("sleep", "suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate"):
        machine.succeed(f"test \"$(systemctl is-enabled {target}.target)\" = masked")
    for tool in ("pnpm", "sqlite3", "bc", "hyperfine", "just", "delta", "lazygit", "tokei", "cloc", "yt-dlp", "perf", "xdotool"):
        machine.succeed(as_user(f"command -v {tool}"))
    apply_report = json.loads(machine.succeed("fleet-update-apply --dry-run --json"))
    assert apply_report["action"] == "noop", apply_report
    machine.wait_until_succeeds("grep -x active /sys/class/watchdog/watchdog0/state", timeout=45)
    machine.succeed("systemctl stop tailscaled.service")
    machine.succeed("for n in 1 2 3 4; do systemctl start fleet-network-watchdog.service; done")
    machine.fail("systemctl is-active tailscaled.service")
    machine.succeed("systemctl is-active fleet-network-watchdog.timer")
    machine.succeed("systemctl start fleet-network-watchdog.service")
    machine.succeed("test -r /run/fleet-network-watchdog/status.json")
    machine.succeed("cmp /etc/claude-code/CLAUDE.md /etc/fleet/AGENTS.md")
    machine.succeed("grep -F 'passwordless sudo' /etc/fleet/AGENTS.md && grep -F 'passwordless sudo' /etc/codex/config.toml")
    # The default template advertises both phones without creating a device,
    # contacting a registry or fetching an Apple runtime.
    machine.succeed("grep -F 'open_android' /etc/fleet/AGENTS.md && grep -F 'open_ios' /etc/codex/config.toml")
    machine.succeed(as_user("command -v fleet-phone-mcp && id -nG | grep -w docker && id -nG | grep -w render"))
    machine.succeed(as_user("systemd-run --user --pipe --wait --collect -p NoNewPrivileges=yes -- docker info >/dev/null"))
    machine.succeed(as_user("codex mcp get fleet_phone --json | jq -e '.enabled'"))
    machine.succeed(as_user("jq -e '.mcpServers.fleet_phone.command == \"/run/current-system/sw/bin/fleet-phone-mcp\"' ~/.claude.json"))
    probe = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = json.loads(machine.succeed(as_user("echo " + shlex.quote(probe) + " | fleet-phone-mcp")))
    names = {t["name"] for t in tools["result"]["tools"]}
    assert {"open_android", "open_ios", "record", "screenshot", "close"} <= names, names
    machine.succeed(as_user("fleet-phone list --json | jq -e 'length == 0'"))
    machine.succeed(as_user("test -z \"$(docker image ls -q)\""))
    machine.succeed(as_user("test ! -e ~/.local/share/fleet-phone/ios"))
    machine.succeed(as_user("codex mcp get fleet_desktop --json | jq -e '.enabled'"))
    machine.succeed(as_user("jq -e '.mcpServers.fleet_desktop.command' ~/.claude.json"))
    machine.succeed(as_user("systemctl --user restart fleet-claude-mcp.service"))
    checks = doctor()
    assert checks["disk reserve"]["status"] == "OK", checks
    assert checks["sudo"]["status"] == "OK", checks
    assert checks["panic recovery"]["status"] == "OK", checks
    assert checks["sleep targets"]["status"] == "OK", checks
    assert checks["Codex MCP"]["status"] == "OK", checks
    assert checks["Codex MCP phone"]["status"] == "OK", checks
    assert checks["Claude MCP phone"]["status"] == "OK", checks
    assert checks["phones"]["status"] == "WARN", checks
    assert checks["Codex CLI defaults"]["status"] == "WARN", checks
    assert checks["Claude CLI defaults"]["status"] == "WARN", checks
    # Temporarily require a password inside the disposable VM.
    machine.succeed("echo 'fleettest ALL=(ALL) PASSWD: ALL' > /root/sudoers-test && chmod 0440 /root/sudoers-test")
    machine.succeed("mount --bind /root/sudoers-test /etc/sudoers")
    try:
        machine.fail(as_user("sudo -n -k -- id -u"))
        restricted = doctor()
        assert restricted["sudo"]["status"] == "FAIL", restricted
        assert restricted["disk reserve"]["status"] == "OK", restricted
    finally:
        machine.succeed("umount /etc/sudoers")
    assert doctor()["sudo"]["status"] == "OK"
    data = "/home/fleettest/.t3/userdata"
    machine.succeed(f"test $(findmnt -no FSTYPE --target {data}) = tmpfs")
    machine.succeed(f"fallocate -l $(( $(df -B1 --output=avail {data} | tail -1) - 4194304 )) {data}/pressure")
    machine.wait_until_succeeds("grep -x released /run/user/1000/fleet-t3-reserve/state", timeout=20)
    machine.succeed(f"test $(df -B1 --output=avail {data} | tail -1) -gt 16777216")
    machine.succeed(f"rm {data}/pressure")
    machine.wait_until_succeeds("grep -x armed /run/user/1000/fleet-t3-reserve/state", timeout=20)
    machine.succeed(as_user("FLEET_TEST_MAX_TWO=1 timeout 150 ${pkgs.python3}/bin/python3 ${./desktop.py}"))
    machine.succeed(as_user("timeout 120 ${pkgs.python3}/bin/python3 -B ${./.}/agent_shell.py"))
    machine.succeed(as_user("test -z \"$(fleet-space list)\""))
    machine.succeed(as_user("systemctl --user stop fleet-t3-reserve && test ! -e $XDG_RUNTIME_DIR/fleet-t3-reserve"))
  '';
}
