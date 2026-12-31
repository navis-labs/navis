import os
from collections.abc import AsyncGenerator, Iterator
from io import StringIO
from pathlib import Path
from typing import Any, NoReturn
from uuid import uuid4

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import Engine, event

from navis.app.factory import create_app
from navis.platform.config import Settings
from navis.platform.database import Database
from tests.support.app import UNREACHABLE_DATABASE_URL, make_settings, running
from tests.support.connection import SharedConnection
from tests.support.neon import (
    Branch,
    UnsafeTestDatabaseError,
    create_test_database,
    disposable_branch,
    pooled,
)
from tests.support.oidc import FakeProvider, oidc_settings, running_provider
from tests.support.people import Meet, Northwind, found, join, meeting
from tests.support.proxy import TcpProxy
from tests.support.runtime_role import (
    MIGRATION_ROLE,
    OPERATOR_GROUP,
    RUNTIME_GROUP,
    RuntimeRole,
    migration_login,
    restricted_login,
)
from tests.support.tenancy import CREATE_TENANT_NOTES, TENANT_NOTES

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


@pytest.fixture(scope="session")
def branch() -> Iterator[Branch]:
    """A Neon branch that exists only for this run."""
    try:
        with disposable_branch(os.environ) as branch:
            yield branch
    except (UnsafeTestDatabaseError, httpx.HTTPError) as error:
        stop(error)


@pytest.fixture(scope="session", autouse=True)
def database_url(branch: Branch) -> str:
    """The direct endpoint of an empty database that the tests may erase."""
    try:
        return create_test_database(branch)
    except (UnsafeTestDatabaseError, psycopg.Error) as error:
        stop(error)


def stop(error: Exception) -> NoReturn:
    # Other errors may quote the URL, so only ours are shown.
    reason = str(error) if isinstance(error, UnsafeTestDatabaseError) else type(error).__name__
    pytest.exit(f"No Neon test branch: {reason}. See docs/development/testing.md.", returncode=1)


@pytest.fixture(scope="session")
def admin_connection(database_url: str) -> Iterator[SharedConnection]:
    connection = SharedConnection(database_url)
    yield connection
    connection.close()


@pytest.fixture(scope="session", autouse=True)
def migration_url(admin_connection: SharedConnection) -> Iterator[str]:
    with migration_login(admin_connection) as url:
        yield url


@pytest.fixture(scope="session", autouse=True)
def runtime_role(admin_connection: SharedConnection) -> Iterator[RuntimeRole]:
    """Migrations grant privileges to this group, so it must exist before any of them runs."""
    with restricted_login(admin_connection, group=RUNTIME_GROUP) as role:
        yield role


@pytest.fixture(scope="session", autouse=True)
def operator_role(admin_connection: SharedConnection) -> Iterator[RuntimeRole]:
    """For bootstrap and recovery. Migrations grant privileges to this group too."""
    with restricted_login(admin_connection, group=OPERATOR_GROUP) as role:
        yield role


@pytest.fixture(scope="session")
def migration_connection(migration_url: str) -> Iterator[SharedConnection]:
    connection = SharedConnection(migration_url)
    yield connection
    connection.close()


@pytest.fixture
def admin(admin_connection: SharedConnection) -> psycopg.Connection:
    """An independent connection, for observing the application from outside."""
    return admin_connection.get()


@pytest.fixture
def empty_database(admin: psycopg.Connection) -> psycopg.Connection:
    admin.execute("DROP SCHEMA public CASCADE")
    admin.execute(
        sql.SQL("CREATE SCHEMA public AUTHORIZATION {}").format(sql.Identifier(MIGRATION_ROLE))
    )
    return admin


@pytest.fixture
def settings(runtime_role: RuntimeRole, migration_url: str) -> Settings:
    """As in production: each endpoint with the login that ADR 0006 gives it."""
    return make_settings(
        database_url=pooled(runtime_role.url),
        direct_database_url=migration_url,
        # Tests find their own connections in the server by this name. The pooler keeps
        # connections of earlier tests open, so a shared name would find those too.
        service_name=f"navis-test-{uuid4().hex}",
        # Opening a connection to a distant region can take several seconds.
        database_health_timeout_seconds=10,
    )


@pytest.fixture
def operator(settings: Settings, operator_role: RuntimeRole) -> Settings:
    return settings.model_copy(update={"database_url": SecretStr(pooled(operator_role.url))})


@pytest.fixture
def direct(settings: Settings, runtime_role: RuntimeRole) -> Settings:
    """Without the pooler, one client connection is exactly one server connection."""
    return settings.model_copy(update={"database_url": SecretStr(runtime_role.url)})


@pytest.fixture
def unsafe(settings: Settings, database_url: str) -> Settings:
    """A mistake: requests use Neon's default role, which bypasses isolation."""
    return settings.model_copy(update={"database_url": SecretStr(pooled(database_url))})


