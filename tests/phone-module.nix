{ pkgs }:
let
  # Only evaluate the CLI registrations. This needs neither the simulator
  # runtime nor the container image, and doesn't start a session in CI.
  host =
    {
      desktop,
      ios,
      mcp,
    }:
    (import (pkgs.path + "/nixos/lib/eval-config.nix") {
      inherit (pkgs.stdenv.hostPlatform) system;
      modules = [
        ../modules/options.nix
        ../modules/desktop.nix
        ../modules/phone.nix
        {
          fleet = {
            desktop.enable = desktop;
            phone = {
              enable = true;
              inherit mcp;
              ios.enable = ios;
              android.enable = true;
            };
          };
          virtualisation.docker.enable = true;
          nixpkgs.config.allowUnfreePredicate = pkg: pkgs.lib.getName pkg == "claude-code";
          system.stateVersion = "26.11";
        }
      ];
    }).config;
  android = host {
    desktop = false;
    ios = false;
    mcp = true;
  };
  both = host {
    desktop = true;
    ios = true;
    mcp = true;
  };
  manual = host {
    desktop = true;
    ios = false;
    mcp = false;
  };
  toml = cfg: cfg.environment.etc."codex/config.toml".source;
  hasPhone =
    cfg: pkgs.lib.hasInfix "register fleet_phone " cfg.systemd.user.services.fleet-claude-mcp.script;
in
assert both.programs.nix-ld.enable;
assert !android.programs.nix-ld.enable;
assert hasPhone android && hasPhone both && !(hasPhone manual);
pkgs.runCommand "fleet-phone-module-tests" { } ''
  ${pkgs.python3}/bin/python3 - <<'PY'
  import tomllib

  def servers(path):
      with open(path, "rb") as f:
          return tomllib.load(f)["mcp_servers"]

  standalone = servers("${toml android}")
  combined = servers("${toml both}")
  cli = servers("${toml manual}")
  assert set(standalone) == {"fleet_phone"}
  assert set(combined) == {"fleet_phone", "fleet_desktop"}
  assert set(cli) == {"fleet_desktop"}
  assert standalone["fleet_phone"] == combined["fleet_phone"]
  assert cli["fleet_desktop"] == combined["fleet_desktop"]
  phone = standalone["fleet_phone"]
  assert phone["command"] == "/run/current-system/sw/bin/fleet-phone-mcp"
  assert phone["tool_timeout_sec"] >= 500
  PY
  touch "$out"
''
