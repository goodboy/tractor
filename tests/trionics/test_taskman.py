'''
Local Trio startup, per-child task handlers and repeatable outcomes.

'''
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
)
from contextlib import asynccontextmanager as acm
from functools import partial
import sys
from types import TracebackType
from typing import (
    Literal,
    cast,
)

from outcome import (
    Error,
    Value,
)
import pytest
import trio
from trio import (
    CancelScope,
    Event,
    Nursery,
    TaskStatus,
)
from trio.lowlevel import (
    Task,
    current_task,
)
from trio.testing import wait_all_tasks_blocked
from typing_extensions import Sentinel

from tractor.trionics import (
    TaskCancelled,
    TaskHandle,
    TaskHandleFactory,
    TaskHandler,
    TaskMngr,
    Unresolved,
    one_cancels_all,
    one_cancels_one,
    open_taskman,
)


type Handle = TaskHandle[object]
type ObservationError = TaskCancelled|ValueError
type StartValue = str|None|Sentinel

# Only a deadlock backstop. Events, not deadlines, order the tasks.
_DEADLOCK_TIMEOUT_SECS: float = 5


def _run(
    main: Callable[[], Awaitable[None]],
) -> None:
    '''
    Run one Trio scenario with a backstop for stranded waiters.

    '''
    async def bounded() -> None:
        '''
        Bound the entire scenario, including nursery teardown.

        '''
        with trio.fail_after(seconds=_DEADLOCK_TIMEOUT_SECS):
            await main()

    trio.run(async_fn=bounded)


async def _gated(
    release: Event,
    value: object,
    *,
    task_status: TaskStatus[None],
) -> object:
    '''
    Report readiness but withhold the return value until released.

    '''
    task_status.started()
    await release.wait()
    return value


async def _park_until_cancelled(
    *,
    task_status: TaskStatus[None],
) -> None:
    '''
    Report readiness and wait for cancellation by the parent scope.

    '''
    task_status.started()
    await trio.sleep_forever()


@pytest.mark.parametrize(
    argnames='value',
    argvalues=[
        pytest.param(None, id='returned-none'),
        pytest.param(0, id='returned-zero'),
        pytest.param(ValueError('a value'), id='returned-exception'),
    ],
)
def test_independent_waiters(
    value: object,
) -> None:
    '''
    Completing task A must not wake readers of task B.

    - A shared ``TaskHandle._exited`` woke B's first reader into a
      ``ValueError`` and let later readers see a premature ``None``.
      Park one reader before releasing A and another after joining
      it. ``wait_all_tasks_blocked()`` drains runnable tasks at both
      boundaries while B's ``release`` event stays unset.

    - After A finishes, ``TaskMngr.handles`` must still include A
      and B in that order. Both readers must wait for B.

    - A later read must also work: ``None`` and zero are valid
      results, and returning an exception is not the same as raising
      it. Consuming the original box must not invalidate the handle.

    '''
    async def main() -> None:
        '''
        Join A between two attempts to read B's pending result.

        '''
        first: Event = Event()
        release: Event = Event()
        results: list[object] = []
        tm: TaskMngr
        readers: Nursery
        async with (
            open_taskman() as tm,
            trio.open_nursery() as readers,
        ):
            a: Handle
            a, _ = await tm.start(
                async_fn=_gated,
                release=first,
                value='A',
            )
            # Exercise positional forwarding through `start()` too.
            b: Handle
            ready: None
            b, ready = await tm.start(
                _gated,
                release,
                value,
            )
            assert ready is None
            assert b.start_value is ready

            async def read_b() -> None:
                '''
                Record only completed reads of B.

                '''
                results.append(await b.wait_for_result())

            readers.start_soon(async_fn=read_b)
            await wait_all_tasks_blocked()
            first.set()
            assert await a.wait_for_result() == 'A'

            readers.start_soon(async_fn=read_b)
            await wait_all_tasks_blocked()
            assert not results
            assert tm.handles == (a, b)
            assert not b.has_outcome
            assert b.maybe_outcome is Unresolved
            assert b.maybe_result is Unresolved
            assert b.maybe_error is Unresolved
            release.set()

        assert results == [value, value]
        assert b.has_outcome
        assert b.maybe_result is value
        assert b.maybe_error is Unresolved
        box: Value[object]|Error = await b.wait_for_outcome()
        assert isinstance(box, Value)
        assert box is b.maybe_outcome
        assert box.unwrap() is value
        assert b.maybe_result is value
        assert await b.wait_for_result() is value
        await b.cancel()
        assert not b.cancel_called

    _run(main)


@pytest.mark.parametrize(
    argnames='cancel',
    argvalues=[
        pytest.param(True, id='individual-cancellation'),
        pytest.param(False, id='isolated-child-failure'),
    ],
)
def test_failed_child_notifies_every_reader(
    cancel: bool,
) -> None:
    '''
    Failure and cancellation must both wake waiters after cleanup.

    - Unwrapping ``outcome.Error`` before setting
      ``TaskHandle._exited`` stranded observers when the child's
      own scope caught cancellation. Park two readers, then cancel
      only that handle or set ``crash`` to let the child raise.
      A sibling must still run to normal completion.

    - Check ``cleaned`` in each reader. Replay the original error
      without accumulating earlier reader frames, even after direct
      consumption of the box. Only cancellation gets fresh wrappers
      so Trio cannot cancel the readers' own nursery by mistake.

    '''
    async def main() -> None:
        '''
        Compare simultaneous reads with one after nursery exit.

        '''
        crash: Event = Event()
        cleaned: Event = Event()
        release: Event = Event()
        fault: ValueError = ValueError('child failed')
        errors: list[ObservationError] = []
        depths: list[int] = []
        expected: type[ObservationError] = ValueError
        if cancel:
            expected = TaskCancelled

        async def child(
            *,
            task_status: TaskStatus[None],
        ) -> None:
            '''
            Mark cleanup on both cancellation and explicit failure.

            '''
            try:
                task_status.started()
                await crash.wait()
                raise fault

            finally:
                cleaned.set()

        tm: TaskMngr
        readers: Nursery
        async with (
            open_taskman(task_handler=one_cancels_one) as tm,
            trio.open_nursery() as readers,
        ):
            sibling: Handle
            sibling, _ = await tm.start(
                async_fn=partial(
                    _gated,
                    release=release,
                    value='alive',
                ),
            )
            handle: TaskHandle[None]
            handle, _ = await tm.start(async_fn=child)

            async def observe() -> None:
                '''
                Compare exception identity and traceback depth.

                '''
                caught: pytest.ExceptionInfo[ObservationError]
                with pytest.raises(
                    expected_exception=expected,
                ) as caught:
                    await handle.wait_for_result()

                assert cleaned.is_set()
                errors.append(caught.value)
                tb: TracebackType|None = caught.value.__traceback__
                depth: int = 0
                while tb is not None:
                    depth += 1
                    tb = tb.tb_next

                depths.append(depth)

            readers.start_soon(async_fn=observe)
            readers.start_soon(async_fn=observe)
            await wait_all_tasks_blocked()
            if cancel:
                handle.cancel_nowait()
                assert handle.cancel_called
                assert not handle.cancelled_caught

            else:
                crash.set()

            await handle.join()
            release.set()
            assert await sibling.wait_for_result() == 'alive'

        assert len(errors) == 2
        assert handle.maybe_result is Unresolved
        box: Value[None]|Error = await handle.wait_for_outcome()
        assert isinstance(box, Error)
        assert box.error is handle.maybe_error
        assert handle.cancelled_caught is cancel
        assert not sibling.cancel_called
        if cancel:
            assert isinstance(box.error, trio.Cancelled)
            await observe()
            assert len(set(errors)) == 3
            err: ObservationError
            for err in errors:
                assert err.__cause__ is box.error

        else:
            with pytest.raises(expected_exception=ValueError):
                box.unwrap()

            await observe()
            assert errors == [fault, fault, fault]
            assert len(set(depths)) == 1
            assert handle.maybe_error is fault

    _run(main)


