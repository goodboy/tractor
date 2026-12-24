'''
Reuse and rebind calls independently of their Trio tasks.

'''
from collections.abc import Awaitable
import functools
from functools import partial

import pytest
import trio

from tractor.trionics import (
    TaskHandle,
    TaskMngr,
    Thunk,
    Unresolved,
    one_cancels_one,
    open_taskman,
)


type Endpoint = tuple[str, int, str]
type Inputs = tuple[str, int, tuple[str, ...], bool, dict[str, str]]

# Only a deadlock backstop. Each child owns its own stop event.
_DEADLOCK_TIMEOUT_SECS: float = 5


async def serve(
    host: str,
    /,
    port: int,
    *,
    name: str,
    task_status: trio.TaskStatus[trio.Event] = (
        trio.TASK_STATUS_IGNORED
    ),
) -> Endpoint:
    '''
    Advertise a fresh stop event or just return the endpoint.

    '''
    # Only `tm.start()` gives the caller a way to set `stop`.
    # Direct calls and `tm.start_soon()` must return without it.
    if task_status is not trio.TASK_STATUS_IGNORED:
        stop: trio.Event = trio.Event()
        task_status.started(value=stop)
        with trio.fail_after(seconds=_DEADLOCK_TIMEOUT_SECS):
            await stop.wait()

    return host, port, name


async def launch(
    primary: Thunk[Awaitable[Endpoint]],
) -> None:
    '''
    Run the same invocation twice, then replace only one child.

    '''
    original: Endpoint = ('localhost', 8000, 'server')
    assert await primary() == original

    tm: TaskMngr
    async with open_taskman() as tm:
        # A thunk describes the return type, not the startup value.
        first: TaskHandle[Endpoint]
        stop_first: object
        first, stop_first = await tm.start(
            async_fn=primary,
            name='first',
        )
        assert isinstance(stop_first, trio.Event)
        other: TaskHandle[Endpoint]
        stop_other: object
        other, stop_other = await tm.start(
            async_fn=primary,
            name='other',
        )
        assert isinstance(stop_other, trio.Event)

        # Distinct handles could still wrap the same task or
        # share a stop event that wakes both calls to `serve()`.
        assert first is not other
        assert first.lowlevel_task is not other.lowlevel_task
        assert stop_first is not stop_other

        # `name='server'` belongs to `serve()`, not to Trio.
        assert first.lowlevel_task.name == 'first'
        assert other.lowlevel_task.name == 'other'

        # An ordinary caller decides when and what to launch next.
        await first.cancel()
        assert first.cancelled_caught
        backup: TaskHandle[Endpoint]
        stop_backup: object
        backup, stop_backup = await tm.start(
            async_fn=primary.rebind(port=8001),
        )
        assert isinstance(stop_backup, trio.Event)
        assert backup.lowlevel_task is not first.lowlevel_task

        # With no explicit name, Trio should see through the
        # thunk to `serve()`, not name the manager's wrapper.
        assert backup.lowlevel_task.name.endswith('.serve')
        assert stop_backup is not stop_other

        # Before we release either child, the sibling should still
        # be waiting. Launching the backup mustn't overwrite the
        # first task's startup value or cancellation outcome.
        assert not other.has_outcome
        assert first.start_value is stop_first
        assert isinstance(first.maybe_error, trio.Cancelled)
        stop_backup.set()
        stop_other.set()

        # No startup channel is carried over from either `start()`.
        last: TaskHandle[Endpoint] = await tm.start_soon(
            async_fn=primary,
        )

    assert await other.wait_for_result() == original
    rebound: Endpoint = await backup.wait_for_result()
    assert rebound == ('localhost', 8001, 'server')

    # `run_soon()` calls `started()` internally. Recording its
    # `None` would make it look like `serve()` signalled readiness.
    assert last.start_value is Unresolved
    assert await last.wait_for_result() == original
    assert await primary() == original


