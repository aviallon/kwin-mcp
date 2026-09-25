{
  description = "kwin-mcp — MCP server for KDE Plasma 6 Wayland GUI automation (NixOS packaging)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/86098a40ac2e2a727cde3dcbc59eeaa36ded8db3";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      eachSystem = nixpkgs.lib.genAttrs systems;
      forAll = f: eachSystem (system: f (import nixpkgs { inherit system; }));
    in
    {
      packages = forAll (pkgs: {
        kwinMcp = pkgs.callPackage ./nix/package.nix { };
        default = self.packages.${pkgs.stdenv.hostPlatform.system}.kwinMcp;
        # Test-only GUI app, resolved from the flake's pinned nixpkgs so the
        # end-to-end test does not depend on a system-installed kcalc.
        kcalc = pkgs.kdePackages.kcalc;
      });

      apps = eachSystem (system: {
        kwin-mcp = {
          type = "app";
          program = "${self.packages.${system}.kwinMcp}/bin/kwin-mcp";
          meta.description = "Run the kwin-mcp MCP server (stdio)";
        };
        default = self.apps.${system}.kwin-mcp;
      });

      devShells = eachSystem (system:
        let
          pkgs = import nixpkgs { inherit system; };
        in
        {
          default = pkgs.callPackage ./nix/shell.nix {
            kwinMcp = self.packages.${system}.kwinMcp;
          };
        });
    };
}