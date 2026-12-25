{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.fleet;
  storage = cfg.storage;
in
{
  options.fleet = {
    watchdog = {
      hardware = mkOption {
        type = types.bool;
        default = true;
        description = "Use an available systemd hardware watchdog and reboot after a kernel panic.";
      };
      network = mkOption {
        type = types.bool;
        default = true;
        description = "Recover a wedged tailscaled or a lost networkd default route.";
      };
    };
    storage = {
      protectT3 = mkOption {
        type = types.bool;
        default = true;
        description = "Hold releasable space on the T3 data filesystem.";
      };
      reserveMiB = mkOption {
        type = types.ints.positive;
        default = 4096;
        description = "Size of the emergency allocation, in MiB.";
      };
      releaseBelowMiB = mkOption {
        type = types.ints.positive;
        default = 2048;
        description = "Release the allocation below this free space, in MiB.";
      };
    };
  };

  config = lib.mkMerge [
    (lib.mkIf cfg.watchdog.hardware {
      systemd.settings.Manager = {
        RuntimeWatchdogSec = lib.mkDefault "30s";
        RebootWatchdogSec = lib.mkDefault "2min";
      };
      boot.kernel.sysctl."kernel.panic" = lib.mkDefault 10;
    })

    (lib.mkIf cfg.watchdog.network {
      systemd.timers.fleet-network-watchdog = {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnBootSec = "3min";
          OnUnitActiveSec = "2min";
          AccuracySec = "10s";
        };
      };
      systemd.services.fleet-network-watchdog = {
        description = "Recover persistent local network failures";
        after = [
          "network.target"
          "tailscaled.service"
        ];
        path = [
          pkgs.iproute2
          pkgs.systemd
          config.services.tailscale.package
        ];
        serviceConfig = {
          Type = "oneshot";
          RuntimeDirectory = "fleet-network-watchdog";
          RuntimeDirectoryPreserve = "yes";
          RuntimeDirectoryMode = "0700";
          ExecStart = "${pkgs.python3}/bin/python3 -I ${../packages/ops/watchdog.py}";
          TimeoutStartSec = "100s";
          ProtectHome = true;
          ProtectSystem = "strict";
          NoNewPrivileges = true;
        };
      };
    })

    (lib.mkIf storage.protectT3 {
      systemd.user.services.fleet-t3-reserve = {
        description = "Reserve emergency disk space for T3 Code";
        wantedBy = [ "default.target" ];
        after = [ "t3code.service" ];
        unitConfig.ConditionUser = cfg.user;
        serviceConfig = {
          RuntimeDirectory = "fleet-t3-reserve";
          RuntimeDirectoryMode = "0700";
          ExecStart = "${pkgs.python3}/bin/python3 -I ${../packages/ops/reserve.py} ${toString storage.reserveMiB} ${toString storage.releaseBelowMiB}";
          Restart = "on-failure";
          RestartSec = 30;
          NoNewPrivileges = true;
        };
      };
    })
  ];
}
