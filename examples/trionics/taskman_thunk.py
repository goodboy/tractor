'''
Run the same call twice, then change one positional argument.

Run with ``python -m examples.trionics.taskman_thunk``.

'''
from collections.abc import Awaitable

import trio

from tractor.trionics import (
    TaskHandle,
    TaskMngr,
    Thunk,
    open_taskman,
)


async def greet(greeting: str, /, *, name: str) -> str:
    '''
    Print once per invocation, not once per result reader.

    '''
    message: str = f'{greeting}, {name}!'
    print(message)
    return message


async def main() -> None:
    '''
    Keep the call, not a coroutine or the task that ran it.

    '''
    hello: Thunk[Awaitable[str]] = Thunk(greet, 'Hello', name='Ada')

    tm: TaskMngr
    async with open_taskman() as tm:
        first: TaskHandle[str] = await tm.start_soon(async_fn=hello)
        assert await first.wait_for_result() == 'Hello, Ada!'
        # Reading again doesn't print anything.
        assert await first.wait_for_result() == 'Hello, Ada!'

        # Launching the same thunk again does.
        again: TaskHandle[str] = await tm.start_soon(async_fn=hello)
        assert again.lowlevel_task is not first.lowlevel_task
        assert await again.wait_for_result() == 'Hello, Ada!'

        # Change a positional-only input by name on a new thunk.
        goodbye: Thunk[Awaitable[str]] = hello.rebind(
            greeting='Goodbye',
        )
        last: TaskHandle[str] = await tm.start_soon(async_fn=goodbye)
        assert await last.wait_for_result() == 'Goodbye, Ada!'
        assert hello.args == ('Hello',)


if __name__ == '__main__':
    trio.run(async_fn=main)
