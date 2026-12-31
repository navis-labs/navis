"""Identity and organization isolation on the real schema, as the restricted login.

`stored` and the changes made through `people` use Neon's default role, which sees everything.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import timedelta
from hashlib import sha256
from typing import Any, LiteralString
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import DBAPIError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.api import (
    AccessContext,
    LastOwnerError,
    MemberNotEligibleError,
    MemberNotFoundError,
    MembershipStatus,
    OrganizationAccessDeniedError,
    OrganizationId,
    OrganizationKind,
    OrganizationMembership,
    Permission,
    PermissionDeniedError,
    PrincipalId,
    Role,
    authenticate_agent,
    authenticate_credential,
    authorize,
    create_invitation,
    get_agent_name,
    get_organization,
    issue_credential,
    issue_human_credential,
    list_agents,
    list_credentials,
    list_human_credentials,
    list_invitations,
    list_members,
    list_memberships,
    register_agent,
    rename_organization,
    tenant_transaction,
    update_membership,
)
from navis.platform.config import Settings
from navis.platform.database import Database, UnsafeDatabaseRoleError
from tests.support.people import until_waiting
from tests.support.runtime_role import RuntimeRole


def principal(number: int) -> PrincipalId:
    return PrincipalId(UUID(int=number))


OLIVIA, ADAM, MIA, SAM, DORA, BEN, AGENT = (principal(number) for number in range(1, 8))
ACME, BETA, HOME = (OrganizationId(UUID(int=number)) for number in range(101, 104))
UNKNOWN = OrganizationId(UUID(int=999))
TABLES = ("principals", "human_identities", "organizations", "memberships")

PRINCIPALS = [
    (OLIVIA, "human", "active"),
    (ADAM, "human", "active"),
    (MIA, "human", "active"),
    (SAM, "human", "active"),
    (DORA, "human", "disabled"),
    (BEN, "human", "active"),
    (AGENT, "agent", "active"),
]
HUMANS = [
    (OLIVIA, "Olivia"),
    (ADAM, "Adam"),
    (MIA, "Mia"),
    (SAM, "Sam"),
    (DORA, "Dora"),
    (BEN, "Ben"),
]
ORGANIZATIONS = [(ACME, "shared", "Acme"), (BETA, "shared", "Beta"), (HOME, "personal", "Home")]
MEMBERSHIPS = [
    (ACME, OLIVIA, "owner", "active"),
    (ACME, ADAM, "admin", "active"),
    (ACME, MIA, "member", "active"),
    (ACME, SAM, "member", "suspended"),
    (ACME, DORA, "admin", "active"),
    (BETA, MIA, "admin", "active"),
    (BETA, BEN, "owner", "active"),
    (HOME, OLIVIA, "owner", "active"),
]


@pytest.fixture
def people(migrated: psycopg.Connection) -> psycopg.Connection:
    with migrated.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO principals (id, kind, status) VALUES (%s, %s, %s)", PRINCIPALS
        )
        cursor.executemany("INSERT INTO human_identities VALUES (%s, 'human', %s)", HUMANS)
        cursor.executemany(
            "INSERT INTO organizations (id, kind, name) VALUES (%s, %s, %s)", ORGANIZATIONS
        )
        cursor.executemany(
            "INSERT INTO memberships (organization_id, principal_id, role, status) "
            "VALUES (%s, %s, %s, %s)",
            MEMBERSHIPS,
        )
    return migrated


@pytest.fixture
async def session(
    people: psycopg.Connection,  # noqa: ARG001, fills the tables
    database: Database,
) -> AsyncGenerator[AsyncSession]:
    async with database.session() as session:
        yield session


def stored(owner: psycopg.Connection) -> tuple[list[tuple[str]], list[tuple[UUID, UUID, str, str]]]:
    names = owner.execute("SELECT name FROM organizations ORDER BY id").fetchall()
    memberships = owner.execute(
        "SELECT organization_id, principal_id, role, status FROM memberships "
        "ORDER BY organization_id, principal_id"
    ).fetchall()
    return names, memberships


UNCHANGED = ([(name,) for _, _, name in ORGANIZATIONS], MEMBERSHIPS)


async def visible(session: AsyncSession) -> dict[str, int]:
    """What a query that forgets every filter returns."""
    return {
        table: await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0  # noqa: S608
        for table in TABLES
    }


async def set_context(session: AsyncSession, **values: UUID) -> None:
    """Bypass the application, to test what the database refuses by itself."""
    for name, value in values.items():
        await session.execute(
            text("SELECT set_config(:name, :value, true)"),
            {"name": f"navis.{name}", "value": str(value)},
        )


# Before an organization is chosen


async def test_a_principal_discovers_only_organizations_that_it_can_enter(
    session: AsyncSession,
) -> None:
    assert await list_memberships(session, OLIVIA, limit=10) == [
        OrganizationMembership(ACME, "Acme", OrganizationKind.SHARED, Role.OWNER),
        OrganizationMembership(HOME, "Home", OrganizationKind.PERSONAL, Role.OWNER),
    ]
    (first,) = await list_memberships(session, OLIVIA, limit=1)
    (second,) = await list_memberships(session, OLIVIA, limit=1, after=first.organization_id)
    assert (first.name, second.name) == ("Acme", "Home")
    for excluded in (SAM, DORA, AGENT, principal(99)):
        assert await list_memberships(session, excluded, limit=10) == []


async def test_discovery_shows_nothing_about_anyone_else(session: AsyncSession) -> None:
    async with session.begin():
        await set_context(session, principal_id=MIA)
        assert await visible(session) == {
            "principals": 1,
            "human_identities": 1,
            "organizations": 2,
            "memberships": 2,
        }


@pytest.mark.parametrize(
    ("principal_id", "organization_id"),
    [
        pytest.param(BEN, ACME, id="not a member"),
        pytest.param(SAM, ACME, id="suspended membership"),
        pytest.param(DORA, ACME, id="disabled principal"),
        pytest.param(OLIVIA, UNKNOWN, id="no such organization"),
        pytest.param(principal(99), ACME, id="no such principal"),
    ],
)
async def test_access_is_refused(
    session: AsyncSession, principal_id: PrincipalId, organization_id: OrganizationId
) -> None:
    with pytest.raises(OrganizationAccessDeniedError):
        await authorize(session, principal_id, organization_id)
    # The database is asked again, so a context that did not come from `authorize` is useless.
    for role in Role:
        forged = AccessContext(principal_id, organization_id, role)
        with pytest.raises(OrganizationAccessDeniedError):
            await get_organization(session, forged)


# Inside an organization


async def test_a_member_reads_its_organization_and_colleagues(session: AsyncSession) -> None:
    access = await authorize(session, MIA, ACME)
    assert access == AccessContext(MIA, ACME, Role.MEMBER)
    assert (await get_organization(session, access)).name == "Acme"

    first = await list_members(session, access, limit=3)
    rest = await list_members(session, access, limit=3, after=first[-1].principal_id)
    assert [member.display_name for member in first] == ["Olivia", "Adam", "Mia"]
    assert [member.display_name for member in rest] == ["Sam", "Dora"]
    assert rest[0].status is MembershipStatus.SUSPENDED


async def test_a_query_without_a_filter_sees_only_the_chosen_organization(
    session: AsyncSession,
) -> None:
    """Mia belongs to both, and one session serves both in turn."""
    for organization_id, members in ((ACME, 5), (BETA, 2)):
        access = await authorize(session, MIA, organization_id)
        async with tenant_transaction(session, access):
            assert await visible(session) == {
                "principals": members,
                "human_identities": members,
                "organizations": 1,
                "memberships": members,
            }
            assert await session.scalar(text("SELECT id FROM organizations")) == organization_id
    async with session.begin():
        assert set((await visible(session)).values()) == {0}


async def test_without_a_complete_context_the_database_shows_no_content(
    session: AsyncSession,
) -> None:
    async with session.begin():
        assert set((await visible(session)).values()) == {0}
    async with session.begin():
        await set_context(session, organization_id=ACME)
        seen = await visible(session)
        assert (seen["organizations"], seen["human_identities"]) == (0, 0)
    for outsider in (BEN, SAM, DORA):
        async with session.begin():
            await set_context(session, organization_id=ACME, principal_id=outsider)
            seen = await visible(session)
            assert (seen["organizations"], seen["human_identities"]) == (0, 1)  # its own identity


@pytest.mark.parametrize("value", ["not-a-uuid", f"{ACME},{BETA}"])
async def test_a_malformed_organization_is_an_error(session: AsyncSession, value: str) -> None:
    await session.execute(
        text("SELECT set_config('navis.organization_id', :value, true)"), {"value": value}
    )
    with pytest.raises(DBAPIError, match="invalid input syntax for type uuid"):
        await visible(session)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE memberships SET status = 'suspended' WHERE principal_id = %s",
        "UPDATE memberships SET role = 'member' WHERE principal_id = %s",
        "DELETE FROM memberships WHERE principal_id = %s",
        "UPDATE principals SET status = 'disabled' WHERE id = %s",
    ],
)
async def test_access_ends_as_soon_as_the_membership_changes(
    session: AsyncSession, people: psycopg.Connection, change: str
) -> None:
    access = await authorize(session, ADAM, ACME)
    people.execute(change.encode(), [ADAM])
    with pytest.raises(OrganizationAccessDeniedError):
        await rename_organization(session, access, "Taken over")
    assert stored(people)[0] == UNCHANGED[0]


# Roles


async def test_admins_and_owners_rename_only_their_organization(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    await rename_organization(session, await authorize(session, ADAM, ACME), "Acme Ltd")
    await rename_organization(session, await authorize(session, OLIVIA, HOME), "My home")
    assert stored(people)[0] == [("Acme Ltd",), ("Beta",), ("My home",)]


async def test_an_admin_manages_members_but_not_owners(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    admin = await authorize(session, ADAM, ACME)
    for target, role in ((OLIVIA, Role.MEMBER), (ADAM, Role.OWNER), (MIA, Role.OWNER)):
        with pytest.raises(PermissionDeniedError):
            await update_membership(session, admin, target, role=role)
    with pytest.raises(PermissionDeniedError):
        await update_membership(session, admin, OLIVIA, status=MembershipStatus.SUSPENDED)
    with pytest.raises(MemberNotFoundError):
        await update_membership(session, admin, BEN, role=Role.MEMBER)
    assert stored(people) == UNCHANGED

    await update_membership(session, admin, MIA, status=MembershipStatus.SUSPENDED)
    await update_membership(session, admin, SAM, role=Role.ADMIN, status=MembershipStatus.ACTIVE)
    memberships = stored(people)[1]
    assert (ACME, MIA, "member", "suspended") in memberships
    assert (ACME, SAM, "admin", "active") in memberships
    assert (BETA, MIA, "admin", "active") in memberships


async def test_the_database_also_enforces_roles(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    async def affected(statement: str, actor: PrincipalId) -> int:
        async with session.begin():
            await set_context(session, organization_id=ACME, principal_id=actor)
            return len((await session.execute(text(f"{statement} RETURNING 1"))).all())

    demote = "UPDATE memberships SET role = 'member' WHERE role = 'owner'"
    promote = "UPDATE memberships SET role = 'owner' WHERE role = 'member'"
    assert await affected("UPDATE organizations SET name = 'x'", MIA) == 0
    assert await affected(promote, MIA) == 0
    assert await affected(demote, ADAM) == 0
    with pytest.raises(DBAPIError, match="violates row-level security policy"):
        await affected(promote, ADAM)
    assert stored(people) == UNCHANGED


async def test_an_organization_keeps_an_active_owner(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    owner = await authorize(session, OLIVIA, ACME)
    with pytest.raises(LastOwnerError):
        await update_membership(session, owner, OLIVIA, role=Role.MEMBER)
    with pytest.raises(LastOwnerError):
        await update_membership(session, owner, OLIVIA, status=MembershipStatus.SUSPENDED)
    assert stored(people) == UNCHANGED

    # An owner whose identity is disabled cannot act, so it does not count.
    with pytest.raises(MemberNotEligibleError):
        await update_membership(session, owner, DORA, role=Role.OWNER)
    with pytest.raises(MemberNotEligibleError):
        await update_membership(session, owner, SAM, role=Role.OWNER)
    people.execute("UPDATE memberships SET role = 'owner' WHERE principal_id = %s", [DORA])
    with pytest.raises(LastOwnerError):
        await update_membership(session, owner, OLIVIA, role=Role.MEMBER)

    await update_membership(session, owner, ADAM, role=Role.OWNER)
    await update_membership(session, owner, OLIVIA, role=Role.MEMBER)
    assert (ACME, OLIVIA, "member", "active") in stored(people)[1]


async def test_a_change_is_refused_if_its_author_is_demoted_while_it_waits(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    admin = await authorize(session, ADAM, ACME)
    with people.transaction():
        people.execute("SELECT FROM organizations WHERE id = %s FOR UPDATE", [ACME])
        change = asyncio.create_task(update_membership(session, admin, MIA, role=Role.ADMIN))
        await until_waiting(people, 1)
        people.execute("UPDATE memberships SET role = 'member' WHERE principal_id = %s", [ADAM])
    with pytest.raises(OrganizationAccessDeniedError):
        await change
    assert (ACME, MIA, "member", "active") in stored(people)[1]


async def test_two_owners_cannot_remove_each_other_at_once(
    session: AsyncSession, people: psycopg.Connection, settings: Settings
) -> None:
    """Even in two processes, which share nothing but the database."""
    people.execute("UPDATE memberships SET role = 'owner' WHERE principal_id = %s", [ADAM])
    olivia, adam = [await authorize(session, someone, ACME) for someone in (OLIVIA, ADAM)]

    async def demote(actor: AccessContext, target: PrincipalId) -> None:
        process = Database(settings)
        try:
            async with process.session() as own:
                await update_membership(own, actor, target, role=Role.MEMBER)
        finally:
            await process.close()

    # Both are verified as owners and then wait for the same row, before either changes anything.
    with people.transaction():
        people.execute("SELECT FROM organizations WHERE id = %s FOR UPDATE", [ACME])
        attempts = asyncio.gather(
            demote(olivia, ADAM), demote(adam, OLIVIA), return_exceptions=True
        )
        await until_waiting(people, 2)
    outcomes = await attempts
    assert outcomes.count(None) == 1
    owners = [row for row in stored(people)[1] if row[0] == ACME and row[2] == "owner"]
    assert len(owners) == 1


# Efficiency

OTHER_TENANTS = """
INSERT INTO principals (id, kind, status)
SELECT ('00000000-0000-0000-0001-' || lpad(n::text, 12, '0'))::uuid, 'human', 'active'
FROM generate_series(1, 10000) AS n;
INSERT INTO human_identities
SELECT id, 'human', 'Someone' FROM principals WHERE id >= '00000000-0000-0000-0001-000000000000';
INSERT INTO organizations (id, kind, name)
SELECT ('00000000-0000-0000-0002-' || lpad(n::text, 12, '0'))::uuid, 'shared', 'Other'
FROM generate_series(0, 999) AS n;
INSERT INTO memberships (organization_id, principal_id, role, status)
SELECT ('00000000-0000-0000-0002-' || lpad((n % 1000)::text, 12, '0'))::uuid,
       ('00000000-0000-0000-0001-' || lpad(n::text, 12, '0'))::uuid, 'member', 'active'
