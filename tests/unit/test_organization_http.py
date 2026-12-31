"""What the organization, invitation and agent endpoints refuse before they need a database."""

from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from navis.app.factory import create_app
from navis.iam.invitation_http import InvitationToken, NewInvitation
from navis.iam.organization_http import MemberChange, NewOrganization
from tests.support.app import make_settings, running

ACME = f"/v1/organizations/{UUID(int=1)}"
AGENT = f"{ACME}/agents/{UUID(int=4)}"
WRITES: list[tuple[str, str, Any]] = [
    ("POST", "/v1/organizations", {"kind": "shared", "name": "Northwind Labs"}),
    ("PATCH", ACME, {"name": "Northwind Labs"}),
    ("PATCH", f"{ACME}/members/{UUID(int=2)}", {"role": "owner"}),
    ("POST", f"{ACME}/ownership/transfer", {"user_id": str(UUID(int=2))}),
    ("POST", f"{ACME}/invitations", {"role": "member", "email": "nadia@example.com"}),
    ("DELETE", f"{ACME}/invitations/{UUID(int=3)}", None),
    ("POST", "/v1/invitations/accept", {"token": "x"}),
    ("POST", f"{ACME}/agents", {"name": "Release bot", "permissions": []}),
    ("PATCH", AGENT, {"name": "Release bot"}),
    ("POST", f"{AGENT}/credentials", {"permissions": [], "expires_in_seconds": 3600}),
    ("DELETE", f"{AGENT}/credentials/{UUID(int=5)}", None),
    ("POST", f"{ACME}/credentials", {"permissions": ["members:read"], "expires_in_seconds": 3600}),
    ("POST", f"{ACME}/credentials/renew", {"expires_in_seconds": 3600}),
    ("DELETE", f"{ACME}/credentials/{UUID(int=5)}", None),
]
READS: list[tuple[str, str, Any]] = [
    ("GET", "/v1/organizations", None),
    ("GET", ACME, None),
    ("GET", f"{ACME}/members", None),
    ("GET", f"{ACME}/invitations", None),
    ("GET", f"{ACME}/agents", None),
    ("GET", f"{ACME}/credentials", None),
    ("GET", AGENT, None),
    ("GET", f"{AGENT}/credentials", None),
]


@pytest.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    settings = make_settings(
        organization_creators="everyone",
        cors_allowed_origins="https://app.example.com",
        cors_allow_credentials=True,
    )
    async with running(create_app(settings)) as client:
        yield client


@pytest.mark.parametrize(("method", "path", "body"), [*READS, *WRITES])
async def test_every_endpoint_requires_a_session(
    client: httpx.AsyncClient, method: str, path: str, body: Any
) -> None:
    headers = {"Origin": "https://app.example.com", "X-User-Id": str(UUID(int=2))}
    response = await client.request(method, path, json=body, headers=headers)
    assert (response.status_code, response.json()["code"]) == (401, "authentication_required")


@pytest.mark.parametrize(("method", "path", "body"), WRITES)
@pytest.mark.parametrize("headers", [{}, {"Origin": "https://attacker.example"}])
async def test_changes_from_other_sites_are_refused(
    client: httpx.AsyncClient, method: str, path: str, body: Any, headers: dict[str, str]
) -> None:
    cookie = {"Cookie": "__Host-navis_session=x"}
    response = await client.request(method, path, json=body, headers=headers | cookie)
    assert (response.status_code, response.json()["code"]) == (403, "untrusted_origin")


@pytest.mark.parametrize(
    "name", ["", " \t ", "x" * 201, "two\nlines", "nul\0", "line\u2028separator", "\ud800", 7, None]
)
def test_unusable_names_are_refused(name: object) -> None:
    with pytest.raises(ValidationError):
        NewOrganization.model_validate({"kind": "shared", "name": name})


@pytest.mark.parametrize("name", ["Zoë's Käserei", "株式会社ナビス", "👩‍💻 Labs"])
def test_names_of_any_language_are_kept(name: str) -> None:
    body = NewOrganization.model_validate({"kind": "personal", "name": f"  {name} "})
    assert body.name == name


@pytest.mark.parametrize(
    "extra", [{"owner_id": str(UUID(int=2))}, {"id": str(UUID(int=2))}, {"status": "active"}]
)
def test_a_client_cannot_choose_more_than_the_kind_and_name(extra: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        NewOrganization.model_validate({"kind": "shared", "name": "Northwind Labs"} | extra)


@pytest.mark.parametrize(
    "body", [{}, {"role": None}, {"role": "superuser"}, {"status": "deleted"}, {"organization": 1}]
)
def test_a_member_change_names_a_known_role_or_status(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MemberChange.model_validate(body)


@pytest.mark.parametrize(
    "recipient",
    [
        {},
        {"email": "nadia@example.com", "user_id": str(UUID(int=2))},
        {"email": "nadia"},
        {"user_id": "nadia@example.com"},
        {"email": "nadia@example.com", "expires_at": "2100-01-01T00:00:00Z"},
        {"email": "nadia@example.com", "invited_by": str(UUID(int=2))},
    ],
)
def test_an_invitation_names_one_recipient_and_nothing_else(recipient: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        NewInvitation.model_validate({"role": "member"} | recipient)


def test_an_invited_address_is_normalized() -> None:
    body = NewInvitation.model_validate({"role": "member", "email": "Nadia@Example.COM"})
    assert body.email == "nadia@example.com"


def test_a_token_is_bounded_and_not_shown_by_accident() -> None:
    assert "secret" not in repr(InvitationToken.model_validate({"token": "secret"}))
    for token in ("", "x" * 129, "\ud800"):
        with pytest.raises(ValidationError):
            InvitationToken.model_validate({"token": token})
