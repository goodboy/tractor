'''
Adapt the original registrar RPC protocol to discovery sessions.

'''
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager as acm
from typing import Any, TYPE_CHECKING

import msgspec
import trio

if TYPE_CHECKING:
    from ..runtime._runtime import Actor
    from ..runtime._portal import Portal, LocalPortal
from ._backend import (
    ActorRecord,
    DiscoverySession,
    DiscoverySnapshot,
    UID,
)


class RegistrarDiscovery(DiscoverySession):
    '''
    Access the current actor's registrar over its selected transport.

    Each call owns its portal, avoiding concurrent RPC readers on a
    shared channel. ``watch()`` awaits server revision changes.

    '''
    def __init__(self) -> None:
        '''
        Track only publications created by this session.

        '''
        self.owned: set[UID] = set()

    async def call(self, method: str, **kwargs: Any) -> Any:
        '''
        Execute one scoped registrar RPC over TCP, UDS or TIPC.

        '''
        from ._api import get_registry
        from ..runtime._state import current_actor

        actor: Actor = current_actor()
        portal: Portal|LocalPortal
        async with get_registry(actor.reg_addrs[0]) as portal:
            return await portal.run_from_ns('self', method, **kwargs)

    async def publish(self, record: ActorRecord) -> None:
        '''
        Publish a complete record and claim cleanup responsibility.

        '''
        await self.call(
            'register_discovery',
            record=msgspec.msgpack.encode(record),
        )
        self.owned.add(record.uid)

    async def withdraw(self, uid: UID) -> None:
        '''
        Remove only a record published by this session.

        '''
        if uid in self.owned:
            await self.call('unregister_actor', uid=uid)
            self.owned.remove(uid)

    async def snapshot(self) -> DiscoverySnapshot:
        '''
        Decode the registrar's versioned observed snapshot.

        '''
        raw: bytes = await self.call('discovery_snapshot')
        return msgspec.msgpack.decode(raw, type=DiscoverySnapshot)

    async def watch(self) -> AsyncIterator[DiscoverySnapshot]:
        '''
        Wait server-side for changes rather than polling membership.

        '''
        revision: int|None = None
        while True:
            raw: bytes = await self.call(
                'discovery_snapshot',
                after=revision,
            )
            snapshot: DiscoverySnapshot = msgspec.msgpack.decode(
                raw,
                type=DiscoverySnapshot,
            )
            revision = snapshot.revision
            yield snapshot


@acm
async def open_registrar_discovery(
) -> AsyncIterator[RegistrarDiscovery]:
    '''
    Withdraw this session's publications on exit with a bounded wait.

    '''
    session: RegistrarDiscovery = RegistrarDiscovery()
    try:
        yield session
    finally:
        with trio.move_on_after(2, shield=True):
            uid: UID
            for uid in tuple(session.owned):
                await session.withdraw(uid)
