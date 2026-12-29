Trio patterns: ``tractor.trionics``
===================================

Sugary structured concurrency (SC) patterns for plain :mod:`trio`
code — **no actor runtime required**. These helpers grew out of
real distributed-system needs in ``tractor`` apps but every one of
them works in a single-process program too; import via
``from tractor import trionics``.

.. currentmodule:: tractor.trionics

Managing local tasks
--------------------

Start with :doc:`/guide/taskman` for worked examples. Use
:func:`open_taskman` rather than constructing a :class:`TaskMngr`
directly. Both launchers are asynchronous.

.. py:function:: open_taskman(task_handler=one_cancels_all, *, task_handle_factory=TaskHandle, strict_exception_groups=None)

   Async context manager yielding a :class:`TaskMngr`. Passes
   ``strict_exception_groups`` through to ``trio.open_nursery``.
   Normal exit waits for all children, including those whose
   siblings failed under :func:`one_cancels_one`.

.. py:class:: TaskMngr

   ``task_handler`` sets the default policy. For either launcher,
   omitting ``task_handler`` or passing ``None`` inherits it.
   ``task_handle_factory`` applies to *all* launches.

   Both methods forward child arguments and validate the call before
   handler setup. ``name`` names the Trio task. Omit a colliding
   option to keep a child's default or bind the child's input with
   ``functools.partial``. Explicit ``None`` still counts as supplying
   an option. ``supervisor`` is ordinary child data.

   .. method:: start(async_fn, *args, name=..., task_handler=..., **kwargs)
      :async:

      Return ``(handle, start_value)`` when the child signals
      readiness. Trio supplies ``task_status``. Startup errors reach
      the caller even when the handler catches them.

   .. method:: start_soon(async_fn, *args, name=..., task_handler=..., **kwargs)
      :async:

      Return a handle after handler setup. The manager doesn't pass
      its ``task_status`` to the child. The child may already have
      exited by the time the caller resumes.

   .. attribute:: handles

      Tuple of registered handles in order of successful handler
      setup. A failed setup leaves no entry; a failed child startup
      does. The manager retains outcomes and tracebacks for its
      lifetime, even after a join.

   .. attribute:: cancel_scope

      The underlying nursery's shared ``trio.CancelScope``.

One execution
~~~~~~~~~~~~~

.. py:class:: TaskHandle(lowlevel_task, start_value=Unresolved)

   One Trio execution, not a reusable call. The handler, manager
   and launcher all use the same handle. Launching the callable
   again never changes this handle's task, scope or outcome.

   .. attribute:: lowlevel_task

      The concrete ``trio.lowlevel.Task`` for this execution.

   .. attribute:: start_value

      The second item returned by :meth:`TaskMngr.start`.
      :meth:`TaskMngr.start_soon` leaves this :data:`Unresolved`.

   .. autoproperty:: TaskHandle.has_started

   .. autoproperty:: TaskHandle.has_outcome

   .. autoproperty:: TaskHandle.maybe_outcome

   .. autoproperty:: TaskHandle.maybe_result

   .. autoproperty:: TaskHandle.maybe_error

   .. autoproperty:: TaskHandle.cancel_called

   .. autoproperty:: TaskHandle.cancelled_caught

   .. automethod:: TaskHandle.cancel_nowait

   .. automethod:: TaskHandle.cancel

   .. automethod:: TaskHandle.join

   .. automethod:: TaskHandle.wait_for_outcome

   .. automethod:: TaskHandle.wait_for_result

.. data:: Unresolved

   Sentinel for an unavailable value. Test by identity, not truth
   value. Use :attr:`TaskHandle.has_outcome` to distinguish a child
   returning this very sentinel from a child still running.

.. autoexception:: TaskCancelled

Handlers and factories
~~~~~~~~~~~~~~~~~~~~~~

The ``_Handle`` annotation below means ``TaskHandle[object]``:
handlers and factories work across child result types.

.. autoclass:: TaskHandleFactory
   :members: __call__

.. autoclass:: TaskHandler
   :members: __call__

.. autofunction:: one_cancels_all

.. autofunction:: one_cancels_one

See also :data:`tractor.devx.debug_on_task_error` for opt-in
post-mortem debugging in the child.

Reusable calls
~~~~~~~~~~~~~~

.. autoclass:: Thunk(func, /, *args, **kwargs)
   :members: rebind

Context-manager helpers
-----------------------

.. autofunction:: gather_contexts

.. autofunction:: maybe_open_context

.. autofunction:: maybe_open_nursery

.. note::

   :func:`gather_contexts` is "a nursery for async context
   managers": it enters N acms concurrently and yields their
   values in input order. :func:`maybe_open_context` is the
   actor-wide cache/multiplex layer on top — the first task pays
   the acm setup cost, later callers get ``(cache_hit=True, ...)``
   and share the same value until all users exit.

Broadcast fan-out
-----------------

.. autofunction:: broadcast_receiver

.. autoclass:: BroadcastReceiver
   :members: receive,
             subscribe,
             aclose

.. autoexception:: Lagged
   :show-inheritance:

.. autoexception:: BroadcastReceiveError
   :show-inheritance:

A single-producer, many-consumer broadcast layer over any
``trio``-style receive channel: non-lossy for the *fastest*
consumer while slower consumers raise :class:`Lagged` (a
:class:`trio.TooSlowError` subtype) once they fall behind the
internal ring. This is exactly the machinery behind
:meth:`tractor.MsgStream.subscribe` — see
``examples/streaming_broadcast_fanout.py``.

If the shared underlying receiver raises an ordinary exception, the
subscriber which owned that receive gets the original failure.
Waiting peers drain their retained values and then raise
:class:`BroadcastReceiveError`, with the original failure available
as ``__cause__``. Later subscribers observe the same terminal state
without retrying the failed underlying receiver.

ExceptionGroup helpers
----------------------

.. autofunction:: collapse_eg

.. autofunction:: maybe_raise_from_masking_exc

.. note::

   :func:`collapse_eg` "un-nests" single-exception
   :class:`ExceptionGroup` wrappers from strict-eg ``trio``
   nurseries so your ``except`` clauses match the original error;
   :func:`maybe_raise_from_masking_exc` surfaces real errors that
   would otherwise be masked by :class:`trio.Cancelled` during
   teardown.

.. seealso::

   :doc:`/api/context` for the IPC-stream consumer of
   :class:`BroadcastReceiver`, :doc:`/guide/streaming` for
   fan-out in a worked pipeline, and the `trio docs`_ for the
   underlying channel and `nursery`_ semantics these helpers
   compose.

.. _trio docs: https://trio.readthedocs.io/en/latest/
.. _nursery: https://trio.readthedocs.io/en/latest/reference-core.html#nurseries-and-spawning
