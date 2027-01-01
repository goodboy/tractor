'''
Canonical tagged-address decoding and legacy input compatibility.

'''
from pathlib import Path
from types import SimpleNamespace

import pytest
import trio

from tractor.discovery._addr import (
    TaggedTCPAddress,
    wrap_address,
)
from tractor.discovery._registry import Registrar
from tractor.ipc._tcp import TCPAddress
from tractor.ipc._uds import UDSAddress


@pytest.mark.parametrize(
    'value',
    [
        ('tcp', '127.0.0.1', 1616),
        ['tcp', '127.0.0.1', 1616],
    ],
)
def test_decode_tagged_tcp_address(value):
    '''
    Shape-only decoding cannot distinguish future transport address
    forms. Feed canonical tuple and msgpack-style list values through
    the compatibility boundary and prove the explicit `tcp` tag
    selects the TCP backend and emits the canonical tagged form.

    '''
    addr = wrap_address(value)

    assert type(addr) is TCPAddress
    assert addr.unwrap() == ('tcp', '127.0.0.1', 1616)


@pytest.mark.parametrize(
    'tag',
    ['unix', 'uds'],
)
@pytest.mark.parametrize('container', [tuple, list])
def test_decode_tagged_unix_address(
    tag: str,
    container: type,
):
    '''
    Multiaddr calls the protocol `unix` while tractor's transport key
    remains `uds`. Decode both spellings from tuple/list containers,
    normalize them to one `UDSAddress`, and emit the canonical `unix`
    spelling.

    '''
    value = container((tag, '/tmp/tractor/registry.sock'))
    addr = wrap_address(value)

    assert type(addr) is UDSAddress
    assert addr.sockpath == Path('/tmp/tractor/registry.sock')
    assert addr.unwrap() == (
        'unix',
        '/tmp/tractor/registry.sock',
    )


@pytest.mark.parametrize('tag', ['unix', 'uds'])
def test_relative_unix_tag_takes_precedence(tag: str):
    '''
    Distinguish a relative tagged path from a legacy UDS pair.

    - Both declarations contain two strings. An exact ``unix`` or
      ``uds`` tag must select the complete path, not a directory.

    - Add ``./`` to the first string to select the legacy directory
      instead. Check both canonical paths without binding a socket.

    '''
    tagged_addr = wrap_address(addr=(tag, 'worker.sock'))
    legacy_addr = wrap_address(addr=(f'./{tag}', 'worker.sock'))
    legacy_path = f'{tag}/worker.sock'

    assert tagged_addr.unwrap() == ('unix', 'worker.sock')
    assert legacy_addr.unwrap() == ('unix', legacy_path)


@pytest.mark.parametrize(
    'value, expected_type',
    [
        (('127.0.0.1', 1616), TCPAddress),
        (['127.0.0.1', 1616], TCPAddress),
        (('/tmp/tractor', 'registry.sock'), UDSAddress),
        (['/tmp/tractor', 'registry.sock'], UDSAddress),
    ],
)
def test_decode_legacy_address_forms(
    value,
    expected_type: type,
):
    '''
    Existing callers, config, and older msgpack payloads still
    provide untagged pairs. Keep tuple/list forms readable while
    canonical tagged emission is introduced, proving the writer
    migration does not break shipped input behavior.

    '''
    addr = wrap_address(value)

    assert type(addr) is expected_type
    assert addr.unwrap()[0] in {'tcp', 'unix'}


def test_tcp_from_native_ipv6_sockname():
    '''
    `socket.getsockname()` returns a four-item IPv6 sockaddr which is
    neither a wire form nor a legacy two-item pair. Preserve it as an
    OS compatibility boundary and intentionally ignore unsupported
    flow-info/scope-id fields when constructing `TCPAddress`.

    '''
    addr = TCPAddress.from_addr(
        ('::1', 1616, 0, 0)
    )

    assert addr.unwrap() == ('tcp', '::1', 1616)


