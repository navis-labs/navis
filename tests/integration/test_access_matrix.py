"""Every operation of the API, tried by every kind of caller.

The tables below say what must happen. An operation that is missing from them fails the first test.
"""

import asyncio
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest

from navis.app.factory import create_app
from tests.support.app import make_settings
from tests.support.oidc import another_browser
from tests.support.people import Northwind, Person, rows

ORGANIZATION = "/v1/organizations/{organization_id}"
DAY = 86_400
READ, MEMBERS = "organization:read", "members:read"
EVERYTHING = [
    READ,
    MEMBERS,
    "organization:update",
    "members:manage",
    "owners:manage",
    "agents:read",
    "agents:manage",
]

# Who belongs to the organization, and the status that each of them must get. Sessions of a member,
# an admin and an owner; credentials of the owner that allow reading the organization, and
# everything; and an agent with all permissions that agents can have.
ROLES = ("member", "admin", "owner", "narrow credential", "full credential", "agent")
# In this order, so that what changes the caller comes last.
IN_THE_ORGANIZATION: dict[tuple[str, str], tuple[int, ...]] = {
    ("GET", ""): (200, 200, 200, 200, 200, 200),
    ("PATCH", ""): (403, 200, 200, 403, 200, 403),
    ("GET", "/members"): (200, 200, 200, 403, 200, 200),
    ("PATCH", "/members/{user_id}"): (403, 200, 200, 403, 200, 403),
    ("GET", "/invitations"): (403, 200, 200, 403, 200, 403),
    ("POST", "/invitations"): (403, 201, 201, 403, 201, 403),
    ("DELETE", "/invitations/{invitation_id}"): (403, 204, 204, 403, 204, 403),
    ("GET", "/agents"): (200, 200, 200, 403, 200, 403),
    ("POST", "/agents"): (403, 201, 201, 403, 201, 403),
    ("GET", "/agents/{agent_id}"): (200, 200, 200, 403, 200, 403),
    ("PATCH", "/agents/{agent_id}"): (403, 200, 200, 403, 200, 403),
    ("GET", "/agents/{agent_id}/credentials"): (403, 200, 200, 403, 200, 403),
    ("POST", "/agents/{agent_id}/credentials"): (403, 201, 201, 403, 201, 403),
    ("DELETE", "/agents/{agent_id}/credentials/{credential_id}"): (403, 204, 204, 403, 204, 403),
    ("GET", "/credentials"): (200, 200, 200, 200, 200, 403),
    ("POST", "/credentials"): (201, 201, 201, 403, 403, 403),
    ("DELETE", "/credentials/{credential_id}"): (204, 204, 204, 204, 204, 403),
    ("POST", "/ownership/transfer"): (403, 403, 200, 403, 200, 403),
    ("POST", "/credentials/renew"): (403, 403, 403, 201, 201, 403),
}
# What needs no organization. A session, a human's credential, an agent's credential, nothing.
ABOUT_THE_CALLER = {
    ("GET", "/v1/identity"): (200, 200, 200, 401),
    ("GET", "/v1/me"): (200, 200, 401, 401),
    ("GET", "/v1/agents/me"): (401, 401, 200, 401),
    ("GET", "/v1/organizations"): (200, 200, 401, 401),
    ("POST", "/v1/organizations"): (201, 401, 401, 401),
    ("POST", "/v1/invitations/accept"): (403, 401, 401, 401),  # someone else's invitation
}
# These identify nobody. `test_login.py` covers them.
PUBLIC = {
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("GET", "/v1/auth/login"),
    ("GET", "/v1/auth/callback"),
    ("POST", "/v1/auth/logout"),
}
# Who does not belong to it, or no longer. Every operation above must answer them with this status.
REFUSED = {
    "nobody": 401,
    "malformed credential": 401,
    "unknown credential": 401,
    "expired credential": 401,
    "revoked credential": 401,
    "expired agent credential": 401,
    "revoked agent credential": 401,
    "session and credential": 400,
    "owner through another site": 403,
    "suspended member": 403,
    "owner of another organization": 403,
    "credential of that owner": 403,
    "agent of another organization": 403,
}


def test_every_operation_has_an_expected_outcome() -> None:
    documented = {
        (method.upper(), path)
        for path, operations in create_app(make_settings()).openapi()["paths"].items()
        for method in operations
    }
    organization = {(method, ORGANIZATION + path) for method, path in IN_THE_ORGANIZATION}
    assert documented == organization | set(ABOUT_THE_CALLER) | PUBLIC


