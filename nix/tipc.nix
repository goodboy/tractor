# TIPC bearer lifecycle, independent of actor IPC and WireGuard.
{ config, lib, pkgs, ... }:
let
  cfg = config.services.tractor-tipc;
  bearer = "udp:${cfg.bearerName}";
  tipc = "${pkgs.iproute2}/bin/tipc";
  args = lib.escapeShellArgs [
    "media" "udp" "name" cfg.bearerName
    "localip" cfg.localAddress "localport" (toString cfg.port)
    "remoteip" cfg.peerAddress "remoteport" (toString cfg.port)
  ];
in {
  options.services.tractor-tipc = {
    enable = lib.mkEnableOption "TIPC discovery on a trusted LAN";
    interface = lib.mkOption {
      type = lib.types.strMatching "[a-zA-Z0-9_.:-]+";
    };
    localAddress = lib.mkOption { type = lib.types.str; };
    peerAddress = lib.mkOption {
      type = lib.types.strMatching "[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+";
    };
    allowTCP = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Allow peer actor TCP connections on the LAN";
    };
    nodeId = lib.mkOption {
      type = lib.types.strMatching "[0-9a-fA-F]{1,32}";
      description = "Unique TIPC node identity within the cluster";
    };
    netId = lib.mkOption {
      type = lib.types.ints.between 1 9999;
      default = 7421;
    };
    bearerName = lib.mkOption {
      type = lib.types.strMatching "[a-zA-Z0-9_-]{1,12}";
      default = "lan";
    };
    port = lib.mkOption {
      type = lib.types.port;
      default = 6118;
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [{
      assertion = !cfg.allowTCP || config.networking.nftables.enable;
      message = "tractor-tipc.allowTCP requires networking.nftables.enable";
    }];
    boot.kernelModules = [ "tipc" ];
    environment.systemPackages = [ pkgs.iproute2 pkgs.util-linux ];
    networking.firewall.interfaces.${cfg.interface}.allowedUDPPorts = [
      cfg.port
    ];
    # TCP actors bind port=0. Pin the range on this test host and
    # permit it only from the configured peer and LAN interface.
    boot.kernel.sysctl = lib.mkIf cfg.allowTCP {
      "net.ipv4.ip_local_port_range" = "32768 60999";
    };
    networking.firewall.extraInputRules = lib.mkIf cfg.allowTCP ''
      iifname "${cfg.interface}" ip saddr ${cfg.peerAddress} tcp dport 32768-60999 accept
    '';
    systemd.services.tractor-tipc = {
      description = "TIPC UDP bearer for tractor discovery";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" "systemd-modules-load.service" ];
      path = [ pkgs.iproute2 pkgs.gnugrep ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        # netlink administration needs this; actor processes do not.
        CapabilityBoundingSet = [ "CAP_NET_ADMIN" ];
        Restart = "on-failure";
        RestartSec = 3;
        TimeoutStartSec = 15;
      };
      script = ''
        # Fail rather than retarget an operator-owned existing bearer.
        if ${tipc} bearer list | grep -Fxq ${lib.escapeShellArg bearer}; then
          echo "TIPC bearer already exists: ${bearer}" >&2
          exit 1
        fi
        ${tipc} node set netid ${toString cfg.netId}
        ${tipc} node set identity ${lib.escapeShellArg cfg.nodeId}
        ${tipc} bearer enable ${args}
      '';
      preStop = ''
        ${tipc} bearer disable media udp name ${lib.escapeShellArg cfg.bearerName}
      '';
    };
  };
}
