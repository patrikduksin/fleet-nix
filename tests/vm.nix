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
    environment.systemPackages = [
      pkgs.jq
      pkgs.xdpyinfo
    ];
    system.stateVersion = "26.11";
  };

  testScript = ''
    import shlex

    def as_user(cmd):
        return "su - fleettest -c " + shlex.quote("export XDG_RUNTIME_DIR=/run/user/1000; " + cmd)

    machine.start()
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_unit("user@1000.service")
    machine.wait_until_succeeds(as_user("systemctl --user is-active t3code"), timeout=60)
    machine.wait_until_succeeds(as_user("grep -x armed $XDG_RUNTIME_DIR/fleet-t3-reserve/state"), timeout=60)
    machine.succeed(as_user("fleet-t3 --version"))
    machine.succeed("grep -x 10 /proc/sys/kernel/panic")
    machine.wait_until_succeeds("grep -x active /sys/class/watchdog/watchdog0/state", timeout=45)
    machine.succeed("systemctl stop tailscaled.service")
    machine.succeed("for n in 1 2 3 4; do systemctl start fleet-network-watchdog.service; done")
    machine.fail("systemctl is-active tailscaled.service")
    machine.succeed("systemctl is-active fleet-network-watchdog.timer")
    machine.succeed("systemctl start fleet-network-watchdog.service")
    machine.succeed("test -r /run/fleet-network-watchdog/status.json")
    machine.succeed("cmp /etc/claude-code/CLAUDE.md /etc/fleet/AGENTS.md")
    machine.succeed(as_user("codex mcp get fleet_desktop --json | jq -e '.enabled'"))
    machine.succeed(as_user("jq -e '.mcpServers.fleet_desktop.command' ~/.claude.json"))
    machine.succeed(as_user("systemctl --user restart fleet-claude-mcp.service"))
    machine.succeed(as_user("fleet-doctor --json | jq -e '.[].[] | select(.check == \"disk reserve\" and .status == \"OK\")'"))
    data = "/home/fleettest/.t3/userdata"
    machine.succeed(f"test $(findmnt -no FSTYPE --target {data}) = tmpfs")
    machine.succeed(f"fallocate -l $(( $(df -B1 --output=avail {data} | tail -1) - 4194304 )) {data}/pressure")
    machine.wait_until_succeeds("grep -x released /run/user/1000/fleet-t3-reserve/state", timeout=20)
    machine.succeed(f"test $(df -B1 --output=avail {data} | tail -1) -gt 16777216")
    machine.succeed(f"rm {data}/pressure")
    machine.wait_until_succeeds("grep -x armed /run/user/1000/fleet-t3-reserve/state", timeout=20)
    machine.succeed(as_user("FLEET_TEST_MAX_TWO=1 timeout 150 ${pkgs.python3}/bin/python3 ${./desktop.py}"))
    machine.succeed(as_user("test -z \"$(fleet-space list)\""))
    machine.succeed(as_user("systemctl --user stop fleet-t3-reserve && test ! -e $XDG_RUNTIME_DIR/fleet-t3-reserve"))
  '';
}
