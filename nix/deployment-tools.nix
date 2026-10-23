# Host tooling only. Kernel configuration remains an explicit host step.
{ lib, buildEnv, writeShellApplication, python313, iproute2,
  util-linux, procps, tcpdump, git, uv, jq }:
let
  check = writeShellApplication {
    name = "tractor-tipc-check";
    runtimeInputs = [ python313 iproute2 ];
    text = ''
      python - <<'PY'
      import platform
      import socket
      if platform.system() != 'Linux':
          raise SystemExit('TIPC discovery requires a Linux host kernel')
      try:
          with socket.socket(socket.AF_TIPC, socket.SOCK_SEQPACKET):
              pass
      except (AttributeError, OSError) as error:
          raise SystemExit(f'TIPC unavailable: {error}; load the tipc module')
      print('AF_TIPC available')
      PY
      tipc node get identity
      tipc bearer list
      tipc link list
    '';
  };
in buildEnv {
  name = "tractor-deployment-tools";
  paths = [
    check python313 iproute2 util-linux procps tcpdump git uv jq
  ];
  meta = {
    description = "Tools for deploying and diagnosing tractor TIPC hosts";
    platforms = lib.platforms.linux;
    mainProgram = "tractor-tipc-check";
  };
}
