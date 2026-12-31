"""Sessions, transactions and the connection pool, through Neon's pooled endpoint."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import psycopg
import pytest
from fastapi import BackgroundTasks
from fastapi.responses import StreamingResponse
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import DBAPIError, IntegrityError, InvalidRequestError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.types import Message, Receive, Scope, Send

from navis.app.factory import create_app
from navis.platform.config import Settings
from navis.platform.database import TCP_KEEPALIVE, Database, DatabaseDep, SessionDep
from tests.support.app import LogReader, make_settings, running

INSERT = text("INSERT INTO notes (body) VALUES (:body)")


def stored(connection: psycopg.Connection) -> list[str]:
    return [row[0] for row in connection.execute("SELECT body FROM notes ORDER BY body")]


def open_connections(admin: psycopg.Connection, settings: Settings) -> list[str]:
    """The state of the application's connections as the server sees them."""
    rows = admin.execute(
        "SELECT state FROM pg_stat_activity "
        "WHERE application_name = %s AND datname = current_database()",
        [settings.service_name],
    )
    return [state for (state,) in rows]


async def test_the_server_is_postgresql_18(database: Database) -> None:
    async with database.session() as session:
        version = await session.scalar(text("SHOW server_version_num"))
    assert int(version) // 10_000 == 18


async def test_statement_timeout_is_enforced(settings: Settings) -> None:
    database = Database(settings.model_copy(update={"database_statement_timeout_ms": 100}))
    try:
        async with database.session() as session:
            with pytest.raises(DBAPIError, match="statement timeout"):
                await session.execute(text("SELECT pg_sleep(5)"))
    finally:
        await database.close()


async def test_committed_work_is_visible_to_others(
    database: Database, notes: psycopg.Connection
) -> None:
    async with database.session() as session, session.begin():
        await session.execute(INSERT, {"body": "kept"})
        assert stored(notes) == []  # isolated until commit
    assert stored(notes) == ["kept"]


async def test_an_error_rolls_back_the_whole_transaction(
    database: Database, notes: psycopg.Connection
) -> None:
    async def fail_halfway(session: AsyncSession) -> None:
        async with session.begin():
            await session.execute(INSERT, {"body": "lost"})
            raise RuntimeError("boom")

    async with database.session() as session:
        with pytest.raises(RuntimeError, match="boom"):
            await fail_halfway(session)
        # The same session is still usable after a rollback.
        async with session.begin():
            await session.execute(INSERT, {"body": "kept"})
    assert stored(notes) == ["kept"]


async def test_closing_a_session_discards_uncommitted_work(
    database: Database, notes: psycopg.Connection
) -> None:
    async with database.session() as session:
        await session.execute(INSERT, {"body": "lost"})
    assert stored(notes) == []


async def test_errors_do_not_reveal_bound_values(
    database: Database, notes: psycopg.Connection, logs: LogReader
) -> None:
    app = create_app(make_settings())
    customer_data = "\n".join(["customer-value-first-line", "customer-value-second-line"])

    @app.post("/duplicate")
    async def duplicate() -> None:
        async with database.session() as session, session.begin():
            await session.execute(INSERT, {"body": customer_data})
            await session.execute(INSERT, {"body": customer_data})

    async with running(app) as client:
        response = await client.post("/duplicate")
    assert response.status_code == 500
    (event,) = [event for event in logs() if event["message"] == "unhandled_exception"]
    assert event["exception"][0]["type"] == IntegrityError.__name__
    assert any(error.get("sqlstate") == "23505" for error in event["exception"])
    assert "duplicate key value" not in str(event)
    assert repr(customer_data) not in str(event)
    for line in customer_data.splitlines():
        assert line not in str(event)
        assert line not in response.text
    assert stored(notes) == []


async def test_each_request_gets_its_own_session_and_releases_it(
    settings: Settings, notes: psycopg.Connection
) -> None:
    app = create_app(settings)
    seen: list[int] = []
    sessions: list[Any] = []

    @app.post("/notes/{body}")
    async def add(body: str, session: SessionDep, fail: bool = False) -> None:
        sessions.append(session)  # kept alive so that ids cannot be reused
        seen.append(id(session))
        async with session.begin():
            await session.execute(INSERT, {"body": body})
            if fail:
                raise RuntimeError("boom")

    async with running(app) as client:
        # Far more requests than the pool holds: this hangs if any connection leaks.
        responses = await asyncio.gather(
            *(client.post(f"/notes/{n:02}", params={"fail": n % 2 == 1}) for n in range(40))
        )
    assert [response.status_code for response in responses] == [200, 500] * 20
    assert len(set(seen)) == 40
    assert stored(notes) == [f"{n:02}" for n in range(0, 40, 2)]