FROM generate_series(1, 10000) AS n;
INSERT INTO invitations (organization_id, digest, email, role, invited_by, expires_at)
SELECT organization_id, sha256(principal_id::text::bytea), principal_id || '@example.com',
       'member', principal_id, now() + interval '1 day'
FROM memberships WHERE principal_id >= '00000000-0000-0000-0001-000000000000';
INSERT INTO principals (id, kind, status)
SELECT ('00000000-0000-0000-0003-' || right(principal_id::text, 12))::uuid, 'agent', 'active'
FROM memberships WHERE principal_id >= '00000000-0000-0000-0001-000000000000';
INSERT INTO agents
    (principal_id, kind, organization_id, name, permissions, sponsor_id, created_by)
SELECT ('00000000-0000-0000-0003-' || right(principal_id::text, 12))::uuid, 'agent',
       organization_id, 'Someone''s agent', '{}', principal_id, principal_id
FROM memberships WHERE principal_id >= '00000000-0000-0000-0001-000000000000';
INSERT INTO agent_credentials
    (id, organization_id, agent_id, digest, permissions, issued_by, issuer_epoch, expires_at)
SELECT principal_id, organization_id, principal_id, sha256(principal_id::text::bytea), '{}',
       created_by, 0, now() + interval '1 day'
