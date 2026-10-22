'''
Shared discovery contracts, independent of actor IPC transports.

'''
from __future__ import annotations

from uuid import uuid4

import pytest
import trio
from trio.testing import wait_all_tasks_blocked
import tractor

from tractor.discovery import (
    ActorRecord,
    DiscoveryConfig,
    NoReachableEndpoint,
    DiscoverySession,
    DiscoverySnapshot,
    open_discovery,
)
from tractor.discovery._backend import local_location
from tractor.ipc._tipc import is_tipc_available


@pytest.fixture(autouse=True)
def require_tipc_when_selected(
    request: pytest.FixtureRequest,
) -> None:
    '''
    Keep registrar contract tests runnable without a TIPC kernel.

    '''
    backend: str|None = getattr(
        getattr(request.node, 'callspec', None), 'params', {},
    ).get('backend')
    if backend == 'tipc' and not is_tipc_available():
        pytest.skip('requires a Linux kernel with TIPC')


@pytest.mark.parametrize('backend', ['registrar', 'tipc'])
def test_discovery_contract(backend: str, reg_addr) -> None:
    '''
    Both implementations must retain duplicate names by full UID,
    deliver existing and future publications, and remove only the
    withdrawn publisher. Waiting uses backend change notification;
    revision notifications preserve publication order.

    The registrar runs over the harness-selected TCP or UDS mode.
    TIPC uses its separate discovery socket in either mode.

    '''
    async def main() -> None:
        '''
        Run both sessions under the original registrar runtime.

        '''
        config: DiscoveryConfig = DiscoveryConfig(
            backend=backend,
            service_type=0x74721001,
        )
        async with tractor.open_root_actor(
            registry_addrs=[reg_addr],
        ):
            async with (
                open_discovery(config) as writer,
                open_discovery(config) as reader,
            ):
                first: ActorRecord = ActorRecord(
                    uid=('example', str(uuid4())),
                    endpoints=(('tcp', '127.0.0.1', 23451),),
                    location=local_location(),
                )
                second: ActorRecord = ActorRecord(
                    uid=('example', str(uuid4())),
                    endpoints=(('tcp', '127.0.0.1', 23452),),
                    location=local_location(),
                )
                with trio.fail_after(10):
                    await writer.publish(first)
                    records = await reader.wait_for('example')
                    assert first in records
                    await writer.publish(second)
                    async for snapshot in reader.watch():
                        records = snapshot.find('example')
                        if len(records) == 2:
                            break
                    assert {r.uid for r in records} == {
                        first.uid,
                        second.uid,
                    }
                    await writer.withdraw(first.uid)
                    async for snapshot in reader.watch():
                        records = snapshot.find('example')
                        if records == (second,):
                            break
                    await writer.withdraw(second.uid)
                    async for snapshot in reader.watch():
                        if not snapshot.find('example'):
                            break
                    assert not (await reader.snapshot()).find(
                        'example',
                    )

    trio.run(main)


@pytest.mark.parametrize('backend', ['registrar', 'tipc'])
def test_wait_update_and_session_cleanup(
    backend: str,
    reg_addr,
) -> None:
    '''
    Cancelling one waiter must leave its session usable. A waiter
    started before publication must wake, record replacement must
    remove the old endpoints, and closing the publishing session
    must eventually remove its contribution from a live observer.

    A blocked-task barrier puts the first waiter into its pending
    receive before cancellation. A second task signals entry before
    the writer publishes; backend revisions prevent a lost wakeup
    even if the server handles publication before the wait RPC.
    Snapshot assertions compare full records, including endpoints.

    '''
    async def main() -> None:
        '''
        Exercise one observer across cancellation, update and exit.

        '''
        config: DiscoveryConfig = DiscoveryConfig(
            backend=backend,
            service_type=0x74721005,
        )
        value: ActorRecord = ActorRecord(
            uid=('future-service', str(uuid4())),
            endpoints=(('tcp', '127.0.0.1', 23455),),
            location=local_location(),
        )
        updated: ActorRecord = ActorRecord(
            uid=value.uid,
            endpoints=(('tcp', '127.0.0.1', 23456),),
            location=value.location,
        )
        reader: DiscoverySession
        writer: DiscoverySession
        with trio.fail_after(10):
            async with tractor.open_root_actor(
                registry_addrs=[reg_addr],
            ):
                async with open_discovery(config) as reader:
                    nursery: trio.Nursery
                    async with trio.open_nursery() as nursery:
                        nursery.start_soon(reader.wait_for, 'never')
                        await wait_all_tasks_blocked()
                        nursery.cancel_scope.cancel()
                    snapshot: DiscoverySnapshot = (
                        await reader.snapshot()
                    )
                    assert not snapshot.find('never')

                    entered: trio.Event = trio.Event()
                    received: trio.Event = trio.Event()

                    async def wait_future() -> None:
                        '''
                        Confirm publication wakes the pending reader.

                        '''
                        entered.set()
                        assert value in await reader.wait_for(
                            'future-service',
                        )
                        received.set()

                    async with open_discovery(config) as writer:
                        async with trio.open_nursery() as nursery:
                            nursery.start_soon(wait_future)
                            await entered.wait()
                            await writer.publish(value)
                            await received.wait()
                        await writer.publish(updated)
                        snapshot: DiscoverySnapshot
                        async for snapshot in reader.watch():
                            if snapshot.find('future-service') == (
                                updated,
                            ):
                                break
                    async for snapshot in reader.watch():
                        if not snapshot.find('future-service'):
                            break

    trio.run(main)


