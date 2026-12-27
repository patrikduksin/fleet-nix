{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.fleet.phone;
  size = types.strMatching "[1-9][0-9]*[MGT]";
  memory =
    default: description:
    mkOption {
      type = size;
      inherit default description;
    };
  count =
    default: limit:
    mkOption {
      type = types.ints.between 1 limit;
      inherit default;
      description = "Maximum concurrent leases for this platform per fleet user.";
    };
in
{
  options.fleet.phone = {
    enable = lib.mkEnableOption "private agent phones";
    mcp = mkOption {
      type = types.bool;
      default = true;
      description = "Register the fleet_phone stdio server with Codex and Claude Code.";
    };
    idleSeconds = mkOption {
      type = types.ints.between 60 86400;
      default = 1800;
      description = "Release a phone after this many seconds without a request.";
    };
    ios = {
      enable = lib.mkEnableOption "local x86Sim phones";
      model = mkOption {
        type = types.str;
        default = "iPhone 17 Pro";
        description = "Model for the shared clean template.";
      };
      os = mkOption {
        type = types.str;
        default = "27.2";
        description = "iOS simulator version for the template.";
      };
      runtime = mkOption {
        type = types.strMatching "[0-9A-Za-z]+";
        default = "24B8117";
        description = "Apple simulator runtime build downloaded by fleet-phone prepare ios.";
      };
      maxSessions = count 2 64;
      memory = memory "8G" "x86Sim memory limit per phone.";
      memoryTotal = memory "16G" "Limit for x86sim.slice, including the shared GPU helper.";
      minFree = memory "8G" "Minimum available host RAM before x86Sim boots another device.";
    };
    android = {
      enable = lib.mkEnableOption "local apksim containers";
      maxSessions = count 4 128;
      memory = memory "2G" "Docker memory limit per Android app.";
      cpus = mkOption {
        type = types.ints.between 1 32;
        default = 2;
        description = "CPU quota per Android app, in cores.";
      };
      device = mkOption {
        type = types.str;
        default = "402x874@2";
        description = "apksim device profile or dimensions in dp followed by density.";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = pkgs.stdenv.hostPlatform.system == "x86_64-linux";
        message = "fleet.phone requires x86_64-linux.";
      }
      {
        assertion = cfg.ios.enable || cfg.android.enable;
        message = "Enable fleet.phone.ios or fleet.phone.android.";
      }
      {
        assertion = !cfg.android.enable || config.virtualisation.docker.enable;
        message = "fleet.phone.android requires the local Docker service.";
      }
    ];
    environment.systemPackages = [ (import ../packages/phone { inherit cfg pkgs; }) ];
    programs.nix-ld.enable = lib.mkIf cfg.ios.enable true;
    # Darling binds its own tree on /opt in an unprivileged mount namespace.
    systemd.tmpfiles.rules = lib.optional cfg.ios.enable "d /opt - - - -";
    fleet.agentInstructions.extra = lib.mkAfter ''
      - This host supports local phone sessions. Use ${
        if cfg.mcp then "fleet_phone" else "fleet-phone hold"
      }. ${lib.optionalString cfg.ios.enable "Use local iOS .app or .ipa builds with x86Sim."}
      ${lib.optionalString cfg.android.enable "Use local APKs with x86_64 libraries or no native code with apksim."}
      Use only your own device IDs. Inspect snapshot and screenshot before acting.
      Use `fleet-phone list` and `fleet-phone view ID` to watch. Let the user
      enter logins with --control. Close devices when done. Use trusted builds.
    '';
  };
}