async def test_the_transaction_ends_before_the_response_is_sent(
    direct: Settings, admin: psycopg.Connection
) -> None:
    """A client that reads slowly must not hold a connection."""
    app = create_app(direct)
    states: list[str] = []

    @app.get("/read")
    async def read(session: SessionDep) -> int:
        return await session.scalar(text("SELECT 1")) or 0

    async def observe(scope: Scope, receive: Receive, send: Send) -> None:
        async def record(message: Message) -> None:
            states.extend(open_connections(admin, direct))
            await send(message)

        await app(scope, receive, record)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=observe)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/read")).json() == 1
    assert set(states) == {"idle"}


async def test_a_closed_session_cannot_be_used_again(database: Database) -> None:
    async with database.session() as session:
        await session.execute(text("SELECT 1"))
    with pytest.raises(InvalidRequestError, match="permanently closed"):
        await session.execute(text("SELECT 1"))


@pytest.fixture
def small(settings: Settings) -> Settings:
    """A pool of two, so that a single leaked connection shows quickly."""
    return settings.model_copy(update={"database_pool_size": 2, "database_max_overflow": 0})


async def test_work_that_outlives_the_endpoint_cannot_leak_its_session(small: Settings) -> None:
    app = create_app(small)

    @app.get("/stream")
    async def stream(session: SessionDep) -> StreamingResponse:
        async def rows() -> AsyncIterator[str]:
            yield str(await session.scalar(text("SELECT 1")))

        return StreamingResponse(rows())

    @app.get("/background")
    async def background(session: SessionDep, tasks: BackgroundTasks) -> None:
        async def later() -> None:
            await session.execute(text("SELECT 1"))

        tasks.add_task(later)

    @app.get("/read")
    async def read(session: SessionDep) -> int:
        return await session.scalar(text("SELECT 1")) or 0

    async with running(app) as client:
        for path in ("/stream", "/background") * 3:
            with pytest.raises(RuntimeError) as caught:
                await client.get(path)
            assert "permanently closed" in str(caught.value.__cause__)
        assert (await client.get("/read")).status_code == 200


async def test_streams_and_background_tasks_use_their_own_sessions(
    small: Settings, notes: psycopg.Connection
) -> None:
    app = create_app(small)

    @app.get("/stream")
    async def stream(database: DatabaseDep, tasks: BackgroundTasks) -> StreamingResponse:
        async def rows() -> AsyncIterator[str]:
            for number in range(3):
                async with database.session() as session:
                    value = await session.scalar(text("SELECT CAST(:n AS int)"), {"n": number})
                yield str(value)  # no connection is held while the client reads

        async def later() -> None:
            async with database.session() as session, session.begin():
                await session.execute(INSERT, {"body": "done"})

        tasks.add_task(later)
        return StreamingResponse(rows(), background=tasks)

    async with running(app) as client:
        assert (await client.get("/stream")).text == "012"
    assert stored(notes) == ["done"]


async def test_cancelled_requests_give_their_connections_back(small: Settings) -> None:
    app = create_app(small)

    @app.get("/slow")
    async def slow(session: SessionDep, seconds: float) -> None:
        await session.execute(text("SELECT pg_sleep(:s)"), {"s": seconds})

    async with running(app) as client:
        for delay in (0.1, 3):  # while connecting, and while the query runs
            requests = [asyncio.create_task(client.get("/slow?seconds=30")) for _ in range(4)]
            await asyncio.sleep(delay)
            for request in requests:
                request.cancel()
            await asyncio.gather(*requests, return_exceptions=True)
        responses = await asyncio.gather(*(client.get("/slow?seconds=0") for _ in range(4)))
    assert [response.status_code for response in responses] == [200] * 4


async def test_dead_connections_are_noticed_in_about_a_minute(database: Database) -> None:
    async with database.session() as session:
        raw = await (await session.connection()).get_raw_connection()
        assert raw.driver_connection is not None
        parameters = raw.driver_connection.info.get_parameters()
    assert parameters.items() >= {name: str(value) for name, value in TCP_KEEPALIVE.items()}.items()


