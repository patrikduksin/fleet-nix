{ pkgs }:
let
  pname = "x86sim";
  version = "0.21.0";
  src = pkgs.fetchurl {
    url = "https://github.com/x86sim/x86sim/releases/download/v${version}/x86sim-${version}-x86_64.AppImage";
    hash = "sha256-dXuU2r43XhiuhJBKatV9gjswH6bvRotYiehy5BDTqL4=";
  };
  # Nix normalizes store directories to 0555. AppRun stages a writable copy.
  contents = pkgs.appimageTools.extract {
    inherit pname version src;
    postExtract = ''
      substituteInPlace "$out/AppRun" \
        --replace-fail 'cp -a "$S/payload/." "$T/"' 'cp -a "$S/payload/." "$T/" && chmod -R u+w "$T"' \
        --replace-fail 'chmod -R u-s,g-s "$T"' 'chmod -R u+w,u-s,g-s "$T"'
    '';
  };
  commands = with pkgs; [
    bash
    coreutils
    gnugrep
    gnused
    gawk
    findutils
    file
    curl
    openssl
    iproute2
    ffmpeg-headless
    rsync
    procps
    util-linux
    systemd
    fuse-overlayfs
    unzip
    zip
  ];
  libraries = with pkgs; [
    stdenv.cc.cc.lib
    openssl
    zlib
    zstd
    curl
    libuuid
    libxml2
    libffi
    vulkan-loader
    alsa-lib
    libdrm
  ];
in
# x86Sim uses /proc to identify the other devices sharing its Metal helper.
# A separate bubblewrap user namespace for each CLI call hides that ownership.
# Use the host's nix-ld, keeping Darling's own unprivileged user namespace.
pkgs.runCommand "x86sim-${version}" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
  mkdir -p "$out/bin"
  makeWrapper ${contents}/AppRun "$out/bin/x86sim" \
    --prefix PATH : ${pkgs.lib.makeBinPath commands} \
    --set NIX_LD ${pkgs.stdenv.cc.bintools.dynamicLinker} \
    --prefix NIX_LD_LIBRARY_PATH : ${pkgs.lib.makeLibraryPath libraries} \
    --prefix LD_LIBRARY_PATH : ${pkgs.lib.makeLibraryPath libraries}
''
