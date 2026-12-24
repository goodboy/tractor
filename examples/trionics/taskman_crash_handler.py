'''
Inspect a failed task with or without a post-mortem debugger.

Run ``python -m examples.trionics.taskman_crash_handler``. Add
``--pdb`` to inspect ``payload`` in the failing task, then type
``continue`` to let the task handler finish.

'''
import argparse
from functools import partial

import trio
from typing_extensions import Sentinel

from tractor.devx import debug_on_task_error
from tractor.trionics import (
    TaskHandle,
    TaskHandler,
    TaskMngr,
    one_cancels_one,
    open_taskman,
)


async def decode() -> int:
    '''
    Reproduce a bad reading with the payload still in scope.

    '''
    payload: bytes = b'not a number'
    return int(payload)


async def main(*, debug: bool = False) -> None:
    '''
    Isolate the same failure whether or not we enter the debugger.

    '''
    task_handler: TaskHandler = one_cancels_one
    if debug:
        # Plain Trio uses `pdbp`. In an actor the preset defers
        # to the runtime's debug mode and coordinated terminal lock.
        task_handler = debug_on_task_error

    tm: TaskMngr
    async with open_taskman(task_handler=task_handler) as tm:
        handle: TaskHandle[int] = await tm.start_soon(
            async_fn=decode,
        )
        await handle.join()
        error: BaseException|Sentinel = handle.maybe_error
        assert isinstance(error, ValueError)
        print(f'Rejected sample: {error}')

    assert not tm.cancel_scope.cancel_called


if __name__ == '__main__':
    parser: argparse.ArgumentParser = argparse.ArgumentParser()
    parser.add_argument('--pdb', action='store_true')
    args: argparse.Namespace = parser.parse_args()
    trio.run(async_fn=partial(main, debug=args.pdb))
