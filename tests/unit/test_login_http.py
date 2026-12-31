"""What the login endpoints decide before they need a database."""

from collections.abc import AsyncGenerator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from navis.app.factory import create_app
from navis.iam.api import CurrentHuman
from tests.support.app import LogReader, make_settings, running
from tests.support.oidc import CLIENT_SECRET, FakeProvider, oidc_settings, running_provider

API, FRONTEND = "https://api.example.com", "https://app.example.com"
HOSTED = {
    "oidc_issuer": "https://login.example.com/",
    "oidc_client_id": "navis",
    "oidc_redirect_uri": f"{API}/v1/auth/callback",
    "login_success_url": FRONTEND,
    "cors_allowed_origins": FRONTEND,
    "cors_allow_credentials": True,
}
SESSION = {"Cookie": "__Host-navis_session=secret-token"}


@pytest.fixture
def app() -> FastAPI:
    app = create_app(make_settings(**HOSTED))

    @app.post("/change")
    async def change(human: CurrentHuman) -> str:
        return str(human)

    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncGenerator[httpx.AsyncClient]:
    async with running(app) as client:
        yield client


def problem(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Cookie": "navis_session=x"},  # another host could have planted this one
        {"Authorization": "Bearer an-id-token"},
    ],
)
async def test_only_a_session_cookie_authenticates(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    response = await client.get("/v1/me", headers=headers)
    assert problem(response) == (401, "authentication_required")


@pytest.mark.parametrize("path", ["/v1/auth/logout", "/change"])
@pytest.mark.parametrize(
    "origin", [None, "null", "https://attacker.example", f"{API}.attacker.example", "", "*"]
)
async def test_changes_from_other_sites_are_refused(
    client: httpx.AsyncClient, path: str, origin: str | None
) -> None:
    headers = SESSION | ({} if origin is None else {"Origin": origin})
    assert problem(await client.post(path, headers=headers)) == (403, "untrusted_origin")


@pytest.mark.parametrize("origin", [API, FRONTEND])
async def test_logout_works_without_a_session_and_clears_the_cookie(
    client: httpx.AsyncClient, origin: str
) -> None:
    response = await client.post("/v1/auth/logout", headers={"Origin": origin})
    assert response.status_code == 204
    cookie = response.headers["Set-Cookie"]
    assert cookie == ('__Host-navis_session=""; HttpOnly; Max-Age=0; Path=/; SameSite=lax; Secure')


async def test_an_origin_that_may_not_send_cookies_is_not_trusted() -> None:
    settings = make_settings(**HOSTED | {"cors_allow_credentials": False})
    async with running(create_app(settings)) as client:
        for origin, status in ((FRONTEND, 403), (API, 204)):
            response = await client.post("/v1/auth/logout", headers={"Origin": origin})
            assert response.status_code == status


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("state=secret-state&code=secret-code", (400, "invalid_login")),
        ("code=secret-code", (422, "validation_error")),
        (f"state=secret-state&code={'secret-code' * 1000}", (422, "validation_error")),
    ],
)
async def test_a_callback_without_a_started_login_is_refused(
    client: httpx.AsyncClient, logs: LogReader, query: str, expected: tuple[int, str]
) -> None:
    response = await client.get(f"/v1/auth/callback?{query}")
    assert problem(response) == expected
    assert "Set-Cookie" not in response.headers
    assert "secret-" not in response.text + str(logs())


async def test_login_can_be_left_unconfigured() -> None:
    async with running(create_app(make_settings())) as client:
        for path in ("/v1/auth/login", "/v1/auth/callback?state=x&code=y"):
            assert problem(await client.get(path)) == (503, "login_not_configured")
        assert problem(await client.get("/v1/me")) == (401, "authentication_required")


async def test_outages_are_reported_and_set_no_cookie(logs: LogReader) -> None:
    async def log_in(provider: FakeProvider, **changes: Any) -> httpx.Response:
        settings = make_settings(**oidc_settings(provider) | changes)
        async with running(create_app(settings)) as client:
            return await client.get("/v1/auth/login")

    async with running_provider() as provider:
        no_database = await log_in(provider)
        no_provider = await log_in(provider, oidc_issuer="http://127.0.0.1:1")
    assert problem(no_database) == (503, "service_unavailable")
    assert problem(no_provider) == (503, "identity_provider_unavailable")
    for response in (no_database, no_provider):
        assert "Set-Cookie" not in response.headers
    assert CLIENT_SECRET not in no_database.text + no_provider.text + str(logs())
