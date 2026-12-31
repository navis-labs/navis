"""Readiness and requests during real connection failures, without a restart."""

import asyncio
import time
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import Engine, event, text

from navis.app.factory import create_app
from navis.platform.config import Settings
from navis.platform.database import Database, DatabaseUnavailableError, SessionDep
from tests.support.app import LogReader, running
from tests.support.proxy import TcpProxy
from tests.support.runtime_role import RuntimeRole

# A check may open a TLS connection to a distant region, which takes about 12 round trips.
HEALTH_TIMEOUT = 4
# One more second for a slow machine.
PATIENCE = HEALTH_TIMEOUT + 1


@pytest.fixture
def proxied(proxy: TcpProxy, settings: Settings) -> Settings:  # noqa: ARG001, redirects engines
    return settings.model_copy(update={"database_health_timeout_seconds": HEALTH_TIMEOUT})


async def status(client: httpx.AsyncClient, path: str) -> int:
    return (await client.get(path)).status_code


async def test_readiness_follows_an_outage_and_recovery(proxy: TcpProxy, proxied: Settings) -> None:
    async with running(create_app(proxied)) as client:
        assert await status(client, "/health/ready") == 200

        await proxy.stop()
        for _ in range(3):
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert response.headers["content-type"] == "application/problem+json"
            assert response.json()["code"] == "service_unavailable"
            assert await status(client, "/health/live") == 200

        await proxy.start()
        assert await status(client, "/health/ready") == 200


async def test_a_hung_database_fails_within_the_timeout_and_recovers(
    proxy: TcpProxy, proxied: Settings
) -> None:
    async with running(create_app(proxied)) as client:
        assert await status(client, "/health/ready") == 200

        await proxy.stop()
        proxy.stall()
        await proxy.start()
        started = time.perf_counter()
        assert await status(client, "/health/ready") == 503
        assert time.perf_counter() - started < PATIENCE
        assert await status(client, "/health/live") == 200

        await proxy.stop()
        # Returns when the attempt that hung has failed, so the next probe starts a new one.
        assert await status(client, "/health/ready") == 503
        await proxy.start()
        assert await status(client, "/health/ready") == 200


async def test_an_open_connection_that_goes_silent_fails_within_the_timeout(
    proxy: TcpProxy, proxied: Settings
) -> None:
    async with running(create_app(proxied)) as client:
        assert await status(client, "/health/ready") == 200

        proxy.stall()
        for _ in range(2):
            started = time.perf_counter()
            assert await status(client, "/health/ready") == 503
            assert time.perf_counter() - started < PATIENCE

        proxy.resume()
        assert await status(client, "/health/ready") == 200


async def test_the_application_starts_during_an_outage_and_becomes_ready(
    proxy: TcpProxy, proxied: Settings, logs: LogReader
) -> None:
    await proxy.stop()
    async with running(create_app(proxied)) as client:
        assert "database_unavailable_at_startup" in [event["message"] for event in logs()]
        assert await status(client, "/health/live") == 200
        assert await status(client, "/health/ready") == 503
        await proxy.start()
        assert await status(client, "/health/ready") == 200


async def test_a_connection_that_opens_slowly_is_kept_for_the_next_probe(
    proxy: TcpProxy, proxied: Settings
) -> None:
    """Otherwise a process that needs longer than one probe to connect is never ready."""
    proxy.stall()
    settings = proxied.model_copy(update={"database_health_timeout_seconds": 2})
    app = create_app(settings)
    async with running(app) as client:
        attempt = app.state.database._running_check
        assert await status(client, "/health/ready") == 503
        proxy.resume()
        assert await attempt is None  # it succeeded, although both callers had given up
        assert await status(client, "/health/ready") == 200


async def test_failures_reveal_nothing_about_the_database(
    proxy: TcpProxy, proxied: Settings, logs: LogReader
) -> None:
    await proxy.stop()
    async with running(create_app(proxied)) as client:
        body = (await client.get("/health/ready")).text
    url = proxied.sqlalchemy_url
    for internal in (str(url.host), "neon", "navis_test", "psycopg", "postgres"):
        assert internal not in body
    (event,) = [event for event in logs() if event["message"] == "request_failed"]
    assert event["error_type"] == "OperationalError"
    (probe,) = [event for event in logs() if event["message"] == "request_completed"]
    assert probe["severity"] == "info"  # only successful probes are hidden at debug level
    assert url.password is not None
    assert str(url.password) not in str(logs())


async def test_a_login_that_bypasses_isolation_is_never_ready(
    unsafe: Settings, logs: LogReader
) -> None:
    async with running(create_app(unsafe)) as client:
        response = await client.get("/health/ready")
        assert await status(client, "/health/live") == 200
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert "row-level" not in response.text
    startup, probe = [event for event in logs() if "exception" in event]
    assert startup["message"] == "database_unavailable_at_startup"
    assert startup["exception"][-1]["type"] == "UnsafeDatabaseRoleError"
    assert probe["error_type"] == "UnsafeDatabaseRoleError"