FROM agents;
INSERT INTO human_credentials (id, principal_id, organization_id, digest, permissions,
                               principal_epoch, membership_epoch, expires_at)
SELECT principal_id, principal_id, organization_id, sha256(principal_id::text::bytea), '{}',
       0, 0, now() + interval '1 day'
FROM memberships WHERE principal_id >= '00000000-0000-0000-0001-000000000000';
"""


@pytest.mark.parametrize("half", [0, 1])  # of the operations, because a test may take a minute
async def test_operations_use_indexes_and_a_fixed_number_of_statements(
    session: AsyncSession, people: psycopg.Connection, half: int
) -> None:
    people.execute(OTHER_TENANTS)
    people.execute(
        "ANALYZE principals, human_identities, organizations, memberships, invitations, agents, "
        "agent_credentials, human_credentials"
    )
    owner = await authorize(session, OLIVIA, ACME)
    agent = await register_agent(session, owner, name="Release bot", permissions=set())
    _, token = await issue_credential(
        session, owner, agent.id, permissions=set(), lifetime=timedelta(days=1)
    )
    scope, day = {Permission.READ_ORGANIZATION}, timedelta(days=1)
    _, human_token = await issue_human_credential(session, owner, permissions=scope, lifetime=day)
    presented = await authenticate_credential(session, human_token)
    bot = await authenticate_agent(session, token)
    operations: dict[str, tuple[Callable[[], Awaitable[object]], int]] = {
        "list_memberships": (lambda: list_memberships(session, OLIVIA, limit=50), 1),
        "authorize": (lambda: authorize(session, OLIVIA, ACME), 0),
        "get_organization": (lambda: get_organization(session, owner), 1),
        "list_members": (lambda: list_members(session, owner, limit=50), 1),
        "rename_organization": (lambda: rename_organization(session, owner, "Acme Ltd"), 5),
        "update_membership": (lambda: update_membership(session, owner, MIA, role=Role.ADMIN), 5),
        "list_invitations": (lambda: list_invitations(session, owner, limit=50), 1),
        "create_invitation": (
            lambda: create_invitation(
                session, owner, role=Role.MEMBER, lifetime=timedelta(days=1), recipient_id=BEN
            ),
            6,
        ),
        "list_agents": (lambda: list_agents(session, owner, limit=50), 1),
        "issue_credential": (
            lambda: issue_credential(
                session, owner, agent.id, permissions=set(), lifetime=timedelta(days=1)
            ),
            6,
        ),
        "list_credentials": (lambda: list_credentials(session, owner, agent.id, limit=50), 1),
        "authenticate_agent": (lambda: authenticate_agent(session, token), 1),
        "get_agent_name": (lambda: get_agent_name(session, bot), 1),
        "authenticate_credential": (lambda: authenticate_credential(session, human_token), 1),
        "get_organization with a credential": (lambda: get_organization(session, presented), 1),
        "list_human_credentials": (lambda: list_human_credentials(session, owner, limit=50), 1),
        "issue_human_credential": (
            lambda: issue_human_credential(session, owner, permissions=scope, lifetime=day),
            5,
        ),
    }
    captured: list[tuple[str, str, Any]] = []
    for name in [*operations][half::2]:
        operation, expected = operations[name]
        statements: list[tuple[str, Any]] = []

        def record(
            _connection: Any, _cursor: Any, statement: str, parameters: Any, *_: Any
        ) -> None:
            statements.append((statement, parameters))  # noqa: B023, removed in this iteration

        event.listen(Engine, "before_cursor_execute", record)
        try:
            await operation()
        finally:
            event.remove(Engine, "before_cursor_execute", record)
        # Every transaction first sets its context. Beginning is not counted.
        assert len(statements) == 1 + expected, name
        captured += [(name, *sent) for sent in statements[1:]]

    async with tenant_transaction(session, owner):
        connection = await session.connection()
        for name, statement, parameters in captured:
            plan = await connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
            text_plan = "\n".join(plan.scalars())
            assert "Seq Scan" not in text_plan, f"{name}:\n{text_plan}"


def hire_2000_people(connection: psycopg.Connection) -> None:
    """After the statistics are taken, so that PostgreSQL still expects a small organization."""
    connection.execute("ANALYZE memberships, human_identities, principals")
    connection.execute(
        "INSERT INTO memberships (organization_id, principal_id, role, status) "
        "SELECT %s, id, 'member', 'active' FROM principals "
        "WHERE kind = 'human' AND id > '00000000-0000-0000-0001-000000000000' "
        "ORDER BY id LIMIT 2000",
        [ACME],
    )


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_access_is_checked_as_fast_in_a_large_organization(
    session: AsyncSession, people: psycopg.Connection, kind: str
) -> None:
    people.execute(OTHER_TENANTS)
    hire_2000_people(people)
    owner = await authorize(session, OLIVIA, ACME)
    caller, credential, function = OLIVIA, "", "iam_current_role()"
    if kind == "agent":
        agent = await register_agent(session, owner, name="Release bot", permissions=set())
        _, token = await issue_credential(
            session, owner, agent.id, permissions=set(), lifetime=timedelta(days=1)
        )
        caller, function = agent.id, "iam_current_agent_permissions()"
        credential = sha256(token.encode()).hexdigest()
    enter = text(
        "SELECT set_config('navis.principal_id', :caller, true), "
        "set_config('navis.credential', :credential, true), "
        "set_config('navis.organization_id', :organization, true)"
    )
    async with session.begin():
        # A connection keeps the plan of its first call, which is often made before an
        # organization is chosen. PostgreSQL then expects no members at all.
        for organization in ("", str(ACME)):
            await session.execute(
                enter,
                {"caller": str(caller), "credential": credential, "organization": organization},
            )
            assert (await session.scalar(text(f"SELECT {function}")) is None) != bool(organization)
        explained = await session.scalar(
            text(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT {function}")
        )
    plan = explained[0]["Plan"]
    assert plan["Shared Hit Blocks"] + plan["Shared Read Blocks"] < 60


async def test_a_page_of_members_costs_no_more_names_in_a_large_organization(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    people.execute(OTHER_TENANTS)
    hire_2000_people(people)
    owner = await authorize(session, OLIVIA, ACME)
    captured: list[tuple[str, Any]] = []

    def record(_connection: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        captured.append((statement, parameters))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        page = await list_members(session, owner, limit=20)
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert [member.principal_id for member in page] == sorted(item.principal_id for item in page)
    assert len(page) == 20

    async with tenant_transaction(session, owner):
        connection = await session.connection()
        statement, parameters = captured[-1]
        explained = await connection.exec_driver_sql(
            f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters
        )
        plan = explained.scalar_one()[0]["Plan"]

    def lookups(node: dict[str, Any], *, limited: bool = False) -> int:
        limited = limited or node["Node Type"] == "Limit"
        found = 0
        if node.get("Relation Name") == "human_identities":
            # A good plan can hide this for a while: before the limit, any number may be read.
            assert not limited
            found = node["Actual Loops"]
        return found + sum(lookups(child, limited=limited) for child in node.get("Plans", []))

    assert lookups(plan) == 20


# Transactions and privileges


async def test_a_failure_rolls_back_everything_and_ends_the_context(
    session: AsyncSession, people: psycopg.Connection
) -> None:
    access = await authorize(session, OLIVIA, ACME)

    async def fail_halfway() -> None:
        async with tenant_transaction(session, access):
            await session.execute(text("UPDATE organizations SET name = 'x'"))
            await session.execute(text("UPDATE memberships SET status = 'suspended'"))
            raise RuntimeError("something else failed")

    with pytest.raises(RuntimeError, match="something else failed"):
        await fail_halfway()
    assert stored(people) == UNCHANGED
    async with session.begin():
        assert set((await visible(session)).values()) == {0}


@pytest.mark.usefixtures("people")
@pytest.mark.parametrize("endpoint", ["settings", "direct"])
@pytest.mark.parametrize("fails", [False, True])
async def test_a_pooled_connection_keeps_nothing_of_the_previous_tenant(
    request: pytest.FixtureRequest, endpoint: str, fails: bool
) -> None:
    settings: Settings = request.getfixturevalue(endpoint)
    database = Database(settings.model_copy(update={"database_pool_size": 1}))
    backend = text("SELECT pg_backend_pid()")
    served: list[Any] = []

    async def serve() -> None:
        async with database.session() as session:
            access = await authorize(session, OLIVIA, ACME)
            async with tenant_transaction(session, access):
                served.append(await session.scalar(backend))
                assert (await visible(session))["memberships"] == 5
                if fails:
                    raise RuntimeError("a request failed")

    try:
        if fails:
            with pytest.raises(RuntimeError, match="a request failed"):
                await serve()
        else:
            await serve()
        async with database.session() as session:
            # The same server process, or the test would prove nothing.
            assert await session.scalar(backend) == served[0]
            assert set((await visible(session)).values()) == {0}
    finally:
        await database.close()


async def test_a_transaction_that_is_already_open_is_never_reused(session: AsyncSession) -> None:
    access = await authorize(session, OLIVIA, ACME)
    async with session.begin():
        with pytest.raises(InvalidRequestError):
            await get_organization(session, access)


async def test_the_default_role_of_neon_is_refused(
    unsafe: Settings, people: psycopg.Connection
) -> None:
    database = Database(unsafe)
    try:
        async with database.session() as session:
            with pytest.raises(UnsafeDatabaseRoleError):
                await list_memberships(session, OLIVIA, limit=10)
            with pytest.raises(UnsafeDatabaseRoleError):
                await rename_organization(session, AccessContext(OLIVIA, ACME, Role.OWNER), "x")
            async with session.begin():  # what would leak without the refusal
                assert (await visible(session))["organizations"] == len(ORGANIZATIONS)
    finally:
        await database.close()
    assert stored(people) == UNCHANGED


@pytest.mark.parametrize(
    ("grant", "revoke"),
    [
        ("ALTER ROLE {login} BYPASSRLS", "ALTER ROLE {login} NOBYPASSRLS"),
        ("ALTER ROLE {group} CREATEROLE", "ALTER ROLE {group} NOCREATEROLE"),
        (
            "CREATE TABLE owned (); GRANT {login} TO CURRENT_USER WITH SET TRUE;"
            "GRANT CREATE ON SCHEMA public TO {login}; ALTER TABLE owned OWNER TO {login}",
            "DROP TABLE owned; REVOKE CREATE ON SCHEMA public FROM {login}",
        ),
    ],
)
async def test_a_login_that_becomes_unsafe_is_refused_on_open_connections(
    session: AsyncSession,
    people: psycopg.Connection,
    runtime_role: RuntimeRole,
    grant: str,
    revoke: str,
) -> None:
    names = {
        "login": sql.Identifier(runtime_role.login),
        "group": sql.Identifier(runtime_role.group),
    }
    access = await authorize(session, OLIVIA, ACME)
    people.execute(sql.SQL(grant).format(**names))  # pyright: ignore[reportArgumentType]
    try:
        with pytest.raises(UnsafeDatabaseRoleError):
            await get_organization(session, access)
    finally:
        people.execute(sql.SQL(revoke).format(**names))  # pyright: ignore[reportArgumentType]
    assert (await get_organization(session, access)).name == "Acme"


@pytest.mark.parametrize(
    ("mistake", "guarantee"),
    [
        (
            "ALTER TABLE memberships DISABLE ROW LEVEL SECURITY",
            test_a_query_without_a_filter_sees_only_the_chosen_organization,
        ),
        (
            "ALTER POLICY tenant ON organizations USING (true)",
            test_a_query_without_a_filter_sees_only_the_chosen_organization,
        ),
        (
            "ALTER POLICY discovery ON memberships USING (iam_current_organization_id() IS NULL)",
            test_discovery_shows_nothing_about_anyone_else,
        ),
    ],
)
async def test_a_broken_policy_makes_the_tests_above_fail(
    session: AsyncSession,
    people: psycopg.Connection,
    mistake: LiteralString,
    guarantee: Callable[[AsyncSession], Awaitable[None]],
) -> None:
    people.execute(mistake)
    with pytest.raises(AssertionError):
        await guarantee(session)


@pytest.mark.usefixtures("people")
def test_the_restricted_login_has_only_the_privileges_that_requests_need(
    runtime_role: RuntimeRole,
) -> None:
    refused = (
        "INSERT INTO principals (kind, status) VALUES ('human', 'active')",
        "INSERT INTO organizations (kind, name) VALUES ('shared', 'x')",
        "INSERT INTO memberships SELECT * FROM memberships",
        "UPDATE principals SET status = 'active'",
        "UPDATE human_identities SET display_name = 'x'",
        "UPDATE organizations SET kind = 'shared'",
        "UPDATE memberships SET organization_id = organization_id",
        "UPDATE memberships SET principal_id = principal_id",
        *(f"DELETE FROM {table}" for table in TABLES),  # noqa: S608
    )
    outcomes: dict[str, str | None] = {}
    with psycopg.connect(runtime_role.url, autocommit=True) as connection:
        for statement in refused:
            try:
                connection.execute(statement.encode())
                outcomes[statement] = "accepted"
            except psycopg.Error as error:
                outcomes[statement] = error.sqlstate
    assert outcomes == dict.fromkeys(refused, "42501")


# Constraints


def test_every_table_is_protected_by_forced_row_level_security(
    migrated: psycopg.Connection,
) -> None:
    unprotected = migrated.execute(
        "SELECT relname::text FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "AND relkind IN ('r', 'p') AND NOT (relrowsecurity AND relforcerowsecurity)"
    ).fetchall()
    assert unprotected == [("alembic_version",)]


def test_an_agent_can_be_neither_a_human_nor_a_member(people: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        people.execute("INSERT INTO human_identities VALUES (%s, 'human', 'Bot')", [AGENT])
    with pytest.raises(psycopg.errors.CheckViolation):
        people.execute("INSERT INTO human_identities VALUES (%s, 'agent', 'Bot')", [AGENT])
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        people.execute(
            "INSERT INTO memberships (organization_id, principal_id, role, status) "
            "VALUES (%s, %s, 'member', 'active')",
            [ACME, AGENT],
        )
