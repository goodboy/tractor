# tractor: structured concurrent "actors".
# Copyright 2018-eternity Tyler Goodlet.

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.

# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

'''
Supervise individual tasks inside a ``trio.Nursery``.

- ``TaskMngr.start()`` waits for the child's own readiness signal
  and returns ``(handle, start_value)``. ``TaskMngr.start_soon()``
  waits only for supervisor setup and returns the handle alone.

- The default supervisor lets Trio cancel siblings on failure.
  ``one_cancels_one`` isolates ordinary failures after startup
  without changing how tasks are observed.

'''
from __future__ import annotations
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
)
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager as acm,
    # contextmanager as cm,
    nullcontext,
)
import functools
import inspect
from types import TracebackType
from typing import (
    Any,
    Literal,
    Never,
    Protocol,
    cast,
)

import msgspec
from outcome import (
    Error,
    Value,
    acapture,
)
import pdbp
import trio
from trio import (
    CancelScope,
    Nursery,
    TaskStatus,
)
from trio.lowlevel import (
    Task,
    current_task,
)
from typing_extensions import Sentinel

from tractor.log import (
    StackLevelAdapter,
    get_logger,
)
from ._beg import _non_cancel_failure
from ._taskc import start_or_cancel

log: StackLevelAdapter = get_logger()

# https://github.com/goodboy/tractor/issues/489
# `typing_extensions` 4.14.1 provides `Sentinel`; 4.16 aliases it
# to PEP 661's `sentinel`, whose name is positional-only.
Unresolved = Sentinel('Unresolved')


class _Omitted:
    '''
    Distinguish an omitted launcher option from explicit ``None``.

    '''


_OMITTED = _Omitted()


class TaskCancelled(Exception):
    '''
    The observed task was cancelled, not the observing task.

    '''


