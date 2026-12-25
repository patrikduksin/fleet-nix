# Every machine follows its inputs (nixpkgs, this fleet, agents-nix: T3 Code,
# Claude Code, Codex) on its own:
#
# - fleet-update-switch (every 2 hours): update every input and switch to it.
#   Services whose config changed restart; T3 Code doesn't (restartIfChanged =
#   false), so agent turns aren't cut off. When workloadAware is enabled, a new
#   T3 Code binary is applied via a quick service restart once the host is idle.
# - fleet-update-reboot (06:00 and 14:00 Santiago): update every input and
#   rebuild. When workloadAware is enabled, only reboots if the kernel, initrd
#   or kernel modules actually changed and the host is idle; otherwise restarts
#   T3 Code if needed without rebooting.
# - fleet-update-apply (every 15 minutes when workloadAware): lightweight check
#   that applies a deferred T3 Code restart or pending kernel reboot as soon as
#   the host goes idle.
#
# The machine owns its flake.lock. All jobs share /run/fleet-update.lock.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  fleet = config.fleet;
  cfg = fleet.updates;
  host = config.networking.hostName;
  applyTool = pkgs.writeShellScriptBin "fleet-update-apply" ''
    exec ${pkgs.python3}/bin/python3 -I ${../packages/ops/update_apply.py} \
      --user ${lib.escapeShellArg fleet.user} "$@"
  '';
  common = {
    path = [ "/run/current-system/sw" ];
    environment.HOME = "/root";
    restartIfChanged = false;
    serviceConfig.Type = "oneshot";
  };
in
{
  environment.systemPackages = [ applyTool ];

  systemd.services.fleet-update-switch = common // {
    description = "Update every input and switch to it";
    startAt = cfg.switchAt;
    script = ''
      exec 9>/run/fleet-update.lock
      flock -n 9 || { echo "another update is running"; exit 0; }
      nix flake update --flake ${cfg.flake}
      timeout 1h nixos-rebuild switch --flake ${cfg.flake}#${host}
    ''
    + lib.optionalString cfg.workloadAware ''
      ${applyTool}/bin/fleet-update-apply --no-reboot
    '';
  };

  systemd.services.fleet-update-reboot = common // {
    description =
      if cfg.workloadAware then
        "Update every input and apply pending kernel reboots when idle"
      else
        "Update every input, build the next boot and reboot";
    startAt = cfg.rebootAt;
    script =
      if cfg.workloadAware then
        ''
          exec 9>/run/fleet-update.lock
          flock 9
          nix flake update --flake ${cfg.flake} || echo "flake update failed, rebuilding the current lock"
          timeout 1h nixos-rebuild switch --flake ${cfg.flake}#${host}
          ${applyTool}/bin/fleet-update-apply
        ''
      else
        ''
          exec 9>/run/fleet-update.lock
          flock 9
          nix flake update --flake ${cfg.flake} || echo "flake update failed, rebuilding the current lock"
          timeout 1h nixos-rebuild boot --flake ${cfg.flake}#${host} || echo "build failed, rebooting into the current generation"
          systemctl reboot
        '';
  };

  systemd.services.fleet-update-apply = lib.mkIf cfg.workloadAware (
    common
    // {
      description = "Apply deferred T3 Code restarts or staged kernel reboots when idle";
      startAt = cfg.applyAt;
      script = ''
        exec 9>/run/fleet-update.lock
        flock -n 9 || { echo "another update is running"; exit 0; }
        ${applyTool}/bin/fleet-update-apply ${lib.optionalString (cfg.rebootAt == [ ]) "--no-reboot"}
      '';
    }
  );
}