@dataclass(frozen=True)
class Target:
    """What the operations are aimed at: one of each, all in the same organization."""

    ids: dict[str, str]
    invitation: str  # its token
    agent: str  # a credential of the agent

    def request(self, method: str, path: str) -> tuple[str, dict[str, Any] | None]:
        """The path, and a body that is valid."""
        body: dict[tuple[str, str], dict[str, Any]] = {
            ("PATCH", ""): {"name": "Renamed"},
            ("PATCH", "/members/{user_id}"): {"role": "admin"},
            ("POST", "/invitations"): {"role": "member", "email": "someone@example.com"},
            ("POST", "/agents"): {"name": "Another bot", "permissions": [READ]},
            ("PATCH", "/agents/{agent_id}"): {"name": "Renamed bot"},
            ("POST", "/credentials"): {"permissions": [READ], "expires_in_seconds": DAY},
            ("POST", "/credentials/renew"): {"expires_in_seconds": DAY},
            ("POST", "/ownership/transfer"): {"user_id": self.ids["user_id"]},
            ("POST", "/v1/organizations"): {"kind": "shared", "name": "Another"},
            ("POST", "/v1/invitations/accept"): {"token": self.invitation},
        }
        body["POST", "/agents/{agent_id}/credentials"] = body["POST", "/credentials"]
        ids = self.ids
        if "/agents/" in path:  # both kinds of credential have the same name in the path
            ids = ids | {"credential_id": ids["agent_credential_id"]}
        url = path if path.startswith("/v1") else ORGANIZATION + path
        return url.format_map(ids), body.get((method, path))


async def succeed(person: Person, method: str, path: str, **body: Any) -> Any:
    status, answer = await person.call(method, path, **body)
    assert status in {200, 201, 204}, answer
    return answer


async def hire(person: Person, organization: str) -> tuple[str, Any]:
    """An agent with all that agents can have: its path, and a credential."""
    scope = {"permissions": [READ, MEMBERS]}
    agent = await succeed(person, "POST", f"/{organization}/agents", name="Release bot", **scope)
    path = f"/{organization}/agents/{agent['id']}"
    return path, await succeed(
        person, "POST", f"{path}/credentials", expires_in_seconds=DAY, **scope
    )


async def own(person: Person, organization: str, *permissions: str) -> Any:
    path = f"/{organization}/credentials"
    wanted = {"permissions": permissions, "expires_in_seconds": DAY}
    return await succeed(person, "POST", path, **wanted)


async def prepare(northwind: Northwind, caller: Person) -> Target:
    """`caller` is who holds the credential that gets revoked."""
    company = northwind.id
    (agent, issued), invited, spare = await asyncio.gather(
        hire(northwind.priya, company),
        succeed(
            northwind.priya,
            "POST",
            f"/{company}/invitations",
            role="member",
            email="nadia@example.com",
        ),
        own(caller, company, READ),
    )
    ids = {
        "organization_id": company,
        "user_id": str(northwind.mei.id),
        "agent_id": agent.rpartition("/")[2],
        "agent_credential_id": issued["id"],
        "credential_id": spare["id"],
        "invitation_id": invited["id"],
    }
    return Target(ids, invited["token"], issued["token"])


@asynccontextmanager
async def bearer(via: Person, token: str) -> AsyncGenerator[httpx.AsyncClient]:
    async with another_browser(via.browser) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client