class TaskHandle[Result](
    msgspec.Struct,
    eq=False,
):
    '''
    Observe or cancel one child, independently of its siblings.

    - Inspect ``maybe_outcome``, ``maybe_result`` and ``maybe_error``
      without blocking or raising. ``Unresolved`` means that the
      requested information isn't available, not a returned ``None``.

    - The supervisor can inspect the child's outcome during teardown.
      ``join()`` also waits for that teardown. Cancelling a waiter
      doesn't cancel the child or interfere with other readers.

    - ``TaskMngr.start()`` stores the readiness value in
      ``TaskHandle.start_value`` before returning it alongside the
      handle. ``start_soon()`` leaves this field ``Unresolved``.

    '''
    lowlevel_task: Task
    # Trio accepts any readiness payload, even `Unresolved` itself.
    start_value: object = Unresolved

    # A shared scope would cancel siblings. A shared event would
    # wake their waiters before they have an outcome to read.
    _scope: CancelScope = msgspec.field(default_factory=CancelScope)
    _exited: trio.Event = msgspec.field(default_factory=trio.Event)
    _outcome: Value[Result]|Error|Sentinel = Unresolved
    _traceback: TracebackType|None = None

    @property
    def has_started(self) -> bool:
        '''
        Has Trio transferred this task to the manager's nursery?

        - With ``TaskMngr.start()``, the child signals readiness
          by calling ``task_status.started()``. Before the transfer,
          the caller awaiting ``start()`` receives startup errors.
          Afterwards, the supervisor can isolate ordinary failures.

        - ``TaskMngr.start_soon()`` signals readiness just before
          calling ``async_fn``, not when the function is ready.

        - Both use ``trio.Nursery.start()``. Trio clears the task's
          ``eventual_parent_nursery`` during the transfer, before
          the caller can record ``TaskHandle.start_value``.

        '''
        return self.lowlevel_task.eventual_parent_nursery is None

    @property
    def has_outcome(self) -> bool:
        '''
        Has the user function returned or raised?

        '''
        return self._outcome is not Unresolved

    @property
    def maybe_outcome(self) -> Value[Result]|Error|Sentinel:
        '''
        Inspect the original box without consuming it.

        '''
        return self._outcome

    @property
    def maybe_result(self) -> Result|Sentinel:
        '''
        Return the payload on success, otherwise ``Unresolved``.

        '''
        if isinstance(self._outcome, Value):
            return self._outcome.value

        return Unresolved

    @property
    def maybe_error(self) -> BaseException|Sentinel:
        '''
        Return the raised exception, otherwise ``Unresolved``.

        '''
        if isinstance(self._outcome, Error):
            return self._outcome.error

        return Unresolved

    @property
    def cancel_called(self) -> bool:
        '''
        Was cancellation requested on this child's private scope?

        '''
        return self._scope.cancel_called

    @property
    def cancelled_caught(self) -> bool:
        '''
        Did the private scope itself absorb cancellation on exit?

        '''
        return self._scope.cancelled_caught

    def cancel_nowait(self) -> None:
        '''
        Request individual cancellation while the child is running.

        '''
        if not self.has_outcome:
            self._scope.cancel()

    async def cancel(self) -> None:
        '''
        Request cancellation, join and propagate cleanup failures.

        - Return silently on normal completion or cancellation
          absorbed by this handle's private scope.

        - Raise ``TaskCancelled`` for out-of-band cancellation.
          The caller's own cancellation still interrupts the wait.

        '''
        self.cancel_nowait()
        out: Value[Result]|Error = await self.wait_for_outcome()
        if isinstance(out, Error):
            exc: BaseException = out.error
            # A scope can catch cancellation in a mixed group while
            # a real cleanup failure escapes. Report failures first.
            self._raise_failure(exc)
            if not self.cancelled_caught:
                self._raise_cancelled(exc)

    async def join(self) -> None:
        '''
        Wait for supervisor exit without reporting the child error.

        '''
        if current_task() is self.lowlevel_task:
            name: str = self.lowlevel_task.name
            raise RuntimeError(f'Task {name!r} cannot join itself')

        await self._exited.wait()

    async def wait_for_outcome(self) -> Value[Result]|Error:
        '''
        Join and inspect the original, single-use ``outcome`` box.

        - Use ``TaskHandle.wait_for_result()`` for repeatable reads,
          even after someone has unwrapped the box.

        - A supervisor can share the handle and then fail during
          setup. In that case ``async_fn`` never ran, so there's no
          outcome to return. Raise ``RuntimeError`` after joining.

        '''
        await self.join()
        out: Value[Result]|Error|Sentinel = self._outcome
        if not isinstance(out, (Value, Error)):
            name: str = self.lowlevel_task.name
            raise RuntimeError(
                f'Task {name!r} exited before calling `async_fn`'
            )

        return out

    # ?TODO, do we need a synchronous `TaskHandle.unwrap()` when
    # supervisors can already inspect `TaskHandle.maybe_outcome`?
    # How would we avoid replaying the child's `trio.Cancelled`?

    def _raise_failure(self, exc: BaseException) -> None:
        '''
        Raise failures but never replay another task's cancellation.

        '''
        failure: BaseException|None = _non_cancel_failure(exc)
        if failure is not None:
            # Raising the same object appends frames. Start from the
            # child's traceback, never the previous reader's stack.
            raise failure.with_traceback(self._traceback)

    def _raise_cancelled(self, exc: BaseException) -> Never:
        '''
        Report the child's cancellation without cancelling a reader.

        '''
        name: str = self.lowlevel_task.name
        raise TaskCancelled(
            f'Task {name!r} was cancelled: {exc}'
        ) from exc

    async def wait_for_result(self) -> Result:
        '''
        Join and return the value or re-raise the child failure.

        Translate child cancellation to ``TaskCancelled``. Trio can
        otherwise absorb a replayed ``Cancelled`` in an unrelated
        nursery after cancelling that nursery's siblings.

        '''
        # `outcome.Value` and `outcome.Error` are both `@final`.
        # Don't patch `Outcome._set_unwrapped()`; it also protects
        # `send()` and `asend()` in Trio itself. Read the public
        # payload here even if someone already consumed the box.
        out: Value[Result]|Error = await self.wait_for_outcome()
        if isinstance(out, Value):
            return out.value

        exc: BaseException = out.error
        self._raise_failure(exc)
        self._raise_cancelled(exc)


type _Handle = TaskHandle[object]


class TaskHandleFactory(Protocol):
    '''
    Construct a fresh handle synchronously inside each child task.

    '''
    def __call__(self, *, lowlevel_task: Task) -> _Handle:
        '''
        Return a ``TaskHandle`` or subclass for ``lowlevel_task``.

        '''
        ...


