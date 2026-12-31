"""Organizations and members over real HTTP, with real sessions, as the restricted login."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.app.factory import create_app
from navis.iam.api import (
    CreationPolicy,
    OrganizationId,
    OrganizationKind,
    PrincipalId,
    authorize,
    create_organization,
    rename_organization,
)
from navis.platform.config import Settings
from navis.platform.database import Database
from tests.support.app import running
from tests.support.oidc import FakeProvider, log_in
from tests.support.people import (
    DENIED,
    FORBIDDEN,
    UNKNOWN_MEMBER,
    Meet,
    Northwind,
    attempt,
    found,
    join,
    problem,
    refused,
    rows,
)

EVERYONE = CreationPolicy("everyone")


@pytest.fixture
async def session(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    database: Database,
) -> AsyncGenerator[AsyncSession]:
    async with database.session() as session:
        yield session


# Creation


async def test_the_fixtures_store_what_logging_in_and_creating_an_organization_do(
    meet: Meet, owner: psycopg.Connection
) -> None:
    """Most tests start from such rows instead of asking for them over HTTP."""
    nadia, (priya,) = await asyncio.gather(meet("nadia"), meet.again("priya"))
    await nadia.create("Same")
    found(owner, priya, "Same")
    # Whatever has to differ is replaced by its kind, and times are compared by the hour.
    differs = (
        "id, principal_id, organization_id, actor_id, request_id, digest, verified_email_digest, "
        "subject, display_name"
    )
    for table, person in (
        ("principals", "id"),
        ("human_identities", "principal_id"),
        ("external_identities", "principal_id"),
        ("browser_sessions", "principal_id"),
        ("memberships", "principal_id"),
        ("security_events", "actor_id"),
    ):
        stored: list[dict[str, Any]] = []
        for someone in (nadia, priya):
            query = f"SELECT to_jsonb(t) FROM {table} t WHERE {person} = %s"  # noqa: S608
            ((row,),) = owner.execute(query.encode(), [someone.id]).fetchall()
            for column in row.keys() & set(differs.split(", ")):
                row[column] = type(row[column]).__name__
            for column in [name for name in row if name.endswith("_at")]:
                since = datetime.fromisoformat(row[column]) - datetime.now(UTC)
                row[column] = round(since / timedelta(hours=1))
            stored.append(row)
        assert stored[0] == stored[1], table


async def test_the_creator_becomes_the_owner(meet: Meet, owner: psycopg.Connection) -> None:
    priya = await meet("priya")
    assert await priya.names() == []
    status, created = await priya.call("POST", kind="personal", name="  Priya's workspace ")
    assert status == 201
    assert created == {
        "id": created["id"],
        "kind": "personal",
        "name": "Priya's workspace",
        "role": "owner",
    }
    assert await priya.call("GET", f"/{created['id']}") == (200, created)
    assert await priya.call("GET") == (200, {"items": [created], "next": None})
    organization_id = UUID(created["id"])
    assert rows(owner, "SELECT * FROM memberships")[0][:4] == (
        organization_id,
        priya.id,
        "owner",
        "active",
    )
    assert rows(
        owner, "SELECT organization_id, actor_id, action, target_id, changes FROM security_events"
    ) == [(organization_id, priya.id, "organization.created", None, {})]


async def test_the_deployment_decides_who_creates_organizations(
    meet: Meet, login_settings: Settings, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    """The first human who logs in to a new server gets nothing."""
    (priya,) = await meet.again("priya")
    for creators, expected in (((), 403), ((uuid4(),), 403), ((priya.id,), 201)):
        settings = login_settings.model_copy(update={"organization_creators": creators})
        async with running(create_app(settings)) as browser:
            browser.headers["Origin"] = "http://127.0.0.1:8000"
            await log_in(browser, provider, {"sub": "priya"})
            response = await browser.post(
                "/v1/organizations", json={"kind": "shared", "name": "Northwind Labs"}
            )
        assert response.status_code == expected
        if expected == 403:
            assert response.json()["code"] == "organization_creation_denied"
            assert rows(owner, "SELECT 1 FROM organizations") == []


@pytest.mark.parametrize(
    "mistake",
    [
        "ALTER TABLE memberships ADD CONSTRAINT broken CHECK (role <> 'owner')",
        "REVOKE INSERT (action) ON security_events FROM navis_runtime",
    ],
    ids=["owner", "event"],
)
async def test_an_organization_is_never_created_without_its_owner_and_event(
    meet: Meet, session: AsyncSession, owner: psycopg.Connection, mistake: LiteralString
) -> None:
    priya = PrincipalId((await meet("priya")).id)
    owner.execute(mistake)
    with pytest.raises(DBAPIError):
        await create_organization(
            session, priya, EVERYONE, kind=OrganizationKind.SHARED, name="Northwind Labs"
        )
    counts = (
        "SELECT (SELECT count(*) FROM organizations), (SELECT count(*) FROM memberships), "
        "(SELECT count(*) FROM security_events)"
    )
    assert rows(owner, counts) == [(0, 0, 0)]


async def test_a_change_without_its_event_is_rolled_back(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    access = await authorize(
        session, PrincipalId(northwind.priya.id), OrganizationId(UUID(northwind.id))
    )
    owner.execute("REVOKE INSERT (action) ON security_events FROM navis_runtime")
    with pytest.raises(DBAPIError):
        await rename_organization(session, access, "Taken over")
    assert await northwind.priya.names() == ["Northwind Labs"]


# Lists


async def test_a_human_sees_only_their_own_organizations_page_by_page(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    mei = northwind.mei
    await mei.create("Mei's workspace", kind="personal")
    join(owner, northwind.contoso, mei, "admin")
    found: list[tuple[str, str]] = []
    after = ""
    page: dict[str, Any] = {}
    for _ in range(3):
        status, page = await mei.call("GET", f"?limit=1{after}")
        assert status == 200
        found += [(item["name"], item["role"]) for item in page["items"]]
        after = f"&after={page['next']}"
    assert sorted(found) == [
        ("Contoso Robotics", "admin"),
        ("Mei's workspace", "owner"),
        ("Northwind Labs", "member"),
    ]
    assert page["next"] is None
    assert await northwind.jonas.names() == ["Contoso Robotics"]


async def test_the_directory_is_paged_and_shows_only_this_organization(
    northwind: Northwind,
) -> None:
    status, first = await northwind.mei.call("GET", f"/{northwind.id}/members?limit=2")
    assert status == 200
    path = f"/{northwind.id}/members?limit=2&after={first['next']}"
    _, second = await northwind.mei.call("GET", path)
    assert second["next"] is None
    people = {
        str(northwind.priya.id): ("Priya Raman", "owner", "active"),
        str(northwind.tomas.id): ("Tomás Oliveira", "admin", "active"),
        str(northwind.mei.id): ("Mei Tanaka", "member", "active"),
    }
    assert [
        (item["id"], (item["display_name"], item["role"], item["status"]))
        for item in first["items"] + second["items"]
    ] == sorted(people.items())
    assert set(first["items"][0]) == {"id", "display_name", "role", "status"}
    for query in ("limit=0", "limit=101", "after=x"):
        answer = await northwind.mei.call("GET", f"/{northwind.id}/members?{query}")
        assert answer == problem(422, "validation_error")


# Roles


async def test_a_member_reads_but_changes_nothing(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    mei, company = northwind.mei, f"/{northwind.id}"
    assert (await mei.call("GET", company))[1]["role"] == "member"
    assert await mei.call("PATCH", company, name="Mei Labs") == FORBIDDEN
    assert await mei.call("PATCH", f"{company}/members/{mei.id}", role="owner") == FORBIDDEN
    everyone = f"{company}/members/{northwind.tomas.id}"
    assert await mei.call("PATCH", everyone, status="removed") == FORBIDDEN
    assert rows(owner, "SELECT 1 FROM security_events WHERE action <> 'organization.created'") == []


async def test_an_admin_manages_members_but_never_owners(northwind: Northwind) -> None:
    tomas, company = northwind.tomas, f"/{northwind.id}"
    status, renamed = await tomas.call("PATCH", company, name="Northwind AI")
    assert (status, renamed["name"], renamed["role"]) == (200, "Northwind AI", "admin")
    for person, change in (
        (tomas, {"role": "owner"}),
        (northwind.mei, {"role": "owner"}),
        (northwind.priya, {"role": "member"}),
        (northwind.priya, {"status": "suspended"}),
        (northwind.priya, {"status": "removed"}),
    ):
        path = f"{company}/members/{person.id}"
        assert await tomas.call("PATCH", path, **change) == FORBIDDEN
    assert await tomas.call("PATCH", f"{company}/members/{northwind.mei.id}", role="admin") == (
        200,
        {
            "id": str(northwind.mei.id),
            "display_name": "Mei Tanaka",
            "role": "admin",
            "status": "active",
        },
    )


async def test_an_owner_hands_over_but_the_last_one_stays(northwind: Northwind) -> None:
    priya, members = northwind.priya, f"/{northwind.id}/members"
    for change in ({"role": "admin"}, {"status": "suspended"}, {"status": "removed"}):
        answer = await priya.call("PATCH", f"{members}/{priya.id}", **change)
        assert answer == problem(409, "last_owner")
    status, _ = await priya.call("PATCH", f"{members}/{northwind.tomas.id}", role="owner")
    assert status == 200
    assert (await priya.call("PATCH", f"{members}/{priya.id}", status="removed"))[0] == 200
    assert await priya.call("GET", f"/{northwind.id}") == DENIED
    assert await northwind.tomas.names() == ["Northwind Labs"]


@pytest.mark.parametrize("change", [{"status": "removed"}, {"role": "member"}])
async def test_two_owners_who_remove_each_other_leave_one(
    northwind: Northwind, owner: psycopg.Connection, change: dict[str, str]
) -> None:
    priya, tomas = northwind.priya, northwind.tomas
    owner.execute("UPDATE memberships SET role = 'owner' WHERE principal_id = %s", [tomas.id])
    members = f"/{northwind.id}/members"
    outcomes = await asyncio.gather(
        priya.call("PATCH", f"{members}/{tomas.id}", **change),
        tomas.call("PATCH", f"{members}/{priya.id}", **change),
    )
    assert sorted(status for status, _ in outcomes) == [200, 403]
    active = "SELECT 1 FROM memberships WHERE role = 'owner' AND status = 'active'"
    assert len(rows(owner, active)) == 2  # one here and Jonas at Contoso


# Between organizations


async def test_an_outsider_learns_nothing_and_changes_nothing(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    jonas = northwind.jonas
    for organization_id in (northwind.id, str(uuid4())):  # exists, does not exist
        company = f"/{organization_id}"
        target = f"{company}/members/{northwind.mei.id}"
        assert await jonas.call("GET", company) == DENIED
        assert await jonas.call("GET", f"{company}/members") == DENIED
        assert await jonas.call("PATCH", company, name="Contoso") == DENIED
        assert await jonas.call("PATCH", target, role="owner") == DENIED
    # In his own organization, people of others do not exist.
    for stranger in (northwind.mei.id, uuid4()):
        path = f"/{northwind.contoso}/members/{stranger}"
        assert await jonas.call("PATCH", path, role="admin") == UNKNOWN_MEMBER
    assert rows(owner, "SELECT name FROM organizations ORDER BY name") == [
        ("Contoso Robotics",),
        ("Northwind Labs",),
    ]


# Status


async def test_a_suspended_member_loses_access_until_restored(northwind: Northwind) -> None:
    mei, path = northwind.mei, f"/{northwind.id}/members/{northwind.mei.id}"
    await northwind.tomas.call("PATCH", path, status="suspended")
    assert await mei.call("GET", f"/{northwind.id}") == DENIED
    assert await mei.names() == []
    _, page = await northwind.tomas.call("GET", f"/{northwind.id}/members")
    assert {item["id"]: item["status"] for item in page["items"]} == {
        str(northwind.priya.id): "active",
        str(northwind.tomas.id): "active",
        str(mei.id): "suspended",
    }
    await northwind.tomas.call("PATCH", path, status="active")
    assert await mei.names() == ["Northwind Labs"]


async def test_removal_is_final(northwind: Northwind) -> None:
    mei, path = northwind.mei, f"/{northwind.id}/members/{northwind.mei.id}"
    status, removed = await northwind.tomas.call("PATCH", path, status="removed")
    assert (status, removed["status"]) == (200, "removed")
    assert await mei.call("GET", f"/{northwind.id}") == DENIED
    assert await mei.names() == []
    _, page = await northwind.priya.call("GET", f"/{northwind.id}/members")
    assert str(mei.id) not in [item["id"] for item in page["items"]]
    for change in ({"status": "active"}, {"status": "removed"}, {"role": "owner"}):
        assert await northwind.priya.call("PATCH", path, **change) == UNKNOWN_MEMBER


async def test_nobody_enters_a_suspended_organization(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    company = f"/{northwind.id}"
    set_status = "UPDATE organizations SET status = %s WHERE id = %s"
    owner.execute(set_status, ["suspended", northwind.id])
    for person in (northwind.priya, northwind.tomas, northwind.mei):
        assert await person.call("GET", company) == DENIED
        assert await person.names() == []
    assert await northwind.priya.call("PATCH", company, name="Still ours") == DENIED
    assert await northwind.jonas.names() == ["Contoso Robotics"]
    owner.execute(set_status, ["active", northwind.id])
    assert await northwind.mei.names() == ["Northwind Labs"]


# Security events


async def test_changes_are_recorded_once_with_their_author(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    tomas, mei = northwind.tomas, northwind.mei
    path = f"/{northwind.id}/members/{mei.id}"
    for _ in range(2):  # the second time changes nothing
        await tomas.call("PATCH", f"/{northwind.id}", name="Northwind AI")
        await tomas.call("PATCH", path, role="admin", status="suspended")
    await tomas.call("PATCH", path, role="owner")  # refused
    assert rows(
        owner,
        "SELECT actor_id, action, target_id, changes FROM security_events "
        "WHERE action <> 'organization.created' ORDER BY id",
    ) == [
        (
            tomas.id,
            "organization.updated",
            None,
            {"name": {"from": "Northwind Labs", "to": "Northwind AI"}},
        ),
        (
            tomas.id,
            "membership.updated",
            mei.id,
            {
                "role": {"from": "member", "to": "admin"},
                "status": {"from": "active", "to": "suspended"},
            },
        ),
    ]


# What the database refuses by itself

INSERT_MEMBER = (
    "INSERT INTO memberships (organization_id, principal_id, role, status) "
    "VALUES (:organization, :actor, 'owner', 'active')"
)
INSERT_ORGANIZATION = (
    "INSERT INTO organizations (id, kind, name) VALUES (:organization, 'shared', 'x')"
)
INSERT_EVENT = (
    "INSERT INTO security_events (organization_id, actor_id, action, changes) "
    "VALUES (:organization, :actor, 'organization.updated', '{}')"
)


async def test_an_existing_organization_cannot_be_claimed(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    jonas, abandoned = northwind.jonas.id, uuid4()
    owner.execute(
        "INSERT INTO organizations (id, kind, name) VALUES (%s, 'shared', 'Abandoned')", [abandoned]
    )
    for organization_id in (abandoned, UUID(northwind.id)):
        await refused(attempt(session, organization_id, jonas, INSERT_MEMBER))
    # The same statements work for a new one, so the refusals above mean something.
    await attempt(session, uuid4(), jonas, INSERT_ORGANIZATION, INSERT_MEMBER)


async def test_a_creator_can_add_only_itself_and_only_as_owner(
    northwind: Northwind, session: AsyncSession
) -> None:
    jonas, mei = northwind.jonas.id, northwind.mei.id
    for statement in (
        INSERT_MEMBER.replace(":actor", ":other"),
        INSERT_MEMBER.replace("owner", "admin"),
        INSERT_MEMBER.replace("active", "suspended"),
        INSERT_MEMBER.replace(":organization", ":foreign"),
    ):
        others = {"other": mei, "foreign": UUID(northwind.id)}
        writes = attempt(session, uuid4(), jonas, INSERT_ORGANIZATION, statement, others=others)
        await refused(writes)
    nobody = uuid4()
    await refused(attempt(session, uuid4(), nobody, INSERT_ORGANIZATION))


async def test_events_cannot_be_forged_read_or_changed(
    northwind: Northwind, session: AsyncSession
) -> None:
    company, mei, jonas = UUID(northwind.id), northwind.mei.id, northwind.jonas.id
    await attempt(session, company, mei, INSERT_EVENT)
    for actor, statement in (
        (jonas, INSERT_EVENT),  # not a member
        (mei, INSERT_EVENT.replace(":actor", ":other")),
        (mei, INSERT_EVENT.replace(":organization", ":foreign")),
        (
            mei,
            INSERT_EVENT.replace("actor_id,", "actor_id, occurred_at,").replace(
                ":actor,", ":actor, now(),"
            ),
        ),
        (mei, "SELECT FROM security_events"),
        (mei, "UPDATE security_events SET action = 'organization.created'"),
        (mei, "DELETE FROM security_events"),
    ):
        others = {"other": jonas, "foreign": UUID(northwind.contoso)}
        await refused(attempt(session, company, actor, statement, others=others))


async def test_requests_cannot_change_the_status_of_an_organization_or_delete_anything(
    northwind: Northwind, session: AsyncSession
) -> None:
    for statement in (
        "UPDATE organizations SET status = 'suspended'",
        "UPDATE organizations SET created_at = now()",
        "DELETE FROM organizations",
        "DELETE FROM memberships",
    ):
        await refused(attempt(session, UUID(northwind.id), northwind.priya.id, statement))


async def test_the_database_keeps_a_removed_member_removed(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    owner.execute(
        "UPDATE memberships SET status = 'removed' WHERE principal_id = %s", [northwind.mei.id]
    )
    restore = "UPDATE memberships SET status = 'active'"
    await attempt(session, UUID(northwind.id), northwind.priya.id, restore)
    assert ("removed",) in rows(owner, "SELECT status FROM memberships")
