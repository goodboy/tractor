# Replace these documentation addresses with the second host's LAN.
# nodeId must differ from the first host; netId must match.
{
  hostName = "tractor-node-b";
  interface = "enp1s0";
  localAddress = "192.0.2.12";
  peerAddress = "192.0.2.11";
  prefixLength = 24;
  gateway = "192.0.2.1";
  nameservers = [ "1.1.1.1" ];
  nodeId = "2";
  netId = 7421;
}
