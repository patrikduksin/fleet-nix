{ pkgs, cfg }:
let
  inherit (pkgs) lib;
  simulator = import ./x86sim.nix { inherit pkgs; };
  settings = pkgs.writeText "fleet-phone.json" (
    builtins.toJSON {
      inherit (cfg) idleSeconds ios;
      android = cfg.android // {
        # aglose/apksim 0.107.0, linux/amd64.
        image = "ghcr.io/aglose/apksim@sha256:460851247d3f5efbd5313305ed5d9adc9dd260d55dd3fc6926eb5019f9dd90ab";
      };
    }
  );
  deps = [
    pkgs.systemd
    pkgs.coreutils
  ]
  ++ lib.optionals cfg.android.enable [
    pkgs.docker-client
    pkgs.ffmpeg-headless
  ]
  ++ lib.optional cfg.ios.enable simulator;
in
pkgs.runCommand "fleet-phone" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
  mkdir -p "$out/bin" "$out/lib"
  cp ${../agent_session.py} "$out/lib/agent_session.py"
  cp ${./phone.py} "$out/lib/phone.py"
  cp ${./session.py} "$out/lib/session.py"
  cp ${./android.py} "$out/lib/android.py"
  cp ${./ios.py} "$out/lib/ios.py"
  cp ${./viewer.py} "$out/lib/viewer.py"
  for command in fleet-phone fleet-phone-mcp; do
    flags=""
    if [ "$command" = fleet-phone-mcp ]; then flags=--mcp; fi
    makeWrapper ${pkgs.python3}/bin/python3 "$out/bin/$command" \
      --add-flags "-Es $out/lib/phone.py $flags" \
      --prefix PATH : ${lib.makeBinPath deps} \
      --set FLEET_PHONE_CONFIG ${settings}
  done
''