def test_start_transfers_ownership_at_readiness() -> None:
    '''
    Only ``task_status.started()`` transfers ownership of the child.

    - Hold the child on ``ready`` until the starter has blocked.
      Publishing the handle as readiness would set ``returned`` too
      early. Report the actual task and check its nursery changes
      during ``started()``, before the next checkpoint.

    - Cancel the starter's wait on the handle. If the starter still
      owned the child, both tasks would be cancelled. Setting
      ``release`` afterwards must let the child return normally.

    '''
    async def main() -> None:
        '''
        Put only the start call and waiter in the local cancel scope.

        '''
        entered: Event = Event()
        ready: Event = Event()
        returned: Event = Event()
        release: Event = Event()

        async def child(
            *,
            task_status: TaskStatus[Task],
        ) -> str:
            '''
            Compare the child task's owner across the handoff.

            '''
            task: Task = current_task()
            startup_tn: Nursery|None = task.parent_nursery
            entered.set()
            await ready.wait()
            task_status.started(value=task)
            assert task.parent_nursery is not startup_tn
            await release.wait()
            return 'finished'

        async def allow_start() -> None:
            '''
            Rule out early return before permitting readiness.

            '''
            await entered.wait()
            await wait_all_tasks_blocked()
            assert not returned.is_set()
            ready.set()

        tm: TaskMngr
        controls: Nursery
        async with (
            open_taskman() as tm,
            trio.open_nursery() as controls,
        ):
            controls.start_soon(async_fn=allow_start)
            starter: CancelScope
            with CancelScope() as starter:
                handle: TaskHandle[str]
                task: Task
                handle, task = await tm.start(
                    async_fn=child,
                    name='worker',
                )
                returned.set()
                assert ready.is_set()
                assert task is handle.start_value
                assert task is handle.lowlevel_task
                assert task.name == 'worker'
                starter.cancel()
                await handle.join()

            assert starter.cancelled_caught
            release.set()
            assert await handle.wait_for_result() == 'finished'

    _run(main)


@pytest.mark.parametrize(
    argnames='absorb',
    argvalues=[
        pytest.param(False, id='child-propagates-cancellation'),
        pytest.param(True, id='child-absorbs-cancellation'),
    ],
)
def test_cancel_before_started(
    absorb: bool,
) -> None:
    '''
    Cancelling ``start()`` before readiness must reap the child.

    - The child sets ``entered`` and blocks without calling
      ``started()``. Cancel only the starter. A child that absorbs
      cancellation can trick Trio into reporting missing readiness.

    - Whether the child returns or re-raises, the starter must get
      cancellation, not a handle or ``RuntimeError``. Check cleanup
      and the retained handle while the destination nursery is still
      open and uncancelled.

    '''
    async def main() -> None:
        '''
        Cancel startup from outside the starter's own scope.

        '''
        entered: Event = Event()
        cleaned: Event = Event()
        starter: CancelScope = CancelScope()

        async def child(
            *,
            task_status: TaskStatus[None],
        ) -> None:
            '''
            Model both graceful and propagating pre-start teardown.

            '''
            entered.set()
            try:
                await trio.sleep_forever()
            except trio.Cancelled:
                if not absorb:
                    raise

            finally:
                cleaned.set()

        async def cancel_start() -> None:
            '''
            Wait until the child has entered its cancellable wait.

            '''
            await entered.wait()
            starter.cancel()

        tm: TaskMngr
        controls: Nursery
        async with (
            open_taskman(task_handler=one_cancels_one) as tm,
            trio.open_nursery() as controls,
        ):
            controls.start_soon(async_fn=cancel_start)
            with starter:
                await tm.start(async_fn=child)
                pytest.fail(
                    reason='start returned without readiness',
                )

            assert starter.cancelled_caught
            assert cleaned.is_set()
            assert not tm.cancel_scope.cancel_called
            handle: Handle
            handle, = tm.handles
            await handle.join()
            assert handle.start_value is Unresolved
            assert not handle.has_started
            assert not handle.cancel_called
            if absorb:
                assert handle.maybe_result is None

            else:
                assert isinstance(handle.maybe_error, trio.Cancelled)

    _run(main)


