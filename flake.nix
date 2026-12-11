{
  description = "kb: personal knowledge graph and todo on PostgreSQL";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";

    pyproject-nix.url = "github:pyproject-nix/pyproject.nix";
    uv2nix.url = "github:pyproject-nix/uv2nix";
    pyproject-build-systems.url = "github:pyproject-nix/build-system-pkgs";

    pyproject-nix.inputs.nixpkgs.follows = "nixpkgs";
    uv2nix.inputs.nixpkgs.follows = "nixpkgs";
    pyproject-build-systems.inputs.nixpkgs.follows = "nixpkgs";
    uv2nix.inputs.pyproject-nix.follows = "pyproject-nix";
    pyproject-build-systems.inputs.pyproject-nix.follows = "pyproject-nix";
    pyproject-build-systems.inputs.uv2nix.follows = "uv2nix";
  };

  outputs = { self, nixpkgs, flake-utils, uv2nix, pyproject-nix, pyproject-build-systems, ... }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
        lib = nixpkgs.lib;
        python = pkgs.python314;
        # the server is shared (server/); kb only needs the client tools: pg_dump and pg_restore
        # for kb backup / restore, and initdb and postgres for the test fixture
        postgresql = pkgs.postgresql_18;

        # uv.lock is the source of truth; the flake only reads it.
        workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };
        uvLockedOverlay = workspace.mkPyprojectOverlay { sourcePreference = "wheel"; };
        pythonSet =
          (pkgs.callPackage pyproject-nix.build.packages { inherit python; })
          .overrideScope (lib.composeManyExtensions [
            pyproject-build-systems.overlays.default
            uvLockedOverlay
          ]);

        kbEnv = pythonSet.mkVirtualEnv "kb-env" workspace.deps.default;

        # The dev venv installs kb editable from $REPO_ROOT/src, so pytest and the
        # kb/kb-setup binaries in `nix develop` run the working tree, not a store copy.
        editableOverlay = workspace.mkEditablePyprojectOverlay { root = "$REPO_ROOT"; };
        editablePythonSet = pythonSet.overrideScope (lib.composeManyExtensions [
          editableOverlay
          (final: prev: {
            kb = prev.kb.overrideAttrs (old: {
              # hatchling needs only the metadata and the package dir for an editable wheel
              src = lib.fileset.toSource {
                root = old.src;
                fileset = lib.fileset.unions [
                  (old.src + "/pyproject.toml")
                  (old.src + "/README.md")
                  (old.src + "/src/kb/__init__.py")
                ];
              };
              nativeBuildInputs = old.nativeBuildInputs
                ++ final.resolveBuildSystem { editables = [ ]; };
            });
          })
        ]);
        kbDevEnv = editablePythonSet.mkVirtualEnv "kb-dev-env" workspace.deps.all;

        # The commit this build comes from, for `kb --version` and `kb status`: pyproject's
        # version is never bumped per release. A dirty tree gives <rev>-dirty.
        buildRev = self.shortRev or self.dirtyShortRev or "unknown";

        # kb calls pg_dump / pg_restore from this package for kb backup / restore: their major
        # version must be at least the server's.
        kb = pkgs.stdenv.mkDerivation {
          pname = "kb";
          version = pythonSet.kb.version;
          dontUnpack = true;
          nativeBuildInputs = [ pkgs.makeWrapper ];
          installPhase = ''
            mkdir -p $out/bin
            for bin in kb kb-setup kb-server; do
              makeWrapper ${kbEnv}/bin/$bin $out/bin/$bin \
                --set-default KB_PG_BIN ${postgresql}/bin \
                --set KB_BUILD_REV ${buildRev} \
                --set KB_PLUGIN_DIR $out/share/kb/claude-plugin
            done
            # the Claude Code plugin; loaded from ~/.nix-profile/share/kb/ (docs/install.md)
            mkdir -p $out/share/kb
            cp -r ${./claude-plugin} $out/share/kb/claude-plugin
          '';
          meta.mainProgram = "kb";
        };
      in
      {
        packages = {
          default = kb;
          inherit kb postgresql;
        };

        apps = {
          default = { type = "app"; program = "${kb}/bin/kb"; };
          kb-setup = { type = "app"; program = "${kb}/bin/kb-setup"; };
        };

        devShells.default = pkgs.mkShell {
          # openssl: the server tests make a CA and a certificate as kb-server init does
          packages = [ kbDevEnv pkgs.uv postgresql pkgs.openssl ];
          env = {
            KB_PG_BIN = "${postgresql}/bin";
            # uv must not manage a venv beside the nix one
            UV_NO_SYNC = "1";
            UV_PYTHON = "${python}/bin/python3.14";
            UV_PYTHON_DOWNLOADS = "never";
          };
          shellHook = ''
            unset PYTHONPATH
            # the editable .pth resolves $REPO_ROOT/src at import time
            export REPO_ROOT=''${REPO_ROOT:-$(git rev-parse --show-toplevel 2>/dev/null)}
            [ -f "$REPO_ROOT/src/kb/__init__.py" ] \
              || echo "kb: run nix develop inside the checkout or export REPO_ROOT" >&2
          '';
        };
      });
}
