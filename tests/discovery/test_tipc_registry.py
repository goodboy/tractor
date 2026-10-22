'''
Publisher identity, lifetime and topology recovery regressions.

'''
from __future__ import annotations

from contextlib import asynccontextmanager as acm
import subprocess
import sys
from uuid import uuid4

import pytest
import trio
from trio.testing import wait_all_tasks_blocked

from tractor.discovery import ActorRecord, DiscoveryConfig
from tractor.discovery._backend import local_location
from tractor.discovery import _tipc_registry as backend
from tractor.ipc._tipc import (
    TIPCAddress,
    TIPCNameEvent,
    TIPCNameEventOverflow,
    is_tipc_available,
)


def record(name: str = 'service') -> ActorRecord:
    '''
    Make a fresh incarnation with a fixed, valid example endpoint.

    '''
    return ActorRecord(
        uid=(name, str(uuid4())),
        endpoints=(('127.0.0.1', 12345),),
        location=local_location(),
    )


def publication(value: ActorRecord) -> TIPCNameEvent:
    '''
    Describe an exact singleton publisher with unknown event scope.

    '''
    return TIPCNameEvent(
        kind='published',
        addr=TIPCAddress(
            _stype=0x74721002,
            _instance=backend.service_instance(value.uid),
            _scope=-1,
        ),
        node=7,
        ref=19,
    )


def test_withdraw_during_metadata_fetch(monkeypatch) -> None:
    '''
    A withdrawn publisher's in-flight response used to be a possible
    resurrection path. Shield the fake fetch so it returns after
    withdrawal, then reuse the same port key for a new fetch. Only
    the scope still owning that key may insert its record.

    Events prove the old request began before withdrawal; the final
    blocked-task barrier proves its late response was processed.

    '''
    async def main() -> None:
        '''
        Hold a stale response across withdrawal and key reuse.

        '''
        entered: trio.Event = trio.Event()
        release: trio.Event = trio.Event()
        old: ActorRecord = record()
        new: ActorRecord = record()

        async def delayed(event, timeout) -> ActorRecord:
            '''
            Ignore cancellation to model an already received reply.

            '''
            entered.set()
            with trio.CancelScope(shield=True):
                await release.wait()
            return old

        monkeypatch.setattr(backend, 'fetch_record', delayed)
        async with trio.open_nursery() as nursery:
            session = backend.TIPCDiscovery(
                DiscoveryConfig(backend='tipc'),
                nursery,
            )
            key: backend.Publisher = (1, 7, 19)
            old_scope: trio.CancelScope = trio.CancelScope()
            session.pending[key] = old_scope
            nursery.start_soon(
                session.hydrate, publication(old), key, old_scope,
            )
            await entered.wait()
            session.forget(key)
            session.pending[key] = trio.CancelScope()
            session.index.put(key, new)
            release.set()
            await wait_all_tasks_blocked()
            assert (await session.snapshot()).records == (new,)
            nursery.cancel_scope.cancel()

    trio.run(main)


@pytest.mark.parametrize('failure', ['overflow', 'eof', 'timeout'])
def test_topology_rebuild(monkeypatch, failure: str) -> None:
    '''
    Lost topology continuity must clear old observations before a new
    subscription can replay membership. The first fake feed delivers
    one record, then fails on command. The second announces readiness
    but withholds replay until the test has observed an empty view.

    This proves invalidation and generation separation, not physical
    link failover; namespace deployment tests cover that boundary.

    '''
    async def main() -> None:
        '''
        Gate replay until feed invalidation has been observed.

        '''
        fail: trio.Event = trio.Event()
        replay: trio.Event = trio.Event()
        reconnected: trio.Event = trio.Event()
        value: ActorRecord = record()
        event: TIPCNameEvent = publication(value)
        calls: int = 0

        async def fetch(event, timeout) -> ActorRecord:
            '''
            Supply valid metadata without a live kernel socket.

            '''
            return value

        @acm
        async def topology(**kwargs):
            '''
            Drive one failing feed and one gated replacement feed.

            '''
            nonlocal calls
            calls += 1
            attempt: int = calls
            tx, rx = trio.open_memory_channel(4)

            async def send() -> None:
                '''
                Inject failure after the test observes membership.

                '''
                if attempt == 1:
                    await tx.send(event)
                    await fail.wait()
                    if failure == 'overflow':
                        raise TIPCNameEventOverflow(event)
                    if failure == 'timeout':
                        await tx.send(TIPCNameEvent(
                            kind='timeout',
                            addr=event.addr,
                            node=event.node,
                            ref=event.ref,
                        ))
                    await tx.aclose()
                else:
                    reconnected.set()
                    await replay.wait()
                    await tx.send(event)
                    await trio.sleep_forever()

            async with trio.open_nursery() as nursery:
                nursery.start_soon(send)
                try:
                    yield rx
                finally:
                    nursery.cancel_scope.cancel()

        monkeypatch.setattr(backend, 'fetch_record', fetch)
        monkeypatch.setattr(
            backend, 'open_topology_events', topology,
        )
        with trio.fail_after(5):
            async with backend.open_tipc_discovery(
                DiscoveryConfig(backend='tipc'),
            ) as session:
                assert await session.wait_for('service') == (value,)
                fail.set()
                await reconnected.wait()
                snapshot = await session.snapshot()
                assert snapshot.records == ()
                replay.set()
                assert await session.wait_for('service') == (value,)

    trio.run(main)


