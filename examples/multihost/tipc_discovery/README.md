# TIPC discovery, independently selected actor IPC

This prototype starts from PR #493 at
`80e1ec6461e73edb6e4300a682babc075626eb5f`. It provides the consumer
registry discussed in #496, publisher identity checks from #501,
and a real two-node, two-bearer exercise for #497. WireGuard and
PR #511 namespace bootstrap integration remain separate work.

Select discovery at the root; children inherit the selection:

```python
from tractor.discovery import DiscoveryConfig

async with tractor.open_nursery(
    discovery=DiscoveryConfig(backend='tipc'),
    enable_transports=['tcp'],
    tpt_bind_addrs=[('192.0.2.11', 0)],
) as nursery:
    ...
```

Use an actual local LAN address in place of the documentation IP.
TIPC discovery needs Linux TIPC even when actor IPC uses TCP or UDS.
It does not enable TIPC actor IPC implicitly. The original registrar
remains the default; its TCP/UDS selection works as before.

## Unified interface and semantics

`tractor.discovery.open_discovery()` provides the same operations
with `DiscoveryConfig(backend='registrar')` and `backend='tipc'`:

| Operation | Contract |
| --- | --- |
| `publish(ActorRecord(...))` | Publish or replace this session's UID. |
| `withdraw(uid)` | Withdraw a publication owned by this session. |
| `snapshot()` | Return the current observed membership. |
| `watch()` | Yield initial and subsequent whole observed snapshots. |
| `wait_for(name)` | Await an exact name using change notifications. |

Records contain the full `(name, uuid)`, endpoint tuples, locality,
and a schema version. Duplicate names remain separate records.
Watchers coalesce changes; this is a membership interface, not an
audit log. TIPC replay has no end-of-snapshot marker, so `connected`
means a live subscription, not globally complete membership. Use
`wait_for()` when startup must await a particular actor.

`find_actor()`, `query_actor()`, and `wait_for_actor()` use the
selected runtime backend. TIPC callers omit registrar addresses.
`open_discovery()` borrows that runtime session unless a config is
explicitly supplied; a borrowed session lives until actor teardown.
Explicit TIPC sessions also work without an actor runtime. The
registrar adapter requires a running actor and its registrar route.

Each TIPC publication owns a separate metadata socket. Topology
events identify the exact publishing node and port; metadata is
fetched through that identity, never through a name that could
load-balance across a digest collision. Actor portals also verify
the full handshake UID before exposing RPC. Kernel socket closure
withdraws publications even after SIGKILL. Overflow, timeout and
subscription loss invalidate observations and trigger fresh replay.

These are identity consistency checks, not authentication. This
deployment assumes a trusted LAN. The service type separates
applications but is not a secret. There is no encryption or WG
configuration in this example.

Remote UDS paths and loopback TCP endpoints remain visible but are
not dialed as local services. `NoReachableEndpoint` reports that
distinction. UDS selection requires matching boot, network and mount
domains. TCP examples advertise numeric LAN addresses. New protocols
need an address wrapper and explicit reachability policy; the record
schema and discovery sockets do not depend on their framing.

Raw `open_topology_events()` remains available with publisher ports,
both range bounds and unknown event scope preserved. The singleton
actor-record consumer does not restrict future range/group discovery,
registrar-less name derivation, or other metadata protocols.

## Minimal examples

Run from this checkout with Python 3.13 and the project's dependencies.
For a new environment, `uv sync --frozen --group testing` provisions
them. Set `PYTHONPATH` explicitly when reusing another worktree's
environment so spawned children also import this checkout:

```xsh
import os
$PYTHONPATH = os.getcwd()
uv run --frozen --no-sync python -m examples.multihost.tipc_discovery.watch
```

On node A, after the bearer is configured:

```xsh
uv run --frozen --no-sync python -m examples.multihost.tipc_discovery.service --proto tcp --host 192.0.2.11
```

On node B, using the same code and service type:

```xsh
uv run --frozen --no-sync python -m examples.multihost.tipc_discovery.client --proto tcp
uv run --frozen --no-sync python -m examples.multihost.tipc_discovery.client --proto tcp --name service.worker
```

Both calls print the response and full actor identity. Switch both
commands to `--proto tipc` to use TIPC actor IPC. `--proto uds` works
on one host; a remote observer still sees the service but receives
`NoReachableEndpoint`. Ctrl-C stops the service and its child.

## Reproducible cluster exercise

The host must have `tipc` loaded, `ip`, `tipc`, `unshare`, and
`nsenter` installed, and allow unprivileged user/network namespaces.
The controller creates two disposable nodes and two independent UDP
bearers. It changes no host bearer or persistent network namespace.

```xsh
$TRACTOR_TIPC_CLUSTER = '1'
uv run --frozen --no-sync pytest tests/discovery/test_tipc_cluster.py
```

For an inspectable standalone run:

```xsh
unshare -Urnpf --kill-child --mount-proc uv run --frozen --no-sync python -m examples.multihost.tipc_discovery.cluster --proto tcp --output /tmp/tractor-cluster-tcp
```

Choose a fresh output directory for each run. The evidence contains
actor logs, ordered observer results and `result.json`. The observer
stays alive across all faults. The controller verifies live link
counts before probing root/child RPC, either bearer failing, total
partition, rejoin, process death/restart, and remote UDS visibility.
Repeat with `--proto tipc` for TIPC actor traffic.

