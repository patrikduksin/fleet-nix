{
  imports = [ ./hardware-configuration.nix ]; # nixos-generate-config writes it

  networking.hostName = "CHANGEME";
  nixpkgs.hostPlatform = "x86_64-linux";

  # Private desktops and phones are enabled by default on x86_64 Linux.
  # To opt out of phones and their dependencies, set fleet.phone.enable = false;
  # For a smaller host, e.g. fleet.desktop.memoryPerSpace = "3G";

  # Anything else this machine needs, such as packages or a desktop.

  system.stateVersion = "26.11"; # the release it was installed with; never change it
}