def test_reuse() -> None:
    '''
    Separate a reusable call from each task's startup and outcome.

    - Build the thunk before Trio even runs. A captured coroutine
      or status would fail on reuse. Hold both tasks open until
      both launches return independent stop events, then cancel one.

    - Rebind its positional port and start a replacement while the
      sibling is still waiting. The sibling and a later launch via
      ``start_soon()`` must still see the original endpoint.

    '''
    host: str = 'localhost'
    port: int = 8000
    primary: Thunk[Awaitable[Endpoint]] = Thunk(
        serve,
        host,
        port,
        name='server',
    )
    assert primary.func is serve
    trio.run(async_fn=partial(launch, primary=primary))
    # A later call mustn't inherit a spent Trio startup channel.
    assert 'task_status' not in primary.keywords


def collect(
    host: str,
    /,
    port: int,
    *paths: str,
    secure: bool = False,
    **labels: str,
) -> Inputs:
    '''
    Expose every supplied argument, including variadic inputs.

    '''
    return host, port, paths, secure, labels


def test_bindings() -> None:
    '''
    Replace named slots without changing how the call was bound.

    - A keyword overlay alone would duplicate ``port`` and put
      ``host`` into ``labels``. Start with a partially bound host
      and trailing paths to expose both mistakes.

    - Change a keyword-only default and a label. The original
      call must retain its omitted default and original label.

    '''
    host: str = 'localhost'
    port: int = 8000
    paths: tuple[str, ...] = ('/one', '/two')
    original: Thunk[Inputs] = Thunk(
        partial(collect, host),
        port,
        *paths,
        role='primary',
    )
    backup: Thunk[Inputs] = original.rebind(
        host='backup',
        port=8001,
        secure=True,
        role='secondary',
    )

    # Sample `before` *after* rebinding so an in-place change to
    # `original` can't hide behind an earlier result.
    before: Inputs = original()
    after: Inputs = backup()
    assert before == (host, port, paths, False, {'role': 'primary'})
    assert after == (
        'backup',
        8001,
        paths,
        True,
        {'role': 'secondary'},
    )

    # `collect()` returns `False` both for an omitted `secure`
    # and for an explicitly bound `secure=False`.
    assert original.keywords == {'role': 'primary'}
    assert backup.keywords is not original.keywords

    # PEP 570: `host` may also be a separate key in `**labels`.
    # The call is legal. Which `host` should `rebind()` replace?
    ambiguous: Thunk[Inputs] = Thunk(collect, host, port, host='db')
    with pytest.raises(expected_exception=TypeError, match='host'):
        ambiguous.rebind(host='other')


def test_nested_partial() -> None:
    '''
    Rebind positions hidden by a partial with wrapper metadata.

    - ``update_wrapper()`` prevents CPython from flattening the
      partial. A keyword overlay would pass ``port`` twice or put
      ``host`` into ``**labels`` instead of changing the endpoint.

    - Bind both positions inside the wrapper and a path outside.
      Check the actual calls, not just their apparent signatures.

    '''
    host: str = 'localhost'
    port: int = 8000
    wrapped: partial[Inputs] = partial(collect, host, port)
    functools.update_wrapper(wrapper=wrapped, wrapped=collect)

    # `inspect.signature(wrapped)` follows `__wrapped__` and lists
    # `host` and `port` again. Both are bound, so the first outer
    # argument is a path, not the host.
    paths: tuple[str, ...] = ('/one',)
    original: Thunk[Inputs] = Thunk(wrapped, *paths, role='web')
    other: Thunk[Inputs] = original.rebind(host='backup', port=8001)
    assert other() == ('backup', 8001, paths, False, {'role': 'web'})
    assert original() == (host, port, paths, False, {'role': 'web'})


