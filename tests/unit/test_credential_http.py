"""How requests with credentials are told apart from each other and from login sessions."""

import json
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from navis.app.factory import create_app
from navis.iam.agent_http import AgentChange, NewAgent, NewCredential
from navis.iam.human_credential_http import NewOwnCredential, Renewal
from tests.support.app import LogReader, make_settings, running

ACME = f"/v1/organizations/{UUID(int=1)}"
COOKIE = "__Host-navis_session=x"
TOKEN = f"navis_agent_{'0' * 32}_{'s' * 43}"
HUMAN_TOKEN = TOKEN.replace("agent", "human")
YEAR = 365 * 86_400


@pytest.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    async with running(create_app(make_settings())) as client:
        yield client


def problem(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer",
        "Bearer an-id-token",
        f"bearer {TOKEN}x",
        f"Bearer {TOKEN[:-1]}",
        f"Bearer {TOKEN.upper()}",
        f"Bearer {TOKEN} {TOKEN}",
    ],
)
@pytest.mark.parametrize("path", ["/v1/identity", "/v1/agents/me", ACME, f"{ACME}/agents"])
async def test_what_is_not_a_credential_is_refused(
    client: httpx.AsyncClient, logs: LogReader, path: str, authorization: str
) -> None:
    response = await client.get(path, headers={"Authorization": authorization})
    assert problem(response) == (401, "invalid_credential")
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert TOKEN[:-1] not in response.text + str(logs())


@pytest.mark.parametrize(
    "path", ["/v1/identity", "/v1/me", "/v1/agents/me", "/v1/organizations", ACME]
)
async def test_two_identities_in_one_request_are_refused(
    client: httpx.AsyncClient, path: str
) -> None:
    agent, human = [("Authorization", f"Bearer {token}") for token in (TOKEN, HUMAN_TOKEN)]
    for headers in ([agent, ("Cookie", COOKIE)], [human, ("Cookie", COOKIE)], [agent, human]):
        response = await client.get(path, headers=headers)
        assert problem(response) == (400, "ambiguous_authentication")


async def test_a_credential_is_no_login_and_a_login_is_no_credential(
    client: httpx.AsyncClient,
) -> None:
    for path in ("/v1/me", "/v1/organizations"):
        response = await client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
        assert problem(response) == (401, "authentication_required")
    human = {"Authorization": f"Bearer {HUMAN_TOKEN}"}
    for headers in ({}, {"Cookie": COOKIE}, {"Authorization": "Basic eDp5"}, human):
        response = await client.get("/v1/agents/me", headers=headers)
        assert problem(response) == (401, "invalid_credential")


async def test_nobody_has_no_identity(client: httpx.AsyncClient) -> None:
    for headers in ({}, {"Authorization": "Basic eDp5"}):
        response = await client.get("/v1/identity", headers=headers)
        assert problem(response) == (401, "authentication_required")


async def test_a_credential_needs_no_origin(client: httpx.AsyncClient) -> None:
    """Browsers never send it by themselves, so another site cannot misuse it."""
    response = await client.patch(
        ACME, json={"name": "x"}, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert problem(response) == (503, "service_unavailable")  # looked up in the database


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Bot"},
        {"name": " ", "permissions": []},
        {"name": "Bot", "permissions": ["members:manage"]},
        {"name": "Bot", "permissions": ["agents:manage"]},
        {"name": "Bot", "permissions": ["everything"]},
        {"name": "Bot", "permissions": [], "sponsor_id": str(UUID(int=2))},
        {"name": "Bot", "permissions": [], "organization_id": str(UUID(int=2))},
    ],
)
def test_an_agent_cannot_be_registered_with_more_than_it_may_have(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        NewAgent.model_validate(body)


@pytest.mark.parametrize(
    "body", [{}, {"name": None}, {"status": "disabled"}, {"created_by": str(UUID(int=2))}]
)
def test_a_change_of_an_agent_names_something_known(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AgentChange.model_validate(body)
    assert AgentChange.model_validate({"permissions": []}).permissions == set()


@pytest.mark.parametrize(
    ("body", "more"),
    [
        (NewOwnCredential, {"expires_in_seconds": 3600}),
        (NewCredential, {"expires_in_seconds": 3600}),
        (NewAgent, {"name": "Bot"}),
        (AgentChange, {}),
    ],
)
def test_a_permission_is_named_once(body: type[BaseModel], more: dict[str, Any]) -> None:
    schema = body.model_json_schema()["properties"]["permissions"]
    assert '"uniqueItems": true' in json.dumps(schema)
    both = ["organization:read", "members:read"]
    body.model_validate({"permissions": both, **more})
    with pytest.raises(ValidationError, match="more than once"):
        body.model_validate({"permissions": [*both, both[0]], **more})
    with pytest.raises(ValidationError):  # neither a permission nor hashable
        body.model_validate({"permissions": [{}, {}], **more})


@pytest.mark.parametrize("seconds", [None, 0, 299, 90 * 86_400 + 1])
def test_a_humans_credential_always_expires_within_90_days(seconds: int | None) -> None:
    body: dict[str, Any] = {"permissions": ["organization:read"], "expires_in_seconds": seconds}
    with pytest.raises(ValidationError):
        NewOwnCredential.model_validate(body)
    with pytest.raises(ValidationError):
        Renewal.model_validate({"expires_in_seconds": seconds})
    with pytest.raises(ValidationError):
        NewOwnCredential.model_validate({"permissions": [], "expires_in_seconds": 3600})
    with pytest.raises(ValidationError):  # nobody issues one for someone else
        NewOwnCredential.model_validate(body | {"user_id": str(UUID(int=2))})


@pytest.mark.parametrize("seconds", [None, 0, 299, YEAR + 1])
def test_a_credential_always_expires(seconds: int | None) -> None:
    body = {"permissions": ["organization:read"], "expires_in_seconds": seconds}
    with pytest.raises(ValidationError):
        NewCredential.model_validate(body)


async def test_the_openapi_document_describes_the_credential() -> None:
    schema = create_app(make_settings()).openapi()
    assert schema["components"]["securitySchemes"]["Credential"]["scheme"] == "bearer"
    assert schema["paths"]["/v1/agents/me"]["get"]["security"] == [{"Credential": []}]