class Supervisor(Protocol):
    '''
    Wrap ``async_fn`` in an async context manager in the child task.

    - ``TaskMngr`` passes itself and the handle it already created.
      Use ``@asynccontextmanager`` with a bare ``yield``. The
      manager records the outcome on that handle before resuming
      the supervisor.

    - If ``async_fn`` raises before readiness, catching the error
      at ``yield`` doesn't hide it from the caller awaiting
      ``TaskMngr.start()``. Check ``handle.has_started`` before
      restarting if the caller should retry failed launches.

    - After readiness, catch ordinary exceptions at ``yield`` to
      isolate them or let them escape to cancel siblings. Fatal
      exceptions and effective ancestor cancellation still escape.

    - Cancellation caught by the child's private scope resumes
      ``yield`` normally. Enclosing scopes see cancellation unwind
      through ``yield``, so ``trio.fail_after()`` works here.

    - Setup and teardown can both await under ancestor cancellation
      rules. Inspect the handle in ``finally`` rather than joining
      your own task. Other tasks wait for the supervisor to exit.

    '''
    def __call__(
        self,
        *,
        tm: TaskMngr,
        handle: _Handle,
    ) -> AbstractAsyncContextManager[None]:
        '''
        Build the hook for one task managed by ``tm``.

        '''
        ...


# ?TODO, does `trio` not already have an internal type for this?
# In Trio 0.29 and 0.35, `trio.TaskStatus` and its `_TaskStatus`
# implementation describe the `task_status=` object, not the child
# callable that accepts it.
#
# `trio.Nursery.start()` takes `Callable[..., Awaitable[object]]`.
# For positional forwarding with `TypeVarTuple`,
# `trio/_core/_run.py` cites this separate inference issue:
# https://github.com/python/mypy/pull/17512
class TaskFnWithArgs[StartValue, Result](Protocol):
    '''
    A task function accepting Trio's status and caller arguments.

    - ``task_status.started()`` publishes a ``StartValue``. Awaiting
      the child yields its ``Result``.

    - A ``ParamSpec`` can't insert ``task_status`` between
      ``Params.args`` and ``Params.kwargs``. The two ``Any``
      annotations leave the other parameters up to the child.
      ``_prepare_call()`` checks their names and arity at launch.

    '''
    def __call__(
        self,
        /,
        *args: Any,
        task_status: TaskStatus[StartValue],
        **kwargs: Any,
    ) -> Awaitable[Result]:
        '''
        Report readiness through Trio's ``task_status``.

        '''
        ...


class TaskFn[StartValue, Result](Protocol):
    '''
    A task function needing only Trio's ``task_status`` to run.

    - Give fully bound calls like ``TaskMngr.start_soon()``'s
      ``run_soon()`` an exact signature. With ``TaskFnWithArgs``
      alone, mypy 2.1 rejects these and infers ``Never`` for both
      the startup value and the result.

    '''
    def __call__(
        self,
        /,
        *,
        task_status: TaskStatus[StartValue],
    ) -> Awaitable[Result]:
        '''
        Report readiness without taking additional arguments.

        '''
        ...


type _Startable[StartValue, Result] = (
    TaskFn[StartValue, Result]
    |TaskFnWithArgs[StartValue, Result]
)


def one_cancels_all(
    *,
    tm: TaskMngr,
    handle: _Handle,
) -> nullcontext[None]:
    '''
    Let Trio cancel siblings on an unhandled failure after startup.

    '''
    # Cancelling `tm.cancel_scope` alone loses the failure.
    return nullcontext()


@acm
async def one_cancels_one(
    *,
    tm: TaskMngr,
    handle: _Handle,
    debug_mode: bool = False,
    repl_fn: Callable[[], Awaitable[None]|None] = pdbp.xpm,
) -> AsyncGenerator[None]:
    '''
    Isolate ordinary failures after startup and optionally debug.

    - With ``debug_mode=True``, call ``repl_fn()`` in the failing
      task's exception handler, even for startup errors that must
      reach the caller. Await async hooks before waking joiners.
      The default ``pdbp.xpm`` runs synchronously.

    - Bind debugger options with ``functools.partial``. Inside an
      actor, ``tractor.pause`` stops here and ``tractor.post_mortem``
      inspects the child's traceback.

    - For automatic debugger selection, pass the preset
      ``tractor.devx.debug_on_task_error`` as the ``supervisor``
      to ``open_taskman()`` instead.

    '''
    task: Task = handle.lowlevel_task
    name: str = task.name
    log.info(msg=f'Spawning task: {name}')

    try:
        yield
    except Exception:
        if debug_mode:
            log.exception(msg=f'{name} crashed!')
            # Post-mortem REPLs need the active exception even
            # across checkpoints, so await in this same handler.
            post_mortem: Awaitable[None]|None = repl_fn()
            if post_mortem is not None:
                await post_mortem

    finally:
        log.info(
            msg=(
                f'Task exited\n'
                f')>\n'
                f' |_{task}\n'
                # ^^TODO? use sclang formatter?
                # -[ ] .devx.pformat.nest_from_op()` yo!
            ),
        )


