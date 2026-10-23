# Import into devenv.nix; runtime commands can use normal processes.*.
# This module neither changes host networking nor synchronizes a venv.
{ pkgs, ... }:
let
  tools = pkgs.callPackage ./deployment-tools.nix {};
in {
  packages = [ tools ];
  scripts.tractor-tipc-check.exec = "${tools}/bin/tractor-tipc-check";
}
