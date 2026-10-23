# Evaluate the template against the local channel without building or
# switching this machine. The root filesystem is an evaluation fixture.
let
  system = import <nixpkgs/nixos> {
    configuration = { ... }: {
      imports = [ ./configuration.nix ];
      fileSystems."/" = { device = "/dev/test-only"; fsType = "ext4"; };
      boot.loader.systemd-boot.enable = true;
    };
  };
  inherit (system) config;
in {
  assertions = builtins.all (entry: entry.assertion) config.assertions;
  hostname = config.networking.hostName;
  modules = config.boot.kernelModules;
  sshPorts = config.services.openssh.ports;
  udpPorts = config.networking.firewall.interfaces.enp1s0.allowedUDPPorts;
  service = config.systemd.services.tractor-tipc.serviceConfig;
  packages = map (pkg: pkg.name) config.environment.systemPackages;
}
