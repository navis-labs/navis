"""Ends a slow asynchronous test by cancelling it, as a server ends a request.

pytest-timeout interrupts the event loop itself. The test would then stay suspended, for example in
the middle of a commit, while its fixtures close what it still uses. That hides the real failure
behind errors of the clean-up, and leaves connections open that fail later tests.
"""

import asyncio
import functools
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakSet

import pytest

_LIMITED: WeakSet[pytest.Item] = WeakSet()
_DEADLINE = pytest.StashKey[tuple[float, float]]()
# How long pytest-timeout waits before it stops everything, so that fixtures can clean up.
_WITH_CLEANUP = 1.5


def start(item: pytest.Item, limit: float) -> float:
    """The limit covers fixtures too, so it starts before them. Return that of pytest-timeout."""
    if item not in _LIMITED:
        return limit
    item.stash[_DEADLINE] = (limit, time.monotonic() + limit)
    return limit * _WITH_CLEANUP


def install(item: pytest.Item) -> None:
    if isinstance(item, pytest.Function) and inspect.iscoroutinefunction(item.obj):
        item.obj = _limited(item, item.obj)
        _LIMITED.add(item)


def _limited(
    item: pytest.Item, test: Callable[..., Awaitable[None]]
) -> Callable[..., Awaitable[None]]:
    @functools.wraps(test)
    async def run(**fixtures: Any) -> None:
        if _DEADLINE not in item.stash:  # no limit was asked for
            return await test(**fixtures)
        limit, deadline = item.stash[_DEADLINE]
        timeout = asyncio.timeout(deadline - time.monotonic())
        try:
            async with timeout:
                await test(**fixtures)
        except TimeoutError:
            if not timeout.expired():
                raise
            pytest.fail(f"Timeout (>{limit}s), the test was cancelled")

    return run