Disabling a TIPC bearer leaves the underlying TCP route intact.
Thus the TCP case proves resilient discovery, while the TIPC case
also exercises actor IPC over the surviving bearer. Neither case
promises recovery of an in-flight RPC or established stream after
a total partition; probes open fresh portals.

Run shared contracts and affected regressions once per IPC mode:

```xsh
uv run --frozen --no-sync pytest tests/discovery/ tests/ipc/ tests/test_local.py tests/test_root_runtime.py tests/test_runtime.py tests/test_rpc.py --tpt-proto=tcp
uv run --frozen --no-sync pytest tests/discovery/ tests/ipc/ tests/test_local.py tests/test_root_runtime.py tests/test_runtime.py tests/test_rpc.py --tpt-proto=uds
```

## Nix tools, overlay and NixOS host module

The repository flake exports these Linux deployment entry points:

| Output | Purpose |
| --- | --- |
| `packages.<system>.deployment-tools` | Python, uv, iproute2, namespace and diagnostic tools. |
| `apps.<system>.tipc-check` | Read-only socket, node, bearer and link checks. |
| `devShells.<system>.deployment` | Tools-only shell, without venv synchronization. |
| `overlays.default` | Adds `pkgs.tractor-deployment-tools`. |
| `nixosModules.tipc` | Kernel module, UDP bearer lifecycle and firewall settings. |
| `devenvModules.deployment` | Reuses the tools through devenv. |

Package/app outputs target `x86_64-linux` and `aarch64-linux`.
These package the host tools; Tractor's Python environment still
uses the repository lockfile. The existing default/docs shells are
preserved. A Nix package cannot supply a missing host kernel feature.

Until these files are committed, use `path:` so Nix includes the
untracked files. From this checkout:

```xsh
nix build --no-link path:.#deployment-tools
nix run path:.#tipc-check
nix develop path:.#deployment
```

Consumers can pin a published revision containing these outputs as
their `tractor` flake input, import `tractor.nixosModules.tipc`, and
set the following in their own host module:

```nix
{
  networking.nftables.enable = true;
  services.tractor-tipc = {
    enable = true;
    interface = "enp1s0";
    localAddress = "192.0.2.12";
    peerAddress = "192.0.2.11";
    nodeId = "2";
    netId = 7421;
    allowTCP = true;
  };
}
```

Use unique node IDs, a common net ID, and reciprocal reachable LAN
addresses. The initial host module owns one UDP bearer. The cluster
exercise configures two; extending the host module to a bearer set
is independent of discovery and actor IPC. `allowTCP` pins the
ephemeral range to 32768–60999 and permits it only from the configured
peer/interface. UDP uses port 6118 on that interface. Installing the
tools alone changes neither firewall nor bearer state.

The workstation-derived second-host template is
[`nixos/configuration.nix`](nixos/configuration.nix). Edit
[`nixos/host.nix`](nixos/host.nix), supply that host's generated
`hardware-configuration.nix`, and review its UEFI boot settings.
It includes nftables, SSH key-only login on 616, the workstation's
public key, Xonsh and Python tools. It contains no private keys.
Set a local password for the wheel user during installation; SSH
password login remains disabled. Keep an existing host's
`system.stateVersion` when adapting the template. No system has
been switched or installed by this work.

For overlay users, add `tractor.overlays.default` to
`nixpkgs.overlays` and select `pkgs.tractor-deployment-tools`.

## devenv composition

The adapter uses devenv's normal
[packages](https://devenv.sh/basics/) and
[scripts](https://devenv.sh/scripts/) options. From a consuming
project with a pinned `tractor` input, use:

```nix
{ inputs, ... }: {
  imports = [ inputs.tractor.devenvModules.deployment ];
  processes.discovery-example.exec = ''
    exec uv run --frozen --no-sync python \
      -m examples.multihost.tipc_discovery.service \
      --proto tcp --host 192.0.2.11
  '';
}
```

Run from the Tractor checkout with its Python environment prepared.
The process entry is an example for a user's `devenv.nix`; the shared
adapter starts no service automatically. Follow devenv's
[input configuration](https://devenv.sh/inputs/) to pin the source
and [process documentation](https://devenv.sh/processes/) to add
readiness, dependencies and shutdown policy. Bearer administration
stays in the host module. The adapter is evaluated as Nix; a live
`devenv up` deployment has not yet been exercised.

## Physical-host handoff and Piker boundary

The two-node namespace proof is runnable now. The next physical test
needs node B's LAN address/interface, its generated hardware config,
and this checkout's Python environment on both hosts. Start the
service on A, call root/child from B, and watch withdrawal/rejoin
while stopping/restarting the service. This requires no WG mesh.

These examples are Tractor services, not a deployed pikerd/chart.
Piker currently supplies explicit registrar addresses in its service
wrappers and attaches local shared-memory buffers in its feed path.
The follow-on integration must thread `DiscoveryConfig` through those
wrappers and provide a local buffer/stream bridge for remote feeds.
Discovery alone does not make shared-memory tokens portable between
hosts. That integration and physical-host results remain unverified.
