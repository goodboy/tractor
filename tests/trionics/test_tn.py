'''
Check ownership and shielding in ``maybe_open_nursery()``.

'''
import trio

import tractor
from tractor.trionics import maybe_open_nursery


def test_new_and_borrowed_trio_nursery() -> None:
    '''
    Only a new Trio nursery should receive the requested shield.

    - Removing the shield assignment to fix ``ActorNursery`` would
      silently ignore ``shield=True`` for a new ``trio.Nursery``.
      Check the new nursery's scope before borrowing it.

    - Borrow that nursery with the opposite setting. Check its
      identity and shield inside the loan, then start a task after
      the loan. Only the owner should close and join the nursery.

    '''
    async def main() -> None:
        '''
        Keep the owner open across the nested borrow.

        '''
        ran: trio.Event = trio.Event()

        async def mark_running() -> None:
            '''
            Prove the owner still accepts tasks after the loan.

            '''
            ran.set()

        tn: trio.Nursery|tractor.ActorNursery
        async with maybe_open_nursery(shield=True) as tn:
            assert isinstance(tn, trio.Nursery)
            assert tn.cancel_scope.shield

            borrowed: trio.Nursery|tractor.ActorNursery
            async with maybe_open_nursery(
                nursery=tn,
                shield=False,
            ) as borrowed:
                assert borrowed is tn
                assert tn.cancel_scope.shield

            tn.start_soon(async_fn=mark_running)

        assert ran.is_set()

    trio.run(async_fn=main)


def test_actor_nursery_has_no_trio_scope(
    reg_addr: tuple[str, int|str],
) -> None:
    '''
    Opening an actor nursery must not touch Trio's ``cancel_scope``.

    - The extracted helper set ``cancel_scope.shield`` before
      yielding. Request ``shield=True`` from the real actor factory
      on the session's isolated registry address. Reaching the body
      rules out the original ``AttributeError`` on entry.

    - Check ``ActorNursery.exited`` on both sides of context exit
      to prove the helper still owns teardown.

    '''
    async def main() -> None:
        '''
        Observe the actor nursery before and after teardown.

        '''
        an: trio.Nursery|tractor.ActorNursery
        async with maybe_open_nursery(
            lib=tractor,
            shield=True,
            registry_addrs=[reg_addr],
        ) as an:
            assert isinstance(an, tractor.ActorNursery)
            assert not an.exited.is_set()

        assert an.exited.is_set()

    trio.run(async_fn=main)
