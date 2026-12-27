{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.fleet.phone;
  supported = pkgs.stdenv.hostPlatform.system == "x86_64-linux";
  inherit (config.virtualisation) docker podman;
  android = builtins.elem "android" cfg.platforms;
  ios = builtins.elem "ios" cfg.platforms;
  # Yield to explicit host settings, including a host's own mkDefault.
  prerequisite = lib.mkOverride 1400;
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
    enable = mkOption {
      type = types.bool;
      default = supported;
      defaultText = lib.literalExpression ''pkgs.stdenv.hostPlatform.system == "x86_64-linux"'';
      description = "Provide on-demand private phone sessions on x86_64 Linux.";
    };
    platforms = mkOption {
      type = types.listOf (
        types.enum [
          "android"
          "ios"
        ]
      );
      readOnly = true;
      default = lib.optionals cfg.enable (
        lib.optional (cfg.android.enable && docker.enable) "android"
        ++ lib.optional (cfg.ios.enable && config.programs.nix-ld.enable) "ios"
      );
      description = "Backends available after applying the host's Docker and nix-ld settings.";
    };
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
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Offer x86Sim on hosts that allow nix-ld. Prepare the runtime separately.";
      };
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
      enable = mkOption {
        type = types.bool;
        default =
          !docker.rootless.enable && !(podman.enable && (podman.dockerCompat || podman.dockerSocket.enable));
        defaultText = lib.literalMD "Enabled unless rootless Docker or Podman's Docker compatibility is configured.";
        description = "Offer apksim, defaulting to local Docker with privileged access for the fleet user.";
      };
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

  config = lib.mkMerge [
    (lib.mkIf cfg.enable {
      assertions = [
        {
          assertion = supported;
          message = "fleet.phone requires x86_64-linux.";
        }
      ];
      virtualisation.docker.enable = lib.mkIf cfg.android.enable (prerequisite true);
      programs.nix-ld.enable = lib.mkIf cfg.ios.enable (prerequisite true);
    })
    (lib.mkIf (cfg.platforms != [ ]) {
      environment.systemPackages = [ (import ../packages/phone { inherit cfg pkgs; }) ];
      users.users.${config.fleet.user}.extraGroups =
        lib.optional android "docker" ++ lib.optional ios "render";
      hardware.graphics.enable = lib.mkIf ios (prerequisite true);
      # Darling binds its own tree on /opt in an unprivileged mount namespace.
      systemd.tmpfiles.rules = lib.optional ios "d /opt - - - -";
      fleet.agentInstructions.extra = lib.mkAfter (
        lib.concatStringsSep "\n  " (
          [ "- For local mobile app testing use ${if cfg.mcp then "fleet_phone" else "fleet-phone hold"}." ]
          ++ lib.optional android "Use ${
            if cfg.mcp then "open_android" else "fleet-phone hold android"
          } with an absolute APK path. apksim needs x86_64 libraries or no native code."
          ++ lib.optionals ios [
            "Use ${
              if cfg.mcp then "open_ios" else "fleet-phone hold ios"
            } with a local .app or .ipa, then launch the bundle ID."
            "x86Sim requires one-time `fleet-phone prepare ios` on an authorized host."
          ]
          ++ [
            "Use trusted builds and your own device IDs. Inspect snapshot and screenshot"
            "before acting. Record with start then stop. Use `fleet-phone view ID` to"
            "watch and --control for the user to enter logins. Close devices when done."
          ]
        )
        + "\n"
      );
    })
  ];
}
