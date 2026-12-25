# Everyday CLI tools available on the default agent PATH across every fleet
# machine, so fresh shells don't hit missing-tool workarounds outside a project
# dev shell.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.fleet.tools;
in
{
  options.fleet.tools = {
    enable = mkOption {
      type = types.bool;
      default = true;
      description = "Install the shared fleet CLI toolset on the default system PATH.";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = with pkgs; [
      # Core shell & VCS utilities
      git
      gh
      ripgrep
      fd
      jq
      tmux
      btop
      curl
      wget
      unzip
      file
      strace
      bc
      sqlite

      # Agent / dev workflow utilities
      pnpm
      hyperfine
      just
      delta
      lazygit
      tokei
      cloc
      yt-dlp
      perf
      xdotool
    ];
  };
}
