# Minimal headless second host, derived from the current workstation.
# Copy in the target installer's hardware-configuration.nix before use.
{ lib, pkgs, ... }:
let
  host = import ./host.nix;
in {
  imports = [ ./tipc.nix ] ++ lib.optional
    (builtins.pathExists ./hardware-configuration.nix)
    ./hardware-configuration.nix;

  # Same UEFI boot scheme as the workstation; adapt for non-UEFI metal.
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.systemd-boot.configurationLimit = 5;

  networking = {
    inherit (host) hostName nameservers;
    useDHCP = false;
    enableIPv6 = false;
    nftables.enable = true;
    interfaces.${host.interface}.ipv4.addresses = [{
      address = host.localAddress;
      inherit (host) prefixLength;
    }];
    defaultGateway = host.gateway;
    firewall.enable = true;
  };

  services.tractor-tipc = {
    enable = true;
    allowTCP = true;
    inherit (host) interface localAddress peerAddress nodeId netId;
  };

  # Match the workstation's temporary SSH service authentication/port.
  services.openssh = {
    enable = true;
    ports = [ 616 ];
    openFirewall = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "no";
    };
  };
  users.users.goodboy = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
    openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIP98WAal3hMzZnIHGDoksEXW+WHWHkrd1JKFyPYg8dEZ lord_fomo"
    ];
  };
  environment.shells = [ pkgs.xonsh ];
  environment.systemPackages = with pkgs; [
    xonsh git neovim python313 uv ruff
    iproute2 util-linux procps tcpdump
  ];
  time.timeZone = "America/Toronto";
  nix.settings.experimental-features = [ "nix-command" "flakes" ];

  # Conservative state baseline copied from the workstation. Keep an
  # existing second host's value instead of changing it on upgrade.
  system.stateVersion = lib.mkDefault "25.05";
}
