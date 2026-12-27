{ pkgs, cfg }:
let
  inherit (pkgs) lib;
  # Enable DRI3 so Xvnc accepts -rendernode for hardware-accelerated rendering
  # when a DRM render node (/dev/dri/renderD*) is available.
  tigervncDri3 = pkgs.tigervnc.overrideAttrs (old:
    let
      postBuild = builtins.replaceStrings [ "--disable-dri3" ] [ "--enable-dri3" ] old.postBuild;
    in
    assert lib.assertMsg (postBuild != old.postBuild) "tigervnc postBuild no longer contains --disable-dri3";
    {
      inherit postBuild;
      buildInputs = old.buildInputs ++ [
        pkgs.libdrm
        pkgs.mesa
        pkgs.libepoxy
        pkgs.libgbm
      ];
    }
  );
  tools = [ tigervncDri3 ] ++ (with pkgs; [
    openbox
    xauth
    xdotool
    xprop
    xdpyinfo
    imagemagick
    dbus
    systemd
    chromium
    xterm
  ]);
in
pkgs.runCommand "fleet-desktop" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
  mkdir -p "$out/bin" "$out/lib"
  cp ${./space.py} "$out/lib/space.py"
  cp ${./mcp.py} "$out/lib/mcp.py"
  cp ${../agent_session.py} "$out/lib/agent_session.py"
  cp ${./LICENSE.t3os} "$out/lib/LICENSE.t3os"
  for pair in fleet-space:space fleet-desktop-mcp:mcp; do
    makeWrapper ${pkgs.python3}/bin/python3 "$out/bin/''${pair%:*}" \
      --add-flags "-Es $out/lib/''${pair#*:}.py" \
      --prefix PATH : ${lib.makeBinPath tools} \
      --set FLEET_OPENBOX_CONFIG ${pkgs.openbox}/etc/xdg:/etc/xdg \
      --set FLEET_SHELL_INTEGRATION ${lib.boolToString (cfg.desktopMcp && cfg.shellIntegration)} \
      --set FLEET_MAX_SPACES ${toString cfg.maxSpaces} \
      --set FLEET_SPACE_MEMORY ${lib.escapeShellArg cfg.memoryPerSpace} \
      --set FLEET_SPACE_SWAP ${lib.escapeShellArg cfg.swapPerSpace}
  done
''
