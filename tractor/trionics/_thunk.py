# tractor: structured concurrent "actors".
# Copyright 2018-eternity Tyler Goodlet.

# This program is free software: you can redistribute it and/or
# modify it under the terms of the GNU Affero General Public License
# as published by the Free Software Foundation, either version 3 of
# the License, or (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.

# You should have received a copy of the GNU Affero General Public
# License along with this program.  If not, see
# <https://www.gnu.org/licenses/>.

'''
Bind a reusable call independently of any task manager.

'''
from __future__ import annotations
from collections.abc import Callable
from functools import partial
import inspect


def _flatten[Result](call: partial[Result]) -> partial[Result]:
    '''
    Expose positional bindings hidden by nested partials.

    - CPython can leave a partial with its own attributes intact.
      Its signature can hide bound positions or, if ``__wrapped__``
      is set, describe an unbound call instead.

    - Rebuild from the inside out so ``partial`` itself merges
      keywords and fills Python 3.14 ``Placeholder`` slots. Don't
      silently discard a subclass's custom call behavior.

    '''
    target: Callable[..., Result] = call.func
    if isinstance(target, partial):
        if type(target).__call__ is not partial.__call__:
            kind: str = type(target).__qualname__
            raise TypeError(
                f'Thunk.rebind() cannot flatten {kind!r} with a '
                f'custom `__call__`; wrap it in a function'
            )

        target = _flatten(call=target)

    return partial(target, *call.args, **call.keywords)


class Thunk[Result](partial[Result]):
    '''
    Bind inputs now and call ``Thunk.func`` afresh on each use.

    - Like ``functools.partial``, keep the callable, not its result.
      For an async function each call creates a new awaitable.

    - ``functools.partial`` can flatten another partial. Its
      ``func``, ``args`` and ``keywords`` describe the effective
      call, not necessarily the original outer wrapper.

    - ``rebind()`` copies the bindings, not the objects they refer
      to. As with any partial, don't mutate ``Thunk.keywords`` on
      an invocation shared by callers.

    '''
    def rebind(self, /, **changes: object) -> Thunk[Result]:
        '''
        Return a new invocation with selected inputs changed by name.

        - Replace positional inputs by name, including positional-
          only inputs. Reject a name also bound in ``**kwargs``.
          Keep ``*args`` intact and pass other changes as keywords
          without filling defaults.

        - Check the resulting partial call. Required inputs such as
          ``task_status`` may still come from the eventual caller.
          The target must have an inspectable signature. Nested
          partials are flattened, not copied with their metadata.

        '''
        call: partial[Result] = self
        if isinstance(self.func, partial):
            call = _flatten(call)

        target: Callable[..., Result] = call.func
        name: str = getattr(
            target,
            '__name__',
            type(target).__name__,
        )
        try:
            sig: inspect.Signature = inspect.signature(obj=target)
        except (
            TypeError,
            ValueError,
        ) as exc:
            raise TypeError(
                f'Thunk.rebind() cannot inspect {name!r}'
            ) from exc

        args: list[object] = list(call.args)
        index: int
        param: inspect.Parameter
        for index, param in enumerate(sig.parameters.values()):
            if (
                index == len(args)
                or
                param.kind not in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ):
                break

            key: str = param.name
            if key in changes:
                # A positional-only name can also occur in **kwargs.
                if key in call.keywords:
                    raise TypeError(
                        f'Thunk.rebind(): {key!r} is bound both '
                        f'positionally and by keyword'
                    )

                args[index] = changes.pop(key)

        kwargs: dict[str, object] = call.keywords | changes
        try:
            sig.bind_partial(*args, **kwargs)
        except TypeError as exc:
            raise TypeError(
                f'Thunk.rebind() calling {name!r}: {exc}'
            ) from exc

        return Thunk(target, *args, **kwargs)
