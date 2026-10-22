'''
Transport-independent discovery records and backend sessions.

'''
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager as acm
import ipaddress
import os
from pathlib import Path
import socket
from typing import Literal, TYPE_CHECKING

import msgspec
import trio

if TYPE_CHECKING:
    from ._addr import Address
    from ..ipc import Channel
    from ..runtime._portal import Portal
    from ..runtime._runtime import Actor

type UID = tuple[str, str]
type Endpoint = tuple[str|int, ...]
type Location = tuple[str, int, int]


class DiscoveryConfig(msgspec.Struct, frozen=True):
    '''
    Select discovery independently of actor IPC transport selection.

    ``service_type`` isolates a TIPC application domain. All peers
    in that domain must agree on it. It is not an authentication key.
    ``scope`` controls publication, not inferred event visibility.

    '''
    backend: Literal['registrar', 'tipc'] = 'registrar'
    service_type: int = 0x74720001
    scope: int = 2
    event_buffer: int = 1024
    metadata_timeout: float = 2.0
    retry_delay: float = 0.1

    def __post_init__(self) -> None:
        '''
        Reject invalid configuration before any socket is opened.

        '''
        if self.backend not in ('registrar', 'tipc'):
            raise ValueError('unknown discovery backend')
        if not 64 <= self.service_type <= 0xFFFF_FFFF:
            raise ValueError('service_type must be a user TIPC type')
        if self.scope not in (2, 3):
            raise ValueError('scope must be cluster (2) or node (3)')
        if (
            self.event_buffer < 1
            or self.metadata_timeout <= 0
            or self.retry_delay <= 0
        ):
            raise ValueError(
                'buffers and deadlines must be positive',
            )


class ActorRecord(msgspec.Struct, frozen=True):
    '''
    Describe one actor independently of its transport endpoints.

    ``location`` identifies a host boot, network namespace and
    mount namespace. It is reachability metadata, not credentials.
    UID includes the full actor UUID, never just a TIPC digest.

    '''
    uid: UID
    endpoints: tuple[Endpoint, ...]
    location: Location
    version: int = 1


class DiscoverySnapshot(msgspec.Struct, frozen=True):
    '''
    Expose the observed view and its subscription continuity.

    ``connected`` means the event feed is live; it does not promise
    a complete or globally atomic cluster snapshot. ``revision`` is
    local to one session and advances on invalidation as well.

    '''
    records: tuple[ActorRecord, ...]
    revision: int
    connected: bool = True

    def find(self, name: str) -> tuple[ActorRecord, ...]:
        '''
        Match the actor name exactly, preserving duplicate names.

        '''
        return tuple(r for r in self.records if r.uid[0] == name)


class NoReachableEndpoint(LookupError):
    '''
    An actor is visible but has no locally usable enabled transport.

    '''


class DiscoveryIdentityError(RuntimeError):
    '''
    A discovered endpoint handshook as a different actor identity.

    '''


def local_location() -> Location:
    '''
    Read process locality without treating remote paths as local.

    Linux boot IDs distinguish hosts without persisting another ID.
    Namespace inode numbers are compared only within that host boot.

    '''
    try:
        host: str = Path(
            '/proc/sys/kernel/random/boot_id',
        ).read_text().strip()
        net: int = os.stat('/proc/self/ns/net').st_ino
        mount: int = os.stat('/proc/self/ns/mnt').st_ino
        return host, net, mount
    except OSError:
        return socket.gethostname(), 0, 0


def select_endpoints(
    record: ActorRecord,
    enabled: list[str],
    location: Location|None = None,
) -> tuple[Endpoint, ...]:
    '''
    Filter locality before applying transport preference.

    Unknown protocols remain visible but are not dialed. New
    protocols need a wrapper and reachability rule before selection.

    '''
    from ._addr import wrap_address

    here: Location = location or local_location()
    same_host: bool = here[0] == record.location[0]
    same_net: bool = same_host and here[1] == record.location[1]
    same_mount: bool = same_host and here[2] == record.location[2]
    candidates: list[Endpoint] = []
    endpoint: Endpoint
    for endpoint in record.endpoints:
        try:
            address: Address = wrap_address(endpoint)
        except (
            TypeError,
            ValueError,
        ):
            continue
        proto: str = address.proto_key
        if proto not in enabled:
            continue
        if proto == 'uds':
            if same_mount and same_net:
                candidates.append(endpoint)
        elif proto == 'tcp':
            host_addr: str
            (
                _,
                host_addr,
                _,
            ) = address.unwrap()
            try:
                host: ipaddress.IPv4Address|ipaddress.IPv6Address = (
                    ipaddress.ip_address(host_addr)
                )
            except ValueError:
                # DNS names require explicit reachability resolution;
                # do not mistake remote "localhost" for this host.
                continue
            if host.is_unspecified or host.is_link_local:
                continue
            if not host.is_loopback or same_net:
                candidates.append(endpoint)
        elif proto == 'tipc':
            if address.bindspace == 2 or same_net:
                candidates.append(endpoint)
    if not candidates:
        raise NoReachableEndpoint(record.uid)
    candidates.sort(key=lambda addr: enabled.index(
        wrap_address(addr).proto_key,
    ))
    return tuple(candidates)


