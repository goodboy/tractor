'''
Time a task without changing the function it runs.

Run with ``python -m examples.trionics.taskman_custom_handle``.

'''
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager as acm

import trio

from tractor.trionics import (
    TaskCancelled,
    TaskHandle,
    TaskMngr,
    open_taskman,
)


class TimedHandle(TaskHandle[object]):
    '''
    Record elapsed seconds when the supervisor exits.

    '''
    elapsed_s: float|None = None


@acm
async def timed(
    *,
    tm: TaskMngr,
    handle: TaskHandle[object],
) -> AsyncGenerator[None]:
    '''
    Record elapsed seconds around ``yield`` on the existing handle.

    '''
    assert isinstance(handle, TimedHandle)
    started_at: float = trio.current_time()
    try:
        yield
    finally:
        # `handle.maybe_outcome` is ready. Never join our own task!
        handle.elapsed_s = trio.current_time() - started_at


async def main() -> None:
    '''
    Stop one task and read its timing after supervisor teardown.

    '''
    tm: TaskMngr
    async with open_taskman(
        task_handle_factory=TimedHandle,
        supervisor=timed,
    ) as tm:
        handle: TaskHandle[None] = await tm.start_soon(
            async_fn=trio.sleep_forever,
            name='standby',
        )
        assert isinstance(handle, TimedHandle)
        assert handle.elapsed_s is None
        await handle.cancel()
        assert handle.cancelled_caught
        # `cancel()` waits for `timed()` to finish, too.
        elapsed_s: float|None = handle.elapsed_s
        assert elapsed_s is not None

    # The cancellation request succeeded, but there's no result.
    try:
        await handle.wait_for_result()
    except TaskCancelled:
        name: str = handle.lowlevel_task.name
        print(f'{name} cancelled after {elapsed_s:.6f}s')


if __name__ == '__main__':
    trio.run(async_fn=main)
