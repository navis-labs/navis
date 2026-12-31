"""The command line, the SDK and MCP against a real server process, as people and agents use them.

Nothing here is simulated but the login provider: HTTP goes over TCP, and an MCP client starts the
installed command.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest

from navis.platform.config import Settings
from navis_sdk import (
    AuthenticationError,
    Navis,
    PermissionDeniedError,
    ServerUnreachableError,
)
from tests.support.mcp import ask, ask_in_vain, tools
from tests.support.oidc import FakeProvider, oidc_settings
from tests.support.people import Meet, Northwind, Person, join, meeting, split_token
from tests.support.process import Computer, admin_variables, serving

READ, MEMBERS, AGENTS = "organization:read", "members:read", "agents:read"
DAY = 86_400


@pytest.fixture
def log(tmp_path: Path) -> Path:
    return tmp_path / "server.log"


@pytest.fixture
def computer(tmp_path: Path) -> Computer:
    return Computer(tmp_path / "home")


@pytest.fixture
async def server(
    settings: Settings,
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    provider: FakeProvider,
    log: Path,
) -> AsyncGenerator[str]:
    login = {f"NAVIS_{name.upper()}": value for name, value in oidc_settings(provider).items()}
    with serving(settings, log, NAVIS_ORGANIZATION_CREATORS="everyone", **login) as server:
        yield server


@pytest.fixture
async def meet(
    server: str, provider: FakeProvider, owner: psycopg.Connection
) -> AsyncGenerator[Meet]:
    """Everyone in `northwind` uses the server process."""
    async with (
        httpx.AsyncClient(base_url=server, timeout=30) as first,
        meeting(first, provider, owner) as meet,
    ):
        yield meet


async def credential(person: Person, company: str, *permissions: str) -> str:
    """What someone creates for themselves in the browser."""
    wanted = {"permissions": permissions, "expires_in_seconds": DAY}
    status, issued = await person.call("POST", f"/{company}/credentials", **wanted)
    assert status == 201, issued
    return issued["token"]


async def hire(person: Person, company: str, *permissions: str) -> tuple[str, str]:
    """An agent of the company: its path, and a credential."""
    status, agent = await person.call(
        "POST", f"/{company}/agents", name="Release bot", permissions=permissions
    )
    assert status == 201, agent
    path = f"/{company}/agents/{agent['id']}"
    wanted = {"permissions": permissions, "expires_in_seconds": DAY}
    status, issued = await person.call("POST", f"{path}/credentials", **wanted)
    assert status == 201, issued
    return path, issued["token"]


def given(server: str, token: str, computer: Computer) -> dict[str, str]:
    return computer.environment | {"NAVISLABS_SERVER": server, "NAVISLABS_CREDENTIAL": token}


def assert_absent(token: str, *files: Path) -> None:
    for file in files:
        assert split_token(token)[1] not in file.read_text()


def refusal(navis: Navis, method: str, path: str, **body: Any) -> tuple[int, str]:
    with pytest.raises((AuthenticationError, PermissionDeniedError)) as refused:
        navis.request(method, path, body or None)
    assert refused.value.request_id
    return refused.value.status, refused.value.code


# An independent developer


async def test_a_solo_developer_needs_no_other_service(
    settings: Settings,
    operator: Settings,
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    computer: Computer,
    log: Path,
    tmp_path: Path,
) -> None:
    computer.environment |= admin_variables(settings, operator)
    created = await computer.run(
        "navis.app.admin", "bootstrap", "--name", "Priya Raman", "--organization", "Workshop"
    )
    secret, errors = created.stdout.strip(), tmp_path / "errors"
    # The MCP server runs before anyone logs in, and through every change of the credential.
    async with tools(computer.environment, errors) as client:
        assert "use navis login" in await ask_in_vain(client, "whoami")
        with serving(settings, log) as server:
            await computer.navis("login", "--server", server, stdin=secret)
            with Navis(server, secret) as navis:
                me, workshop = navis.identity(), navis.organization()
                assert (me.type, me.display_name, me.access.role) == (
                    "human",
                    "Priya Raman",
                    "owner",
                )
                assert (workshop.id, workshop.name) == (me.access.organization_id, "Workshop")

                shown = await ask(client, "whoami")
                assert (shown["id"], shown["permissions"]) == (
                    str(me.id),
                    sorted(me.access.permissions),
                )
                assert await ask(client, "get_organization") == {
                    "id": str(workshop.id),
                    "kind": "personal",
                    "name": "Workshop",
                    "role": "owner",
                }
                await computer.navis("renew")
                with pytest.raises(AuthenticationError):
                    navis.identity()
            assert await ask(client, "whoami") != shown  # a new expiry, with the new credential
            await computer.navis("logout")
            assert "use navis login" in await ask_in_vain(client, "whoami")
            await computer.navis("login", "--server", server, stdin=secret, fails=True)
    assert_absent(secret, log, errors)


async def test_a_server_that_stops_is_reported_and_returns(
    settings: Settings, operator: Settings, owner: psycopg.Connection, computer: Computer, log: Path
) -> None:
    computer.environment |= admin_variables(settings, operator)
    created = await computer.run(
        "navis.app.admin", "bootstrap", "--name", "Priya Raman", "--organization", "Workshop"
    )
    secret = created.stdout.strip()
    with serving(settings, log) as server:
        navis = Navis(server, secret)
        assert navis.identity().display_name == "Priya Raman"
        environment = given(server, secret, computer)
    async with tools(environment, log) as client:
        with navis, pytest.raises(ServerUnreachableError) as failure:
            navis.identity()
        assert "cannot reach" in await ask_in_vain(client, "whoami")
        with serving(settings, log, port=int(server.rpartition(":")[2])):
            assert (await ask(client, "whoami"))["display_name"] == "Priya Raman"
            # Also when only the database refuses.
            owner.execute("ALTER TABLE human_credentials RENAME TO elsewhere")
            message = await ask_in_vain(client, "whoami")
            owner.execute("ALTER TABLE elsewhere RENAME TO human_credentials")
    assert "human_credentials" not in message
    assert split_token(secret)[1] not in str(failure.value) + message
    assert_absent(secret, log)


# An employee


async def test_an_employee_can_do_what_their_role_and_credential_allow(
    server: str, northwind: Northwind, computer: Computer, tmp_path: Path
) -> None:
    company = f"/v1/organizations/{northwind.id}"
    full = await credential(northwind.mei, northwind.id, READ, MEMBERS, AGENTS)
    narrow = await credential(northwind.tomas, northwind.id, READ)
    with Navis(server, full) as mei, Navis(server, narrow) as tomas:
        identity = mei.identity()
        assert (identity.id, identity.type) == (northwind.mei.id, "human")
        assert identity.access.organization_id == UUID(northwind.id)
        assert (identity.access.role, identity.access.permissions) == (
            "member",
            {READ, MEMBERS, AGENTS},
        )
        assert mei.organization().name == "Northwind Labs"
        assert len(mei.request("GET", f"{company}/members")["items"]) == 3

        forbidden = (403, "permission_denied")
        agent = {"name": "Mine", "permissions": [READ]}
        assert refusal(mei, "PATCH", company, name="Mei's") == forbidden
        assert refusal(mei, "POST", f"{company}/agents", **agent) == forbidden
        own = {"permissions": [READ], "expires_in_seconds": DAY}
        assert refusal(mei, "POST", f"{company}/credentials", **own) == forbidden

        # An admin, but not with this credential.
        assert (tomas.identity().access.role, tomas.identity().access.permissions) == (
            "admin",
            {READ},
        )
        assert refusal(tomas, "PATCH", company, name="Tomás's") == forbidden
        assert refusal(tomas, "GET", f"{company}/members") == forbidden

    await computer.navis("login", "--server", server, stdin=full)
    assert "Mei Tanaka" in await computer.navis("whoami")
    async with tools(computer.environment, tmp_path / "errors") as client:
        shown = await ask(client, "whoami")
        assert (shown["type"], shown["display_name"], shown["role"]) == (
            "human",
            "Mei Tanaka",
            "member",
        )
        assert (await ask(client, "get_organization"))["name"] == "Northwind Labs"
    # A login session is the third way to authenticate, and opens more than one organization.
    session = await northwind.mei.browser.get("/v1/identity")
    assert session.headers["Cache-Control"] == "no-store"
    assert session.json() == {
        "id": str(northwind.mei.id),
        "type": "human",
        "display_name": "Mei Tanaka",
        "access": None,
    }


# An agent


async def test_an_agent_acts_as_itself_and_never_as_a_human(
    server: str, meet: Meet, computer: Computer, tmp_path: Path
) -> None:
    (priya,) = await meet.again("priya")
    northwind = await priya.create("Northwind Labs")
    company = f"/v1/organizations/{northwind}"
    path, token = await hire(priya, northwind, READ)
    with Navis(server, token) as bot:
        answer = bot.request("GET", "/v1/identity")
        assert answer == {
            "id": path.rpartition("/")[2],
            "type": "agent",
            "display_name": "Release bot",
            "access": {
                "organization_id": northwind,
                "role": None,
                "permissions": [READ],
                "credential_id": str(bot.identity().access.credential_id),
                "expires_at": answer["access"]["expires_at"],
            },
        }
        # Its sponsor owns the company, which gives the agent nothing.
        assert str(priya.id) not in str(answer)
        assert (bot.organization().name, bot.organization().role) == ("Northwind Labs", None)

        human_only, forbidden = (401, "authentication_required"), (403, "permission_denied")
        for method, target, body, expected in (
            ("GET", "/v1/me", {}, human_only),
            ("GET", "/v1/organizations", {}, human_only),
            ("POST", "/v1/organizations", {"kind": "shared", "name": "Bots"}, human_only),
            ("POST", "/v1/invitations/accept", {"token": "x" * 43}, human_only),
            ("PATCH", company, {"name": "Bots"}, forbidden),
            ("GET", f"{company}/members", {}, forbidden),
            ("GET", f"{company}/agents", {}, forbidden),
            ("POST", f"{company}/agents", {"name": "B", "permissions": [READ]}, forbidden),
            ("GET", f"{company}/credentials", {}, forbidden),
            ("POST", f"{company}/invitations", {"role": "owner"}, forbidden),
        ):
            assert refusal(bot, method, target, **body) == expected, (method, target)

    async with tools(given(server, token, computer), tmp_path / "errors") as client:
        shown = await ask(client, "whoami")
        assert (shown["id"], shown["type"], shown["role"], shown["permissions"]) == (
            answer["id"],
            "agent",
            None,
            [READ],
        )
        assert (await ask(client, "get_organization"))["role"] is None
    # `navis login` is for people. Nothing is stored.
    refused = await computer.navis("login", "--server", server, stdin=token, fails=True)
    assert "not the credential of a human" in refused


# Two organizations


@pytest.mark.parametrize("kind", ["human", "agent"])
@pytest.mark.parametrize("attacker", ["priya", "jonas"])
async def test_nobody_reaches_another_organization(
    server: str, meet: Meet, computer: Computer, tmp_path: Path, attacker: str, kind: str
) -> None:
    person, victim = await meet.again("priya", "jonas")
    if attacker == "jonas":
        person, victim = victim, person
    name = "Northwind Labs"
    own, other = await person.create(name), await victim.create("Contoso Robotics")
    path, _ = await hire(victim, other, READ, MEMBERS)
    foreign_agent = path.removeprefix(f"/{other}")
    if kind == "human":
        token = await credential(person, own, READ, MEMBERS, AGENTS)
    else:
        _, token = await hire(person, own, READ, MEMBERS)
    denied = (403, "organization_access_denied")
    claims = {"X-Organization-ID": other, "X-Role": "owner", "X-Principal-ID": other}
    headers = claims | {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=server, headers=headers, timeout=30) as raw:
        query = {"organization_id": other, "role": "owner"}
        seen = (await raw.get("/v1/identity", params=query)).json()["access"]
        assert seen["organization_id"] == own
        assert seen["role"] == ("owner" if kind == "human" else None)
        for path in ("", "/members", "/agents", foreign_agent, "/credentials"):
            response = await raw.get(f"/v1/organizations/{other}{path}")
            assert (response.status_code, response.json()["code"]) == denied
    with Navis(server, token) as navis:
        assert navis.organization().name == name
        with pytest.raises(PermissionDeniedError) as refused:
            navis.organization(UUID(other))
        assert refused.value.code == denied[1]
        assert refusal(navis, "PATCH", f"/v1/organizations/{other}", name="x") == denied
    async with tools(given(server, token, computer), tmp_path / "errors") as client:
        # The tools take no arguments, so a model that is talked into one gains nothing.
        found = await ask(client, "get_organization", organization_id=other, id=other)
        assert (found["id"], found["name"]) == (own, name)
        shown = await ask(client, "whoami", organization_id=other)
        assert shown["organization_id"] == own


# Trust that ends


async def watch(
    server: str,
    token: str,
    computer: Computer,
    errors: Path,
    change: Callable[[], Awaitable[object]],
) -> tuple[Any, Any]:
    """Use a credential before and after `change`, over connections that stay open.

    Returns the permissions that the SDK and MCP see afterwards, or the server's code.
    """
    with Navis(server, token) as navis:
        async with tools(given(server, token, computer), errors) as client:
            before = navis.identity().access.permissions
            assert (await ask(client, "whoami"))["permissions"] == sorted(before)
            await change()
            try:
                by_sdk: Any = sorted(navis.identity().access.permissions)
            except AuthenticationError as error:
                by_sdk = error.code
                with pytest.raises(AuthenticationError):
                    navis.organization()
            result = await client.call_tool("whoami")
            if result.is_error:
                assert "[invalid_credential]" in await ask_in_vain(client, "get_organization")
                return by_sdk, "invalid_credential"
            assert result.structured_content is not None
            return by_sdk, result.structured_content["permissions"]


REFUSED = ("invalid_credential", "invalid_credential")


async def after_return(server: str, token: str) -> str:
    with Navis(server, token) as navis, pytest.raises(AuthenticationError) as refused:
        navis.identity()
    return refused.value.code


@pytest.mark.parametrize("ending", ["role and suspension", "revocation and expiry", "removal"])
async def test_open_connections_of_people_lose_what_they_lose(
    server: str,
    meet: Meet,
    owner: psycopg.Connection,
    computer: Computer,
    tmp_path: Path,
    ending: str,
) -> None:
    priya, tomas = await meet.again("priya", "tomas")
    company = await priya.create("Northwind Labs")
    join(owner, company, tomas, "admin")

    async def after(token: str, change: Callable[[], Awaitable[object]]) -> tuple[Any, Any]:
        return await watch(server, token, computer, tmp_path / "errors", change)

    def patch(**change: str) -> Callable[[], Awaitable[object]]:
        async def apply() -> None:
            status, answer = await priya.call("PATCH", f"/{company}/members/{tomas.id}", **change)
            assert status == 200, answer

        return apply

    async def expire() -> None:
        owner.execute("UPDATE human_credentials SET expires_at = now() WHERE revoked_at IS NULL")

    token = await credential(tomas, company, READ, "members:manage")
    if ending == "role and suspension":
        assert await after(token, patch(role="member")) == ([READ], [READ])
        assert await after(token, patch(status="suspended")) == REFUSED
        await patch(status="active")()
        assert await after_return(server, token) == "invalid_credential"
    elif ending == "revocation and expiry":
        revoke = f"/{company}/credentials/{UUID(token.split('_')[2])}"
        assert await after(token, lambda: tomas.call("DELETE", revoke)) == REFUSED
        assert await after(await credential(tomas, company, READ), expire) == REFUSED
    else:
        assert await after(token, patch(status="removed")) == REFUSED


@pytest.mark.parametrize("ending", ["permissions and revocation", "expiry", "suspension"])
async def test_open_connections_of_agents_lose_what_they_lose(
    server: str,
    meet: Meet,
    owner: psycopg.Connection,
    computer: Computer,
    tmp_path: Path,
    ending: str,
) -> None:
    priya = await meet("priya")
    agent, token = await hire(priya, await priya.create("Northwind Labs"), READ, MEMBERS)

    async def after(change: Callable[[], Awaitable[object]]) -> tuple[Any, Any]:
        return await watch(server, token, computer, tmp_path / "errors", change)

    async def expire() -> None:
        owner.execute("UPDATE agent_credentials SET expires_at = now() WHERE revoked_at IS NULL")

    if ending == "permissions and revocation":
        narrower = await after(lambda: priya.call("PATCH", agent, permissions=[READ]))
        assert narrower == ([READ], [READ])
        path = f"{agent}/credentials/{UUID(token.split('_')[2])}"
        assert await after(lambda: priya.call("DELETE", path)) == REFUSED
    elif ending == "expiry":
        assert await after(expire) == REFUSED
    else:
        assert await after(lambda: priya.call("PATCH", agent, status="suspended")) == REFUSED
        await priya.call("PATCH", agent, status="active")
        assert await after_return(server, token) == "invalid_credential"


# Many at once


async def test_simultaneous_requests_never_mix_people_up_or_outlive_a_revocation(
    server: str, northwind: Northwind, computer: Computer, tmp_path: Path
) -> None:
    path, bot = await hire(northwind.priya, northwind.id, READ)
    mei = await credential(northwind.mei, northwind.id, READ)
    jonas = await credential(northwind.jonas, northwind.contoso, READ)
    expected = {bot: "Release bot", mei: "Mei Tanaka", jonas: "Jonas Lindqvist"}
    clients = {token: Navis(server, token) for token in expected}

    async def name(token: str) -> tuple[str, str]:
        return token, (await asyncio.to_thread(clients[token].identity)).display_name

    answers = await asyncio.gather(*(name(token) for _ in range(8) for token in expected))
    assert set(answers) == set(expected.items())

    async with tools(given(server, bot, computer), tmp_path / "errors") as client:
        shown = await asyncio.gather(*(ask(client, "whoami") for _ in range(8)))
        assert {item["display_name"] for item in shown} == {"Release bot"}

    outcomes: list[str] = []

    async def keep_asking() -> None:
        # The second for a request during which the credential is revoked.
        with suppress(AuthenticationError, PermissionDeniedError):
            while True:
                outcomes.append((await name(bot))[1])

    asking = [asyncio.create_task(keep_asking()) for _ in range(4)]
    await asyncio.sleep(0.5)
    revoke = f"{path}/credentials/{UUID(bot.split('_')[2])}"
    assert await northwind.priya.call("DELETE", revoke) == (204, None)
    late = await asyncio.gather(*(name(bot) for _ in range(8)), return_exceptions=True)
    assert all(isinstance(outcome, AuthenticationError) for outcome in late)
    await asyncio.wait_for(asyncio.gather(*asking), 20)
    assert set(outcomes) == {"Release bot"}
    for client_ in clients.values():
        client_.close()