@pytest.mark.skipif(not is_tipc_available(), reason='requires TIPC')
def test_colliding_service_instances(monkeypatch) -> None:
    '''
    Duplicate TIPC binds succeed and name dials may load-balance.
    Force two distinct actor UIDs onto one instance, then prove that
    direct publisher-port metadata preserves both identities and
    withdrawing one leaves the other available.

    '''
    monkeypatch.setattr(backend, 'service_instance', lambda uid: 17)

    async def main() -> None:
        '''
        Publish colliding names and observe independent lifetimes.

        '''
        config = DiscoveryConfig(
            backend='tipc',
            service_type=0x74721003,
        )
        first: ActorRecord = record()
        second: ActorRecord = record()
        with trio.fail_after(10):
            async with (
                backend.open_tipc_discovery(config) as writer,
                backend.open_tipc_discovery(config) as reader,
            ):
                await writer.publish(first)
                await writer.publish(second)
                async for snapshot in reader.watch():
                    if len(snapshot.records) == 2:
                        break
                assert set(snapshot.records) == {first, second}
                await writer.withdraw(first.uid)
                async for snapshot in reader.watch():
                    if snapshot.records == (second,):
                        break

    trio.run(main)


@pytest.mark.skipif(not is_tipc_available(), reason='requires TIPC')
def test_process_death_withdraws_publication() -> None:
    '''
    SIGKILL bypasses Python unregister/finally code. A separately
    publisher proves that kernel socket lifetime supplies withdrawal.
    The observer waits for actual publication
    before killing its owned child, then requires an empty view.

    '''
    async def main() -> None:
        '''
        Observe kernel withdrawal after the owned process exits.

        '''
        config = DiscoveryConfig(
            backend='tipc',
            service_type=0x74721004,
        )
        code: str = '''
import trio
from tractor.discovery import ActorRecord, DiscoveryConfig
from tractor.discovery import open_discovery
from tractor.discovery._backend import local_location
async def main():
    async with open_discovery(DiscoveryConfig(
        backend='tipc', service_type=0x74721004,
    )) as session:
        await session.publish(ActorRecord(
            uid=('doomed', 'full-uuid'),
            endpoints=(('127.0.0.1', 12345),),
            location=local_location(),
        ))
        await trio.sleep_forever()
trio.run(main)
'''
        with trio.fail_after(10):
            async with backend.open_tipc_discovery(config) as reader:
                proc = await trio.lowlevel.open_process(
                    [sys.executable, '-c', code],
                    stdout=subprocess.DEVNULL,
                )
                try:
                    await reader.wait_for('doomed')
                    proc.kill()
                    await proc.wait()
                    assert proc.returncode != 0
                    async for snapshot in reader.watch():
                        if not snapshot.find('doomed'):
                            break
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    with trio.CancelScope(shield=True):
                        await proc.wait()

    trio.run(main)


def test_topology_range_is_not_collapsed() -> None:
    '''
    Kernel service ranges are richer than this registry's singleton
    advertisements. Preserve both bounds in the raw topology event
    so future group/range consumers are not limited by the registrar.

    '''
    import struct
    from tractor.ipc import _tipc

    raw: bytes = struct.pack(
        _tipc._EVENT_FMT,
        _tipc.TIPC_PUBLISHED, 10, 20, 19, 7,
        0x74721002, 0, 100, 0xFFFF_FFFF, 1, b'tractor\0',
    )
    event = _tipc._decode_name_event(raw, stype=0x74721002)
    assert event.addr._instance == 10
    assert event.upper == 20
    assert event.addr._scope == _tipc.TIPC_SCOPE_UNKNOWN
