{
  description = "The kb team server: PostgreSQL 18 on a plain Linux box, through system-manager";

  # On the box (Ubuntu with Nix): write /etc/kb-server/server.toml, then from this directory
  #   sudo nix run github:numtide/system-manager -- switch --flake .
  # docs/server.md has the whole runbook. Every box-specific value is in that file, none here.
  inputs = {
    kb.url = "github:okolovmark/kb";
    # system-manager's main branch goes with nixos-unstable; the server's PostgreSQL comes from
    # here, kb (and the pg_dump of a developer's kb backup) from kb's own lock: both 18.x
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    system-manager = {
      url = "github:numtide/system-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, kb, nixpkgs, system-manager, ... }:
    let
      system = "x86_64-linux";
    in
    {
      systemConfigs.default = system-manager.lib.makeSystemConfig {
        modules = [ ./module.nix ];
        extraSpecialArgs = { kb = kb.packages.${system}.kb; };
      };
    };
}
