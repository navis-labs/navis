"""What requests do to the connections they use: how often they wait, and what they leave behind."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from navis.platform.config import Settings
from navis.platform.database import Database
from navis.platform.database.database import _Connection  # pyright: ignore[reportPrivateUsage]
from tests.support.people import Northwind, send, until_waiting
from tests.support.tenancy import TENANT_A

ENTER = text("SELECT set_config('navis.organization_id', :id, true)")
INSERT = text("INSERT INTO tenant_notes VALUES (:organization, :id, 'new')")
# What `write_two_rows` sends, each time waiting for the answer.
MESSAGES = ("begin", "organization", "first row", "second row", "commit")

type Waits = dict[asyncio.Task[Any] | None, int]


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> Waits:
    """How often each task has waited for PostgreSQL. A negative count cancels the task at zero."""
    counts: Waits = {}
    wait = _Connection.wait

    async def count(self: _Connection, gen: Any, *arguments: Any, **options: Any) -> Any:
        is_idle = self.info.transaction_status is TransactionStatus.IDLE
        if is_idle and gen.__name__ == "_rollback_gen":
            return await wait(self, gen, *arguments, **options)  # sends nothing
        task = asyncio.current_task()
        counts[task] = counts.get(task, 0) + 1
        if counts[task] == 0 and task is not None:
            # Once the message has been sent, and before its answer can be read.
            asyncio.get_running_loop().call_soon(task.cancel)
        return await wait(self, gen, *arguments, **options)

    monkeypatch.setattr(_Connection, "wait", count)
    return counts


def states(observer: psycopg.Connection, settings: Settings) -> list[str]:
    """Of the application's connections, as the server sees them now.

    Within a transaction, PostgreSQL answers every look at this view with what the first one saw.
    """
    observer.execute("SELECT pg_stat_clear_snapshot()")
    rows = observer.execute(
        "SELECT state FROM pg_stat_activity WHERE application_name = %s", [settings.service_name]
    )
    return [state for (state,) in rows]


async def until(observer: psycopg.Connection, settings: Settings, *expected: str) -> None:
    deadline = time.monotonic() + 3  # a look takes two round trips, so do not count them instead
    while not set(found := states(observer, settings)) <= set(expected):
        if time.monotonic() > deadline:
            pytest.fail(f"still {found} after 3 seconds")
        await asyncio.sleep(0.05)


async def write_two_rows(database: Database, number: int) -> None:
    async with database.session() as session, session.begin():
        await session.execute(ENTER, {"id": str(TENANT_A)})
        for id_ in (number, number + 1):
            await session.execute(INSERT, {"organization": TENANT_A, "id": id_})


async def test_a_request_cancelled_at_any_moment_leaves_nothing_behind(
    direct: Settings, tenant_notes: psycopg.Connection, waits: Waits
) -> None:
    size = len(MESSAGES)
    settings = direct.model_copy(update={"database_pool_size": size, "database_max_overflow": 0})
    database = Database(settings)

    async def see_nothing(everyone_is_here: asyncio.Barrier) -> None:
        async with database.session() as session, session.begin():
            await everyone_is_here.wait()  # so that each has a connection of its own
            assert await session.scalar(text("SELECT count(*) FROM tenant_notes")) == 0

    try:
        for _ in range(2):  # with new connections, and with those that the first round left
            barrier = asyncio.Barrier(size)
            await asyncio.gather(*(see_nothing(barrier) for _ in range(size)))
        requests: dict[str, asyncio.Task[None]] = {}
        for position, message in enumerate(MESSAGES):
            task = asyncio.create_task(write_two_rows(database, 100 + 10 * position))
            waits[task] = -(position + 1)
            requests[message] = task
        outcomes = await asyncio.gather(*requests.values(), return_exceptions=True)
        assert [type(outcome) for outcome in outcomes] == [asyncio.CancelledError] * size

        # None holds a lock, or a transaction, on the server.
        await until(tenant_notes, settings, "idle")
        # Each connection of the pool can be used, and none still acts for the organization.
        barrier = asyncio.Barrier(size)
        await asyncio.gather(*(see_nothing(barrier) for _ in range(size)))
    finally:
        await database.close()
    await until(tenant_notes, settings)

    written = [
        id_ for (id_,) in tenant_notes.execute("SELECT id FROM tenant_notes WHERE id >= 100")
    ]
    # Both rows or none. Only a commit that was sent can have succeeded.
    assert sorted(written) in ([], [140, 141])


async def test_a_write_waits_once_for_each_message(
    database: Database,
    tenant_notes: psycopg.Connection,  # noqa: ARG001, creates the table
    waits: Waits,
) -> None:
    """Otherwise the test above would miss some."""
    await write_two_rows(database, 100)
    before = sum(waits.values())
    await write_two_rows(database, 200)
    assert sum(waits.values()) - before == len(MESSAGES)


async def test_an_abandoned_transaction_is_noticed(
    direct: Settings, admin: psycopg.Connection
) -> None:
    """Otherwise the tests below could pass, or fail, because of what an earlier look saw."""
    url = direct.database_url.get_secret_value()
    with admin.transaction():
        assert states(admin, direct) == []
        with psycopg.connect(url, application_name=direct.service_name) as abandoned:
            with pytest.raises(psycopg.errors.DivisionByZero):
                abandoned.execute("SELECT 1 / 0")
            with pytest.raises(pytest.fail.Exception, match=r"idle in transaction \(aborted\)"):
                await until(admin, direct, "idle")
        await until(admin, direct)


async def test_a_cancelled_request_stops_its_statement_on_the_server(
    direct: Settings, tenant_notes: psycopg.Connection
) -> None:
    """Otherwise it would keep its locks until the statement timeout."""
    database = Database(direct)
    try:
        with tenant_notes.transaction():
            tenant_notes.execute("LOCK TABLE tenant_notes")
            request = asyncio.create_task(write_two_rows(database, 100))
            await until_waiting(tenant_notes, 1)
            assert states(tenant_notes, direct) == ["active"]
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            # While the lock is still held, so it is not what ended the statement.
            await until(tenant_notes, direct)
        await write_two_rows(database, 200)  # with a new connection
    finally:
        await database.close()
    written = tenant_notes.execute("SELECT id FROM tenant_notes WHERE id >= 100 ORDER BY id")
    assert written.fetchall() == [(200,), (201,)]


@pytest.mark.parametrize("ending", ["finishes", "is cancelled", "goes on"])
async def test_a_shutdown_closes_the_connection_of_a_request_that_is_still_running(
    direct: Settings, tenant_notes: psycopg.Connection, ending: str
) -> None:
    database = Database(direct)
    has_written, may_finish = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        async with database.session() as session, session.begin():
            await session.execute(ENTER, {"id": str(TENANT_A)})
            await session.execute(INSERT, {"organization": TENANT_A, "id": 100})
            has_written.set()
            await may_finish.wait()
            await session.execute(text("SELECT pg_sleep(0.1)"))

    request = asyncio.create_task(work())
    await has_written.wait()
    if ending == "finishes":
        may_finish.set()
    elif ending == "is cancelled":
        request.cancel()
    started = time.monotonic()
    await database.close()
    assert time.monotonic() - started < 2.5
    await until(tenant_notes, direct)

    may_finish.set()
    (outcome,) = await asyncio.gather(request, return_exceptions=True)
    expected = {"finishes": type(None), "is cancelled": asyncio.CancelledError}
    assert isinstance(outcome, expected.get(ending, DBAPIError)), outcome
    saved = tenant_notes.execute("SELECT count(*) FROM tenant_notes WHERE id = 100").fetchone()
    assert saved == ((1,) if ending == "finishes" else (0,))


async def test_requests_wait_for_the_database_no_more_often_than_they_need(
    northwind: Northwind, waits: Waits
) -> None:
    """The distance to the database multiplies this number. See docs/operations/performance.md."""
    company, mei = f"/{northwind.id}", str(northwind.mei.id)
    _, issued = await northwind.priya.call(
        "POST",
        f"{company}/credentials",
        permissions=["organization:read"],
        expires_in_seconds=86_400,
    )
    calls: dict[str, tuple[Callable[[], Awaitable[tuple[int, Any]]], int]] = {
        "read with a session": (lambda: northwind.priya.call("GET", company), 8),
        "read with a credential": (
            lambda: send(northwind.priya, issued, f"/organizations{company}"),
            8,
        ),
        "change a role": (
            lambda: northwind.priya.call("PATCH", f"{company}/members/{mei}", role="admin"),
            12,
        ),
    }
    found: dict[str, int] = {}
    for name, (call, _) in calls.items():
        before = sum(waits.values())
        status, _ = await call()
        assert status == 200
        found[name] = sum(waits.values()) - before
    assert found == {name: expected for name, (_, expected) in calls.items()}
