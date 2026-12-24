'''
Post-mortem debugger selection in a Trio task handler.

'''
import bdb
import sys
from types import (
    FrameType,
    TracebackType,
)

import pdbp
import pytest
import trio
from trio.lowlevel import (
    Task,
    current_task,
)

import tractor
from tractor.devx.debug import _post_mortem
from tractor.trionics import (
    TaskHandle,
    TaskMngr,
    open_taskman,
)


@pytest.mark.parametrize(
    argnames=('actor_debug', 'fault_type', 'expected'),
    argvalues=[
        pytest.param(None, ValueError, 'pdbp', id='plain-trio'),
        pytest.param(False, ValueError, None, id='actor-debug-off'),
        pytest.param(True, ValueError, 'actor', id='actor-debug-on'),
        pytest.param(True, bdb.BdbQuit, None, id='no-reentry'),
    ],
)
def test_debug_on_task_error(
    monkeypatch: pytest.MonkeyPatch,
    reg_addr: tuple[str, int|str],
    actor_debug: bool|None,
    fault_type: type[Exception],
    expected: str|None,
) -> None:
    '''
    Select the debugger at failure time without bypassing TTY locks.

    - With no actor, use ``pdbp.xpm()``. Open a real root actor to
      check that disabling debug mode never falls back to raw
      ``pdbp`` and quitting the debugger doesn't reopen it.

    - Replace both post-mortem entry points, not the runtime gate.
      Check the active traceback in the failing task, including
      after a checkpoint in the async debugger.

    - Check the call and retained error at ``TaskHandle.join()``.
      Check the nursery again on exit: cancelling it could skip
      the assertions inside ``open_taskman()``.

    '''
    fault: Exception = fault_type()
    calls: list[tuple[str, Task]] = []

    def plain_pm(t: TracebackType, Pdb: type[pdbp.Pdb]) -> None:
        '''
        Check the traceback forwarded by ``pdbp.xpm()``.

        '''
        assert sys.exception() is fault
        assert t is fault.__traceback__
        calls.append(('pdbp', current_task()))

    async def actor_pm(
        *,
        tb: TracebackType,
        api_frame: FrameType,
    ) -> None:
        '''
        Suspend as if waiting for the actor tree's terminal lock.

        '''
        await trio.lowlevel.checkpoint()
        assert sys.exception() is fault
        assert tb is fault.__traceback__
        calls.append(('actor', current_task()))

    monkeypatch.setattr(
        target=pdbp,
        name='post_mortem',
        value=plain_pm,
    )
    monkeypatch.setattr(
        target=_post_mortem,
        name='post_mortem',
        value=actor_pm,
    )

    async def fail() -> None:
        '''
        Raise the same exception the debugger should inspect.

        '''
        raise fault

    async def check_handler() -> None:
        '''
        Observe the isolated failure before nursery teardown.

        '''
        tm: TaskMngr
        async with open_taskman(
            task_handler=tractor.devx.debug_on_task_error,
        ) as tm:
            handle: TaskHandle[None] = await tm.start_soon(
                async_fn=fail,
            )
            await handle.join()
            assert handle.maybe_error is fault
            if expected is None:
                assert not calls

            else:
                assert calls == [(expected, handle.lowlevel_task)]

        assert not tm.cancel_scope.cancel_called

    async def main() -> None:
        '''
        Run the same preset with or without an actor runtime.

        '''
        if actor_debug is None:
            await check_handler()
            return

        async with tractor.open_root_actor(
            registry_addrs=[reg_addr],
            debug_mode=actor_debug,
        ):
            await check_handler()

    trio.run(async_fn=main)