async def test_readiness_follows_the_privileges_of_the_login(
    settings: Settings, runtime_role: RuntimeRole, admin: psycopg.Connection
) -> None:
    alter = sql.SQL("ALTER ROLE {} {}")
    login = sql.Identifier(runtime_role.login)
    async with running(create_app(settings)) as client:
        assert await status(client, "/health/ready") == 200
        try:
            admin.execute(alter.format(login, sql.SQL("BYPASSRLS")))
            assert await status(client, "/health/ready") == 503
        finally:
            admin.execute(alter.format(login, sql.SQL("NOBYPASSRLS")))
        assert await status(client, "/health/ready") == 200


@pytest.mark.parametrize("failure", ["down", "silent", "pool exhausted"])
async def test_requests_get_503_while_the_database_is_unavailable_and_then_recover(
    proxy: TcpProxy, proxied: Settings, failure: str
) -> None:
    app = create_app(
        proxied.model_copy(
            update={
                "database_pool_size": 1,
                "database_max_overflow": 0,
                "database_pool_timeout_seconds": 0.3,
                "database_statement_timeout_ms": 2000,
            }
        )
    )

    @app.get("/read")
    async def read(session: SessionDep) -> int:
        return await session.scalar(text("SELECT 1")) or 0

    async with running(app) as client:
        assert await status(client, "/read") == 200

        async with app.state.database.session() as other:
            if failure == "down":
                await proxy.stop()
            elif failure == "silent":
                proxy.stall()
            else:
                await other.execute(text("SELECT 1"))
            # At most one unanswered statement and one attempt to reconnect.
            async with asyncio.timeout(3 + proxied.database_connect_timeout_seconds):
                response = await client.get("/read")
            assert response.status_code == 503
            assert response.json()["code"] == "service_unavailable"

        if failure == "down":
            await proxy.start()
        proxy.resume()
        assert await status(client, "/read") == 200


async def test_a_statement_that_runs_too_long_is_not_reported_as_an_outage(
    proxied: Settings,
) -> None:
    app = create_app(proxied.model_copy(update={"database_statement_timeout_ms": 100}))

    @app.get("/slow")
    async def slow(session: SessionDep) -> None:
        await session.execute(text("SELECT pg_sleep(5)"))

    async with running(app) as client:
        assert await status(client, "/slow") == 500


async def test_a_transaction_left_idle_is_not_reported_as_an_outage(
    either: Settings, logs: LogReader
) -> None:
    app = create_app(either)

    @app.get("/idle")
    async def idle(session: SessionDep) -> None:
        await session.execute(
            text("SELECT set_config('idle_in_transaction_session_timeout', '50', true)")
        )
        await asyncio.sleep(0.3)
        await session.execute(text("SELECT 1"))

    async with running(app) as client:
        assert await status(client, "/idle") == 500
        assert "IdleInTransactionSessionTimeout" in str(logs())
        assert await status(client, "/health/ready") == 200


async def test_readiness_reports_the_database_even_when_requests_use_every_connection(
    proxy: TcpProxy, proxied: Settings
) -> None:
    settings = proxied.model_copy(
        update={
            "database_pool_size": 1,
            "database_max_overflow": 0,
            "database_pool_timeout_seconds": 0.2,
        }
    )
    app = create_app(settings)

    @app.get("/read")
    async def read(session: SessionDep) -> int:
        return await session.scalar(text("SELECT 1")) or 0

    async with running(app) as client:
        async with app.state.database.session() as busy:
            await busy.execute(text("SELECT 1"))
            assert await status(client, "/read") == 503

            # Many probes at once still share one extra connection.
            probes = await asyncio.gather(*(client.get("/health/ready") for _ in range(50)))
            assert {probe.status_code for probe in probes} == {200}
            assert proxy.open_connections == 2

            # A real outage is noticed although the pool is just as busy.
            proxy.stall()
            started = time.perf_counter()
            probes = await asyncio.gather(*(client.get("/health/ready") for _ in range(50)))
            assert {probe.status_code for probe in probes} == {503}
            assert time.perf_counter() - started < PATIENCE
            proxy.resume()
            assert await status(client, "/health/ready") == 200
        assert await status(client, "/read") == 200


