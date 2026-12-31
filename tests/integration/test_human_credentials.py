"""Credentials that people who log in issue to themselves, over real HTTP."""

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
    OrganizationId,
    Permission,
    PrincipalId,
    authenticate_credential,
    authorize,
    issue_human_credential,
    renew_human_credential,
    revoke_human_credential,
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

READ, MEMBERS = "organization:read", "members:read"
RENAME, MANAGE = "organization:update", "members:manage"
DAY = 86_400


@pytest.fixture
async def session(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    database: Database,
) -> AsyncGenerator[AsyncSession]:
    async with database.session() as session:
        yield session


async def try_to_issue(by: Person, company: str, *permissions: str) -> tuple[int, Any]:
    body = {"permissions": permissions, "expires_in_seconds": DAY}
    return await by.call("POST", f"/{company}/credentials", **body)


async def issue(by: Person, company: str, *permissions: str) -> Any:
    status, issued = await try_to_issue(by, company, *permissions)
    assert status == 201, issued
    return issued


async def test_someone_who_logged_in_works_with_a_credential_until_it_is_revoked(
    meet: Meet, owner: psycopg.Connection, logs: LogReader
) -> None:
    priya = await meet("priya")
    company, other = await priya.create("Northwind Labs"), await priya.create("Side project")
    issued = await issue(priya, company, READ, RENAME)
    status, me = await send(priya, issued, "/me")
    assert (status, me["id"], me["display_name"]) == (200, str(priya.id), "Priya Raman")
    assert me["credential"] == {
        "id": issued["id"],
        "organization_id": company,
        "permissions": [READ, RENAME],
        "expires_at": issued["expires_at"],
    }
    assert (await priya.browser.get("/v1/me")).json()["credential"] is None

    _, page = await send(priya, issued, "/organizations")
    assert [(item["id"], item["role"]) for item in page["items"]] == [(company, "owner")]
    assert await send(priya, issued, f"/organizations/{other}") == DENIED
    path = f"/organizations/{company}"
    status, renamed = await send(priya, issued, path, "PATCH", name="Northwind")
    assert (status, renamed["name"]) == (200, "Northwind")
    assert await send(priya, issued, f"{path}/members") == FORBIDDEN

    _, listed = await priya.call("GET", f"/{company}/credentials")
    assert [(item["id"], item["is_active"]) for item in listed["items"]] == [(issued["id"], True)]
    assert await send(priya, issued, f"{path}/credentials/{issued['id']}", "DELETE") == (204, None)
    for refused_path in ("/me", "/organizations", path):
        assert await send(priya, issued, refused_path) == INVALID

    # The log tells who read something, and who tried to.
    requests = [event for event in logs() if event["message"] == "request_completed"]
    named = {
        (event["status"], event.get("principal_id"), event.get("authenticated_by"))
        for event in requests
        if event["path"] == "/v1/organizations/{organization_id}" and event["method"] == "GET"
        if event["organization_id"] in {company, other}
    }
    assert named == {(403, str(priya.id), issued["id"]), (401, None, None)}

    # Who did it, and with what. The database adds the last part by itself.
    credential = UUID(issued["id"])
    assert rows(
        owner,
        "SELECT action, actor_id, human_credential_id, authenticated_by, operator_login "
        "FROM security_events WHERE action <> 'organization.created' ORDER BY id",
    ) == [
        ("human_credential.issued", priya.id, credential, None, None),
        ("organization.updated", priya.id, None, credential, None),
        ("human_credential.revoked", priya.id, credential, credential, None),
    ]
    output = str(logs()) + str(listed) + str(rows(owner, "SELECT e::text FROM security_events e"))
    output += str(rows(owner, "SELECT c::text FROM human_credentials c"))
    assert split_token(issued["token"])[1] not in output


# What a credential allows


