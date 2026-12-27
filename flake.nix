{
  description = "patrikduksin's machine fleet: shared NixOS base, T3 Code, one MCP for every machine";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    # T3 Code nightly, Claude Code and Codex from official release binaries;
    # CI there bumps the pins hourly. Its overlay replaces nixpkgs' claude-code
    # and codex (days behind).
    agents-nix = {
      url = "github:patrikduksin/agents-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, agents-nix, ... }: {
    checks.x86_64-linux.operations =
      let pkgs = nixpkgs.legacyPackages.x86_64-linux;
      in pkgs.runCommand "fleet-operations-tests" { } ''
        export PYTHONPATH=${./packages/ops}
        ${pkgs.python3}/bin/python3 -B ${./tests/test_ops.py}
        touch "$out"
      '';

    checks.x86_64-linux.phones =
      let pkgs = nixpkgs.legacyPackages.x86_64-linux;
      in pkgs.runCommand "fleet-phone-tests" { } ''
        export PYTHONPATH=${./packages/phone}:${./packages}
        ${pkgs.python3}/bin/python3 -B ${./tests/test_phone.py}
        touch "$out"
      '';

    checks.x86_64-linux.phone-module = import ./tests/phone-module.nix {
      pkgs = nixpkgs.legacyPackages.x86_64-linux;
    };

    checks.x86_64-linux.workstation = import ./tests/vm.nix {
      pkgs = nixpkgs.legacyPackages.x86_64-linux;
      module = self.nixosModules.default;
    };

    # Import this in a machine's flake; see template/ and README.md.
    nixosModules.default = {
      imports = [
        ./modules/options.nix
        ./modules/base.nix
        ./modules/tools.nix
        ./modules/updates.nix
        ./modules/t3.nix
        ./modules/fleet-link.nix
        ./modules/desktop.nix
        ./modules/phone.nix
        ./modules/recovery.nix
        ./modules/doctor.nix
      ];
      nixpkgs.overlays = [ agents-nix.overlays.default ];
    };

    templates.default = {
      path = ./template;
      description = "A new fleet machine";
    };
  };
}