@pytest.mark.parametrize(
    'legacy, canonical',
    [
        (
            ('127.0.0.1', 1616),
            ('tcp', '127.0.0.1', 1616),
        ),
        (
            ('/tmp/tractor', 'registry.sock'),
            ('unix', '/tmp/tractor/registry.sock'),
        ),
    ],
)
def test_registrar_stores_canonical_addresses(
    legacy: tuple,
    canonical: tuple,
):
    '''
    Normalize registrar entries before stale-address eviction.

    - Failure: comparing the input tuple directly left the first
      actor in ``Registrar._registry`` when a second actor registered
      the same endpoint with a different spelling.

    - Proof: check canonical storage after registering the legacy
      declaration, then register the tagged spelling under another
      UID. Only the replacement UID and canonical address remain.

    '''
    registrar = SimpleNamespace(
        _registry={},
        _waiters={},
    )
    old_uid = ('old', 'old-uid')
    new_uid = ('new', 'new-uid')

    async def register_both():
        await Registrar.register_actor(
            registrar,
            old_uid,
            legacy,
        )
        assert registrar._registry[old_uid] == [canonical]

        await Registrar.register_actor(
            registrar,
            new_uid,
            canonical,
        )

    trio.run(register_both)

    assert registrar._registry == {
        new_uid: [canonical],
    }


def test_registrar_rejects_unbound_tcp_address():
    '''
    Reject TCP port zero before publishing an actor's address.

    - Failure: registering a bind request before the OS assigned a
      port could enter a debugger instead of reporting bad input.

    - Proof: register a port-zero address with a pending waiter.
      Verify the error names the actor and address, and that the
      registrar neither stores the address nor wakes the waiter.

    '''
    name = 'service'
    uid: tuple[str, str] = (name, 'service-uid')
    addr: TaggedTCPAddress = ('tcp', '127.0.0.1', 0)

    async def register_unbound() -> None:
        '''
        Check registrar state before and after the rejected call.

        '''
        waiter = trio.Event()
        registrar = SimpleNamespace(
            _registry={},
            _waiters={name: [waiter]},
        )
        with pytest.raises(
            ValueError,
            match=r'Registrar\.register_actor\(\) refused',
        ) as raised:
            await Registrar.register_actor(
                registrar,
                uid=uid,
                addr=addr,
            )

        error = str(raised.value)
        assert repr(uid) in error
        assert repr(addr) in error
        assert registrar._registry == {}
        assert registrar._waiters == {name: [waiter]}
        assert not waiter.is_set()

    trio.run(register_unbound)


@pytest.mark.parametrize('container', [tuple, list])
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(('127.0.0.1', 1616), id='legacy-tcp'),
        pytest.param(
            ('tcp', '127.0.0.1', 1616),
            id='tagged-tcp',
        ),
        pytest.param(
            ('/tmp/tractor', 'registry.sock'),
            id='legacy-uds',
        ),
        pytest.param(
            ('unix', '/tmp/tractor/registry.sock'),
            id='tagged-unix',
        ),
        pytest.param(
            ('uds', '/tmp/tractor/registry.sock'),
            id='uds-alias',
        ),
    ],
)
def test_registrar_deletes_equivalent_address_forms(
    declaration: tuple,
    container: type,
):
    '''
    Delete a canonical registration using any accepted spelling.

    ``Registrar.register_actor()`` stores canonical tagged addresses,
    but ``Registrar.delete_addr()`` previously compared the supplied
    tuple unchanged. A legacy declaration or ``uds`` alias therefore
    left a stale entry in ``Registrar._registry``. Register each
    declaration, verify its stored canonical form, then delete with
    the original spelling as a tuple or msgpack-style list. Returning
    the registered uid and leaving no entry proves normalization at
    the deletion boundary without requiring a mixed-version tree.

    '''
    registrar = SimpleNamespace(
        _registry={},
        _waiters={},
    )
    uid = ('service', 'service-uid')
    canonical = wrap_address(declaration).unwrap()

    async def register_then_delete():
        await Registrar.register_actor(registrar, uid, declaration)
        assert registrar._registry == {uid: [canonical]}

        deleted_uid = await Registrar.delete_addr(
            registrar,
            container(declaration),
        )
        assert deleted_uid == uid
        assert registrar._registry == {}

    trio.run(register_then_delete)
