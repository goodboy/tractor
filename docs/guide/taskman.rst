Manage individual Trio tasks
============================

A running tally matters. The dashboard displaying it is optional.
How do you let the dashboard crash without losing the tally, but
still shut everything down if the tally itself fails?

:func:`tractor.trionics.open_taskman` opens one Trio nursery. Choose
how to handle each child's failures when you launch it. No actor
runtime is required. Run the examples from the repo root with
``python -m examples.trionics.taskman_mixed_policies`` and so on.

Keep the tally running
----------------------

.. literalinclude:: ../../examples/trionics/taskman_mixed_policies.py
   :caption: examples/trionics/taskman_mixed_policies.py
   :language: python
   :start-at: import trio
   :end-before: if __name__

The tally uses the default **one-cancels-all** (OCA) policy. An
unhandled failure after startup escapes to Trio and cancels its
siblings. The dashboard alone uses **one-cancels-one** (OCO): an
ordinary failure ends that child and stays on its handle. Neither
policy restarts anything.

Notice where the caller catches ``ConnectionError``. Reading an
isolated failure with ``wait_for_result()`` raises it *in the
reader*. Let it escape the manager block and Trio will cancel the
tally after all! Here the second send on an unbuffered channel
proves the tally is still receiving. Closing the sender lets it
finish and return ``42``.

Who owns startup?
-----------------

Both launchers are async, but they wait for different things:

- ``handle, send = await tm.start(async_fn=tally)`` waits for
  ``tally`` to call ``task_status.started(value=send)``. Use
  ``handle, _`` if you don't need the value. If the child calls
  ``started()`` without a value, you get ``(handle, None)``.
- ``handle = await tm.start_soon(async_fn=update_dashboard)`` waits
  for the task handler to finish setup. The manager signals Trio
  immediately before invoking the function. The function needn't
  accept ``task_status``. It could even finish before you resume.

Unlike ``trio.Nursery.start_soon()``, a series of managed launches
isn't an atomic batch. The handler can await setup in the child and
the caller can receive a setup error. If no child should start work
until all have launched, have them wait on a shared ``trio.Event``
and set it after the last launch. With ``start()``, signal readiness
*before* waiting on that gate or the first launch will never return.

Until Trio transfers the task, the caller waiting in ``start()``
owns it. Cancelling that wait cancels startup. A child that raises
instead of signalling readiness sends the error to the caller, even
under OCO. Returning normally without signalling is a protocol error.
Once Trio transfers the task, the manager's nursery owns it and the
chosen failure policy applies.

That transfer happens inside ``started()``, not when the caller
next runs. A child can call ``started()`` and raise on the very next
line. Its handler can already see ``handle.has_started`` as true
while ``handle.start_value`` is still ``Unresolved``. The caller
records the value before returning from ``start()``. Don't infer
readiness from the payload: even ``Unresolved`` is a legal value,
and ``start_soon()`` never records a payload.

.. warning::

   A handler can **observe** a startup failure but can't turn it
   into a successful launch. Suppose a server fails to bind a port.
   Its handler catches ``OSError`` and starts a backup on another
   port. The backup's ``started()`` completes a *different* call.
   The original caller still receives ``OSError`` and might start
   a second backup. Let the caller decide what to do with a failed
   launch. After a successful launch it can wait for the handle to
   finish before deciding whether to run another task.

Inspect the crash in the child
------------------------------

Run ``python -m examples.trionics.taskman_crash_handler --pdb``.
At the prompt, enter ``p payload`` to inspect ``b'not a number'`` in
``decode()``, then ``continue``. Without ``--pdb`` the example runs
unattended.

.. literalinclude:: ../../examples/trionics/taskman_crash_handler.py
   :caption: examples/trionics/taskman_crash_handler.py
   :language: python
   :start-at: async def decode
   :end-before: if __name__

