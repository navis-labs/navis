"""What is particular to Neon: its identity, its two endpoints and its pooler."""

import asyncio
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import Engine, event, text

from navis.app.factory import create_app
from navis.platform.config import Settings
from navis.platform.database import Database, DatabaseUnavailableError, SessionDep
from tests.support.app import LogReader, running
from tests.support.neon import Branch, UnsafeTestDatabaseError, pooled, verify

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def test_only_the_provisioned_branch_is_accepted(branch: Branch) -> None:
    for other in (replace(branch, branch_id="br-other"), replace(branch, project_id="other")):
        with pytest.raises(UnsafeTestDatabaseError, match="not the provisioned test branch"):
            verify(other)


def test_a_branch_that_holds_data_is_refused(
    branch: Branch, database_url: str, notes: psycopg.Connection
) -> None:
    notes.execute("INSERT INTO notes VALUES ('kept')")
    with pytest.raises(UnsafeTestDatabaseError, match="not empty"):
        verify(replace(branch, url=database_url))
    assert notes.execute("SELECT body FROM notes").fetchone() == ("kept",)


@pytest.mark.usefixtures("empty_database")
async def test_the_application_uses_the_pooler_and_migrations_never_do(settings: Settings) -> None:
    hosts: set[str] = set()

    def record(connection: Any, _: object) -> None:
        hosts.add(getattr(connection, "driver_connection", connection).info.host)

    event.listen(Engine, "connect", record)
    try:
        async with running(create_app(settings)) as client:
            assert (await client.get("/health/ready")).status_code == 200
        assert hosts == {settings.sqlalchemy_url.host}

        hosts.clear()
        config = Config(ALEMBIC_INI)
        config.attributes["settings"] = settings
        command.upgrade(config, "head")
        assert hosts == {settings.migration_url.host}
    finally:
        event.remove(Engine, "connect", record)


def test_only_the_pooler_rejects_limits_sent_as_connection_options(database_url: str) -> None:
    """The reason why every transaction sets its own limits."""
    options = "-c statement_timeout=1000"
    with psycopg.connect(database_url, options=options) as connection:
        assert connection.execute("SHOW statement_timeout").fetchone() == ("1s",)
    with pytest.raises(psycopg.OperationalError, match="unsupported startup parameter"):
        psycopg.connect(pooled(database_url), options=options)


async def test_limits_apply_to_every_transaction_and_never_leak(
    database: Database, settings: Settings, admin: psycopg.Connection
) -> None:
    async with database.session() as session:
        for _ in range(3):
            async with session.begin():
                assert await session.scalar(text("SHOW statement_timeout")) == "30s"
                assert (
                    await session.scalar(text("SHOW idle_in_transaction_session_timeout")) == "1min"
                )
                assert await session.scalar(text("SHOW timezone")) == "UTC"

    default = admin.execute("SHOW statement_timeout").fetchone()
    assert default != ("30s",)
    # Other clients reuse the same server connections and must find them unchanged.
    for _ in range(4):
        with psycopg.connect(settings.database_url.get_secret_value()) as other:
            assert other.execute("SHOW statement_timeout").fetchone() == default


async def test_queries_survive_a_migration_that_changes_their_table(
    database: Database, notes: psycopg.Connection
) -> None:
    async def read() -> int:
        # Commits, because psycopg forgets its prepared statements after a rollback.
        async with database.session() as session, session.begin():
            return len((await session.execute(text("SELECT * FROM notes"))).keys())

    # Often enough for psycopg to have prepared the statement, if that were enabled.
    assert [await read() for _ in range(10)] == [1] * 10
    notes.execute("ALTER TABLE notes ADD COLUMN author text")
    assert [await read() for _ in range(10)] == [2] * 10