def _validate_handle(
    candidate: object,
    task: Task,
) -> _Handle:
    '''
    Check the factory result before entering the supervisor.

    '''
    name: str = task.name
    if not isinstance(candidate, TaskHandle):
        kind: str = type(candidate).__qualname__
        if inspect.iscoroutine(object=candidate):
            state: str = inspect.getcoroutinestate(
                coroutine=candidate,
            )
            if state == inspect.CORO_CREATED:
                # Don't leak an async factory's unstarted coroutine.
                candidate.close()

        raise RuntimeError(
            f'Task handle factory for {name!r} returned {kind!r}, '
            f'expected a `TaskHandle`'
        )

    if (
        candidate.lowlevel_task is not task
        or
        candidate.has_outcome
    ):
        raise RuntimeError(
            f'Task handle factory must return a fresh `TaskHandle` '
            f'for task {name!r}'
        )

    return candidate


def _check_supervisor_yield(
    task: Task,
    value: object,
) -> None:
    '''
    Require ``None`` rather than silently discard a yielded handle.

    '''
    if value is not None:
        kind: str = type(value).__qualname__
        name: str = task.name
        raise RuntimeError(
            f'Task supervisor for {name!r} yielded {kind!r}, '
            f'expected None. Use `task_handle_factory=` to '
            f'customize the handle.'
        )


def _check_launch_options(
    *,
    bound: inspect.BoundArguments,
    fn_name: str,
    name: object,
    supervisor: Supervisor|None|_Omitted,
) -> None:
    '''
    Reject launcher options that could silently steal a child value.

    - A positional argument or explicit ``partial()`` binding
      disambiguates the call. An unused child default does not.

    - ``**kwargs`` alone doesn't declare a collision. Keep the set
      of reserved names stable: adding one would silently change
      what an existing child receives.

    '''
    # `async_fn` always selects the target. Its namesake on the
    # child needs a partial only if the child requires it.
    sig: inspect.Signature = bound.signature
    key: str
    option: object
    role: str
    for (
        key,
        option,
        role,
    ) in (
        ('async_fn', _OMITTED, 'selects the callable'),
        ('name', name, 'names the Trio task'),
        ('supervisor', supervisor, 'selects the supervisor'),
    ):
        param: inspect.Parameter|None = sig.parameters.get(key)
        if (
            param is None
            or
            key in bound.arguments
            or
            param.kind not in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        ):
            continue

        if (
            option is not _OMITTED
            or
            param.default is inspect.Parameter.empty
        ):
            raise TypeError(
                f'`{key}=` {role} but also matches a child '
                f'parameter. Bind the child value with '
                f'`partial({fn_name}, {key}=...)`'
            )