async def test_steady_load_reuses_connections_instead_of_reopening_them(
    settings: Settings,
) -> None:
    """Connections beyond the pool size are closed after every use, which is expensive."""
    opened: list[object] = []
    database = Database(settings)

    async def work() -> None:
        for _ in range(10):
            async with database.session() as session:
                await session.execute(text("SELECT 1"))
            await asyncio.sleep(0.01)  # the time a request spends without a connection

    def record(connection: object, _: object) -> None:
        opened.append(connection)

    event.listen(Engine, "connect", record)
    try:
        await asyncio.gather(*(work() for _ in range(10)))
    finally:
        event.remove(Engine, "connect", record)
        await database.close()
    assert len(opened) <= 10


async def test_an_exhausted_pool_fails_instead_of_waiting_forever(settings: Settings) -> None:
    database = Database(
        settings.model_copy(
            update={
                "database_pool_size": 1,
                "database_max_overflow": 0,
                "database_pool_timeout_seconds": 0.1,
            }
        )
    )
    try:
        async with database.session() as first, database.session() as second:
            await first.execute(text("SELECT 1"))
            with pytest.raises(PoolTimeoutError):
                await second.execute(text("SELECT 1"))
    finally:
        await database.close()


async def test_connections_killed_while_idle_are_replaced(
    either: Settings, admin: psycopg.Connection
) -> None:
    """What happens when Neon suspends an idle compute."""
    database = Database(either)
    try:
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE application_name = %s AND datname = current_database()",
            [either.service_name],
        )
        async with database.session() as session:
            assert await session.scalar(text("SELECT 1")) == 1
    finally:
        await database.close()


async def test_shutdown_closes_every_connection(
    direct: Settings, admin: psycopg.Connection
) -> None:
    app = create_app(direct)
    async with running(app) as client:
        await asyncio.gather(*(client.get("/health/ready") for _ in range(5)))
        async with app.state.database.session() as session:
            await session.execute(text("SELECT 1"))
        assert open_connections(admin, direct)
    # The server notices a closed socket slightly later than the client closes it.
    for _ in range(50):
        if not open_connections(admin, direct):
            break
        await asyncio.sleep(0.05)
    assert open_connections(admin, direct) == []


async def test_connections_are_replaced_when_they_reach_their_maximum_age(
    direct: Settings,
) -> None:
    async def backends(maximum_age: int) -> set[int]:
        database = Database(
            direct.model_copy(update={"database_pool_recycle_seconds": maximum_age})
        )
        used: set[int] = set()
        for _ in range(3):
            async with database.session() as session:
                used.add(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
            await asyncio.sleep(0.01)
        await database.close()
        return used

    assert len(await backends(maximum_age=240)) == 1
    assert len(await backends(maximum_age=0)) == 3


async def test_objects_stay_readable_after_their_transaction(
    database: Database, notes: psycopg.Connection
) -> None:
    """If a commit expired them, building the response would need the closed session."""

    class Model(DeclarativeBase):
        pass

    class Note(Model):
        __tablename__ = "notes"
        body: Mapped[str] = mapped_column(primary_key=True)

    async with database.session() as session, session.begin():
        note = Note(body="kept")
        session.add(note)
    assert note.body == "kept"
    assert stored(notes) == ["kept"]


async def test_a_process_never_opens_more_connections_than_its_budget_counts(
    settings: Settings,
) -> None:
    settings = settings.model_copy(update={"database_pool_size": 3, "database_max_overflow": 2})
    app = create_app(settings)
    now = most = 0

    def opened(*_: object) -> None:
        nonlocal now, most
        now += 1
        most = max(most, now)

    def closed(*_: object) -> None:
        nonlocal now
        now -= 1

    @app.get("/busy")
    async def busy(session: SessionDep) -> None:
        await session.execute(text("SELECT pg_sleep(0.05)"))

    event.listen(Engine, "connect", opened)
    event.listen(Engine, "close", closed)
    try:
        async with running(app) as client:
            paths = ["/busy", "/health/ready"] * 20
            responses = await asyncio.gather(*(client.get(path) for path in paths))
    finally:
        event.remove(Engine, "connect", opened)
        event.remove(Engine, "close", closed)
    assert {response.status_code for response in responses} == {200}
    assert most == settings.database_connections_per_process == 6
    assert now == 0