async def refusal(settings: Settings, **options: str) -> str:
    """Why a connection with these TLS options fails."""
    url = settings.sqlalchemy_url.set(drivername="postgresql", query=options)
    changed = SecretStr(url.render_as_string(hide_password=False))
    database = Database(settings.model_copy(update={"database_url": changed}))
    try:
        with pytest.raises(DatabaseUnavailableError) as caught:
            await database.check()
    finally:
        await database.close()
    return str(caught.value.__cause__)


async def test_unencrypted_connections_are_refused(settings: Settings) -> None:
    assert "connection is insecure" in await refusal(settings, sslmode="disable")


@pytest.fixture
def another_authority(tmp_path: Path) -> str:
    command = (
        "openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 "
        "-subj /CN=another-authority -keyout other.key -out other.crt"
    )
    subprocess.run(command.split(), cwd=tmp_path, check=True, capture_output=True)
    return str(tmp_path / "other.crt")


async def test_an_untrusted_certificate_is_rejected(
    settings: Settings, another_authority: str
) -> None:
    reason = await refusal(settings, sslmode="verify-full", sslrootcert=another_authority)
    assert "certificate verify failed" in reason


async def test_cancelling_stops_the_query_on_the_server(
    either: Settings, admin: psycopg.Connection
) -> None:
    """Otherwise it would keep its locks until the statement timeout."""
    database = Database(either)
    running_queries = (
        "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' "
        "AND query = 'SELECT pg_sleep(20)' AND datname = current_database()"
    )

    async def wait_for(count: int) -> None:
        for _ in range(200):
            if admin.execute(running_queries).fetchone() == (count,):
                return
            await asyncio.sleep(0.02)
        pytest.fail(f"expected {count} running queries")

    async def work() -> None:
        async with database.session() as session:
            await session.execute(text("SELECT pg_sleep(20)"))

    try:
        task = asyncio.create_task(work())
        await wait_for(1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        await wait_for(0)
    finally:
        await database.close()


@pytest.fixture
def slow_commits(notes: psycopg.Connection) -> psycopg.Connection:
    """Makes COMMIT on `notes` take a while, so that a test can interrupt it."""
    notes.execute(
        "CREATE OR REPLACE FUNCTION pause() RETURNS trigger LANGUAGE plpgsql "
        "AS 'BEGIN PERFORM pg_sleep(5); RETURN NULL; END'"
    )
    notes.execute(
        "CREATE CONSTRAINT TRIGGER slow AFTER INSERT ON notes DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION pause()"
    )
    return notes


async def write_and_terminate(settings: Settings, admin: psycopg.Connection, during: str) -> int:
    """Return the status of a request whose server process is ended during a statement."""
    app = create_app(settings)

    @app.post("/notes")
    async def add(session: SessionDep) -> None:
        async with session.begin():
            await session.execute(text("INSERT INTO notes (body) VALUES ('customer-text')"))
            if during != "COMMIT":
                await session.execute(text(during))

    terminate = (
        "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
        "WHERE state = 'active' AND query = %s AND datname = current_database()"
    )
    async with running(app) as client:
        request = asyncio.create_task(client.post("/notes"))
        for _ in range(200):
            if admin.execute(terminate, [during]).fetchone() != (0,):
                break
            await asyncio.sleep(0.02)
        status = (await request).status_code
        assert (await client.get("/health/ready")).status_code == 200
        assert app.state.database._engine.pool.checkedout() == 0
    return status


async def test_a_server_that_ends_during_a_statement_is_an_outage(
    either: Settings, notes: psycopg.Connection
) -> None:
    assert await write_and_terminate(either, notes, during="SELECT pg_sleep(5)") == 503
    assert notes.execute("SELECT count(*) FROM notes").fetchone() == (0,)


async def test_a_server_that_ends_during_a_commit_is_never_an_outage(
    either: Settings, slow_commits: psycopg.Connection, logs: LogReader
) -> None:
    assert await write_and_terminate(either, slow_commits, during="COMMIT") == 500
    assert "CommitOutcomeUnknownError" in str(logs())
    assert "customer-text" not in str(logs())