def test_custom_partial() -> None:
    '''
    Don't turn a callable wrapper into a different function.

    - A nested partial can override ``__call__``. Flattening it as
      if it only bound inputs would silently drop the override.

    - Keep the wrapper visible with ``update_wrapper()``. Check the
      custom result first and require an explicit rejection rather
      than producing a thunk that returns the unmodified string.

    '''
    class Upper(partial[str]):
        '''
        Uppercase the result of the bound call.

        '''
        def __call__(
            self,
            /,
            *args: object,
            **kwargs: object,
        ) -> str:
            '''
            Preserve the partial's calling convention.

            '''
            return super().__call__(*args, **kwargs).upper()

    wrapped: Upper = Upper(str.strip, ' hello ')
    functools.update_wrapper(wrapper=wrapped, wrapped=str.strip)
    original: Thunk[str] = Thunk(wrapped)
    assert original() == 'HELLO'

    # Even `rebind()` with no changes would turn 'HELLO' into
    # 'hello' if it kept `str.strip` but dropped `Upper.__call__`.
    with pytest.raises(
        expected_exception=TypeError,
        match='Upper.*__call__',
    ):
        original.rebind()


def test_placeholder() -> None:
    '''
    Keep unfilled positional slots when rebinding a later input.

    - On Python 3.14 a ``Placeholder`` reserves a position, not
      a default value. Rebuilding from just the concrete inputs
      would move ``port`` into the positional-only ``host`` slot.

    - Fill the hole at call time and again by name on another
      copy. Neither change may fill the original thunk's slot.

    '''
    hole: object = getattr(functools, 'Placeholder', None)
    if hole is None:
        pytest.skip(reason='functools.Placeholder needs Python 3.14')

    port: int = 8000
    original: Thunk[Inputs] = Thunk(collect, hole, port)
    other: Thunk[Inputs] = original.rebind(port=8001)
    host: str = 'backup'
    # Fill the same hole two ways: pass `host` at call time or
    # bind its positional slot by name and call with no arguments.
    assert other(host) == (host, 8001, (), False, {})
    assert other.rebind(host=host)() == other(host)
    assert original(host) == (host, port, (), False, {})


async def reject_bad_calls() -> None:
    '''
    Keep incomplete or ambiguous invocations out of the manager.

    '''
    host: str = 'localhost'
    pending: Thunk[Awaitable[Endpoint]] = Thunk(
        serve,
        host,
        name='worker',
    )
    # `rebind()` can leave `port` for later, but no later argument
    # can make `prt` a valid keyword for `serve()`.
    with pytest.raises(expected_exception=TypeError, match='prt'):
        pending.rebind(prt=8001)

    tm: TaskMngr
    async with open_taskman(task_handler=one_cancels_one) as tm:
        with pytest.raises(
            expected_exception=TypeError,
            match='port',
        ):
            await tm.start_soon(async_fn=pending)

        with pytest.raises(
            expected_exception=TypeError,
            match='port',
        ):
            await tm.start(async_fn=pending)

        # `start()` also propagates a child's startup `TypeError`.
        # `TaskMngr` registers the handle before calling `serve()`,
        # so an empty `tm.handles` rules out that false positive.
        assert not tm.handles

        # Repair just the missing port. The launcher's `name` must
        # still be independent of the one bound for `serve()`.
        handle: TaskHandle[Endpoint] = await tm.start_soon(
            async_fn=pending.rebind(port=8000),
            name='task',
        )
        assert handle.lowlevel_task.name == 'task'
        result: Endpoint = await handle.wait_for_result()
        assert result == (host, 8000, 'worker')


def test_validation() -> None:
    '''
    A callable wrapper must not hide a malformed invocation.

    - A generic ``__call__(*args, **kwargs)`` can pass validation
      and fail only after the ``start_soon()`` handoff under OCO.
      Require both methods to reject the missing port before any
      handle exists, then launch the repaired call in that manager.

    '''
    trio.run(async_fn=reject_bad_calls)