def _prepare_call(
    *,
    method: Literal['start', 'start_soon'],
    async_fn: Callable[..., Awaitable[object]],
    args: tuple[object, ...],
    kwargs: dict[str, object],
    name: object,
    supervisor: Supervisor|None|_Omitted,
) -> tuple[object, Supervisor|None]:
    '''
    Validate a launch and return its task name and policy override.

    - ``TaskMngr.start_soon()`` signals readiness before invoking
      the child. Binding there would turn a typo into an isolated
      failure under OCO. Never catch a running child's ``TypeError``
      to diagnose a bad call.

    - Check the target's declared signature without running it.
      Opaque callables need an inspectable async wrapper.

    '''
    # A partial's signature hides positional bindings. If a child
    # also accepts `**kwargs`, a duplicate can look legal. Check the
    # underlying signature but still run the original callable.
    target: Callable[..., Awaitable[object]] = async_fn
    while isinstance(target, functools.partial):
        kwargs = target.keywords | kwargs
        # Python 3.14 fills `Placeholder` slots before appending
        # args. Binding only needs the resulting positional count.
        placeholder: object = getattr(functools, 'Placeholder', None)
        if placeholder is not None:
            slots: int = 0
            arg: object
            for arg in target.args:
                if arg is placeholder:
                    slots += 1

            if slots > len(args):
                supplied: int = len(args)
                raise TypeError(
                    f'TaskMngr.{method}() got {supplied} args for '
                    f'{slots} `functools.Placeholder` slots'
                )

            args = args[slots:]

        args = target.args + args
        target = target.func

    fn_name: str = getattr(target, '__name__', type(target).__name__)
    call: str = f'TaskMngr.{method}() calling {fn_name!r}'
    if method == 'start':
        if 'task_status' in kwargs:
            raise TypeError(
                f'{call}: remove `task_status=`; Trio supplies it'
            )

        # Only check the shape here. Trio supplies the real status
        # to `run_child()`; don't mutate the user's keyword dict.
        kwargs = dict(kwargs, task_status=trio.TASK_STATUS_IGNORED)

    try:
        sig: inspect.Signature = inspect.signature(obj=target)
    except (
        TypeError,
        ValueError,
    ) as exc:
        raise TypeError(
            f'{call}: cannot inspect the signature; '
            f'wrap the target in an async function'
        ) from exc

    try:
        # Report an unexpected keyword before the missing argument
        # it misspells. Don't apply defaults: only an explicit child
        # binding can disambiguate a launcher option.
        bound: inspect.BoundArguments = sig.bind_partial(
            *args,
            **kwargs,
        )
        _check_launch_options(
            bound=bound,
            fn_name=fn_name,
            name=name,
            supervisor=supervisor,
        )
        sig.bind(*args, **kwargs)

    except TypeError as exc:
        raise TypeError(f'{call}: {exc}') from exc

    # Name the user task, not `run_child` or `run_soon`.
    if (
        name is _OMITTED
        or
        name is None
    ):
        name = async_fn

    if isinstance(supervisor, _Omitted):
        supervisor = None

    return name, supervisor


async def _capture_child[StartValue, Result](
    *,
    handle: TaskHandle[Result],
    async_fn: _Startable[StartValue, Result],
    args: tuple[object, ...],
    kwargs: dict[str, object],
    task_status: TaskStatus[StartValue],
) -> None:
    '''
    Record the outcome before unwinding the child's private scope.

    - Let ``TaskHandle._scope`` absorb its own cancellation before
      the supervisor resumes, including nested nursery cancellations.

    - Raise everything else through the supervisor's ``yield``.
      Resuming normally would bypass the cancellation check in a
      supervisor's ``trio.fail_after()``.

    '''
    try:
        with handle._scope:
            out: Value[Result]|Error = await acapture(
                async_fn,
                *args,
                task_status=task_status,
                **kwargs,
            )
            handle._outcome = out
            if isinstance(out, Error):
                handle._traceback = out.error.__traceback__
                raise out.error

    except BaseException as remaining:
        if remaining is not handle.maybe_error:
            # The scope stripped private cancellation from a mixed
            # group. Supervise the actual remaining cleanup failure.
            handle._outcome = Error(error=remaining)
            handle._traceback = remaining.__traceback__

        raise