def state(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    """Everything that a request could have changed."""
    return rows(
        owner,
        "SELECT 'organization', o::text FROM organizations o "
        "UNION ALL SELECT 'member', m::text FROM memberships m "
        "UNION ALL SELECT 'principal', p::text FROM principals p "
        "UNION ALL SELECT 'name', h::text FROM human_identities h "
        "UNION ALL SELECT 'invitation', i::text FROM invitations i "
        "UNION ALL SELECT 'agent', a::text FROM agents a "
        "UNION ALL SELECT 'agent credential', c::text FROM agent_credentials c "
        "UNION ALL SELECT 'credential', c::text FROM human_credentials c "
        "UNION ALL SELECT 'event', e::text FROM security_events e ORDER BY 1, 2",
    )


async def try_all(
    clients: dict[str, httpx.AsyncClient], target: Target, operations: Iterable[tuple[str, str]]
) -> dict[tuple[str, str, str], httpx.Response]:
    """Each client tries each operation. Several at once, but fewer than the connection pool."""
    room = asyncio.Semaphore(8)

    async def attempt(name: str, method: str, path: str) -> tuple[Any, httpx.Response]:
        url, body = target.request(method, path)
        async with room:
            response = await clients[name].request(method, url, json=body)
        return (name, method, path), response

    tries = [attempt(name, *operation) for name in clients for operation in operations]
    return dict(await asyncio.gather(*tries))


@pytest.mark.parametrize("part", range(4))  # of the callers, because a test may take a minute
async def test_outsiders_and_dead_credentials_do_nothing_in_an_organization(
    northwind: Northwind, owner: psycopg.Connection, part: int
) -> None:
    priya, tomas, jonas = northwind.priya, northwind.tomas, northwind.jonas
    target = await prepare(northwind, priya)
    expired, revoked, living, foreign = await asyncio.gather(
        own(priya, northwind.id, *EVERYTHING),
        own(priya, northwind.id, *EVERYTHING),
        own(priya, northwind.id, *EVERYTHING),
        own(jonas, northwind.contoso, *EVERYTHING),
    )
    agent = f"/{northwind.id}/agents/{target.ids['agent_id']}"
    scope = {"permissions": [READ, MEMBERS], "expires_in_seconds": DAY}
    expired_bot = await succeed(priya, "POST", f"{agent}/credentials", **scope)
    (_, foreign_bot), *_ = await asyncio.gather(
        hire(jonas, northwind.contoso),
        succeed(priya, "DELETE", f"/{northwind.id}/credentials/{revoked['id']}"),
        succeed(priya, "DELETE", f"{agent}/credentials/{target.ids['agent_credential_id']}"),
        succeed(priya, "PATCH", f"/{northwind.id}/members/{tomas.id}", status="suspended"),
    )
    owner.execute("UPDATE human_credentials SET expires_at = now() WHERE id = %s", [expired["id"]])
    owner.execute(
        "UPDATE agent_credentials SET expires_at = now() WHERE id = %s", [expired_bot["id"]]
    )
    before = state(owner)

    tokens = {
        "malformed credential": "navis_human_x",
        "unknown credential": f"navis_human_{UUID(int=1).hex}_{'A' * 43}",
        "expired credential": expired["token"],
        "revoked credential": revoked["token"],
        "expired agent credential": expired_bot["token"],
        "revoked agent credential": target.agent,
        "credential of that owner": foreign["token"],
        "agent of another organization": foreign_bot["token"],
    }
    async with (
        another_browser(priya.browser) as nobody,
        another_browser(priya.browser) as both,
        another_browser(priya.browser) as elsewhere,
        another_browser(priya.browser) as holder,
    ):
        nobody.headers["Origin"] = priya.browser.headers["Origin"]
        both.cookies.update(priya.browser.cookies)
        both.headers["Authorization"] = f"Bearer {living['token']}"
        elsewhere.cookies.update(priya.browser.cookies)
        elsewhere.headers["Origin"] = "https://elsewhere.example"
        clients = {
            "nobody": nobody,
            "session and credential": both,
            "suspended member": tomas.browser,
            "owner of another organization": jonas.browser,
            "owner through another site": elsewhere,
        }
        changes = [operation for operation in IN_THE_ORGANIZATION if operation[0] != "GET"]
        names = sorted(REFUSED)[part::4]
        found: dict[tuple[str, str, str], httpx.Response] = {}
        for name in names:
            holder.headers["Authorization"] = f"Bearer {tokens.get(name)}"
            # Other sites may cause a request that only reads, but cannot see the answer.
            tried = changes if name == "owner through another site" else IN_THE_ORGANIZATION
            found |= await try_all({name: clients.get(name, holder)}, target, tried)

    assert {name for name, _, _ in found} == set(names) <= clients.keys() | tokens.keys()
    unexpected = {
        attempted: response.status_code
        for attempted, response in found.items()
        if response.status_code != REFUSED[attempted[0]]
    }
    assert unexpected == {}
    # A refusal tells nothing about the organization.
    assert not [answer for answer in found.values() if "Northwind" in answer.text]
    assert state(owner) == before


@asynccontextmanager
async def acting(
    northwind: Northwind, role: str
) -> AsyncGenerator[tuple[dict[str, httpx.AsyncClient], Target, dict[tuple[str, str], int]]]:
    """Someone with this role or credential, their target, and what they must be answered."""
    person = {"member": northwind.mei, "admin": northwind.tomas}.get(role, northwind.priya)
    target = await prepare(northwind, person)
    expected = {
        operation: statuses[ROLES.index(role)]
        for operation, statuses in IN_THE_ORGANIZATION.items()
    }
    scope = {"narrow credential": [READ], "full credential": EVERYTHING}.get(role)
    if scope is not None:
        token = (await own(person, northwind.id, *scope))["token"]
    else:
        token = target.agent
    async with bearer(person, token) as holder:
        client = person.browser if role in {"member", "admin", "owner"} else holder
        yield {role: client}, target, expected


def changes_something(operation: tuple[str, str], status: int) -> bool:
    return status != 403 and operation[0] != "GET"


@pytest.mark.parametrize("role", ROLES)
async def test_members_read_and_are_refused_as_their_role_and_credential_say(
    northwind: Northwind, owner: psycopg.Connection, role: str
) -> None:
    async with acting(northwind, role) as (clients, target, everything):
        expected = {
            operation: status
            for operation, status in everything.items()
            if not changes_something(operation, status)
        }
        before = state(owner)
        found = await try_all(clients, target, expected)
    refusals = [answer.json() for answer in found.values() if answer.status_code == 403]
    assert {refusal["code"] for refusal in refusals} <= {"permission_denied"}
    assert state(owner) == before  # what was refused did not happen
    assert {key[1:]: answer.status_code for key, answer in found.items()} == expected


# Those who may change almost everything do it in two parts, because a test may take a minute.
CHANGES_IN_PARTS = {
    "member": 1,
    "admin": 2,
    "owner": 2,
    "narrow credential": 1,
    "full credential": 2,
}


@pytest.mark.parametrize(
    ("role", "part", "parts"),
    [(role, part, parts) for role, parts in CHANGES_IN_PARTS.items() for part in range(parts)],
)
async def test_members_change_what_their_role_and_credential_allow(
    northwind: Northwind, role: str, part: int, parts: int
) -> None:
    async with acting(northwind, role) as (clients, target, everything):
        expected = {
            operation: status
            for operation, status in everything.items()
            if changes_something(operation, status)
        }
        expected = dict(list(expected.items())[part::parts])
        found: dict[tuple[str, str, str], httpx.Response] = {}
        for operation in expected:  # one at a time, in the order above
            found |= await try_all(clients, target, [operation])
    assert found
    assert {key[1:]: answer.status_code for key, answer in found.items()} == expected


def test_an_agent_can_change_nothing() -> None:
    """So it has no part above, and the test before shows that every attempt is refused."""
    assert set(ROLES) - CHANGES_IN_PARTS.keys() == {"agent"}
    outcomes = {
        operation: statuses[ROLES.index("agent")]
        for operation, statuses in IN_THE_ORGANIZATION.items()
    }
    assert not [key for key, status in outcomes.items() if changes_something(key, status)]


async def test_an_owner_cannot_reach_others_through_an_organization_of_their_own(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    """The path names Contoso, which Jonas owns, and the ID belongs to Northwind."""
    target = await prepare(northwind, northwind.priya)
    foreign = Target(
        target.ids | {"organization_id": northwind.contoso}, target.invitation, target.agent
    )
    named = [
        operation
        for operation in IN_THE_ORGANIZATION
        if operation[1].count("{") or operation[1] == "/ownership/transfer"
    ]
    before = state(owner)
    credential = await own(northwind.jonas, northwind.contoso, *EVERYTHING)
    issued = [row for row in state(owner) if row not in before]
    async with bearer(northwind.jonas, credential["token"]) as holder:
        clients = {"session": northwind.jonas.browser, "credential": holder}
        found = await try_all(clients, foreign, named)
    assert len(found) == 2 * 9
    unexpected = {
        key: answer.status_code
        for key, answer in found.items()
        if answer.status_code != 404 and answer.json()["code"] != "member_not_eligible"
    }
    assert unexpected == {}
    assert sorted(state(owner)) == sorted(before + issued)


async def test_what_callers_do_outside_an_organization(northwind: Northwind) -> None:
    mei = northwind.mei
    target = await prepare(northwind, mei)
    hers = await own(mei, northwind.id, READ)
    async with (
        bearer(mei, hers["token"]) as credential,
        bearer(mei, target.agent) as agent,
        another_browser(mei.browser) as nobody,
    ):
        nobody.headers["Origin"] = mei.browser.headers["Origin"]
        clients = {
            "session": mei.browser,
            "credential": credential,
            "agent": agent,
            "nobody": nobody,
        }
        found = await try_all(clients, target, ABOUT_THE_CALLER)
    assert {key: answer.status_code for key, answer in found.items()} == {
        (name, *operation): status
        for operation, statuses in ABOUT_THE_CALLER.items()
        for name, status in zip(clients, statuses, strict=True)
    }
