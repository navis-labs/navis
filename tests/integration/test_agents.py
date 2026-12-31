"""Agents and their credentials over real HTTP, as the restricted login."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.api import (
    AgentStatus,
    OrganizationId,
    Permission,
    PrincipalId,
    authorize,
    issue_credential,
    register_agent,
    revoke_credential,
    update_agent,
)
from navis.platform.database import Database
from tests.support.app import LogReader
from tests.support.people import (
    DENIED,
    EXCEEDED,
    FORBIDDEN,
    INVALID,
    LIMIT,
    NO_LOGIN,
    UNKNOWN_CREDENTIAL,
    Meet,
    Northwind,
    Person,
    attempt,
    join,
    problem,
    refused,
    rows,
    send,
    split_token,
    until_waiting,
)

UNKNOWN_AGENT = problem(404, "agent_not_found")
SUSPENDED = problem(409, "agent_suspended")
NO_SPONSOR = problem(409, "sponsor_not_eligible")
READ, MEMBERS = "organization:read", "members:read"
DAY = 86_400


@pytest.fixture
async def session(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    database: Database,
) -> AsyncGenerator[AsyncSession]:
    async with database.session() as session:
        yield session


async def register(by: Person, organization_id: str, *permissions: str) -> str:
    status, agent = await by.call(
        "POST", f"/{organization_id}/agents", name="Release bot", permissions=permissions
    )
    assert status == 201, agent
    return f"/{organization_id}/agents/{agent['id']}"


async def issue(by: Person, agent: str, *permissions: str) -> Any:
    status, issued = await try_to_issue(by, agent, *permissions)
    assert status == 201, issued
    return issued


async def try_to_issue(by: Person, agent: str, *permissions: str) -> tuple[int, Any]:
    body = {"permissions": permissions, "expires_in_seconds": DAY}
    return await by.call("POST", f"{agent}/credentials", **body)


def standing(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    return rows(owner, "SELECT id, revoked_at IS NOT NULL FROM agent_credentials ORDER BY id")


def kinds(owner: psycopg.Connection) -> list[str]:
    query = "SELECT action FROM security_events WHERE action <> 'organization.created' ORDER BY id"
    return [action for (action,) in rows(owner, query)]


# The whole story


async def test_an_agent_works_with_its_own_credential_until_it_is_revoked(
    meet: Meet, owner: psycopg.Connection, logs: LogReader
) -> None:
    priya = await meet("priya")
    company = await priya.create("Northwind Labs")
    agent = await register(priya, company, READ, MEMBERS)
    first = await issue(priya, agent, READ)

    status, me = await send(priya, first)
    assert status == 200
    assert me == {
        "id": agent.rpartition("/")[2],
        "name": "Release bot",
        "organization_id": company,
        "permissions": [READ],
        "credential_id": first["id"],
        "credential_expires_at": first["expires_at"],
    }
    organization = f"/organizations/{company}"
    assert await send(priya, first, organization) == (
        200,
        {"id": company, "kind": "shared", "name": "Northwind Labs", "role": None},
    )
    assert await send(priya, first, f"{organization}/members") == FORBIDDEN

    second = await issue(priya, agent, READ, MEMBERS)  # both work while clients change over
    assert (await send(priya, first))[0] == 200
    status, members = await send(priya, second, f"{organization}/members")
    assert (status, [item["display_name"] for item in members["items"]]) == (200, ["Priya Raman"])
    path = f"{agent}/credentials/{first['id']}"
    assert await priya.call("DELETE", path) == (204, None)
    assert await priya.call("DELETE", path) == UNKNOWN_CREDENTIAL
    assert await send(priya, first) == INVALID
    assert (await send(priya, second))[0] == 200

    _, page = await priya.call("GET", f"{agent}/credentials")
    assert [(item["id"], item["is_active"]) for item in page["items"]] == [
        (first["id"], False),
        (second["id"], True),
    ]
    output = str(logs()) + str(page) + str(rows(owner, "SELECT e::text FROM security_events e"))
    output += str(rows(owner, "SELECT c::text FROM agent_credentials c"))
    for credential in (first, second):
        assert credential["token"] not in output
        assert split_token(credential["token"])[1] not in output


async def test_every_change_names_who_did_what_with_which_credential(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    agent = await register(priya, company, READ)
    agent_id = UUID(agent.rpartition("/")[2])
    response = await priya.browser.post(
        f"/v1/organizations{agent}/credentials",
        json={"permissions": [READ], "expires_in_seconds": DAY},
    )
    issued = response.json()
    await priya.call("PATCH", agent, name="Deploy bot", status="suspended")
    credential = UUID(issued["id"])
    found = rows(
        owner,
        "SELECT actor_id, action, target_id, credential_id, changes FROM security_events "
        "WHERE action <> 'organization.created' ORDER BY id",
    )
    assert [event[:4] for event in found] == [
        (priya.id, "agent.registered", agent_id, None),
        (priya.id, "credential.issued", agent_id, credential),
        (priya.id, "agent.updated", agent_id, None),
        (priya.id, "credential.revoked", agent_id, credential),
    ]
    assert found[1][4]["permissions"] == {"from": None, "to": READ}
    assert found[2][4] == {
        "name": {"from": "Release bot", "to": "Deploy bot"},
        "status": {"from": "active", "to": "suspended"},
    }
    assert rows(
        owner, "SELECT request_id FROM security_events WHERE action = 'credential.issued'"
    ) == [(UUID(response.headers["X-Request-ID"]),)]
    assert rows(owner, "SELECT count(*) FROM security_events WHERE request_id IS NULL") == [(0,)]


# Who may manage agents


async def test_admins_manage_agents_and_members_only_see_them(northwind: Northwind) -> None:
    tomas, mei, company = northwind.tomas, northwind.mei, northwind.id
    agent = await register(tomas, company, READ)
    _, seen = await mei.call("GET", agent)
    assert (seen["name"], seen["sponsor_id"], seen["created_by"]) == (
        "Release bot",
        str(tomas.id),
        str(tomas.id),
    )
    assert await mei.call("GET", f"/{company}/agents") == (200, {"items": [seen], "next": None})
    creation: dict[str, Any] = {"name": "Mine", "permissions": []}
    assert await mei.call("POST", f"/{company}/agents", **creation) == FORBIDDEN
    assert await mei.call("PATCH", agent, name="Mine") == FORBIDDEN
    assert await try_to_issue(mei, agent) == FORBIDDEN
    assert await mei.call("GET", f"{agent}/credentials") == FORBIDDEN
    assert await mei.call("DELETE", f"{agent}/credentials/{uuid4()}") == FORBIDDEN


async def test_agents_of_another_organization_do_not_exist(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    jonas = northwind.jonas
    agent = await register(northwind.priya, northwind.id, READ)
    issued = await issue(northwind.priya, agent, READ)
    before = standing(owner)
    own = agent.replace(northwind.id, northwind.contoso)
    for path, refusal in ((agent, DENIED), (own, UNKNOWN_AGENT)):
        assert await jonas.call("GET", path) == refusal
        assert await jonas.call("PATCH", path, status="suspended") == refusal
        assert await try_to_issue(jonas, path) == refusal
        assert await jonas.call("GET", f"{path}/credentials") == refusal
    unknown = await jonas.call("DELETE", f"{own}/credentials/{issued['id']}")
    assert unknown == UNKNOWN_CREDENTIAL
    assert await jonas.call("GET", f"/{northwind.contoso}/agents") == (
        200,
        {"items": [], "next": None},
    )
    assert await send(jonas, issued, f"/organizations/{northwind.contoso}") == DENIED
    assert standing(owner) == before


async def test_agents_are_listed_in_pages(meet: Meet) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    created = [(await register(priya, company)).rpartition("/")[2] for _ in range(3)]
    _, first = await priya.call("GET", f"/{company}/agents?limit=2")
    _, second = await priya.call("GET", f"/{company}/agents?limit=2&after={first['next']}")
    assert [item["id"] for item in first["items"] + second["items"]] == created
    assert second["next"] is None


# What an agent may do


async def test_an_agent_never_manages_anything(meet: Meet, owner: psycopg.Connection) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    agent = await register(priya, company, READ, MEMBERS)
    issued = await issue(priya, agent, READ, MEMBERS)
    before = kinds(owner)
    changes: list[tuple[str, str, dict[str, Any]]] = [
        ("PATCH", f"/{company}", {"name": "Bot Labs"}),
        ("PATCH", f"/{company}/members/{priya.id}", {"status": "removed"}),
        ("POST", f"/{company}/ownership/transfer", {"user_id": agent.rpartition("/")[2]}),
        ("POST", f"/{company}/invitations", {"role": "member", "email": "eve@example.com"}),
        ("POST", f"/{company}/agents", {"name": "Child", "permissions": []}),
        ("GET", agent, {}),
        ("PATCH", agent, {"permissions": [READ]}),
        ("POST", f"{agent}/credentials", {"permissions": [], "expires_in_seconds": DAY}),
        ("DELETE", f"{agent}/credentials/{issued['id']}", {}),
    ]
    for method, path, body in changes:
        answer = await send(priya, issued, f"/organizations{path}", method, **body)
        assert answer == FORBIDDEN, path
    assert await send(priya, issued, "/organizations") == NO_LOGIN
    assert await send(priya, issued, "/invitations/accept", "POST", token="x") == NO_LOGIN
    assert kinds(owner) == before


async def test_permissions_are_those_that_agent_and_credential_share(meet: Meet) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    agent = await register(priya, company, READ)
    assert await try_to_issue(priya, agent, READ, MEMBERS) == EXCEEDED
    await priya.call("PATCH", agent, permissions=[READ, MEMBERS])
    issued = await issue(priya, agent, READ, MEMBERS)
    for granted, expected in (([MEMBERS], [MEMBERS]), ([], []), ([READ], [READ])):
        assert (await priya.call("PATCH", agent, permissions=granted))[0] == 200
        assert (await send(priya, issued))[1]["permissions"] == expected  # at once
    assert await send(priya, issued, f"/organizations/{company}/members") == FORBIDDEN


# When a credential does not work


async def test_wrong_and_expired_credentials_are_alike(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    agent = await register(priya, await priya.create("Northwind Labs"), READ)
    one, two = [await issue(priya, agent, READ) for _ in range(2)]
    prefix, secret = split_token(one["token"])
    other_id, _ = split_token(two["token"])
    for token in (
        f"{prefix}_{'A' * 43}",
        f"{other_id}_{secret}",
        f"navis_agent_{uuid4().hex}_{secret}",
    ):
        assert await send(priya, {"token": token}) == INVALID
    owner.execute("UPDATE agent_credentials SET expires_at = now() WHERE id = %s", [one["id"]])
    assert await send(priya, one) == INVALID
    assert (await send(priya, two))[0] == 200
    await issue(priya, agent, READ)  # the expired one does not count


async def test_a_reactivated_agent_needs_a_new_credential(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    agent = await register(priya, await priya.create("Northwind Labs"), READ)
    issued = await issue(priya, agent, READ)
    assert (await priya.call("PATCH", agent, status="suspended"))[1]["status"] == "suspended"
    assert await send(priya, issued) == INVALID
    assert await try_to_issue(priya, agent, READ) == SUSPENDED
    assert (await priya.call("PATCH", agent, status="active"))[0] == 200
    assert await send(priya, issued) == INVALID
    assert (await send(priya, await issue(priya, agent, READ)))[0] == 200
    assert kinds(owner).count("credential.revoked") == 1


@pytest.mark.parametrize(
    ("stop", "restart", "works_again"),
    [
        (
            "UPDATE organizations SET status = 'suspended'",
            "UPDATE organizations SET status = 'active'",
            True,
        ),
        (
            "UPDATE principals SET status = 'disabled' WHERE kind = 'agent'",
            "UPDATE principals SET status = 'active'",
            True,
        ),
        # The human who issued it. As with their own sessions, enabling them restores nothing.
        (
            "UPDATE principals SET status = 'disabled' WHERE kind = 'human'",
            "UPDATE principals SET status = 'active'",
            False,
        ),
    ],
    ids=["organization", "agent", "issuer"],
)
async def test_operators_stop_credentials_at_once(
    meet: Meet,
    owner: psycopg.Connection,
    stop: LiteralString,
    restart: LiteralString,
    works_again: bool,
) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    issued = await issue(priya, await register(priya, company, READ), READ)
    owner.execute(stop)
    assert await send(priya, issued) == INVALID
    assert await send(priya, issued, f"/organizations/{company}") == INVALID
    owner.execute(restart)
    status, _ = await send(priya, issued)
    assert status == (200 if works_again else 401)


# When humans leave


@pytest.mark.parametrize("status", ["suspended", "removed"])
async def test_an_agent_outlives_its_creator_but_not_with_their_credentials(
    northwind: Northwind, owner: psycopg.Connection, status: str
) -> None:
    priya, tomas = northwind.priya, northwind.tomas
    agent = await register(tomas, northwind.id, READ)
    his, hers = await issue(tomas, agent, READ), await issue(priya, agent, READ)
    member = f"/{northwind.id}/members/{tomas.id}"
    assert (await priya.call("PATCH", member, status=status))[0] == 200

    assert await send(priya, his) == INVALID
    assert (await send(priya, hers))[0] == 200
    _, kept = await priya.call("GET", agent)
    assert (kept["status"], kept["created_by"], kept["sponsor_id"]) == (
        "active",
        str(tomas.id),
        str(tomas.id),
    )
    assert rows(
        owner,
        "SELECT actor_id, credential_id FROM security_events WHERE action = 'credential.revoked'",
    ) == [(priya.id, UUID(his["id"]))]
    if status == "suspended":
        await priya.call("PATCH", member, status="active")
        assert await send(priya, his) == INVALID
    await issue(priya, agent, READ)  # his replacement


async def test_only_an_active_member_can_be_the_sponsor(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    priya, mei = northwind.priya, northwind.mei
    agent = await register(priya, northwind.id)
    assert await priya.call("PATCH", agent, sponsor_id=str(northwind.jonas.id)) == NO_SPONSOR
    status, changed = await priya.call("PATCH", agent, sponsor_id=str(mei.id))
    assert (status, changed["sponsor_id"], changed["created_by"]) == (
        200,
        str(mei.id),
        str(priya.id),
    )
    assert await mei.call("PATCH", agent, name="Mine") == FORBIDDEN  # responsible, not an admin
    owner.execute("UPDATE memberships SET status = 'suspended' WHERE role = 'admin'")
    assert await priya.call("PATCH", agent, sponsor_id=str(northwind.tomas.id)) == NO_SPONSOR


# At the same time


async def test_simultaneous_requests_leave_two_active_credentials(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    agent = await register(priya, await priya.create("Northwind Labs"), READ)
    with owner.transaction():
        owner.execute("SELECT FROM organizations FOR UPDATE")
        attempts = asyncio.gather(*(try_to_issue(priya, agent, READ) for _ in range(4)))
        await until_waiting(owner, 4)
    outcomes = sorted(await attempts, key=lambda outcome: outcome[0])
    assert [status for status, _ in outcomes] == [201, 201, 409, 409]
    assert outcomes[2:] == [LIMIT, LIMIT]
    assert len(standing(owner)) == 2


async def test_no_credential_survives_a_simultaneous_suspension(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    agent = await register(priya, await priya.create("Northwind Labs"), READ)
    with owner.transaction():
        owner.execute("SELECT FROM organizations FOR UPDATE")
        attempts = asyncio.gather(
            try_to_issue(priya, agent, READ),
            priya.call("PATCH", agent, status="suspended"),
        )
        await until_waiting(owner, 2)
    (issued, _), (suspended, _) = await attempts
    assert issued in {201, 409}
    assert suspended == 200
    assert all(revoked for _, revoked in standing(owner))


# Security events


async def test_nothing_happens_without_its_event(
    meet: Meet, session: AsyncSession, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    company = OrganizationId(UUID(await priya.create("Northwind Labs")))
    access = await authorize(session, PrincipalId(priya.id), company)
    scope, lifetime = {Permission.READ_ORGANIZATION}, timedelta(days=1)
    agent = await register_agent(session, access, name="Release bot", permissions=scope)
    issued, _ = await issue_credential(
        session, access, agent.id, permissions=scope, lifetime=lifetime
    )
    snapshot: LiteralString = (
        "SELECT (SELECT array_agg(a::text) FROM agents a), "
        "(SELECT array_agg(c::text) FROM agent_credentials c), "
        "(SELECT count(*) FROM principals), (SELECT count(*) FROM security_events)"
    )
    before = rows(owner, snapshot)
    owner.execute("REVOKE INSERT (action) ON security_events FROM navis_runtime")
    for operation in (
        lambda: register_agent(session, access, name="Another", permissions=scope),
        lambda: update_agent(session, access, agent.id, status=AgentStatus.SUSPENDED),
        lambda: issue_credential(session, access, agent.id, permissions=scope, lifetime=lifetime),
        lambda: revoke_credential(session, access, agent.id, issued.id),
    ):
        with pytest.raises(DBAPIError):
            await operation()
    assert rows(owner, snapshot) == before


# What the database refuses by itself


async def test_the_database_shows_a_credential_only_to_managers_and_its_bearer(
    northwind: Northwind, session: AsyncSession
) -> None:
    company, contoso = UUID(northwind.id), UUID(northwind.contoso)
    priya, mei, jonas = northwind.priya.id, northwind.mei.id, northwind.jonas.id
    path = await register(northwind.priya, northwind.id, READ)
    agent = UUID(path.rpartition("/")[2])
    token = (await issue(northwind.priya, path, READ))["token"]
    await issue(northwind.priya, path, READ)
    credentials, agents = "SELECT 1 FROM agent_credentials", "SELECT 1 FROM agents"
    names, organizations = "SELECT 1 FROM human_identities", "SELECT 1 FROM organizations"
    for organization_id, actor, presented, statement, expected in (
        (company, priya, None, credentials, 2),
        (company, mei, None, credentials, 0),
        (company, jonas, None, credentials, 0),
        (contoso, jonas, None, credentials, 0),
        (contoso, jonas, None, agents, 0),
        (company, jonas, None, agents, 0),
        (company, mei, None, agents, 1),
        (company, agent, token, credentials, 1),
        (company, agent, token, agents, 1),
        (company, agent, token, organizations, 1),
        (company, agent, token, names, 0),  # not without members:read
        (contoso, agent, token, organizations, 0),
        (company, agent, None, credentials, 0),
        (company, agent, None, organizations, 0),
    ):
        found = await attempt(session, organization_id, actor, statement, token=presented)
        assert found == expected, (actor, statement)


async def test_the_database_refuses_forged_agents_and_credentials(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    company, priya = UUID(northwind.id), northwind.priya.id
    path = await register(northwind.priya, northwind.id, READ)
    agent = UUID(path.rpartition("/")[2])
    token = (await issue(northwind.priya, path, READ))["token"]
    add_principal = "INSERT INTO principals (id, kind, status) VALUES (:new, 'agent', 'active')"
    add_agent = (
        "INSERT INTO agents "
        "(principal_id, kind, organization_id, name, permissions, sponsor_id, created_by) "
        "VALUES (:new, 'agent', :organization, 'x', '{}', :actor, :actor)"
    )
    add_credential = (
        "INSERT INTO agent_credentials (id, organization_id, agent_id, digest, permissions, "
        "issued_by, issuer_epoch, expires_at) VALUES "
        "(:new, :organization, :agent, '\\x00', '{}', :actor, 0, now() + interval '1 day')"
    )
    revoke = "UPDATE agent_credentials SET revoked_at = now(), revoked_by = :actor"
    others = {
        "agent": agent,
        "other": northwind.tomas.id,
        "foreign": UUID(northwind.contoso),
    }
    for actor, presented, *statements in (
        (northwind.mei.id, None, add_principal),
        (agent, token, add_principal),
        (agent, token, add_credential),
        (priya, None, add_principal.replace("'agent'", "'human'")),
        (priya, None, add_principal, add_agent.replace(":organization", ":foreign")),
        (priya, None, add_principal, add_agent.replace(":actor)", ":other)")),
        (priya, None, add_credential.replace(":actor", ":other")),
        (priya, None, revoke.replace(":actor", ":other")),
        (priya, None, "UPDATE agent_credentials SET expires_at = now()"),
        (priya, None, "UPDATE agents SET created_by = sponsor_id"),
        (priya, None, "DELETE FROM agents"),
        (priya, None, "DELETE FROM agent_credentials"),
    ):
        given = others | {"new": uuid4()}
        write = attempt(session, company, actor, *statements, token=presented, others=given)
        await refused(write)
    for actor, presented in ((agent, token), (northwind.mei.id, None)):
        assert await attempt(session, company, actor, revoke, token=presented) == 0
    # These work, so the refusals above mean something. A revocation cannot be undone.
    given = others | {"new": uuid4()}
    assert await attempt(session, company, priya, add_principal, add_agent, others=given) == 1
    assert await attempt(session, company, priya, revoke) == 1
    undo = "UPDATE agent_credentials SET revoked_at = NULL, revoked_by = NULL"
    assert await attempt(session, company, priya, undo) == 0
    for table in ("agents", "agent_credentials"):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner.execute(f"UPDATE {table} SET permissions = '{{members:manage}}'")  # noqa: S608
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner.execute("UPDATE agent_credentials SET organization_id = %s", [northwind.contoso])
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner.execute(
            "INSERT INTO memberships (organization_id, principal_id, role, status) "
            "VALUES (%s, %s, 'admin', 'active')",
            [company, agent],
        )


async def test_a_member_who_joins_later_can_replace_every_credential(
    meet: Meet, owner: psycopg.Connection
) -> None:
    priya, nadia = await meet.again("priya", "nadia")
    company = await priya.create("Northwind Labs")
    agent = await register(priya, company, READ)
    old = await issue(priya, agent, READ)
    join(owner, company, nadia, "admin")
    new = await issue(nadia, agent, READ)
    assert await nadia.call("DELETE", f"{agent}/credentials/{old['id']}") == (204, None)
    assert (await send(nadia, new))[0] == 200
    assert await send(nadia, old) == INVALID