class TaskMngr(
    msgspec.Struct,
    eq=False,
):
    '''
    Run supervised tasks and retain their handles for inspection.

    - A per-call ``supervisor`` overrides ``TaskMngr.supervisor``.
      Pass ``None`` to inherit the default.

    - ``TaskMngr.task_handle_factory`` builds one handle per child
      before supervisor entry. The supervisor, manager and caller
      all use that same instance, regardless of policy overrides.

    - A handle first appears in ``TaskMngr.handles`` after supervisor
      setup and before the call to ``async_fn``. If setup fails,
      there's no entry. If ``async_fn`` fails before signalling
      readiness, the handle still records the exception.

    '''
    _tn: Nursery
    supervisor: Supervisor = one_cancels_all
    task_handle_factory: TaskHandleFactory = TaskHandle[object]
    _handles: list[_Handle] = msgspec.field(default_factory=list)

    @property
    def handles(self) -> tuple[_Handle, ...]:
        '''
        Return a snapshot of running and finished tasks' handles.

        Handles appear in the order supervisor setup finished.

        '''
        return tuple(self._handles)

    @property
    def cancel_scope(self) -> CancelScope:
        '''
        The underlying nursery's shared cancellation scope.

        '''
        return self._tn.cancel_scope

    async def _start_managed[StartValue, Result](
        self,
        *,
        async_fn: _Startable[StartValue, Result],
        args: tuple[object, ...],
        kwargs: dict[str, object],
        name: object,
        supervisor: Supervisor|None,
    ) -> tuple[TaskHandle[Result], StartValue]:
        '''
        Run the supervisor and user function in one Trio task.

        - Bind the handle before the child can signal readiness.
          Only Trio's own ``task_status`` transfers ownership.

        - Only ``async_fn`` runs under ``outcome.acapture()``. Hook
          faults reach the starter before handoff and the destination
          nursery afterwards.

        '''
        tn: Nursery = self._tn
        if supervisor is None:
            supervisor = self.supervisor

        handle: TaskHandle[Result]|None = None

        async def run_child(
            *,
            task_status: TaskStatus[StartValue],
        ) -> None:
            '''
            Publish the outcome to the hook before waking waiters.

            - The supervisor wraps the private scope. It can isolate
              ordinary failures only after Trio transfers ownership.

            - Remember mandatory errors until the supervisor exits.
              Even if it suppresses or replaces one, the starter or
              destination nursery must still see it.

            '''
            nonlocal handle
            task: Task = current_task()
            fresh: _Handle = _validate_handle(
                candidate=self.task_handle_factory(
                    lowlevel_task=task,
                ),
                task=task,
            )
            # The factory doesn't know `Result`. Only `run_child()`
            # supplies it, from this `async_fn`. `mypy` needs
            # positional `cast()` args.
            handle = cast(TaskHandle[Result], fresh)
            required: BaseException|None = None
            try:
                value: object
                async with supervisor(
                    tm=self,
                    handle=fresh,
                ) as value:
                    try:
                        _check_supervisor_yield(task, value)
                        self._handles.append(fresh)
                        await _capture_child(
                            handle=handle,
                            async_fn=async_fn,
                            args=args,
                            kwargs=kwargs,
                            task_status=task_status,
                        )
                    except BaseException as exc:
                        # `started()` changes `parent_nursery` before
                        # the starter resumes. Only ordinary failures
                        # after this transfer are policy decisions.
                        if (
                            task.parent_nursery is not tn
                            or
                            not isinstance(exc, Exception)
                        ):
                            required = exc

                        raise

            except BaseException as fault:
                if required is None:
                    raise

                if fault is not required:
                    # A supervisor's own nursery can wrap the child
                    # error. Don't report that same error twice.
                    if (
                        isinstance(fault, BaseExceptionGroup)
                        and
                        fault.subgroup(lambda exc: exc is required)
                    ):
                        raise

                    child: BaseException|None = _non_cancel_failure(
                        exc=required,
                    )
                    if child is None:
                        raise

                    raise BaseExceptionGroup(
                        'Child and task supervisor both failed',
                        [child, fault],
                    ) from None

            finally:
                # Even a failed `__aenter__()` may have shared the
                # handle. Wake its waiters without registering it.
                fresh._exited.set()

            if required is not None:
                failure: BaseException|None = _non_cancel_failure(
                    exc=required,
                )
                if failure is not None:
                    raise failure

                # Never replay a supervisor's expired cancellation
                # into an unrelated nursery. Recheck only ancestors
                # still effective after the supervisor has exited.
                await trio.lowlevel.checkpoint_if_cancelled()

        start_value: StartValue = await start_or_cancel(
            nursery=tn,
            async_fn=run_child,
            name=name,
        )
        assert handle is not None
        return handle, start_value

    async def start[StartValue, Result](
        self,
        /,
        async_fn: _Startable[StartValue, Result],
        *args: object,
        name: object = _OMITTED,
        supervisor: Supervisor|None|_Omitted = _OMITTED,
        **kwargs: object,
    ) -> tuple[TaskHandle[Result], StartValue]:
        '''
        Wait for readiness as in ``trio.Nursery.start()``.

        - Forward child arguments as in ``start_soon()`` but let
          Trio supply ``task_status``. Never bind it yourself.

        - Until readiness the starter owns cancellation and receives
          startup exceptions. Returning without readiness is a
          protocol error, not an implicit ``started(None)``.

        - Return ``(handle, start_value)``, including ``None`` for
          ``started(None)``. Unpack ``handle, _`` to ignore it.

        - The starter records ``TaskHandle.start_value``, so a fast
          child's hook may finish before this field is available.

        '''
        name, supervisor = _prepare_call(
            method='start',
            async_fn=async_fn,
            args=args,
            kwargs=kwargs,
            name=name,
            supervisor=supervisor,
        )
        handle: TaskHandle[Result]
        start_value: StartValue
        handle, start_value = await self._start_managed(
            async_fn=async_fn,
            args=args,
            kwargs=kwargs,
            name=name,
            supervisor=supervisor,
        )
        handle.start_value = start_value
        return handle, start_value

    async def start_soon[Result](
        self,
        /,
        async_fn: Callable[..., Awaitable[Result]],
        *args: object,
        name: object = _OMITTED,
        supervisor: Supervisor|None|_Omitted = _OMITTED,
        **kwargs: object,
    ) -> TaskHandle[Result]:
        '''
        Wait for supervisor setup, not user-function readiness.

        - Forward positional and keyword arguments to ``async_fn``.
          Reserve ``async_fn``, ``name`` and ``supervisor`` for the
          launcher. Bind colliding child keywords explicitly with
          ``functools.partial()``.

        - Both methods raise ``TypeError`` before supervisor setup
          if the signature is unavailable or binding fails, even
          under ``one_cancels_one``. The child's own exceptions
          still follow the selected policy after handoff.

        - The child may finish before the starter resumes. Its handle
          still retains the outcome and can be joined repeatedly.

        '''
        name, supervisor = _prepare_call(
            method='start_soon',
            async_fn=async_fn,
            args=args,
            kwargs=kwargs,
            name=name,
            supervisor=supervisor,
        )
        # NOTE: internals of a nursery don't let you know what
        # the most recently spawned task is by order.. so we'd
        # have to either change that or do set ops.
        # pre_start_tasks: set[Task] = n._children.copy()
        # new_tasks = n._children - pre_start_Tasks
        # assert len(new_tasks) == 1
        # task = new_tasks.pop()
        async def run_soon(
            *,
            task_status: TaskStatus[None],
        ) -> Result:
            '''
            Signal readiness after supervisor setup, before calling
            ``async_fn``.

            '''
            task_status.started()
            return await async_fn(*args, **kwargs)

        handle: TaskHandle[Result]
        handle, _ = await self._start_managed(
            async_fn=run_soon,
            args=(),
            kwargs={},
            name=name,
            supervisor=supervisor,
        )
        return handle


