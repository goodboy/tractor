# Local validation

Validated on 2026-10-22 with Python 3.13.11, the Trio spawn backend,
and a Linux 7.3.0 kernel providing TIPC. Actor subprocesses used this
worktree through an explicit `PYTHONPATH`. Neither
`TRACTOR_SPAWN_METHOD` nor `TRACTOR_LOGLEVEL` overrode the runs.

| Check | Result |
| --- | --- |
| Discovery, IPC, local/root/runtime/RPC regressions; TCP | 152 passed, 2 non-strict xfails passed. |
| Same regression selection; UDS | 150 passed, 2 opt-in cluster tests skipped, 2 non-strict xfails passed. |
| Final backend and topology contracts; TCP | 18 passed. |
| Final backend and topology contracts; UDS | 18 passed. |
| Real two-node, dual UDP bearer cluster | Passed for TCP and TIPC IPC, included in the TCP regression run. |
| Standalone service, child, client, watcher | Passed with TCP, UDS and TIPC on one host. |
| Ruff on changed Python modules and new examples/tests | Passed. |
| Git whitespace check | Passed. |
| Flake output evaluation with existing lockfile | Passed. |
| `deployment-tools` derivation build and diagnostic | Passed on x86_64-linux. |
| NixOS template assertions against pinned nixpkgs | Passed with a dummy root filesystem for evaluation. |
| Overlay and devenv adapter expression evaluation | Passed against pinned nixpkgs. |
| Generated NixOS bearer commands in isolated netns | Startup, existing-bearer refusal and cleanup passed. |

The final contract runs followed the last behavioral change, which
lets endpoint selection skip an unfamiliar protocol while retaining
a supported endpoint. Those runs also cover waiter cancellation,
future publication, replacement and session-exit withdrawal.

The broader regression runs emitted 24 multiprocessing warnings
each about forking a process with multiple threads. The two xpasses
were existing non-strict duplicate-name cases. No full repository
suite claim is made here.

Physical second-host deployment, NixOS boot/system activation,
aarch64 builds, live `devenv up`, WireGuard, and a distributed
pikerd/chart have not been validated. See the README for the Piker
registrar and shared-memory integration boundary. Namespace fault
tests use fresh RPC portals and do not prove established stream
recovery after a total partition.