def test_startup_failures_reach_starter() -> None:
    '''
    An isolating handler must not hide a failed startup.

    - Raise before ``started()``. ``one_cancels_one`` catches the
      error at ``yield``. Unless ``TaskMngr`` re-raises it, Trio
      sees a normal return without readiness and reports a protocol
      error instead. Check the original exception by identity at
      the call to ``start()``.

    - Return normally without calling ``started()`` in the same
      nursery. Only this case should raise Trio's protocol error.
      Both function outcomes must survive the failed handshakes.

    '''
    fault: LookupError = LookupError('not ready')

    async def fail(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Fail during initialization.

        '''
        raise fault

    async def forget(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Exit without signalling readiness or raising an error.

        '''
        return

    async def main() -> None:
        '''
        Catch both failures at the starter, not at nursery exit.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            caught: pytest.ExceptionInfo[LookupError]
            with pytest.raises(
                expected_exception=LookupError,
            ) as caught:
                await tm.start(async_fn=fail)

            assert caught.value is fault
            with pytest.raises(
                expected_exception=RuntimeError,
                match='without calling',
            ):
                await tm.start(async_fn=forget)

        failed: Handle
        returned: Handle
        failed, returned = tm.handles
        assert not failed.has_started
        assert not returned.has_started
        assert failed.maybe_error is fault
        assert returned.maybe_result is None
        assert returned.start_value is Unresolved

    _run(main)


@pytest.mark.parametrize(
    argnames='first',
    argvalues=[
        pytest.param('first', id='ordinary-start-value'),
        pytest.param(None, id='explicit-none-as-start-value'),
        pytest.param(Unresolved, id='sentinel-as-start-value'),
    ],
)
def test_second_started_is_a_child_failure(
    first: StartValue,
) -> None:
    '''
    Trio rejects duplicate readiness after ownership has transferred.

    - Call ``started()`` twice without a checkpoint so the starter
      cannot run between the calls. A proxy could overwrite the
      first value or report the second call's error to ``start()``.

    - An iterable handle erased both element types. Require a real
      tuple with the original handle and first value, even for
      ``None`` or ``Unresolved``. ``TaskHandle.wait_for_result()``
      must raise Trio's duplicate call error. ``has_started`` must
      report the transfer even when the payload looks unresolved.

    '''
    async def child(
        *,
        task_status: TaskStatus[StartValue],
    ) -> None:
        '''
        Violate the protocol immediately after the handoff.

        '''
        task_status.started(value=first)
        task_status.started(value='second')

    async def main() -> None:
        '''
        Observe readiness and failure through separate calls.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            pair: tuple[
                TaskHandle[None],
                StartValue,
            ] = await tm.start(async_fn=child)
            assert isinstance(pair, tuple)
            handle: TaskHandle[None]
            start_value: StartValue
            handle, start_value = pair
            assert handle is tm.handles[0]
            assert not isinstance(handle, Iterable)
            assert start_value is first
            assert handle.has_started
            assert handle.start_value is first
            caught: pytest.ExceptionInfo[RuntimeError]
            with pytest.raises(
                expected_exception=RuntimeError,
                match='twice',
            ) as caught:
                await handle.wait_for_result()

            assert caught.value is handle.maybe_error

    _run(main)


@pytest.mark.parametrize(
    argnames='custom_default',
    argvalues=[
        pytest.param(False, id='one-cancels-all-fallback'),
        pytest.param(True, id='custom-handler-fallback'),
    ],
)
@pytest.mark.parametrize(
    argnames='soon',
    argvalues=[
        pytest.param(False, id='start'),
        pytest.param(True, id='async-start-soon'),
    ],
)
def test_per_call_override_and_fallback(
    custom_default: bool,
    soon: bool,
) -> None:
    '''
    A per-call handler must not replace the manager's factory.

    - The prototype ignored the override and dropped ``name``.
      Mark only the task wrapped by ``tagged()``. It accepts just
      ``handle=``: passing the manager too would fail on entry.
      Both launches must still run the factory in the child, not
      its starter. Check the names and both handle identities.

    - ``child()`` returns without a checkpoint. The handler must see
      ``handle.has_started`` before the caller can record the
      readiness value. Only ``start()`` should return a pair.

    '''
    names: list[str] = []

    class Tagged(TaskHandle[object]):
        '''
        Record which task ran the custom handler.

        '''
        tagged: bool = False

    created: list[Tagged] = []
    seen: list[Tagged] = []

    def make_handle(*, lowlevel_task: Task) -> Tagged:
        '''
        Capture the factory's return value before handler entry.

        '''
        assert lowlevel_task is current_task()
        handle: Tagged = Tagged(lowlevel_task=lowlevel_task)
        created.append(handle)
        return handle

    @acm
    async def tagged(*, handle: Handle) -> AsyncGenerator[None]:
        '''
        Inspect one manager-owned instance across the handoff.

        '''
        assert isinstance(handle, Tagged)
        seen.append(handle)
        assert handle is created[-1]
        assert handle.lowlevel_task is current_task()
        started_on_entry: bool = handle.has_started
        assert not started_on_entry
        handle.tagged = True
        yield
        assert handle.has_started
        assert handle.start_value is Unresolved
        assert handle.maybe_result == 'done'

    async def child(
        *,
        task_status: TaskStatus[str] = trio.TASK_STATUS_IGNORED,
    ) -> str:
        '''
        Give readiness and completion distinguishable values.

        '''
        names.append(current_task().name)
        task_status.started(value='ready')
        return 'done'

    async def main() -> None:
        '''
        Exercise the same two launches through each nursery method.

        '''
        task_handler: TaskHandler = one_cancels_all
        override: TaskHandler = tagged
        if custom_default:
            task_handler = tagged
            override = one_cancels_one

        tm: TaskMngr
        async with open_taskman(
            task_handler=task_handler,
            task_handle_factory=make_handle,
        ) as tm:
            handle: TaskHandle[str]
            fallback: TaskHandle[str]
            if soon:
                handle = await tm.start_soon(
                    async_fn=child,
                    name='managed',
                    task_handler=override,
                )
                fallback = await tm.start_soon(
                    async_fn=child,
                    name='next',
                )
                assert isinstance(handle, TaskHandle)
                assert not isinstance(handle, Iterable)
                assert handle.start_value is Unresolved
                assert fallback.start_value is Unresolved

            else:
                ready: str
                handle, ready = await tm.start(
                    async_fn=child,
                    name='managed',
                    task_handler=override,
                )
                fallback_ready: str
                fallback, fallback_ready = await tm.start(
                    async_fn=child,
                    name='next',
                )
                assert ready == fallback_ready == 'ready'
                assert handle.start_value is ready
                assert fallback.start_value is fallback_ready

            assert tm.task_handler is task_handler
            assert len(seen) == 1
            first: Tagged
            second: Tagged
            first, second = created
            assert first is handle
            assert second is fallback
            assert first.tagged is not custom_default
            assert second.tagged is custom_default
            assert tm.handles == (handle, fallback)
            assert await handle.wait_for_result() == 'done'
            assert await fallback.wait_for_result() == 'done'

        assert names == ['managed', 'next']

    _run(main)


@pytest.mark.parametrize(
    argnames='soon',
    argvalues=[
        pytest.param(False, id='start'),
        pytest.param(True, id='start-soon'),
    ],
)
def test_child_keywords(soon: bool) -> None:
    '''
    Forward child keywords without stealing task configuration.

    - The child accepts a keyword-only ``self`` and has defaults
      for both launcher options. Omitting those options must leave
      its defaults intact. Let Trio name the underlying function.

    - Bind the colliding names explicitly with ``partial()``.
      They still appear in its signature, but now the caller can
      select the task name and handler independently of the child.
      Pass ``supervisor=`` directly: it's now child data, not a
      second way to specify the handler.

    - Verify both the readiness value and the result. Inject Trio's
      status only for ``start()``, never for ``start_soon()``.

    '''
    async def worker(
        *,
        self: str,
        supervisor: str,
        name: str = 'default',
        task_handler: str = 'local',
        task_status: TaskStatus[str] = trio.TASK_STATUS_IGNORED,
    ) -> str:
        '''
        Keep user data distinct from the Trio task's own name.

        '''
        assert (task_status is trio.TASK_STATUS_IGNORED) is soon
        task_status.started(value=self)
        return f'{self}:{name}:{task_handler}:{supervisor}'

    async def main() -> None:
        '''
        Compare omitted options with explicit launcher overrides.

        '''
        tm: TaskMngr
        async with open_taskman() as tm:
            first: TaskHandle[str]
            second: TaskHandle[str]
            if soon:
                first = await tm.start_soon(
                    async_fn=worker,
                    self='first',
                    supervisor='alice',
                )
                second = await tm.start_soon(
                    async_fn=partial(
                        worker,
                        name='child',
                        task_handler='remote',
                    ),
                    self='second',
                    supervisor='bob',
                    name='task',
                    task_handler=one_cancels_one,
                )
                assert second.start_value is Unresolved

            else:
                ready: str
                first, ready = await tm.start(
                    async_fn=worker,
                    self='first',
                    supervisor='alice',
                )
                assert ready == 'first'
                second, ready = await tm.start(
                    async_fn=partial(
                        worker,
                        name='child',
                        task_handler='remote',
                    ),
                    self='second',
                    supervisor='bob',
                    name='task',
                    task_handler=one_cancels_one,
                )
                assert ready == 'second'
                assert second.start_value is ready

            assert first.lowlevel_task.name.endswith('worker')
            assert second.lowlevel_task.name == 'task'
            assert await first.wait_for_result() == (
                'first:default:local:alice'
            )
            assert await second.wait_for_result() == (
                'second:child:remote:bob'
            )

    _run(main)


@pytest.mark.parametrize(
    argnames='method',
    argvalues=['start', 'start_soon'],
)
def test_bad_launch_arguments(
    method: Literal['start', 'start_soon'],
) -> None:
    '''
    A malformed call belongs to the launcher, even under OCO.

    - Signalling readiness before binding ``start_soon()``'s
      arguments hid a typo on a failed handle. Require both methods
      to reject the same mistakes before registering any child.

    - An optional child parameter can silently lose its value to a
      launcher option. Reject even an explicit ``None`` and explain
      how to disambiguate the call with ``partial()``. Binding an
      unrelated keyword doesn't resolve the collision.

    - ``worker()`` doesn't take ``supervisor=``. Treat it like
      any other unexpected child keyword, not a handler alias.

    - Even an opaque callable must fail before handoff. A
      ``TypeError`` raised by ``worker()`` after readiness is a real
      task failure. It must still be isolated on its handle.

    '''
    fault: TypeError = TypeError('inside worker')

    async def worker(
        *,
        port: int,
        name: str = 'child',
        task_handler: str = 'child policy',
        task_status: TaskStatus[None] = trio.TASK_STATUS_IGNORED,
    ) -> None:
        '''
        Raise only once the caller has handed off ownership.

        '''
        task_status.started()
        raise fault

    async def wrapper(
        *,
        async_fn: Callable[..., Awaitable[None]],
        task_status: TaskStatus[None] = trio.TASK_STATUS_IGNORED,
    ) -> None:
        '''
        Require a separate callable as child data.

        '''
        task_status.started()
        await async_fn()

    async def main() -> None:
        '''
        Reject mismatches and then prove the same manager works.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            launch: Callable[..., Awaitable[object]] = getattr(
                tm,
                method,
            )
            with pytest.raises(
                expected_exception=TypeError,
                match=rf'{method}.*worker.*prt',
            ):
                await launch(async_fn=worker, prt=1)

            with pytest.raises(
                expected_exception=TypeError,
                match=rf'{method}.*worker.*port',
            ):
                await launch(async_fn=worker)

            with pytest.raises(
                expected_exception=TypeError,
                match=r'worker.*name=.*partial',
            ):
                await launch(async_fn=worker, port=1, name='task')

            with pytest.raises(
                expected_exception=TypeError,
                match=r'worker.*task_handler=.*partial',
            ):
                await launch(
                    async_fn=partial(worker, port=1),
                    task_handler=None,
                )

            with pytest.raises(
                expected_exception=TypeError,
                match=rf'{method}.*worker.*supervisor',
            ):
                await launch(
                    async_fn=worker,
                    port=1,
                    supervisor=one_cancels_one,
                )

            with pytest.raises(
                expected_exception=TypeError,
                match=r'wrapper.*async_fn=.*partial',
            ):
                await launch(async_fn=wrapper)

            # Simulate a callable with no usable Python signature.
            setattr(wrapper, '__signature__', object())
            with pytest.raises(
                expected_exception=TypeError,
                match=r'wrapper.*cannot inspect.*wrap',
            ):
                await launch(async_fn=wrapper)

            before: tuple[Handle, ...] = tm.handles
            assert not before
            await launch(async_fn=worker, port=1)
            handle: Handle
            handle, = tm.handles
            await handle.join()
            assert handle.maybe_error is fault
            assert not tm.cancel_scope.cancel_called

    _run(main)


@pytest.mark.parametrize(
    argnames='method',
    argvalues=['start', 'start_soon'],
)
def test_partial_positional_binding(
    method: Literal['start', 'start_soon'],
) -> None:
    '''
    A partial's positional bindings must survive signature checks.

    - ``inspect.signature(partial(worker, ...))`` hides ``port``.
      Its remaining ``**kwargs`` then appears to accept a duplicate
      child keyword. OCO can isolate the resulting ``TypeError``
      after ``start_soon()`` hands off the child.

    - Bind both ``name`` and ``port`` positionally. A launcher name
      is now unambiguous but passing ``port`` again must fail.
      Check that no handle is registered for the invalid call.

    '''
    async def worker(
        name: str,
        port: int,
        *,
        task_status: TaskStatus[None] = trio.TASK_STATUS_IGNORED,
        **kwargs: object,
    ) -> tuple[str, int]:
        '''
        Accept extra keywords without losing the bound child name.

        '''
        task_status.started()
        return name, port

    async def main() -> None:
        '''
        Compare a duplicate child binding with a task name.

        '''
        name: str = 'child'
        port: int = 1
        bound: partial = partial(worker, name, port)
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            launch: Callable[..., Awaitable[object]] = getattr(
                tm,
                method,
            )
            with pytest.raises(
                expected_exception=TypeError,
                match=rf'{method}.*worker.*multiple.*port',
            ):
                await launch(async_fn=bound, port=2)

            before: tuple[Handle, ...] = tm.handles
            assert not before
            await launch(async_fn=bound, name='task')
            await launch(worker, name, port=port, name='another')
            first: Handle
            second: Handle
            first, second = tm.handles
            assert first.lowlevel_task.name == 'task'
            assert second.lowlevel_task.name == 'another'
            assert await first.wait_for_result() == (name, port)
            assert await second.wait_for_result() == (name, port)

    _run(main)


def test_reserved_task_status() -> None:
    '''
    Only ``start()`` owns the child's ``task_status`` keyword.

    - An injected status can silently override a partial's keyword.
      Reject both pre-bound and direct attempts before startup.

    - For ``start_soon()``, the adapter owns the handshake. Its
      status must not replace a user keyword, even for a child
      declaring only ``**kwargs``. Keep launcher options out too.

    '''
    async def collect(**kwargs: str) -> dict[str, str]:
        '''
        Return exactly the child keywords the launcher supplied.

        '''
        return kwargs

    async def main() -> None:
        '''
        Contrast both launchers using the same reserved spelling.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            with pytest.raises(
                expected_exception=TypeError,
                match=r'start.*task_status',
            ):
                await tm.start(
                    async_fn=_park_until_cancelled,
                    task_status=trio.TASK_STATUS_IGNORED,
                )

            with pytest.raises(
                expected_exception=TypeError,
                match=r'start.*task_status',
            ):
                await tm.start(
                    async_fn=partial(
                        _park_until_cancelled,
                        task_status=trio.TASK_STATUS_IGNORED,
                    ),
                )

            assert not tm.handles
            handle: TaskHandle[dict[str, str]] = await tm.start_soon(
                async_fn=collect,
                name='task',
                task_handler=one_cancels_all,
                supervisor='child data',
                task_status='user data',
                self='also user data',
            )
            assert await handle.wait_for_result() == {
                'supervisor': 'child data',
                'task_status': 'user data',
                'self': 'also user data',
            }

    _run(main)


@pytest.mark.parametrize(
    argnames='mode',
    argvalues=['disabled', 'sync', 'async'],
)
def test_crash_repl(
    mode: Literal['disabled', 'sync', 'async'],
) -> None:
    '''
    Run the selected REPL in the failing child only in debug mode.

    - A fixed ``pdbp.xpm()`` call can't run an async debugger.
      Bind ``hide_tb`` on a stand-in for ``tractor.pause`` and
      check ``sys.exception()`` after a checkpoint. This catches
      both an unawaited hook and loss of the exception context.

    - Check the calls immediately after ``TaskHandle.join()``. The
      hook must have finished exactly once, or not run at all with
      debugging off. Either way the handle retains the child error.

    '''
    fault: ValueError = ValueError('child crashed')
    calls: list[tuple[Task, BaseException|None]] = []

    def record() -> None:
        '''
        Observe the debugger's task and active exception.

        '''
        calls.append((current_task(), sys.exception()))

    async def pause(*, hide_tb: bool) -> None:
        '''
        Model an async pause with a caller-bound option.

        '''
        assert not hide_tb
        await trio.lowlevel.checkpoint()
        record()

    async def fail() -> None:
        '''
        Crash just after ``start_soon()`` signals readiness.

        '''
        raise fault

    async def main() -> None:
        '''
        Observe hook completion without opening a real debugger.

        '''
        repl_fn: Callable[[], Awaitable[None]|None] = record
        if mode == 'async':
            repl_fn = partial(pause, hide_tb=False)

        tm: TaskMngr
        async with open_taskman(
            task_handler=partial(
                one_cancels_one,
                debug_mode=mode != 'disabled',
                repl_fn=repl_fn,
            ),
        ) as tm:
            handle: TaskHandle[None] = await tm.start_soon(
                async_fn=fail,
            )
            await handle.join()
            assert handle.maybe_error is fault
            if mode == 'disabled':
                assert not calls

            else:
                assert calls == [(handle.lowlevel_task, fault)]

    _run(main)


@pytest.mark.parametrize(
    argnames='cancel',
    argvalues=[
        pytest.param(False, id='server-returns'),
        pytest.param(True, id='server-cancels-nursery'),
    ],
)
def test_oco_waits_for_sibling_on_exit(cancel: bool) -> None:
    '''
    Isolating a failure must not cancel or abandon a live sibling.

    - The shutdown example queues both commands before leaving the
      block. Withhold ``stop`` here to distinguish waiting for the
      server from exiting as soon as it answers ``ping``.

    - Set ``ping`` after joining the failed reporter. No checkpoint
      precedes scope exit, so ``pong`` proves the server ran during
      teardown. Drain runnable tasks before checking ``exited`` to
      rule out a caller that simply hasn't resumed yet.

    - Only then allow the server to return its count or cancel the
      nursery. Neither exit should re-raise the reporter's error;
      require that exact exception from ``wait_for_result()``.

    '''
    async def main() -> None:
        '''
        Keep the controller outside the manager's cancel scope.

        '''
        fault: ConnectionError = ConnectionError('reporter offline')
        ping: Event = Event()
        pong: Event = Event()
        stop: Event = Event()
        exited: Event = Event()

        async def serve() -> int:
            '''
            Answer one request and wait for permission to stop.

            '''
            await ping.wait()
            pong.set()
            await stop.wait()
            if cancel:
                tm.cancel_scope.cancel()
                await trio.lowlevel.checkpoint()

            return 1

        async def report() -> None:
            '''
            Fail before the server receives its request.

            '''
            raise fault

        async def allow_stop() -> None:
            '''
            Require a reply and a blocked caller before shutdown.

            '''
            await wait_all_tasks_blocked()
            assert pong.is_set()
            assert not exited.is_set()
            assert not server.has_outcome
            assert not tm.cancel_scope.cancel_called
            stop.set()

        controls: Nursery
        async with trio.open_nursery() as controls:
            tm: TaskMngr
            async with open_taskman(
                task_handler=one_cancels_one,
            ) as tm:
                server: TaskHandle[int] = await tm.start_soon(
                    async_fn=serve,
                )
                reporter: TaskHandle[None] = await tm.start_soon(
                    async_fn=report,
                )
                await reporter.join()
                assert reporter.maybe_error is fault
                controls.start_soon(async_fn=allow_stop)
                ping.set()
                assert not pong.is_set()

            exited.set()

        assert tm.cancel_scope.cancel_called is cancel
        if cancel:
            assert isinstance(server.maybe_error, trio.Cancelled)
            assert not server.cancelled_caught

        else:
            assert await server.wait_for_result() == 1

        caught: pytest.ExceptionInfo[ConnectionError]
        with pytest.raises(
            expected_exception=ConnectionError,
        ) as caught:
            await reporter.wait_for_result()

        assert caught.value is fault

    _run(main)


def test_parent_shutdown_joins_cancelled_child() -> None:
    '''
    Ancestor cancellation must leave a readable, cancelled handle.

    - Cancel the parent after ``_park_until_cancelled`` reports
      readiness. Shielding the child would stall nursery exit.

    - Losing completion while propagating ``trio.Cancelled`` would
      strand a later waiter. Check the parent caught cancellation,
      not the child's private scope, then join outside both scopes.

    - A late ``cancel()`` used to silently claim any cancellation.
      Require both it and ``wait_for_result()`` to report the same
      out-of-band cause without changing the private scope's flags.

    '''
    async def main() -> None:
        '''
        Observe child cancellation from outside the cancelled scope.

        '''
        parent: CancelScope
        with CancelScope() as parent:
            tm: TaskMngr
            async with open_taskman(
                task_handler=one_cancels_one,
            ) as tm:
                handle: TaskHandle[None]
                handle, _ = await tm.start(
                    async_fn=_park_until_cancelled,
                )
                parent.cancel()
                await trio.sleep_forever()

        assert parent.cancelled_caught
        await handle.join()
        assert isinstance(handle.maybe_error, trio.Cancelled)
        cause: trio.Cancelled = handle.maybe_error
        late: pytest.ExceptionInfo[TaskCancelled]
        with pytest.raises(expected_exception=TaskCancelled) as late:
            await handle.cancel()

        assert late.value.__cause__ is cause
        assert not handle.cancel_called
        assert not handle.cancelled_caught
        read: pytest.ExceptionInfo[TaskCancelled]
        with pytest.raises(expected_exception=TaskCancelled) as read:
            await handle.wait_for_result()

        assert read.value.__cause__ is cause

    _run(main)


class _Fatal(BaseException):
    '''
    Model a fatal error without interrupting the pytest process.

    '''


@pytest.mark.parametrize(
    argnames='fault',
    argvalues=[
        pytest.param(ValueError('child'), id='default-propagates'),
        pytest.param(_Fatal(), id='hook-cannot-hide-fatal-error'),
    ],
)
@pytest.mark.parametrize(
    argnames='soon',
    argvalues=[
        pytest.param(False, id='fail-after-user-readiness'),
        pytest.param(True, id='fail-after-handler-setup'),
    ],
)
def test_failure_policy(
    fault: BaseException,
    soon: bool,
) -> None:
    '''
    The default propagates errors; no hook may hide fatal ones.

    - Start a sibling first and fail immediately after handoff,
      before the launcher can resume. Require both launch methods
      to return. Use the default for ordinary failure but try to
      consume the fatal one in the hook.

    - Either error must reach the nursery as its only failure and
      cancel the parked sibling. A catch-all wrapper would instead
      leave the parent and sibling asleep. Drop both handles and
      reuse a name to expose overwrites in ``TaskMngr.handles``.

    '''
    consumed: list[_Fatal] = []

    @acm
    async def consume(*, handle: Handle) -> AsyncGenerator[None]:
        '''
        Suppress the fatal error after checking its recorded outcome.

        '''
        try:
            yield
        except _Fatal as exc:
            assert handle.maybe_error is exc
            consumed.append(exc)

    async def fail(
        *,
        task_status: TaskStatus[None] = trio.TASK_STATUS_IGNORED,
    ) -> None:
        '''
        Fail in the destination nursery before another checkpoint.

        '''
        task_status.started()
        raise fault

    async def main() -> None:
        '''
        Inspect the nursery failure and both retained outcomes.

        '''
        returned: bool = False
        caught: pytest.ExceptionInfo[BaseExceptionGroup]
        with pytest.raises(
            expected_exception=BaseExceptionGroup,
        ) as caught:
            tm: TaskMngr
            async with open_taskman() as tm:
                await tm.start(
                    async_fn=_park_until_cancelled,
                    name='worker',
                )
                task_handler: TaskHandler|None = None
                if not isinstance(fault, Exception):
                    task_handler = consume

                if soon:
                    await tm.start_soon(
                        async_fn=fail,
                        name='worker',
                        task_handler=task_handler,
                    )

                else:
                    await tm.start(
                        async_fn=fail,
                        name='worker',
                        task_handler=task_handler,
                    )

                returned = True
                await trio.sleep_forever()

        assert returned
        if isinstance(fault, _Fatal):
            assert consumed == [fault]

        assert caught.value.exceptions == (fault,)
        sibling: Handle
        failed: Handle
        sibling, failed = tm.handles
        assert failed.maybe_error is fault
        await sibling.join()
        with pytest.raises(expected_exception=TaskCancelled):
            await sibling.wait_for_result()

    _run(main)


@pytest.mark.parametrize(
    argnames='phase',
    argvalues=['setup', 'teardown'],
)
@pytest.mark.parametrize(
    argnames='malformed',
    argvalues=[
        pytest.param(False, id='handler-raises'),
        pytest.param(True, id='wrong-yield-count'),
    ],
)
def test_handler_faults_escape(
    phase: Literal['setup', 'teardown'],
    malformed: bool,
) -> None:
    '''
    Handler faults must not be recorded as child failures.

    - Raise or yield the wrong number of times. A setup failure
      must reach ``start()``; a teardown failure after readiness
      must reach the nursery. Capturing either as a child outcome
      would send the error to the wrong observer.

    - Check the generator's ``finally`` marker in all four cases,
      including an extra yield that leaves the hook suspended.

    - Share the handle before setup fails. ``join()`` must return,
      but ``child()`` never ran. Check that the handle has no
      outcome and doesn't appear in ``TaskMngr.handles``.

    '''
    closed: list[bool] = []
    seen: list[Handle] = []
    fault: ArithmeticError = ArithmeticError('handler error')

    @acm
    async def broken(*, handle: Handle) -> AsyncGenerator[None]:
        '''
        Fail on the selected side of the generator's first yield.

        '''
        seen.append(handle)
        try:
            if phase == 'setup':
                if malformed:
                    return

                raise fault

            yield
            if malformed:
                yield

            raise fault

        finally:
            closed.append(True)

    async def child(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Hand off normally so only the hook can fail.

        '''
        task_status.started()

    def check_handler_error(exc: BaseException) -> None:
        '''
        Distinguish a protocol violation from the hook's own error.

        '''
        if malformed:
            assert isinstance(exc, RuntimeError)
            if phase == 'setup':
                assert 'yield' in str(exc)

            else:
                assert 'stop' in str(exc)

        else:
            assert exc is fault

    async def main() -> None:
        '''
        Catch setup faults locally and let teardown faults escape.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=broken) as tm:
            if phase == 'setup':
                caught: pytest.ExceptionInfo[Exception]
                with pytest.raises(
                    expected_exception=Exception,
                ) as caught:
                    await tm.start(async_fn=child)

                check_handler_error(exc=caught.value)
                handle: Handle
                handle, = seen
                assert not tm.handles
                await handle.join()
                assert not handle.has_started
                assert not handle.has_outcome
                with pytest.raises(
                    expected_exception=RuntimeError,
                    match='before calling `async_fn`',
                ):
                    await handle.wait_for_outcome()

            else:
                await tm.start(async_fn=child)

    if phase == 'setup':
        _run(main)

    else:
        caught: pytest.ExceptionInfo[ExceptionGroup]
        with pytest.raises(
            expected_exception=ExceptionGroup,
        ) as caught:
            _run(main)

        exc: Exception
        exc, = caught.value.exceptions
        check_handler_error(exc)

    assert closed == [True]


@pytest.mark.parametrize(
    argnames='wrap',
    argvalues=[
        pytest.param(False, id='distinct-teardown-fault'),
        pytest.param(True, id='handler-nursery-wraps-startup'),
    ],
)
def test_startup_failure_during_handler_exit(wrap: bool) -> None:
    '''
    A handler must not replace or duplicate a startup failure.

    - Raise in ``finally`` as the child error escapes through
      ``yield``. Without an outer guard this would replace the
      startup failure before Trio can deliver it. Require both
      original objects at the call to ``start()``.

    - Instead wrap ``yield`` in a nursery. Trio groups the same
      error, so comparing only the outer exception identities used
      to report it twice. Require just the original nursery group.

    '''
    startup: ValueError = ValueError('startup')
    teardown: TypeError = TypeError('teardown')

    @acm
    async def handler(*, handle: Handle) -> AsyncGenerator[None]:
        '''
        Wrap the startup error or replace it during teardown.

        '''
        if wrap:
            async with trio.open_nursery():
                yield

        else:
            try:
                yield
            finally:
                assert not handle.has_started
                assert handle.maybe_error is startup
                raise teardown

    async def fail(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Fail before the destination nursery owns this task.

        '''
        raise startup

    async def main() -> None:
        '''
        Verify neither exception is lost during handler teardown.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=handler) as tm:
            caught: pytest.ExceptionInfo[ExceptionGroup]
            with pytest.raises(
                expected_exception=ExceptionGroup,
            ) as caught:
                await tm.start(async_fn=fail)

            if wrap:
                assert caught.value.exceptions == (startup,)

            else:
                assert caught.value.exceptions == (startup, teardown)

            handle: Handle
            handle, = tm.handles
            await handle.join()
            assert handle.maybe_error is startup

    _run(main)


@pytest.mark.parametrize(
    argnames='invalid',
    argvalues=['wrong-type', 'wrong-task', 'resolved', 'async'],
)
def test_reject_invalid_handle(
    invalid: Literal[
        'wrong-type',
        'wrong-task',
        'resolved',
        'async',
    ],
) -> None:
    '''
    Reject an invalid factory result before the hook sees it.

    - A string would fail on attribute access. A handle for the
      starter or one with an existing outcome would give observers
      the wrong execution. Return each from the same factory.

    - An async factory would delay handle creation. Return a
      coroutine and require rejection without running its body.
      No invalid result may reach the hook or ``TaskMngr.handles``.

    '''
    async def main() -> None:
        '''
        Keep the starter's task for the wrong-task factory case.

        '''
        starter: Task = current_task()
        seen: list[Handle] = []

        async def deferred() -> Handle:
            '''
            The manager must not await a factory result.

            '''
            pytest.fail(reason='awaited an asynchronous factory')

        def factory(
            *,
            lowlevel_task: Task,
        ) -> Handle|str|Awaitable[Handle]:
            '''
            Violate exactly one requirement on the fresh handle.

            '''
            if invalid == 'async':
                return deferred()

            if invalid == 'wrong-type':
                return 'not a handle'

            if invalid == 'wrong-task':
                return TaskHandle(lowlevel_task=starter)

            return TaskHandle(
                lowlevel_task=lowlevel_task,
                _outcome=Value(value=None),
            )

        @acm
        async def unexpected(
            *,
            handle: Handle,
        ) -> AsyncGenerator[None]:
            '''
            A handler must never receive a rejected handle.

            '''
            seen.append(handle)
            yield

        tm: TaskMngr
        async with open_taskman(
            task_handler=unexpected,
            task_handle_factory=cast(TaskHandleFactory, factory),
        ) as tm:
            with pytest.raises(
                expected_exception=RuntimeError,
                match='factory.*TaskHandle',
            ):
                await tm.start_soon(
                    async_fn=trio.lowlevel.checkpoint,
                )

            assert not seen
            assert not tm.handles

    _run(main)


def test_reject_replacement_handle() -> None:
    '''
    A handler must not replace the manager's task handle.

    - Yield another valid handle for this task, as in the old
      protocol. Even a hook catching ``RuntimeError`` must not
      hide this mistake or let ``unexpected()`` run.

    - Check that the generator saw the validation error, ran its
      finalizer and left ``TaskMngr.handles`` empty.

    '''
    closed: list[bool] = []
    suppressed: list[RuntimeError] = []

    @acm
    async def invalid(*, handle: Handle) -> AsyncGenerator[Handle]:
        '''
        Try to replace a valid handle inside the hook.

        '''
        try:
            yield TaskHandle(lowlevel_task=handle.lowlevel_task)
        except RuntimeError as exc:
            suppressed.append(exc)
        finally:
            closed.append(True)

    async def unexpected() -> None:
        '''
        Fail if the hook was accepted.

        '''
        pytest.fail(reason='ran a child after replacing its handle')

    async def main() -> None:
        '''
        Bypass the type check to exercise runtime validation.

        '''
        tm: TaskMngr
        async with open_taskman() as tm:
            caught: pytest.ExceptionInfo[RuntimeError]
            with pytest.raises(
                expected_exception=RuntimeError,
                match='handler.*TaskHandle.*None',
            ) as caught:
                await tm.start_soon(
                    async_fn=unexpected,
                    task_handler=cast(TaskHandler, invalid),
                )

            assert suppressed == [caught.value]
            assert not tm.handles
            assert closed == [True]

    _run(main)


@pytest.mark.parametrize(
    argnames='fail',
    argvalues=[
        pytest.param(False, id='cancel-whole-subtree'),
        pytest.param(True, id='retain-nested-cleanup-error'),
    ],
)
def test_cancel_nested_nursery(
    fail: bool,
) -> None:
    '''
    Cancelling one subtree must not cancel the manager's siblings.

    - A nested nursery groups the child's cancellation with its
      descendant's. Bypassing the private scope with that group
      cancelled the outer nursery and interrupted ``cancel()``.
      Wait for the descendant before announcing readiness.

    - The default must absorb a group of cancellations. Under
      isolation, replace one cancellation with a cleanup failure
      and require that exact error alone. In both cases require
      the unrelated sibling to return after ``cancel()`` finishes.

    '''
    fault: LookupError = LookupError('descendant cleanup')

    async def descendant(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Optionally replace one cancellation with a real failure.

        '''
        task_status.started()
        try:
            await trio.sleep_forever()
        except trio.Cancelled:
            if fail:
                raise fault

            raise

    async def child(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Ensure two tasks receive the same private cancellation.

        '''
        tn: Nursery
        async with trio.open_nursery() as tn:
            await tn.start(async_fn=descendant)
            task_status.started()
            await trio.sleep_forever()

    async def main() -> None:
        '''
        Observe the subtree and prove its sibling is still live.

        '''
        release: Event = Event()
        task_handler: TaskHandler|None = None
        if fail:
            task_handler = one_cancels_one

        tm: TaskMngr
        async with open_taskman() as tm:
            sibling: Handle
            sibling, _ = await tm.start(
                async_fn=partial(
                    _gated,
                    release=release,
                    value='alive',
                ),
            )
            handle: TaskHandle[None]
            handle, _ = await tm.start(
                async_fn=child,
                task_handler=task_handler,
            )
            if fail:
                caught: pytest.ExceptionInfo[ExceptionGroup]
                with pytest.raises(
                    expected_exception=ExceptionGroup,
                ) as caught:
                    await handle.cancel()

                assert caught.value.exceptions == (fault,)
                assert handle.maybe_error is caught.value

            else:
                await handle.cancel()
                assert isinstance(
                    handle.maybe_error,
                    BaseExceptionGroup,
                )
                with pytest.raises(expected_exception=TaskCancelled):
                    await handle.wait_for_result()

            assert handle.cancelled_caught
            release.set()
            assert await sibling.wait_for_result() == 'alive'

        # An escaped `Cancelled` can skip the whole nursery body.
        assert not tm.cancel_scope.cancel_called
        assert sibling.maybe_result == 'alive'

    _run(main)


def test_handler_scope_cancellation() -> None:
    '''
    A handler's cancellation must not escape its own scope.

    - Expire ``move_on_after()`` on entry. The child's first
      checkpoint delivers ``Cancelled``. Resuming the generator
      normally used to skip the scope's acknowledgement, while
      replaying cancellation after exit would cancel siblings.

    - Check outside the nursery since Trio could silently skip the
      rest of its body. Neither the handle's private scope nor the
      destination scope should receive a cancellation request.

    '''
    @acm
    async def handler(*, handle: Handle) -> AsyncGenerator[None]:
        '''
        Expire only the work inside this handler's scope.

        '''
        scope: CancelScope
        with trio.move_on_after(seconds=0) as scope:
            yield

        assert scope.cancelled_caught
        assert isinstance(handle.maybe_error, trio.Cancelled)

    async def main() -> None:
        '''
        Require the observing task to return from its join.

        '''
        joined: bool = False
        tm: TaskMngr
        async with open_taskman(task_handler=handler) as tm:
            handle: TaskHandle[None] = await tm.start_soon(
                async_fn=trio.sleep_forever,
            )
            await handle.join()
            joined = True

        assert joined
        assert not handle.cancel_called
        assert not handle.cancelled_caught
        assert not tm.cancel_scope.cancel_called

    _run(main)


@pytest.mark.parametrize(
    argnames='ready',
    argvalues=[
        pytest.param(False, id='starter-sees-timeout'),
        pytest.param(True, id='nursery-sees-timeout'),
    ],
)
def test_handler_timeout(ready: bool) -> None:
    '''
    A handler's ``fail_after()`` must see child cancellation.

    - Sending a completed handle back through ``yield`` used to
      bypass ``CancelScope.cancelled_caught``. Trio then lost the
      timeout. A zero deadline expires on entry, but cancellation
      cannot reach the child until its first checkpoint.

    - Call ``started()`` before that checkpoint only in the ready
      case. Require ``TooSlowError`` from the destination nursery
      after handoff and directly from ``start()`` otherwise.

    - The handler raises the timeout, not the user function.
      Check its handle records the original ``Cancelled`` before
      the deadline scope exits and remains joinable afterwards.

    '''
    @acm
    async def handler(*, handle: Handle) -> AsyncGenerator[None]:
        '''
        Require cancellation to pass through the deadline scope.

        '''
        with trio.fail_after(seconds=0):
            try:
                yield
            except trio.Cancelled as exc:
                assert handle.has_started is ready
                assert handle.maybe_error is exc
                raise

    async def child(
        *,
        task_status: TaskStatus[None],
    ) -> None:
        '''
        Select who owns the task when cancellation arrives.

        '''
        if ready:
            task_status.started()

        await trio.sleep_forever()

    async def main() -> None:
        '''
        Distinguish the launch error from the nursery error.

        '''
        tm: TaskMngr
        if ready:
            caught: pytest.ExceptionInfo[ExceptionGroup]
            with pytest.raises(
                expected_exception=ExceptionGroup,
            ) as caught:
                async with open_taskman(task_handler=handler) as tm:
                    await tm.start(async_fn=child)

            exc: Exception
            exc, = caught.value.exceptions
            assert isinstance(exc, trio.TooSlowError)

        else:
            async with open_taskman(task_handler=handler) as tm:
                with pytest.raises(
                    expected_exception=trio.TooSlowError,
                ):
                    await tm.start(async_fn=child)

            assert not tm.cancel_scope.cancel_called

        handle: Handle
        handle, = tm.handles
        await handle.join()
        if ready:
            assert handle.start_value is None

        else:
            assert handle.start_value is Unresolved

        assert isinstance(handle.maybe_error, trio.Cancelled)
        assert not handle.cancelled_caught

    _run(main)


@pytest.mark.parametrize(
    argnames='out_of_band',
    argvalues=[
        pytest.param(False, id='private-cancellation-acknowledged'),
        pytest.param(True, id='handler-cancelled-first'),
    ],
)
def test_cancel_acknowledgement(out_of_band: bool) -> None:
    '''
    A private request alone cannot prove cancellation ownership.

    - Park the child inside a handler's scope. Optionally cancel
      that scope just before ``TaskHandle.cancel()`` requests
      private cancellation. No checkpoint separates the requests,
      so both are effective before the child can unwind.

    - ``cancel_called`` is true in both cases. Only a cancellation
      caught by the private scope should make ``cancel()`` silent.
      Result retrieval must raise ``TaskCancelled`` in either case.

    '''
    async def main() -> None:
        '''
        Make the handler's scope visible to the requesting task.

        '''
        outer: CancelScope = CancelScope()

        @acm
        async def handler(*, handle: Handle) -> AsyncGenerator[None]:
            '''
            Keep the outer scope active across the child's wait.

            '''
            with outer:
                yield

        tm: TaskMngr
        async with open_taskman(task_handler=handler) as tm:
            handle: TaskHandle[None]
            handle, _ = await tm.start(
                async_fn=_park_until_cancelled,
            )
            if out_of_band:
                outer.cancel()
                caught: pytest.ExceptionInfo[TaskCancelled]
                with pytest.raises(
                    expected_exception=TaskCancelled,
                ) as caught:
                    await handle.cancel()

                assert caught.value.__cause__ is handle.maybe_error

            else:
                await handle.cancel()

            assert handle.cancel_called
            assert handle.cancelled_caught is not out_of_band
            assert outer.cancelled_caught is out_of_band
            with pytest.raises(expected_exception=TaskCancelled):
                await handle.wait_for_result()

        assert not tm.cancel_scope.cancel_called

    _run(main)


def test_async_handler_lifetime() -> None:
    '''
    Both launch and cancellation must respect async hook boundaries.

    - Delay the first yield on ``setup``. A premature return from
      ``start_soon()`` would set ``launched`` while the hook is
      still waiting. Check after draining all runnable tasks.

    - Delay hook exit on ``finish`` after private cancellation.
      The hook must see the child's cancellation but remain able
      to await cleanup. Publishing completion before hook exit
      would let ``cancel()`` set ``joined`` too soon.

    '''
    async def main() -> None:
        '''
        Hold setup and teardown open from a separate control task.

        '''
        entering: Event = Event()
        setup: Event = Event()
        launched: Event = Event()
        leaving: Event = Event()
        finish: Event = Event()
        joined: Event = Event()

        @acm
        async def handler(*, handle: Handle) -> AsyncGenerator[None]:
            '''
            Await both gates in the child, outside its private scope.

            '''
            assert handle.lowlevel_task is current_task()
            started_on_entry: bool = handle.has_started
            assert not started_on_entry
            entering.set()
            await setup.wait()
            yield
            assert handle.lowlevel_task is current_task()
            assert handle.has_started
            assert handle.cancelled_caught
            assert isinstance(handle.maybe_error, trio.Cancelled)
            leaving.set()
            await finish.wait()

        async def release() -> None:
            '''
            Require both callers to block until their gate opens.

            '''
            await entering.wait()
            await wait_all_tasks_blocked()
            assert not launched.is_set()
            assert not tm.handles
            setup.set()
            await leaving.wait()
            await wait_all_tasks_blocked()
            assert tm.handles == (handle,)
            assert not joined.is_set()
            finish.set()

        tm: TaskMngr
        controls: Nursery
        async with (
            open_taskman(task_handler=handler) as tm,
            trio.open_nursery() as controls,
        ):
            controls.start_soon(async_fn=release)
            handle: TaskHandle[None] = await tm.start_soon(
                async_fn=trio.sleep_forever,
            )
            launched.set()
            await handle.cancel()
            joined.set()
            assert finish.is_set()
            assert handle.cancel_called
            assert handle.cancelled_caught

    _run(main)


@pytest.mark.parametrize(
    argnames='fault',
    argvalues=[
        pytest.param(None, id='child-returns-during-cancel'),
        pytest.param(LookupError('cleanup'), id='cleanup-fails'),
        pytest.param(
            TaskCancelled('another task'),
            id='unrelated-task-cancelled',
        ),
    ],
)
def test_cancel_observes_cleanup(
    fault: LookupError|TaskCancelled|None,
) -> None:
    '''
    A cancellation request is not proof the child was cancelled.

    - Catch cancellation inside the child, before the private
      scope can absorb it. Return a value or raise a new failure.

    - Check the failure by identity. A raised ``TaskCancelled``
      models observing another task's cancellation. Suppressing
      that exception by type would lose an unrelated failure.

    '''
    async def child() -> str:
        '''
        Replace cancellation with a real return or cleanup error.

        '''
        try:
            await trio.sleep_forever()
        except trio.Cancelled:
            if fault is not None:
                raise fault

            return 'recovered'

    async def main() -> None:
        '''
        Check the blocking operation and the retained outcome.

        '''
        tm: TaskMngr
        async with open_taskman(task_handler=one_cancels_one) as tm:
            handle: TaskHandle[str] = await tm.start_soon(
                async_fn=child,
            )
            if fault is not None:
                caught: pytest.ExceptionInfo[
                    LookupError|TaskCancelled
                ]
                with pytest.raises(
                    expected_exception=type(fault),
                ) as caught:
                    await handle.cancel()

                assert caught.value is fault
                assert handle.maybe_error is fault

            else:
                await handle.cancel()
                assert handle.maybe_result == 'recovered'

            assert handle.cancel_called
            assert not handle.cancelled_caught

    _run(main)