async def test_checks_that_arrive_together_share_one_query(proxied: Settings) -> None:
    statements: list[str] = []

    def record(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    async with running(create_app(proxied)) as client:
        event.listen(Engine, "before_cursor_execute", record)
        try:
            probes = await asyncio.gather(*(client.get("/health/ready") for _ in range(50)))
        finally:
            event.remove(Engine, "before_cursor_execute", record)
    assert {probe.status_code for probe in probes} == {200}
    assert 1 <= len(statements) < 5


async def test_a_check_runs_its_query_without_a_transaction(
    direct: Settings, admin: psycopg.Connection
) -> None:
    """A transaction doubles the round trips, which can fail a check of a distant database."""
    database = Database(direct)
    try:
        await database.check()
        last_statements = admin.execute(
            "SELECT query FROM pg_stat_activity "
            "WHERE application_name = %s AND datname = current_database()",
            [direct.service_name],
        ).fetchall()
    finally:
        await database.close()
    ((statement,),) = last_statements
    assert "pg_roles" in statement  # not COMMIT or ROLLBACK


async def test_a_caller_that_gives_up_does_not_disturb_the_shared_check(
    proxy: TcpProxy, proxied: Settings
) -> None:
    app = create_app(proxied)
    async with running(app) as client:
        proxy.stall()
        impatient = asyncio.create_task(app.state.database.check())
        patient = asyncio.create_task(client.get("/health/ready"))
        await asyncio.sleep(0.1)
        impatient.cancel()
        proxy.resume()
        assert (await patient).status_code == 200
        with pytest.raises(asyncio.CancelledError):
            await impatient


async def test_shutdown_during_a_silent_probe_is_bounded_and_final(
    proxy: TcpProxy, proxied: Settings
) -> None:
    existing_tasks = asyncio.all_tasks()
    database = Database(proxied)
    await database.check()
    proxy.stall()
    probe = asyncio.create_task(database.check())
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await asyncio.gather(database.close(), database.close())
    assert time.monotonic() - started < 2
    with pytest.raises(asyncio.CancelledError):
        await probe
    with pytest.raises(DatabaseUnavailableError):
        await database.check()
    with pytest.raises(RuntimeError, match="closed"):
        database.session()
    proxy.resume()
    for _ in range(40):
        if proxy.open_connections == 0:
            break
        await asyncio.sleep(0.025)
    assert proxy.open_connections == 0
    await proxy.stop()
    await asyncio.sleep(0)
    assert not asyncio.all_tasks() - existing_tasks


async def test_cancelled_shutdown_waiter_does_not_abandon_cleanup(
    proxy: TcpProxy, proxied: Settings
) -> None:
    database = Database(proxied)
    await database.check()
    proxy.stall()
    probe = asyncio.create_task(database.check())
    await asyncio.sleep(0.05)
    closer = asyncio.create_task(database.close())
    await asyncio.sleep(0)
    closer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closer
    await database.close()
    with pytest.raises(asyncio.CancelledError):
        await probe


@pytest.mark.parametrize(("failure", "saved"), [("request lost", 0), ("answer lost", 1)])
async def test_a_commit_without_an_answer_is_not_reported_as_safe_to_retry(
    proxy: TcpProxy,
    proxied: Settings,
    notes: psycopg.Connection,
    logs: LogReader,
    failure: str,
    saved: int,
) -> None:
    """503 invites a retry, but the server may have committed."""
    app = create_app(
        proxied.model_copy(
            update={"database_pool_timeout_seconds": 0.3, "database_statement_timeout_ms": 2000}
        )
    )

    @app.post("/notes")
    async def add(session: SessionDep) -> None:
        async with session.begin():
            await session.execute(text("INSERT INTO notes (body) VALUES ('x')"))
            if failure == "answer lost":
                proxy.withhold_answers()
            else:
                await proxy.stop()

    @app.get("/read")
    async def read(session: SessionDep) -> int:
        return await session.scalar(text("SELECT count(*) FROM notes")) or 0

    async with running(app) as client:
        response = await client.post("/notes")
        assert response.status_code == 500
        assert "CommitOutcomeUnknownError" in str(logs())
        # Asked directly, while the application still has no answer.
        assert notes.execute("SELECT count(*) FROM notes").fetchone() == (saved,)
        if failure == "request lost":
            await proxy.start()
        proxy.resume()
        assert (await client.get("/read")).json() == saved


async def test_a_commit_that_postgresql_rejects_is_rolled_back(
    proxied: Settings, notes: psycopg.Connection
) -> None:
    app = create_app(proxied)
    notes.execute(
        "ALTER TABLE notes ADD CONSTRAINT later UNIQUE (body) DEFERRABLE INITIALLY DEFERRED, "
        "DROP CONSTRAINT notes_pkey"
    )

    @app.post("/notes")
    async def add(session: SessionDep) -> None:
        async with session.begin():
            await session.execute(text("INSERT INTO notes (body) VALUES ('x'), ('x')"))

    async with running(app) as client:
        assert await status(client, "/health/ready") == 200
        assert (await client.post("/notes")).status_code == 500
    assert notes.execute("SELECT count(*) FROM notes").fetchone() == (0,)
