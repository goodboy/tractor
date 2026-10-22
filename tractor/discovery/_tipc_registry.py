'''
TIPC topology discovery with publisher-pinned metadata exchange.

Actor IPC never passes through these discovery sockets.

'''
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager as acm
from hashlib import blake2b
import socket

import msgspec
import trio

from ..ipc._tipc import (
    AF_TIPC,
    TIPC_ADDR_ID,
    TIPC_ADDR_NAMESEQ,
    TIPC_SUB_PORTS,
    TIPCNameEvent,
    TIPCNameEventOverflow,
    open_topology_events,
)
from ..log import get_logger
from ._backend import (
    ActorRecord,
    DiscoveryConfig,
    DiscoverySession,
    DiscoverySnapshot,
    RecordIndex,
    UID,
)


log = get_logger(__name__)
type Publisher = tuple[int, int, int]
_MAX_RECORD: int = 65000
_decoder: msgspec.msgpack.Decoder = msgspec.msgpack.Decoder(
    ActorRecord,
)


def service_instance(uid: UID) -> int:
    '''
    Derive a numeric selector, never an authoritative actor identity.

    '''
    encoded: bytes = msgspec.msgpack.encode(uid)
    return int.from_bytes(blake2b(encoded, digest_size=4).digest())


async def fetch_record(
    event: TIPCNameEvent,
    timeout: float,
) -> ActorRecord:
    '''
    Fetch metadata from the exact event publisher's port identity.

    Connecting by service name would round-robin on digest collisions
    and could associate a response with the wrong lifetime.

    '''
    sock: trio.socket.SocketType = trio.socket.socket(
        AF_TIPC, socket.SOCK_SEQPACKET,
    )
    try:
        with trio.fail_after(timeout):
            await sock.connect((
                TIPC_ADDR_ID,
                event.node,
                event.ref,
                0,
            ))
            raw: bytes = await sock.recv(_MAX_RECORD + 1)
        if not raw or len(raw) > _MAX_RECORD:
            raise ValueError('invalid discovery metadata size')
        record: ActorRecord = _decoder.decode(raw)
        if (
            record.version != 1
            or not all(record.uid)
            or not record.endpoints
            or service_instance(record.uid) != event.addr._instance
        ):
            raise ValueError('invalid discovery publisher identity')
        return record
    finally:
        sock.close()