class RecordIndex:
    '''
    Own an observed publication set and wake readers on changes.

    Keys are backend publisher identities. Multiple publishers with
    the same actor UID are retained internally, so withdrawing one
    cannot remove another publisher's record.

    '''
    def __init__(self) -> None:
        '''
        Start with no records and no established subscription.

        '''
        self.records: dict[object, ActorRecord] = {}
        self.revision: int = 0
        self.connected: bool = False
        self.changed: trio.Event = trio.Event()

    def notify(self) -> None:
        '''
        Advance ``RecordIndex.revision`` and wake current observers.

        '''
        self.revision += 1
        self.changed.set()
        self.changed = trio.Event()

    def put(self, key: object, record: ActorRecord) -> None:
        '''
        Replace one publisher's contribution and notify readers.

        '''
        self.records[key] = record
        self.notify()

    def remove(self, key: object) -> None:
        '''
        Remove only the specified publisher, if still present.

        '''
        if self.records.pop(key, None) is not None:
            self.notify()

    def invalidate(self) -> None:
        '''
        Discard all observations after losing feed continuity.

        '''
        self.records.clear()
        self.connected = False
        self.notify()

    def snapshot(self) -> DiscoverySnapshot:
        '''
        Copy the current observed view, deduplicated by full UID.

        '''
        by_uid: dict[UID, ActorRecord] = {
            record.uid: record for record in self.records.values()
        }
        return DiscoverySnapshot(
            records=tuple(by_uid.values()),
            revision=self.revision,
            connected=self.connected,
        )


class DiscoverySession:
    '''
    Access records and wait for backend-driven changes.

    Implementations own publication cleanup and subscription lifetime
    inside ``open_discovery()``. Watchers receive whole observed
    snapshots, so slow consumers coalesce changes without losing the
    ability to reconstruct current membership.

    '''
    async def publish(self, record: ActorRecord) -> None:
        '''
        Publish or update a record owned by this session.

        '''
        raise NotImplementedError

    async def withdraw(self, uid: UID) -> None:
        '''
        Withdraw a publication owned by this session.

        '''
        raise NotImplementedError

    async def snapshot(self) -> DiscoverySnapshot:
        '''
        Return the currently observed membership.

        '''
        raise NotImplementedError

    async def watch(self) -> AsyncIterator[DiscoverySnapshot]:
        '''
        Yield an initial snapshot and subsequent observed changes.

        '''
        raise NotImplementedError
        yield  # pragma: no cover

    async def wait_for(self, name: str) -> tuple[ActorRecord, ...]:
        '''
        Wait without polling until at least one exact name appears.

        '''
        snapshot: DiscoverySnapshot
        async for snapshot in self.watch():
            records: tuple[ActorRecord, ...] = snapshot.find(name)
            if records:
                return records
        raise trio.ClosedResourceError


@acm
async def open_discovery(
    config: DiscoveryConfig|None = None,
) -> AsyncIterator[DiscoverySession]:
    '''
    Open a selected session or borrow the actor's existing session.

    TIPC sessions can also run without an actor runtime. Registrar
    sessions use the current actor's configured registrar RPC route.

    '''
    from ..runtime._state import current_actor

    actor: Actor|None = current_actor(err_on_no_runtime=False)
    session: DiscoverySession|None
    if config is None and actor is not None:
        session = getattr(actor, '_discovery', None)
        if session is not None:
            yield session
            return
    config = config or DiscoveryConfig()
    if config.backend == 'tipc':
        from ._tipc_registry import open_tipc_discovery

        async with open_tipc_discovery(config) as session:
            yield session
    else:
        from ._registrar_client import open_registrar_discovery

        async with open_registrar_discovery() as session:
            yield session


async def serve_actor_discovery(
    actor: Actor,
    *,
    task_status: trio.TaskStatus[None] = trio.TASK_STATUS_IGNORED,
) -> None:
    '''
    Publish bound listeners and own discovery until cancellation.

    Children inherit configuration through serialized runtime vars;
    socket objects and namespace capabilities stay with their owner.

    '''
    from ..runtime._state import _runtime_vars

    config: DiscoveryConfig = DiscoveryConfig(
        **_runtime_vars['_discovery'],
    )
    session: DiscoverySession
    async with open_discovery(config) as session:
        record: ActorRecord = ActorRecord(
            uid=actor.aid.uid,
            endpoints=tuple(actor.accept_addrs),
            location=local_location(),
        )
        await session.publish(record)
        actor._discovery = session
        try:
            task_status.started()
            await trio.sleep_forever()
        finally:
            actor._discovery = None


@acm
async def open_discovered_portal(
    record: ActorRecord,
) -> AsyncIterator[Portal]:
    '''
    Dial eligible endpoints and verify the full actor handshake UID.

    A numeric TIPC collision or reused TCP/UDS endpoint must never
    yield a portal to an actor other than the selected record.

    '''
    from ..ipc import _connect_chan
    from ..runtime._portal import open_portal
    from ..runtime._state import current_ipc_protos

    endpoints: tuple[Endpoint, ...] = select_endpoints(
        record,
        current_ipc_protos(),
    )
    endpoint: Endpoint
    for endpoint in endpoints:
        entered: bool = False
        try:
            channel: Channel
            portal: Portal
            async with _connect_chan(endpoint) as channel:
                async with open_portal(channel) as portal:
                    if channel.aid.uid != record.uid:
                        raise DiscoveryIdentityError(record.uid)
                    entered = True
                    yield portal
                    return
        except OSError:
            if entered or endpoint == endpoints[-1]:
                raise
