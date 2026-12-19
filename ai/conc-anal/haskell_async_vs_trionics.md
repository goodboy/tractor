# NG-SC reading: Haskell's `async` and `trionics` task supervision

The useful comparison is between **who ends a child's lifetime**
and **who hears about its failure**. Haskell's `async` 2.2.6 lets
callers choose those independently.

## One child: [`withAsync`][with-async]

```haskell
withAsync :: IO a -> (Async a -> IO b) -> IO b
```

For example, if `fetchPage` is an `IO` action:

```haskell
withAsync fetchPage $ \handle -> do
    renderHeader
    page <- wait handle
    renderBody page
```

The lambda is the body of the scope. `withAsync` starts `fetchPage`
in a lightweight thread and passes its `Async` handle to the body.
The body can render the header while the fetch runs. If it returns
or throws before the fetch finishes, `withAsync` cancels the child
and waits for it to exit. This is the `bracket` pattern, not special
syntax. The lifetime is scoped even if the handle escapes.

Now suppose the fetch fails while `renderHeader` is blocked. The
failure is recorded, but `withAsync` alone won't interrupt the
renderer. `wait` rethrows the failure when reached. Compare `link`
for notification in the calling thread, or `concurrently` to run
two actions and cancel the other if either fails.

## A group: [`withWarden`][warden]

`withWarden` uses `bracket create shutdown`. Each `spawn` returns
an `Async` and the warden forgets children as they finish. Shutdown
cancels outstanding children without propagating their failures.

In the `open_taskman()` draft, normal nursery exit instead waits
for children to finish, and `TaskMngr.handles` retains even finished
handles. The default `one_cancels_all` propagates child failures
without an explicit wait. `one_cancels_one` isolates ordinary
post-start failures without changing the nursery's exit policy.

## Reading an `Async a` as a `TaskHandle`

- `poll` returns `IO (Maybe (Either SomeException a))`. Like
  `maybe_outcome`, it distinguishes *not finished* from *finished
  with a failure* without raising that failure.
- `waitCatch` and `wait_for_outcome()` expose success or failure as
  data. `wait` and `wait_for_result()` return a value or raise.
- The analogy stops at cancellation: `TaskHandle.wait_for_result()`
  translates child cancellation to `TaskCancelled` rather than
  replaying Trio cancellation in the observer. Both blocking reads
  also wait for the supervisor's teardown.

[with-async]: https://hackage.haskell.org/package/async-2.2.6/docs/Control-Concurrent-Async.html#v:withAsync
[warden]: https://hackage.haskell.org/package/async-2.2.6/docs/Control-Concurrent-Async-Warden.html#v:withWarden