class TIPCDiscovery(DiscoverySession):
    '''
    Own independent publication sockets and an observed TIPC view.

    ``TIPCDiscovery.pending`` assigns a scope to each live publisher.
    Completion must still own that exact scope before inserting a
    record, preventing withdrawal/republication ABA races.

    '''
    def __init__(
        self,
        config: DiscoveryConfig,
        nursery: trio.Nursery,
    ) -> None:
        '''
        Initialize publication ownership and bounded metadata I/O.

        '''
        self.config: DiscoveryConfig = config
        self.nursery: trio.Nursery = nursery
        self.index: RecordIndex = RecordIndex()
        self.publishers: dict[UID, trio.CancelScope] = {}
        self.pending: dict[Publisher, trio.CancelScope] = {}
        self.limiter: trio.CapacityLimiter = trio.CapacityLimiter(32)

    async def _serve(
        self,
        record: ActorRecord,
        *,
        task_status: trio.TaskStatus = trio.TASK_STATUS_IGNORED,
    ) -> None:
        '''
        Publish only after the metadata socket is accepting clients.

        Closing this socket withdraws its name in the kernel, even
        when the actor process exits without Python cleanup.

        '''
        raw: bytes = msgspec.msgpack.encode(record)
        if record.version != 1 or len(raw) > _MAX_RECORD:
            raise ValueError('unsupported discovery record')
        sock: trio.socket.SocketType = trio.socket.socket(
            AF_TIPC, socket.SOCK_SEQPACKET,
        )
        scope: trio.CancelScope
        try:
            with trio.CancelScope() as scope:
                sock.listen(128)
                await sock.bind((
                    TIPC_ADDR_NAMESEQ,
                    self.config.service_type,
                    service_instance(record.uid),
                    service_instance(record.uid),
                    self.config.scope,
                ))
                task_status.started(scope)
                while True:
                    conn: trio.socket.SocketType
                    _: tuple
                    conn, _ = await sock.accept()
                    try:
                        # Records fit one bounded seqpacket. A slow
                        # client cannot hold up publications forever.
                        with trio.move_on_after(
                            self.config.metadata_timeout,
                        ):
                            await conn.send(raw)
                    except OSError:
                        pass
                    finally:
                        conn.close()
        finally:
            sock.close()

    async def publish(self, record: ActorRecord) -> None:
        '''
        Replace this session's publication for the full actor UID.

        '''
        await self.withdraw(record.uid)
        scope: trio.CancelScope = await self.nursery.start(
            self._serve,
            record,
        )
        self.publishers[record.uid] = scope

    async def withdraw(self, uid: UID) -> None:
        '''
        Close only a socket owned by this session.

        '''
        scope: trio.CancelScope|None = self.publishers.pop(uid, None)
        if scope is not None:
            scope.cancel()
        await trio.lowlevel.checkpoint()

    async def snapshot(self) -> DiscoverySnapshot:
        '''
        Return this session's current observed publication view.

        '''
        return self.index.snapshot()

    async def watch(self) -> AsyncIterator[DiscoverySnapshot]:
        '''
        Coalesce changes without missing a notification around yield.

        '''
        while True:
            changed: trio.Event = self.index.changed
            yield self.index.snapshot()
            await changed.wait()

    def forget(self, key: Publisher) -> None:
        '''
        Invalidate pending metadata before removing its contribution.

        '''
        scope: trio.CancelScope|None = self.pending.pop(key, None)
        if scope is not None:
            scope.cancel()
        self.index.remove(key)

    def invalidate(self) -> None:
        '''
        Cancel every previous-generation fetch and discard its view.

        '''
        key: Publisher
        for key in tuple(self.pending):
            self.forget(key)
        self.index.invalidate()

    async def hydrate(
        self,
        event: TIPCNameEvent,
        key: Publisher,
        scope: trio.CancelScope,
    ) -> None:
        '''
        Retry transient fetch failures while the publisher is live.

        A response received after ``forget()`` cannot resurrect a
        withdrawn actor, including when socket IDs are reused.

        '''
        with scope:
            while self.pending.get(key) is scope:
                try:
                    async with self.limiter:
                        record: ActorRecord = await fetch_record(
                            event,
                            self.config.metadata_timeout,
                        )
                    if self.pending.get(key) is scope:
                        self.index.put(key, record)
                    return
                except (
                    OSError,
                    trio.TooSlowError,
                    trio.BrokenResourceError,
                ):
                    await trio.sleep(self.config.retry_delay)
                except (
                    ValueError,
                    msgspec.DecodeError,
                ) as error:
                    log.warning(f'Rejected TIPC metadata: {error}')
                    return

    async def track(
        self,
        *,
        task_status: trio.TaskStatus = trio.TASK_STATUS_IGNORED,
    ) -> None:
        '''
        Rebuild from a fresh subscription after loss of continuity.

        The topology protocol supplies replayed current publications
        but no end-of-snapshot marker. Readiness means subscribed,
        not globally complete. Call ``wait_for()`` to await a name.

        '''
        started: bool = False
        while True:
            try:
                events: trio.MemoryReceiveChannel[TIPCNameEvent]
                async with open_topology_events(
                    stype=self.config.service_type,
                    filt=TIPC_SUB_PORTS,
                    buf_size=self.config.event_buffer,
                ) as events:
                    self.index.connected = True
                    self.index.notify()
                    if not started:
                        task_status.started()
                        started = True
                    event: TIPCNameEvent
                    async for event in events:
                        key: Publisher = (
                            event.addr._instance,
                            event.node,
                            event.ref,
                        )
                        if event.kind == 'timeout':
                            break
                        if event.kind == 'withdrawn':
                            self.forget(key)
                        elif event.kind == 'published':
                            if event.upper not in (
                                None, event.addr._instance,
                            ):
                                continue
                            self.forget(key)
                            scope: trio.CancelScope = (
                                trio.CancelScope()
                            )
                            self.pending[key] = scope
                            self.nursery.start_soon(
                                self.hydrate,
                                event,
                                key,
                                scope,
                            )
            except BaseException as error:
                if isinstance(error, BaseExceptionGroup):
                    _, rest = error.split((
                        OSError,
                        trio.BrokenResourceError,
                        TIPCNameEventOverflow,
                    ))
                    if rest is not None:
                        raise rest
                elif not isinstance(error, (
                    OSError,
                    trio.BrokenResourceError,
                    TIPCNameEventOverflow,
                )):
                    raise
                if not started:
                    raise
                log.warning(f'Restarting TIPC discovery: {error}')
            finally:
                self.invalidate()
            await trio.sleep(self.config.retry_delay)


@acm
async def open_tipc_discovery(
    config: DiscoveryConfig,
) -> AsyncIterator[TIPCDiscovery]:
    '''
    Close publications and subscriptions with their owning scope.

    '''
    nursery: trio.Nursery
    async with trio.open_nursery() as nursery:
        session: TIPCDiscovery = TIPCDiscovery(config, nursery)
        await nursery.start(session.track)
        try:
            yield session
        finally:
            nursery.cancel_scope.cancel()