@pytest.fixture(params=["pooled", "direct"])
def either(request: pytest.FixtureRequest) -> Settings:
    """For behaviour that must be the same through both endpoints."""
    return request.getfixturevalue("settings" if request.param == "pooled" else "direct")


@pytest.fixture
async def database(settings: Settings) -> AsyncGenerator[Database]:
    database = Database(settings)
    yield database
    await database.close()


@pytest.fixture
def notes(empty_database: psycopg.Connection) -> Iterator[psycopg.Connection]:
    """A table that exists only in tests, for exercising transactions."""
    empty_database.execute(
        sql.SQL(
            "CREATE TABLE notes (body text PRIMARY KEY);"
            "GRANT USAGE ON SCHEMA public TO {group};"
            "GRANT SELECT, INSERT ON notes TO {group}"
        ).format(group=sql.Identifier(RUNTIME_GROUP))
    )
    yield empty_database
    empty_database.execute("DROP TABLE notes")


@pytest.fixture
def tenant_notes(
    empty_database: psycopg.Connection, runtime_role: RuntimeRole
) -> Iterator[psycopg.Connection]:
    """Rows of two organizations, and the privileges that a request would need."""
    empty_database.execute(CREATE_TENANT_NOTES)
    empty_database.cursor().executemany(
        "INSERT INTO tenant_notes VALUES (%s, %s, %s)", TENANT_NOTES
    )
    empty_database.execute(
        sql.SQL(
            "GRANT USAGE ON SCHEMA public TO {group};"
            "GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_notes TO {group}"
        ).format(group=sql.Identifier(runtime_role.group))
    )
    yield empty_database
    empty_database.execute("DROP TABLE tenant_notes")


@pytest.fixture(scope="session")
def schema() -> str:
    """The SQL of every migration, as `alembic upgrade head --sql` prints it."""
    config = Config(ALEMBIC_INI, output_buffer=StringIO())
    config.attributes["settings"] = make_settings(direct_database_url=UNREACHABLE_DATABASE_URL)
    command.upgrade(config, "head", sql=True)
    assert isinstance(config.output_buffer, StringIO)
    return config.output_buffer.getvalue()


@pytest.fixture
def migrated(
    empty_database: psycopg.Connection, migration_connection: SharedConnection, schema: str
) -> psycopg.Connection:
    """The real schema, without any rows.

    Sent at once: Alembic needs about 150 round trips, which every test would wait for.
    `test_migrations.py` proves that both ways give the same schema.
    """
    migration_connection.get().execute(schema.encode())
    return empty_database


@pytest.fixture
async def proxy(settings: Settings) -> AsyncGenerator[TcpProxy]:
    """Carries every connection that SQLAlchemy opens, so that a test can break the network."""
    url = settings.sqlalchemy_url
    proxy = TcpProxy(url.host or "", url.port or 5432)
    await proxy.start()

    # Only the address changes: Neon routes, and authenticates itself, by the hostname.
    def redirect(_dialect: Any, _record: Any, _args: Any, parameters: dict[str, Any]) -> None:
        parameters.update(hostaddr="127.0.0.1", port=proxy.port)

    event.listen(Engine, "do_connect", redirect)
    yield proxy
    event.remove(Engine, "do_connect", redirect)
    await proxy.stop()


@pytest.fixture
async def provider() -> AsyncGenerator[FakeProvider]:
    async with running_provider() as provider:
        yield provider


@pytest.fixture
def login_settings(settings: Settings, provider: FakeProvider) -> Settings:
    changes = oidc_settings(provider)
    secret = SecretStr(changes["oidc_client_secret"])
    return settings.model_copy(update=changes | {"oidc_client_secret": secret})


@pytest.fixture
async def meet(
    migrated: psycopg.Connection,
    login_settings: Settings,
    provider: FakeProvider,
) -> AsyncGenerator[Meet]:
    settings = login_settings.model_copy(update={"organization_creators": "everyone"})
    async with running(create_app(settings)) as first, meeting(first, provider, migrated) as meet:
        yield meet


@pytest.fixture
def owner(migrated: psycopg.Connection) -> psycopg.Connection:
    """An operator, who sees and changes every row."""
    return migrated


@pytest.fixture
async def northwind(meet: Meet, owner: psycopg.Connection) -> Northwind:
    priya, tomas, mei, jonas = await meet.again("priya", "tomas", "mei", "jonas")
    company = found(owner, priya, "Northwind Labs")
    contoso = found(owner, jonas, "Contoso Robotics")
    join(owner, company, tomas, "admin")
    join(owner, company, mei, "member")
    return Northwind(company, priya, tomas, mei, jonas, contoso)