def test_remote_local_endpoints_are_not_dialable() -> None:
    '''
    A remote UDS path or loopback address can name an unrelated
    local service. Select by published locality before transport
    preference, and retain the record when it has no usable route.

    '''
    from tractor.discovery._backend import select_endpoints

    record: ActorRecord = ActorRecord(
        uid=('remote', str(uuid4())),
        endpoints=(
            ('unix', '/tmp/same-name.sock'),
            ('tcp', '127.0.0.1', 1234),
            ('tcp', '192.0.2.5', 1234),
        ),
        location=('other-host', 1, 1),
    )
    assert select_endpoints(record, ['tcp', 'uds']) == (
        ('tcp', '192.0.2.5', 1234),
    )
    with pytest.raises(NoReachableEndpoint):
        select_endpoints(record, ['uds'])


def test_unknown_endpoint_does_not_hide_supported_endpoint() -> None:
    '''
    A newer publisher can advertise a protocol this reader cannot
    wrap. That endpoint must remain in the record without preventing
    selection of a supported TCP route advertised beside it.

    '''
    from tractor.discovery._backend import select_endpoints

    record: ActorRecord = ActorRecord(
        uid=('future-protocol', str(uuid4())),
        endpoints=(
            ('quic', '192.0.2.5', 1234),
            ('192.0.2.5', 1234),
        ),
        location=('other-host', 1, 1),
    )
    assert select_endpoints(record, ['tcp']) == (
        ('192.0.2.5', 1234),
    )
    assert record.endpoints[0][0] == 'quic'


async def greeting() -> str:
    '''
    Identify the service reached through discovery.

    '''
    return tractor.current_actor().name


async def discover_service() -> str:
    '''
    Look up a sibling without a spawn-time portal to that sibling.

    '''
    async with tractor.wait_for_actor('service') as portal:
        return await portal.run(greeting)


@pytest.mark.parametrize('backend', ['registrar', 'tipc'])
def test_actor_discovery(backend: str, reg_addr, tpt_proto) -> None:
    '''
    A sibling must discover and call the service using TCP or UDS
    even when TIPC supplies discovery. Child bootstrap inherits the
    backend configuration; the client has no service peer channel.

    '''
    async def main() -> None:
        '''
        Discover a sibling through the selected backend.

        '''
        with trio.fail_after(15):
            async with tractor.open_nursery(
                discovery=DiscoveryConfig(backend=backend),
                registry_addrs=(
                    [reg_addr] if backend == 'registrar' else None
                ),
                enable_transports=[tpt_proto],
            ) as nursery:
                await nursery.start_actor(
                    'service',
                    enable_modules=[__name__],
                )
                client = await nursery.start_actor(
                    'client',
                    enable_modules=[__name__],
                )
                assert (
                    await client.run(discover_service)
                ) == 'service'
                await nursery.cancel()

    trio.run(main)


def test_uds_requires_matching_network_namespace() -> None:
    '''
    Two simulated cluster nodes can share a host boot and filesystem.
    A UDS pathname alone must not bypass their network isolation.
    Require the published network domain as well as mount locality,
    even though a deliberately shared filesystem could permit IPC.

    '''
    from tractor.discovery._backend import select_endpoints

    actor: ActorRecord = ActorRecord(
        uid=('isolated', str(uuid4())),
        endpoints=(('/tmp', 'isolated.sock'),),
        location=('same-host', 2, 1),
    )
    with pytest.raises(NoReachableEndpoint):
        select_endpoints(actor, ['uds'], ('same-host', 1, 1))


def test_discovery_handshake_checks_full_uid(reg_addr) -> None:
    '''
    Reusing a TCP/UDS endpoint or colliding on a TIPC name must not
    authorize RPC to a different actor. Advertise a false UUID at an
    actual child's address and require rejection after its handshake,
    before the caller can receive a usable portal.

    '''
    from tractor.discovery import DiscoveryIdentityError
    from tractor.discovery._backend import open_discovered_portal

    async def main() -> None:
        '''
        Reject a false discovery identity at a real endpoint.

        '''
        async with tractor.open_nursery(
            registry_addrs=[reg_addr],
        ) as nursery:
            await nursery.start_actor('real-service')
            async with open_discovery() as discovery:
                with trio.fail_after(10):
                    actual: ActorRecord = (
                        await discovery.wait_for('real-service')
                    )[0]
            fake: ActorRecord = ActorRecord(
                uid=('real-service', 'wrong-uuid'),
                endpoints=actual.endpoints,
                location=local_location(),
            )
            with pytest.raises(DiscoveryIdentityError):
                async with open_discovered_portal(fake):
                    pytest.fail('identity mismatch yielded a portal')
            await nursery.cancel()

    trio.run(main)


@pytest.mark.skipif(not is_tipc_available(), reason='requires TIPC')
def test_mixed_ipc_listeners_with_tipc_discovery() -> None:
    '''
    Selecting discovery must not restrict the actor's listener set.
    TCP and UDS listeners should be advertised together with TIPC
    discovery remaining a separate socket and backend selection.

    '''
    async def main() -> None:
        '''
        Observe both bound listeners in the discovery record.

        '''
        async with tractor.open_root_actor(
            discovery=DiscoveryConfig(backend='tipc'),
            enable_transports=['tcp', 'uds'],
        ) as actor:
            assert len(actor.accept_addrs) == 2
            async with open_discovery() as session:
                records = await session.wait_for(actor.name)
                assert records[0].endpoints == tuple(
                    actor.accept_addrs,
                )

    trio.run(main)
