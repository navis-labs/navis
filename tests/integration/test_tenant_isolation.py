"""Row-level security between two organizations, for queries that forget their own filter.

The tests assume that the server sets the right organization. Someone who can run SQL of their own
as this login could set another one, and nothing here protects against that.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import CursorResult, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.platform.config import Settings
from navis.platform.database import Database
from tests.support.neon import pooled
from tests.support.runtime_role import RuntimeRole
from tests.support.tenancy import CURRENT_ORGANIZATION, TENANT_A, TENANT_B, TENANT_NOTES

ANOTHER = {"another": TENANT_B}


async def act_for(session: AsyncSession, organization: UUID | str) -> None:
    """Set the organization until the transaction ends, like SET LOCAL."""
    await session.execute(
        text("SELECT set_config('navis.organization_id', :id, true)"), {"id": str(organization)}
    )


async def visible(session: AsyncSession) -> list[str]:
    return list(await session.scalars(text("SELECT body FROM tenant_notes ORDER BY body")))


async def affected(session: AsyncSession, statement: str, **values: object) -> int:
    result = await session.execute(text(statement), values)
    assert isinstance(result, CursorResult)
    return result.rowcount


def stored(owner: psycopg.Connection) -> list[tuple[UUID, int, str]]:
    return owner.execute("SELECT * FROM tenant_notes ORDER BY organization_id, id").fetchall()


async def assert_policy_refuses(
    database: Database, organization: UUID | str, statement: str
) -> None:
    async def attempt() -> None:
        async with database.session() as session, session.begin():
            await act_for(session, organization)
            await session.execute(text(statement), ANOTHER)

    # A missing privilege would be reported differently.
    with pytest.raises(DBAPIError, match="violates row-level security policy"):
        await attempt()


async def test_without_an_organization_nothing_is_visible(
    database: Database, tenant_notes: psycopg.Connection
) -> None:
    async with database.session() as session:
        async with session.begin():
            assert await visible(session) == []
            assert await affected(session, "DELETE FROM tenant_notes") == 0
        for organization in ("", uuid4()):
            async with session.begin():
                await act_for(session, organization)
                assert await visible(session) == []
    assert stored(tenant_notes) == TENANT_NOTES


@pytest.mark.usefixtures("tenant_notes")
@pytest.mark.parametrize("value", ["not-a-uuid", f"{TENANT_A},{TENANT_B}"])
async def test_a_malformed_organization_is_an_error(database: Database, value: str) -> None:
    async with database.session() as session:
        await act_for(session, value)
        with pytest.raises(DBAPIError, match="invalid input syntax for type uuid"):
            await visible(session)


async def test_a_tenant_reads_and_changes_its_own_rows(
    database: Database, tenant_notes: psycopg.Connection
) -> None:
    async with database.session() as session, session.begin():
        await act_for(session, TENANT_A)
        assert await visible(session) == ["a1", "a2"]
        assert await affected(session, "UPDATE tenant_notes SET body = 'new'") == 2
        assert await affected(session, "DELETE FROM tenant_notes WHERE id = 2") == 1
        insert = "INSERT INTO tenant_notes VALUES (:own, 3, 'a3')"
        assert await affected(session, insert, own=TENANT_A) == 1
    assert stored(tenant_notes) == [(TENANT_A, 1, "new"), (TENANT_A, 3, "a3"), TENANT_NOTES[2]]


async def test_a_tenant_cannot_read_or_change_rows_of_another(
    database: Database, tenant_notes: psycopg.Connection
) -> None:
    async with database.session() as session, session.begin():
        await act_for(session, TENANT_A)
        for statement in (
            "SELECT * FROM tenant_notes WHERE organization_id = :another",
            "UPDATE tenant_notes SET body = 'x' WHERE organization_id = :another",
            "DELETE FROM tenant_notes WHERE organization_id = :another",
        ):
            assert await affected(session, statement, **ANOTHER) == 0, statement
    assert stored(tenant_notes) == TENANT_NOTES


async def test_rows_cannot_be_inserted_for_another_tenant(
    database: Database, tenant_notes: psycopg.Connection
) -> None:
    insert = "INSERT INTO tenant_notes VALUES (:another, 9, 'x')"
    for organization in (TENANT_A, ""):
        await assert_policy_refuses(database, organization, insert)
    assert stored(tenant_notes) == TENANT_NOTES


async def test_rows_cannot_be_moved_to_another_tenant(
    database: Database, tenant_notes: psycopg.Connection
) -> None:
    move = "UPDATE tenant_notes SET organization_id = :another"
    # Only WITH CHECK refuses the first. The second reads the row, so USING applies as well.
    for statement in (move, f"{move} WHERE id = 2"):
        await assert_policy_refuses(database, TENANT_A, statement)
    assert stored(tenant_notes) == TENANT_NOTES


@pytest.mark.parametrize(
    ("mistake", "guarantee"),
    [
        (
            "ALTER TABLE tenant_notes DISABLE ROW LEVEL SECURITY",
            test_without_an_organization_nothing_is_visible,
        ),
        (
            "ALTER POLICY tenant ON tenant_notes USING "
            f"({CURRENT_ORGANIZATION} IS NULL OR organization_id = {CURRENT_ORGANIZATION})",
            test_without_an_organization_nothing_is_visible,
        ),
        (
            "ALTER POLICY tenant ON tenant_notes USING (true)",
            test_a_tenant_cannot_read_or_change_rows_of_another,
        ),
        (
            "ALTER POLICY tenant ON tenant_notes WITH CHECK (true)",
            test_rows_cannot_be_inserted_for_another_tenant,
        ),
        (
            "ALTER POLICY tenant ON tenant_notes WITH CHECK (true)",
            test_rows_cannot_be_moved_to_another_tenant,
        ),
    ],
)
async def test_a_broken_policy_makes_the_tests_above_fail(
    database: Database,
    tenant_notes: psycopg.Connection,
    mistake: LiteralString,
    guarantee: Callable[[Database, psycopg.Connection], Awaitable[None]],
) -> None:
    tenant_notes.execute(mistake)
    with pytest.raises((AssertionError, pytest.fail.Exception)):
        await guarantee(database, tenant_notes)


async def backend_and_rows(session: AsyncSession) -> tuple[Any, list[str]]:
    return await session.scalar(text("SELECT pg_backend_pid()")), await visible(session)


@pytest.mark.usefixtures("tenant_notes")
@pytest.mark.parametrize("ending", ["commit", "rollback"])
@pytest.mark.parametrize("endpoint", ["pooled", "direct"])
async def test_the_organization_ends_with_its_transaction(
    settings: Settings, runtime_role: RuntimeRole, endpoint: str, ending: str
) -> None:
    url = SecretStr(pooled(runtime_role.url) if endpoint == "pooled" else runtime_role.url)
    database = Database(settings.model_copy(update={"database_url": url, "database_pool_size": 1}))
    try:
        async with database.session() as session:
            await act_for(session, TENANT_A)
            backend, rows = await backend_and_rows(session)
            assert rows == ["a1", "a2"]
            await (session.commit() if ending == "commit" else session.rollback())
        async with database.session() as session:
            # The same server process, or the test would prove nothing.
            assert await backend_and_rows(session) == (backend, [])
    finally:
        await database.close()


@pytest.mark.usefixtures("tenant_notes")
def test_an_organization_set_for_the_session_would_leak(runtime_role: RuntimeRole) -> None:
    """Why the setting must be local. Direct, so that it cannot reach another test."""
    with psycopg.connect(runtime_role.url, autocommit=True) as connection:
        connection.execute("SELECT set_config('navis.organization_id', %s, false)", [str(TENANT_A)])
        assert connection.execute("SELECT * FROM tenant_notes").rowcount == 2


@pytest.mark.usefixtures("tenant_notes")
async def test_tenants_that_share_connections_never_see_each_other(settings: Settings) -> None:
    # Fewer connections than organizations, or each could keep a connection of its own.
    # They queue for them on purpose, so none may give up as a request would.
    crowded = {
        "database_pool_size": 2,
        "database_max_overflow": 0,
        "database_pool_timeout_seconds": 30,
    }
    database = Database(settings.model_copy(update=crowded))
    expected: dict[UUID | str, list[str]] = {TENANT_A: ["a1", "a2"], TENANT_B: ["b1"], "": []}
    served: dict[Any, set[UUID | str]] = {}

    async def request(organization: UUID | str) -> None:
        async with database.session() as session, session.begin():
            await act_for(session, organization)
            backend, rows = await backend_and_rows(session)
            assert rows == expected[organization]
            served.setdefault(backend, set()).add(organization)

    try:
        await asyncio.gather(*(request(organization) for organization in [*expected] * 5))
    finally:
        await database.close()
    assert any(len(organizations) > 1 for organizations in served.values()), "nothing was shared"


def test_forced_row_level_security_also_applies_to_an_owner(
    tenant_notes: psycopg.Connection,
) -> None:
    """How a migration role without BYPASSRLS experiences its own tables."""
    count = "SELECT count(*) FROM tenant_notes"
    with tenant_notes.transaction(force_rollback=True):
        tenant_notes.execute(
            "CREATE ROLE navis_test_owner NOLOGIN;"
            "GRANT navis_test_owner TO CURRENT_USER WITH SET TRUE;"
            "GRANT USAGE, CREATE ON SCHEMA public TO navis_test_owner;"
            "ALTER TABLE tenant_notes OWNER TO navis_test_owner;"
            "SET LOCAL ROLE navis_test_owner"
        )
        # A data migration that sets no organization changes nothing, and reports success.
        assert tenant_notes.execute("UPDATE tenant_notes SET body = 'x'").rowcount == 0

        # With this setting it fails instead.
        with tenant_notes.transaction(force_rollback=True):
            tenant_notes.execute("SET LOCAL row_security = off")
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                tenant_notes.execute("UPDATE tenant_notes SET body = 'x'")

        tenant_notes.execute(
            "SELECT set_config('navis.organization_id', %s, true)", [str(TENANT_A)]
        )
        assert tenant_notes.execute(count).fetchone() == (2,)

        tenant_notes.execute("ALTER TABLE tenant_notes NO FORCE ROW LEVEL SECURITY")
        assert tenant_notes.execute(count).fetchone() == (3,)
