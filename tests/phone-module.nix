{ pkgs }:
let
  # Exercise the default install and host profiles without fetching app data.
  inherit (pkgs) lib;
  evaluate =
    system: overrides:
    (import (pkgs.path + "/nixos/lib/eval-config.nix") {
      inherit system;
      modules = [
        ../modules/options.nix
        ../modules/desktop.nix
        ../modules/phone.nix
        {
          fleet.user = "example";
          nixpkgs.config.allowUnfreePredicate = pkg: lib.getName pkg == "claude-code";
          system.stateVersion = "26.11";
        }
        overrides
      ];
    }).config;
  host = evaluate pkgs.stdenv.hostPlatform.system;
  both = host { };
  android = host {
    fleet.desktop.enable = false;
    fleet.phone.ios.enable = false;
  };
  ios = host { fleet.phone.android.enable = false; };
  manual = host { fleet.phone.mcp = false; };
  disabled = host { fleet.phone.enable = false; };
  noDocker = host { virtualisation.docker.enable = lib.mkDefault false; };
  rootless = host { virtualisation.docker.rootless.enable = true; };
  podman = host {
    virtualisation.podman = {
      enable = true;
      dockerCompat = true;
    };
  };
  noLoader = host { programs.nix-ld.enable = false; };
  neither = host {
    virtualisation.docker.enable = false;
    programs.nix-ld.enable = false;
  };
  arm = evaluate "aarch64-linux" { };
  toml = cfg: cfg.environment.etc."codex/config.toml".source;
  hasPhone =
    cfg: lib.hasInfix "register fleet_phone " cfg.systemd.user.services.fleet-claude-mcp.script;
  groups = cfg: cfg.users.users.example.extraGroups or [ ];
in
assert
  both.fleet.phone.platforms == [
    "android"
    "ios"
  ];
assert both.programs.nix-ld.enable && both.hardware.graphics.enable;
assert both.virtualisation.docker.enable;
assert lib.all (name: builtins.elem name (groups both)) [
  "docker"
  "render"
];
assert lib.all
  (
    cfg:
    cfg.fleet.phone.platforms == [ "ios" ]
    && !cfg.virtualisation.docker.enable
    && !(builtins.elem "docker" (groups cfg))
    && hasPhone cfg
  )
  [
    ios
    noDocker
    rootless
    podman
  ];
assert lib.all
  (cfg: cfg.fleet.phone.platforms == [ "android" ] && !cfg.programs.nix-ld.enable && hasPhone cfg)
  [
    android
    noLoader
  ];
assert lib.all
  (
    cfg:
    cfg.fleet.phone.platforms == [ ]
    && !cfg.virtualisation.docker.enable
    && !cfg.programs.nix-ld.enable
    && !(hasPhone cfg)
    && cfg.fleet.agentInstructions.extra == ""
  )
  [
    disabled
    neither
    arm
  ];
assert hasPhone both && !(hasPhone manual);
pkgs.runCommand "fleet-phone-module-tests" { } ''
  ${pkgs.python3}/bin/python3 - <<'PY'
  import tomllib

  def read(path, expected):
      with open(path, "rb") as f:
          data = tomllib.load(f)
      guidance = data['developer_instructions']
      for word in ('fleet_phone', 'open_android', 'open_ios', 'fleet-phone hold'):
          assert (word in guidance) == (word in expected), (word, expected)
      return data["mcp_servers"]

  standalone = read("${toml android}", {"fleet_phone", "open_android"})
  iphone = read("${toml ios}", {"fleet_phone", "open_ios"})
  combined = read("${toml both}", {"fleet_phone", "open_android", "open_ios"})
  cli = read("${toml manual}", {"fleet-phone hold"})
  off = read("${toml disabled}", set())
  assert set(standalone) == {"fleet_phone"}
  assert set(combined) == {"fleet_phone", "fleet_desktop"}
  assert set(cli) == set(off) == {"fleet_desktop"}
  assert standalone["fleet_phone"] == iphone["fleet_phone"] == combined["fleet_phone"]
  assert cli["fleet_desktop"] == combined["fleet_desktop"]
  phone = standalone["fleet_phone"]
  assert phone["command"] == "/run/current-system/sw/bin/fleet-phone-mcp"
  assert phone["tool_timeout_sec"] >= 500
  PY
  touch "$out"
''