async def test_a_credential_never_allows_more_than_when_it_was_issued(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    priya, tomas, mei, company = northwind.priya, northwind.tomas, northwind.mei, northwind.id
    assert await try_to_issue(mei, company, READ, RENAME) == EXCEEDED
    hers = await issue(mei, company, READ)
    his = await issue(tomas, company, READ, RENAME)
    path = f"/organizations/{company}"
    only_members = await issue(mei, company, MEMBERS)
    assert (await send(mei, only_members, f"{path}/members"))[0] == 200
    assert await send(mei, only_members, path) == FORBIDDEN
    await priya.call("PATCH", f"/{company}/members/{mei.id}", role="admin")
    assert await send(mei, hers, path, "PATCH", name="Mine") == FORBIDDEN
    assert (await mei.call("PATCH", f"/{company}", name="Northwind"))[0] == 200
    await priya.call("PATCH", f"/{company}/members/{tomas.id}", role="member")
    assert await send(tomas, his, path, "PATCH", name="Mine") == FORBIDDEN
    assert (await send(tomas, his, "/me"))[1]["credential"]["permissions"] == [READ]
    status, renewed = await send(
        tomas, his, f"{path}/credentials/renew", "POST", expires_in_seconds=DAY
    )
    assert (status, renewed["permissions"]) == (201, [READ])
    owner.execute("UPDATE memberships SET role = 'owner' WHERE principal_id = %s", [tomas.id])
    assert await send(tomas, renewed, path, "PATCH", name="Mine") == FORBIDDEN


async def test_a_permission_that_is_repeated_is_refused(meet: Meet) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    assert await try_to_issue(priya, company, READ, READ) == problem(422, "validation_error")
    _, page = await priya.call("GET", f"/{company}/credentials")
    assert page["items"] == []


async def test_a_credential_cannot_multiply_or_leave_its_organization(meet: Meet) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    issued = await issue(priya, company, *Permission)
    path = f"/organizations/{company}/credentials"
    body = {"permissions": [READ], "expires_in_seconds": DAY}
    assert await send(priya, issued, path, "POST", **body) == FORBIDDEN
    assert await priya.call("POST", f"/{company}/credentials/renew", expires_in_seconds=DAY) == (
        FORBIDDEN
    )  # a login session has nothing to renew
    creation = {"kind": "shared", "name": "Another"}
    assert await send(priya, issued, "/organizations", "POST", **creation) == NO_LOGIN
    assert await send(priya, issued, "/invitations/accept", "POST", token="x") == NO_LOGIN
    assert await send(priya, issued) == INVALID  # it is no agent


async def test_renewal_replaces_a_credential_exactly_once(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    issued = await issue(priya, company, READ)
    path = f"/organizations/{company}/credentials/renew"
    with owner.transaction():
        owner.execute("LOCK TABLE human_credentials IN SHARE MODE")
        attempts = asyncio.gather(
            *(send(priya, issued, path, "POST", expires_in_seconds=DAY) for _ in range(2))
        )
        await until_waiting(owner, 2)
    outcomes = sorted(await attempts, key=lambda outcome: outcome[0])
    assert outcomes[0][0] == 201
    assert outcomes[1] == DENIED
    assert await send(priya, issued, "/me") == INVALID
    assert (await send(priya, outcomes[0][1], "/me"))[0] == 200
    assert rows(
        owner, "SELECT revoked_at IS NULL, count(*) FROM human_credentials GROUP BY 1 ORDER BY 1"
    ) == [(False, 1), (True, 1)]


async def test_the_number_of_active_credentials_is_limited(
    meet: Meet, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    company = await priya.create("Northwind Labs")
    outcomes = await asyncio.gather(*(try_to_issue(priya, company, READ) for _ in range(12)))
    assert sorted(status for status, _ in outcomes) == [201] * 10 + [409] * 2
    assert await try_to_issue(priya, company, READ) == LIMIT
    owner.execute("UPDATE human_credentials SET expires_at = now()")
    await issue(priya, company, READ)  # expired ones do not count
    _, first = await priya.call("GET", f"/{company}/credentials?limit=10")
    _, last = await priya.call("GET", f"/{company}/credentials?limit=10&after={first['next']}")
    assert (len(first["items"]), len(last["items"]), last["next"]) == (10, 1, None)


# When a credential stops working


@pytest.mark.parametrize("permanent", ["suspended", "removed"])
async def test_a_membership_that_ends_ends_its_credentials_for_good(
    meet: Meet, owner: psycopg.Connection, permanent: str
) -> None:
    priya, mei = await meet.again("priya", "mei")
    company = await priya.create("Northwind Labs")
    join(owner, company, mei, "member")
    issued = await issue(mei, company, READ)
    member = f"/{company}/members/{mei.id}"
    assert (await priya.call("PATCH", member, status=permanent))[0] == 200
    assert await send(mei, issued, "/me") == INVALID
    assert await send(mei, issued, f"/organizations/{company}") == INVALID
    if permanent == "suspended":
        await priya.call("PATCH", member, status="active")
        assert await send(mei, issued, "/me") == INVALID
        _, page = await mei.call("GET", f"/{company}/credentials")
        assert [item["is_active"] for item in page["items"]] == [False]
        assert (await send(mei, await issue(mei, company, READ), "/me"))[0] == 200


@pytest.mark.parametrize(
    ("stop", "restart", "works_again"),
    [
        (
            "UPDATE principals SET status = 'disabled'",
            "UPDATE principals SET status = 'active'",
            False,
        ),
        (
            "UPDATE organizations SET status = 'suspended'",
            "UPDATE organizations SET status = 'active'",
            True,
        ),
        (
            "UPDATE human_credentials SET expires_at = now()",
            "SELECT 1",
            False,
        ),
    ],
    ids=["account", "organization", "expiry"],
)
async def test_a_credential_stops_at_once(
    meet: Meet,
    owner: psycopg.Connection,
    stop: LiteralString,
    restart: LiteralString,
    works_again: bool,
) -> None:
    (priya,) = await meet.again("priya")
    issued = await issue(priya, await priya.create("Northwind Labs"), READ)
    owner.execute(stop)
    assert await send(priya, issued, "/me") == INVALID
    owner.execute(restart)
    assert (await send(priya, issued, "/me"))[0] == (200 if works_again else 401)


async def test_a_wrong_secret_is_refused_like_an_unknown_credential(meet: Meet) -> None:
    (priya,) = await meet.again("priya")
    issued = await issue(priya, await priya.create("Northwind Labs"), READ)
    prefix, secret = split_token(issued["token"])
    for token in (
        f"{prefix}_{'A' * 43}",
        f"navis_human_{uuid4().hex}_{secret}",
        issued["token"].replace("human", "agent"),
    ):
        assert await send(priya, {"token": token}, "/organizations/" + str(uuid4())) == INVALID


# Other people


async def test_nobody_reaches_the_credentials_of_someone_else(
    northwind: Northwind, owner: psycopg.Connection, session: AsyncSession
) -> None:
    mei, company = northwind.mei, northwind.id
    hers = await issue(mei, company, READ)
    own = f"/{northwind.contoso}/credentials/{hers['id']}"
    assert await northwind.jonas.call("DELETE", own) == UNKNOWN_CREDENTIAL
    assert await northwind.jonas.call("GET", f"/{company}/credentials") == DENIED
    path = f"/{company}/credentials"
    assert await northwind.priya.call("GET", path) == (200, {"items": [], "next": None})
    assert await northwind.priya.call("DELETE", f"{path}/{hers['id']}") == UNKNOWN_CREDENTIAL
    assert rows(owner, "SELECT count(*) FROM human_credentials WHERE revoked_at IS NULL") == [(1,)]

    # The database refuses by itself what the application would never ask.
    token, organization = hers["token"], UUID(company)
    credentials = "SELECT 1 FROM human_credentials"
    for actor, presented, expected in (
        (mei.id, None, 1),
        (northwind.priya.id, None, 0),
        (northwind.jonas.id, None, 0),
        (northwind.jonas.id, token, 1),  # whoever has the token, as at authentication
    ):
        found = await attempt(session, organization, actor, credentials, human_token=presented)
        assert found == expected
    # Someone else's credential gives no role to whoever claims to be another person.
    for actor, expected in ((mei.id, 1), (northwind.priya.id, 0)):
        role = "SELECT 1 WHERE iam_current_role() IS NOT NULL"
        assert await attempt(session, organization, actor, role, human_token=token) == expected
    insert = (
        "INSERT INTO human_credentials (id, principal_id, organization_id, digest, permissions, "
        "principal_epoch, membership_epoch, expires_at) "
        "VALUES (:new, :holder, :organization, '\\x00', '{}', 0, 0, now() + interval '1 day')"
    )
    revoke = "UPDATE human_credentials SET revoked_at = now()"
    new = {"new": uuid4(), "holder": mei.id}
    await refused(attempt(session, organization, northwind.priya.id, insert, others=new))
    outsider = new | {"holder": northwind.jonas.id}
    await refused(attempt(session, organization, northwind.jonas.id, insert, others=outsider))
    for change in ("expires_at = now()", "permissions = '{}'", "principal_epoch = 1"):
        await refused(
            attempt(session, organization, mei.id, f"UPDATE human_credentials SET {change}")  # noqa: S608
        )
    await refused(attempt(session, organization, mei.id, "DELETE FROM human_credentials"))
    await refused(attempt(session, organization, mei.id, "SELECT FROM deployment"))
    assert await attempt(session, organization, northwind.priya.id, revoke) == 0
    # These work, so the refusals above mean something. A revocation cannot be undone.
    assert await attempt(session, organization, mei.id, insert, others=new) == 1
    assert await attempt(session, organization, mei.id, revoke) == 2
    undo = "UPDATE human_credentials SET revoked_at = NULL"
    assert await attempt(session, organization, mei.id, undo) == 0


async def test_nothing_happens_without_its_event(
    meet: Meet, session: AsyncSession, owner: psycopg.Connection
) -> None:
    (priya,) = await meet.again("priya")
    company = OrganizationId(UUID(await priya.create("Northwind Labs")))
    access = await authorize(session, PrincipalId(priya.id), company)
    scope, day = {Permission.READ_ORGANIZATION}, timedelta(days=1)
    issued, token = await issue_human_credential(session, access, permissions=scope, lifetime=day)
    presented = await authenticate_credential(session, token)
    snapshot: LiteralString = (
        "SELECT (SELECT array_agg(c::text) FROM human_credentials c), "
        "(SELECT count(*) FROM security_events)"
    )
    before = rows(owner, snapshot)
    owner.execute("REVOKE INSERT (action) ON security_events FROM navis_runtime")
    for operation in (
        lambda: issue_human_credential(session, access, permissions=scope, lifetime=day),
        lambda: renew_human_credential(session, presented, lifetime=day),
        lambda: revoke_human_credential(session, access, issued.id),
    ):
        with pytest.raises(DBAPIError):
            await operation()
    assert rows(owner, snapshot) == before