The handler wraps the whole function in the same Trio task. This
example fails after handoff, but the debugger can also inspect an
exception raised during initialization, **before** ``started()``.
The original failing frame and locals are still in the traceback.
Continuing lets the handler finish; a startup error then reaches the
starter. Inside an actor, :data:`tractor.devx.debug_on_task_error`
respects the actor's debug mode and terminal lock instead of opening
an independent REPL.

Time a child and cancel just that task
--------------------------------------

.. literalinclude:: ../../examples/trionics/taskman_custom_handle.py
   :caption: examples/trionics/taskman_custom_handle.py
   :language: python
   :start-at: class TimedHandle
   :end-before: if __name__

Two independent choices are at work here:

- ``task_handle_factory=TimedHandle`` tells the manager how to make
  a handle. The factory runs synchronously inside the child with
  ``lowlevel_task=``. It must return a fresh handle for that task.
- ``task_handler=timed`` wraps the execution. It gets only
  ``handle=``. Await setup before a bare ``yield``, catch errors
  around it if needed, and inspect the outcome in ``finally``.
  Never join the task you're running in. A per-launch handler
  replaces the default handler, not the handle factory.

``cancel_nowait()`` requests cancellation. ``await handle.cancel()``
also waits through handler teardown and surfaces cleanup failures.
``cancel_called`` records the request; ``cancelled_caught`` means
the private scope actually caught cancellation. A child can instead
catch it itself and return a value. A result reader gets that value,
or :class:`tractor.trionics.TaskCancelled` if the task ended by
cancellation. Cancellation of the reader is still Trio cancellation.

Reuse a call, not a handle
--------------------------

**One handle represents one execution.** Reading its result twice
doesn't run the function again. To do that, keep the callable and
inputs. A :class:`tractor.trionics.Thunk` is a ``functools.partial``
that also lets you change a bound positional argument by name.

.. literalinclude:: ../../examples/trionics/taskman_thunk.py
   :caption: examples/trionics/taskman_thunk.py
   :language: python
   :start-at: async def greet
   :end-before: if __name__

You should see two hellos and one goodbye. Each launch creates a new
task, cancellation scope and outcome. ``rebind()`` copies bindings,
not the objects they reference. If you bind a channel, the calls
share that channel. Its owner still has to keep it open.

Both launchers forward positional and keyword arguments. The names
``async_fn``, ``name`` and ``task_handler`` belong to the launcher;
Trio supplies ``task_status`` on ``start()``. Here the thunk binds
``name`` to the child, so you could still pass a separate ``name=``
to the launcher. A plain ``functools.partial``
works too. Ambiguous options and invalid calls fail before handler
setup. This checks names and arity, not annotated argument types.

Finish the nursery
------------------

Normal exit **waits** for remaining children. Isolating one failure
doesn't tell a server listening forever when to stop. This example
queues two commands without yielding, then leaves the block. The
server answers ``ping`` while the caller waits for nursery exit.
Only ``stop`` cancels the shared scope, including the server itself.

.. literalinclude:: ../../examples/trionics/taskman_oco_shutdown.py
   :caption: examples/trionics/taskman_oco_shutdown.py
   :language: python
   :pyobject: main

Choose what you want to observe:

- ``await handle.join()`` waits through cleanup without raising the
  child's error. ``has_outcome`` can become true *before* cleanup.
- ``await handle.wait_for_outcome()`` returns the original
  ``outcome.Value`` or ``outcome.Error`` box. Unwrap that box only
  once. For non-blocking inspection use ``maybe_outcome``,
  ``maybe_result`` or ``maybe_error``.
- ``await handle.wait_for_result()`` returns the value or raises
  the failure. This is repeatable, even after the box was consumed
  or the manager exited.

``tm.handles`` includes finished tasks in registration order. The
manager retains them, including results and failure tracebacks, for
its lifetime. Joining doesn't evict them. For long-running programs,
keep manager lifetimes bounded where possible and keep only the
handles you still need afterwards.

See :doc:`/api/trionics` for the complete interface and
:doc:`cancellation` for how cancellation works across actors.
