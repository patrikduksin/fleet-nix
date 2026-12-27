{ config, pkgs, ... }:
let
  cfg = config.fleet;
  settings = pkgs.writeText "fleet-doctor.json" (
    builtins.toJSON {
      inherit (cfg)
        tag
        user
        hub
        servePort
        storage
        watchdog
        power
        ;
      workloadAware = cfg.updates.workloadAware;
      desktop = cfg.desktop.enable && cfg.desktop.agentSpaces;
      phone = cfg.phone.platforms != [ ];
      phoneMcp = cfg.phone.platforms != [ ] && cfg.phone.mcp;
      mcp = cfg.desktop.enable && cfg.desktop.agentSpaces && cfg.desktop.desktopMcp;
      instructions = cfg.agentInstructions.enable;
    }
  );
  doctor = pkgs.writeShellScriptBin "fleet-doctor" ''
    exec ${pkgs.python3}/bin/python3 -I ${../packages/ops/doctor.py} ${settings} "$@"
  '';
in
{
  environment.systemPackages = [ doctor ];
}
