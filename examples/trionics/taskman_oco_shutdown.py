'''
Keep serving requests after a sibling crashes, even on scope exit.

Run with ``python -m examples.trionics.taskman_oco_shutdown``.

'''
import trio

from tractor.trionics import (
    TaskHandle,
    TaskMngr,
    one_cancels_one,
    open_taskman,
)


async def main() -> None:
    '''
    Let the server decide when to shut down the task manager.

    - ``one_cancels_one`` catches the reporter's error. Leaving the
      ``async with`` block still waits for the server to finish.

    - Only the ``stop`` command cancels the nursery. After cleanup,
      ask the reporter's handle to raise its original error.

    '''
    fault: ConnectionError = ConnectionError('reporter offline')
    replies: list[str] = []
    # Buffer both commands so the caller can queue them without
    # yielding to the server until `open_taskman()` starts exiting.
    send: trio.MemorySendChannel[str]
    receive: trio.MemoryReceiveChannel[str]
    send, receive = trio.open_memory_channel[str](max_buffer_size=2)

    async def serve() -> None:
        '''
        Keep listening until cancellation interrupts the next read.

        '''
        print('server: listening')
        try:
            with receive:
                command: str
                async for command in receive:
                    if command == 'ping':
                        replies.append('pong')
                        print('server: pong')

                    elif command == 'stop':
                        print('server: cancelling the nursery')
                        # We could instead `return len(replies)`
                        # to give the caller a count and leave any
                        # other siblings running. Here we want to
                        # shut down the whole nursery, server too.
                        tm.cancel_scope.cancel()

        finally:
            # On `stop`, the next receive raises `trio.Cancelled`.
            # Run cleanup and let it unwind to the nursery's scope.
            print('server: stopped')

    async def report() -> None:
        '''
        Fail independently of the server's request loop.

        '''
        raise fault

    # Keep the channel open: closing it would also end the loop.
    with send:
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            server: TaskHandle[None] = await tm.start_soon(
                async_fn=serve,
            )
            reporter: TaskHandle[None] = await tm.start_soon(
                async_fn=report,
            )
            await reporter.join()
            assert reporter.maybe_error is fault
            assert not tm.cancel_scope.cancel_called
            assert not server.has_outcome
            print('caller: reporter failed, leaving the manager')
            send.send_nowait(value='ping')
            send.send_nowait(value='stop')
            assert not replies

    assert replies == ['pong']
    assert tm.cancel_scope.cancel_called
    assert isinstance(server.maybe_error, trio.Cancelled)
    print('caller: task manager exited normally')
    try:
        await reporter.wait_for_result()
    except ConnectionError as err:
        assert err is fault
        print(f'caller: wait_for_result() raised {err!r}')

    else:
        raise AssertionError('Lost the reporter failure')


if __name__ == '__main__':
    trio.run(async_fn=main)
