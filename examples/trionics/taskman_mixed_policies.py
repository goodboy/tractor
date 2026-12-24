'''
Keep counting samples even if the optional dashboard goes down.

Run with ``python -m examples.trionics.taskman_mixed_policies``.

'''
import trio

from tractor.trionics import (
    TaskHandle,
    TaskMngr,
    one_cancels_one,
    open_taskman,
)


async def tally(
    *,
    task_status: trio.TaskStatus[trio.MemorySendChannel[int]],
) -> int:
    '''
    Hand the caller the send channel and return the sum on close.

    '''
    send: trio.MemorySendChannel[int]
    receive: trio.MemoryReceiveChannel[int]
    send, receive = trio.open_memory_channel[int](max_buffer_size=0)
    total: int = 0
    async with receive:
        task_status.started(value=send)
        sample: int
        async for sample in receive:
            total += sample

    return total


async def update_dashboard() -> None:
    '''
    Simulate a failed update without needing a dashboard server.

    '''
    raise ConnectionError('dashboard offline')


async def main() -> None:
    '''
    Keep the default fail-fast policy for the tally only.

    '''
    tm: TaskMngr
    async with open_taskman() as tm:
        # `start()` returns the handle and the `started()` payload.
        handle: TaskHandle[int]
        send: trio.MemorySendChannel[int]
        handle, send = await tm.start(async_fn=tally)
        assert handle.start_value is send
        async with send:
            await send.send(value=19)
            update: TaskHandle[None] = await tm.start_soon(
                async_fn=update_dashboard,
                task_handler=one_cancels_one,
            )
            try:
                await update.wait_for_result()
            except ConnectionError as err:
                print(f'Skipping update: {err}')

            # With no buffer, this needs a live receiver.
            await send.send(value=23)

        total: int = await handle.wait_for_result()
        print(f'Total: {total}')

    # Reading the result didn't consume it.
    assert total == 42
    assert await handle.wait_for_result() == total


if __name__ == '__main__':
    trio.run(async_fn=main)