@acm
async def open_taskman(
    supervisor: Supervisor = one_cancels_all,
    *,
    task_handle_factory: TaskHandleFactory = TaskHandle,
    strict_exception_groups: bool|None = None,
) -> AsyncGenerator[TaskMngr]:
    '''
    Open a task manager and join its children on normal scope exit.

    - By default ``one_cancels_all`` preserves Trio's fail-fast
      behavior while retaining every supervised child's outcome.

    - Pass ``one_cancels_one`` for failure isolation or supply a
      custom ``Supervisor`` accepting ``tm=`` and ``handle=``.

    - ``task_handle_factory`` defaults to ``TaskHandle``. Pass a
      subclass or a synchronous factory to attach custom state.
      The manager calls it with ``lowlevel_task=`` inside each
      child before entering the supervisor.

    '''
    tn: Nursery
    async with trio.open_nursery(
        strict_exception_groups=strict_exception_groups,
    ) as tn:
        yield TaskMngr(
            _tn=tn,
            supervisor=supervisor,
            task_handle_factory=task_handle_factory,
        )


if __name__ == '__main__':
    from tractor.log import get_console_log
    get_console_log(level='info')

    async def ensure_cancelled() -> None:
        '''
        Turn individual cancellation into a debuggable failure.

        '''
        try:
            await trio.sleep_forever()
        except trio.Cancelled:
            raise AssertionError('Only this task should crash')

    async def main() -> None:
        '''
        Enter post-mortem debugging in the cancelled child.

        '''
        tm: TaskMngr
        async with open_taskman(
            supervisor=functools.partial(
                one_cancels_one,
                debug_mode=True,
            ),
        ) as tm:
            # Extra task we want to engage in debugger post mortem.
            handle: TaskHandle[None] = await tm.start_soon(
                async_fn=ensure_cancelled,
            )
            handle.cancel_nowait()
            await handle.join()

    trio.run(async_fn=main)
