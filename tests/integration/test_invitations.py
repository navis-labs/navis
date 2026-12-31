"""Invitations and ownership transfer over real HTTP, as the restricted login."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.api import (
    AccessContext,
    ActiveSession,
    OrganizationAccessDeniedError,
    OrganizationId,
    PrincipalId,
    Role,
    accept_invitation,
    authorize,
    create_invitation,
    revoke_invitation,
    transfer_ownership,
)
from navis.platform.database import Database
from tests.support.app import LogReader
from tests.support.people import (
    DENIED,
    FORBIDDEN,
    UNKNOWN_MEMBER,
    Meet,
    Northwind,
    Person,
    attempt,
    join,
    problem,
    refused,
    rows,
    until_waiting,
)

INVALID = problem(400, "invalid_invitation")
WRONG_RECIPIENT = problem(403, "wrong_recipient")
UNVERIFIED = problem(403, "verified_email_required")
ALREADY_INVITED = problem(409, "already_invited")
ALREADY_MEMBER = problem(409, "already_member")
REMOVED = problem(409, "membership_removed")
UNKNOWN_INVITATION = problem(404, "invitation_not_found")
NOT_ELIGIBLE = problem(409, "member_not_eligible")
LIFETIME = timedelta(days=7)


@pytest.fixture
async def session(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    database: Database,
) -> AsyncGenerator[AsyncSession]:
    async with database.session() as session:
        yield session


async def invite(by: Person, organization_id: str, role: str = "member", **recipient: Any) -> Any:
    status, issued = await by.call(
        "POST", f"/{organization_id}/invitations", role=role, **recipient
    )
    assert status == 201, issued
    return issued


async def pending(by: Person, organization_id: str) -> list[Any]:
    status, page = await by.call("GET", f"/{organization_id}/invitations")
    assert status == 200
    return page["items"]


def standing(owner: psycopg.Connection, organization_id: str) -> dict[UUID, tuple[str, str]]:
    found = owner.execute(
        "SELECT principal_id, role, status FROM memberships WHERE organization_id = %s",
        [organization_id],
    )
    return {principal_id: (role, status) for principal_id, role, status in found}


# Onboarding


async def test_a_new_colleague_joins_by_invitation(
    meet: Meet, owner: psycopg.Connection, logs: LogReader
) -> None:
    priya = await meet("priya")
    company = await priya.create("Northwind Labs")
    issued = await invite(priya, company, email="Nadia@Example.com")
    token = issued.pop("token")
    expires_at = datetime.fromisoformat(issued["expires_at"])
    assert abs(expires_at - datetime.now(UTC) - LIFETIME) < timedelta(minutes=5)
    assert issued == {
        "id": issued["id"],
        "email": "nadia@example.com",
        "user_id": None,
        "role": "member",
        "invited_by": str(priya.id),
        "expires_at": issued["expires_at"],
    }
    assert await pending(priya, company) == [issued]  # without the token

    nadia, jonas = await asyncio.gather(meet("nadia"), meet("jonas"))
    contoso = await jonas.create("Contoso Robotics")
    assert await nadia.call("GET", f"/{company}") == DENIED
    joined = {"id": company, "kind": "shared", "name": "Northwind Labs", "role": "member"}
    assert await nadia.accept(token) == (200, joined)

    assert await nadia.call("GET", f"/{company}") == (200, joined)
    assert await nadia.names() == ["Northwind Labs"]
    _, page = await nadia.call("GET", f"/{company}/members")
    assert [item["display_name"] for item in page["items"]] == ["Priya Raman", "Nadia Haddad"]
    assert await nadia.call("PATCH", f"/{company}", name="Nadia Labs") == FORBIDDEN
    others = (f"/{contoso}", f"/{contoso}/members", f"/{contoso}/invitations")
    answers = await asyncio.gather(*(nadia.call("GET", path) for path in others))
    assert answers == [DENIED] * 3

    # Nothing of the invitation is left except its history, which names nobody by email.
    assert await pending(priya, company) == []
    assert rows(owner, "SELECT 1 FROM invitations") == []
    invitation_id = UUID(issued["id"])
    granted = {"role": {"from": None, "to": "member"}}
    assert rows(
        owner,
        "SELECT actor_id, action, target_id, invitation_id, changes FROM security_events "
        "WHERE action <> 'organization.created' ORDER BY id",
    ) == [
        (priya.id, "invitation.created", None, invitation_id, granted),
        (nadia.id, "invitation.accepted", nadia.id, invitation_id, granted),
        (nadia.id, "membership.created", nadia.id, invitation_id, granted),
    ]
    output = str(logs()).lower()
    assert token.lower() not in output
    assert "nadia@example.com" not in output


async def test_the_database_keeps_only_a_digest_of_the_token(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    issued = await invite(northwind.priya, northwind.id, email="nadia@example.com")
    (row,) = rows(owner, "SELECT invitations::text, digest FROM invitations")
    assert issued["token"] not in row[0]
    assert len(row[1]) == 32


# Who may invite


async def test_owners_and_admins_invite_members_and_admins_but_no_owners(
    northwind: Northwind, meet: Meet
) -> None:
    invitations = f"/{northwind.id}/invitations"
    for number, person in enumerate((northwind.priya, northwind.tomas)):
        for role in ("member", "admin"):
            await invite(person, northwind.id, role, email=f"{role}{number}@example.com")
        answer = await person.call("POST", invitations, role="owner", email="nadia@example.com")
        assert answer == FORBIDDEN
    (nadia,) = await meet.again("nadia")
    issued = await invite(northwind.tomas, northwind.id, "admin", user_id=str(nadia.id))
    assert (await nadia.accept(issued["token"]))[1]["role"] == "admin"
    await invite(nadia, northwind.id, email="someone@example.com")


async def test_others_cannot_create_list_or_revoke(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    issued = await invite(northwind.priya, northwind.id, email="nadia@example.com")
    path = f"/{northwind.id}/invitations"
    for person, refusal in ((northwind.mei, FORBIDDEN), (northwind.jonas, DENIED)):
        answer = await person.call("POST", path, role="member", email="friend@example.com")
        assert answer == refusal
        assert await person.call("GET", path) == refusal
        assert await person.call("DELETE", f"{path}/{issued['id']}") == refusal
    # Through an organization that Jonas does own, the invitation does not exist.
    own = f"/{northwind.contoso}/invitations"
    assert await northwind.jonas.call("DELETE", f"{own}/{issued['id']}") == UNKNOWN_INVITATION
    assert await pending(northwind.jonas, northwind.contoso) == []
    assert rows(owner, "SELECT email FROM invitations") == [("nadia@example.com",)]


async def test_pending_invitations_are_paged(northwind: Northwind) -> None:
    for number in range(3):
        await invite(northwind.priya, northwind.id, email=f"person{number}@example.com")
    path = f"/{northwind.id}/invitations?limit=2"
    _, first = await northwind.tomas.call("GET", path)
    _, second = await northwind.tomas.call("GET", f"{path}&after={first['next']}")
    assert [item["email"] for item in first["items"] + second["items"]] == [
        f"person{number}@example.com" for number in range(3)
    ]
    assert second["next"] is None
    assert "token" not in str(first)


# Who may accept


async def test_a_stranger_cannot_accept_or_use_up_an_invitation(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    before = standing(owner, northwind.id)
    assert await northwind.jonas.accept(token) == WRONG_RECIPIENT
    assert standing(owner, northwind.id) == before
    assert (await (await meet("nadia")).accept(token))[0] == 200


@pytest.mark.parametrize(
    "claims",
    [
        {"email_verified": False},
        {"email_verified": None},
        {"email_verified": "true"},
        {"email": None},
    ],
    ids=str,
)
async def test_an_address_that_the_provider_did_not_verify_is_no_evidence(
    meet: Meet, owner: psycopg.Connection, claims: dict[str, Any]
) -> None:
    priya = await meet("priya")
    company = await priya.create("Northwind Labs")
    token = (await invite(priya, company, email="nadia@example.com"))["token"]
    assert await (await meet("nadia", **claims)).accept(token) == UNVERIFIED
    assert standing(owner, company) == {priya.id: ("owner", "active")}
    # A new login with evidence is enough, and the refusal did not use up the invitation.
    assert (await (await meet("nadia")).accept(token))[0] == 200


async def test_a_session_from_before_the_upgrade_has_no_verified_email(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    (nadia,) = await meet.again("nadia")
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    owner.execute("UPDATE browser_sessions SET verified_email_digest = NULL")
    assert await nadia.accept(token) == UNVERIFIED


async def test_an_invitation_to_a_user_needs_no_email(northwind: Northwind, meet: Meet) -> None:
    nadia = await meet("nadia", email=None)
    token = (await invite(northwind.priya, northwind.id, user_id=str(nadia.id)))["token"]
    assert await northwind.jonas.accept(token) == WRONG_RECIPIENT
    assert (await nadia.accept(token))[0] == 200


async def test_an_invitation_does_not_reveal_whether_a_user_exists(northwind: Northwind) -> None:
    for user_id in (northwind.jonas.id, uuid4()):
        issued = await invite(northwind.priya, northwind.id, user_id=str(user_id))
        assert issued["user_id"] == str(user_id)


# When an invitation no longer works


async def test_a_revoked_or_unknown_token_is_refused(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    before = standing(owner, northwind.id)
    revoked = await invite(northwind.priya, northwind.id, email="nadia@example.com")
    path = f"/{northwind.id}/invitations/{revoked['id']}"
    assert await northwind.tomas.call("DELETE", path) == (204, None)
    assert await northwind.priya.call("DELETE", path) == UNKNOWN_INVITATION
    (nadia,) = await meet.again("nadia")
    for token in (revoked["token"], "x" * 43):
        assert await nadia.accept(token) == INVALID
    assert standing(owner, northwind.id) == before


async def test_a_token_that_is_no_unicode_text_is_refused(meet: Meet, logs: LogReader) -> None:
    (nadia,) = await meet.again("nadia")
    response = await nadia.browser.post(
        "/v1/invitations/accept",
        content=rb'{"token": "secret\ud800"}',  # half of a character, which JSON can carry
        headers={"Content-Type": "application/json"},
    )
    assert (response.status_code, response.json()["code"]) == (422, "validation_error")
    assert response.json()["errors"][0]["location"] == ["body", "token"]
    assert "secret" not in response.text + str(logs())


async def test_an_expired_token_is_refused_and_can_be_replaced(
    meet: Meet, owner: psycopg.Connection
) -> None:
    priya, nadia = await meet.again("priya", "nadia")
    company = await priya.create("Northwind Labs")
    expired = await invite(priya, company, email="nadia@example.com")
    owner.execute("UPDATE invitations SET expires_at = now()")
    assert await pending(priya, company) == []
    assert await nadia.accept(expired["token"]) == INVALID
    assert standing(owner, company) == {priya.id: ("owner", "active")}
    # It does not stand in the way of the next.
    await invite(priya, company, email="nadia@example.com")


async def test_a_token_works_once(meet: Meet) -> None:
    priya, nadia = await meet.again("priya", "nadia")
    company = await priya.create("Northwind Labs")
    token = (await invite(priya, company, email="nadia@example.com"))["token"]
    assert (await nadia.accept(token))[0] == 200
    assert await nadia.accept(token) == INVALID
    assert await (await meet("nadia")).accept(token) == INVALID


async def test_a_recipient_has_one_pending_invitation(northwind: Northwind) -> None:
    path = f"/{northwind.id}/invitations"
    first = await invite(northwind.priya, northwind.id, email="nadia@example.com")
    again = {"role": "admin", "email": "NADIA@example.com"}
    assert await northwind.tomas.call("POST", path, **again) == ALREADY_INVITED
    assert await pending(northwind.priya, northwind.id) == [
        {name: value for name, value in first.items() if name != "token"}
    ]
    await invite(northwind.jonas, northwind.contoso, email="nadia@example.com")
    await northwind.priya.call("DELETE", f"{path}/{first['id']}")
    await invite(northwind.tomas, northwind.id, "admin", email="nadia@example.com")


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE memberships SET role = 'member' WHERE principal_id = %s",
        "UPDATE memberships SET status = 'suspended' WHERE principal_id = %s",
        "UPDATE memberships SET status = 'removed' WHERE principal_id = %s",
        "UPDATE principals SET status = 'disabled' WHERE id = %s",
    ],
    ids=["demoted", "suspended", "removed", "disabled"],
)
async def test_an_invitation_ends_with_the_rights_of_its_author(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection, change: LiteralString
) -> None:
    token = (await invite(northwind.tomas, northwind.id, email="nadia@example.com"))["token"]
    owner.execute(change, [northwind.tomas.id])
    (nadia,) = await meet.again("nadia")
    assert await nadia.accept(token) == INVALID
    assert nadia.id not in standing(owner, northwind.id)


async def test_nobody_joins_a_suspended_organization(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    (nadia,) = await meet.again("nadia")
    owner.execute("UPDATE organizations SET status = 'suspended' WHERE id = %s", [northwind.id])
    assert await nadia.accept(token) == DENIED
    assert nadia.id not in standing(owner, northwind.id)
    owner.execute("UPDATE organizations SET status = 'active' WHERE id = %s", [northwind.id])
    assert (await nadia.accept(token))[0] == 200


# People who already have a membership


@pytest.mark.parametrize(
    ("status", "refusal"),
    [("active", ALREADY_MEMBER), ("suspended", ALREADY_MEMBER), ("removed", REMOVED)],
)
async def test_an_invitation_changes_no_existing_membership(
    northwind: Northwind, owner: psycopg.Connection, status: str, refusal: object
) -> None:
    mei = northwind.mei
    owner.execute("UPDATE memberships SET status = %s WHERE principal_id = %s", [status, mei.id])
    by_id = {"role": "admin", "user_id": str(mei.id)}
    path = f"/{northwind.id}/invitations"
    assert await northwind.priya.call("POST", path, **by_id) == refusal
    # Nobody can tell whose address this is until she accepts.
    issued = await invite(northwind.priya, northwind.id, "admin", email="mei@example.com")
    assert await mei.accept(issued["token"]) == refusal
    assert standing(owner, northwind.id)[mei.id] == ("member", status)
    assert rows(owner, "SELECT 1 FROM security_events WHERE action = 'membership.created'") == []


# At the same time


async def test_simultaneous_acceptances_admit_one_human_once(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    """Two browsers of one person, and another account with the same verified address."""
    browsers = [
        await meet("nadia"),
        await meet("nadia"),
        await meet("nadia", sub="nadia-at-another-account"),
    ]
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    before = standing(owner, northwind.id)
    with owner.transaction():
        owner.execute("SELECT FROM invitations FOR UPDATE")
        attempts = asyncio.gather(*(browser.accept(token) for browser in browsers))
        await until_waiting(owner, 3)
    outcomes = await attempts
    assert sorted(status for status, _ in outcomes) == [200, 400, 400]
    assert [outcome for outcome in outcomes if outcome[0] == 400] == [INVALID, INVALID]
    assert len(standing(owner, northwind.id)) == len(before) + 1
    assert rows(owner, "SELECT count(*) FROM security_events WHERE action = 'membership.created'")[
        0
    ] == (1,)


async def test_an_invitation_revoked_during_acceptance_admits_nobody(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    (nadia,) = await meet.again("nadia")
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    with owner.transaction():
        owner.execute("DELETE FROM invitations")
        accepting = asyncio.create_task(nadia.accept(token))
        await until_waiting(owner, 1)
    assert await accepting == INVALID
    assert nadia.id not in standing(owner, northwind.id)


async def test_simultaneous_invitations_of_one_person_create_one(northwind: Northwind) -> None:
    path = f"/{northwind.id}/invitations"
    body = {"role": "member", "email": "nadia@example.com"}
    outcomes = await asyncio.gather(
        *(person.call("POST", path, **body) for person in (northwind.priya, northwind.tomas))
    )
    assert sorted(status for status, _ in outcomes) == [201, 409]


# Ownership


async def test_an_owner_transfers_ownership(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    priya, mei, path = northwind.priya, northwind.mei, f"/{northwind.id}/ownership/transfer"
    assert await priya.call("POST", path, user_id=str(mei.id)) == (
        200,
        {"id": str(mei.id), "display_name": "Mei Tanaka", "role": "owner", "status": "active"},
    )
    assert standing(owner, northwind.id) == {
        priya.id: ("admin", "active"),
        northwind.tomas.id: ("admin", "active"),
        mei.id: ("owner", "active"),
    }
    assert rows(
        owner,
        "SELECT actor_id, target_id, changes FROM security_events "
        "WHERE action = 'ownership.transferred'",
    ) == [
        (
            priya.id,
            mei.id,
            {
                "role": {"from": "member", "to": "owner"},
                "actor_role": {"from": "owner", "to": "admin"},
            },
        )
    ]
    assert await priya.call("POST", path, user_id=str(priya.id)) == FORBIDDEN
    assert (await mei.call("PATCH", f"/{northwind.id}", name="Northwind AI"))[0] == 200


async def test_only_an_owner_transfers_and_only_to_an_eligible_member(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    priya, tomas, mei, jonas = northwind.priya, northwind.tomas, northwind.mei, northwind.jonas
    path, before = f"/{northwind.id}/ownership/transfer", standing(owner, northwind.id)
    for person, refusal in ((tomas, FORBIDDEN), (mei, FORBIDDEN), (jonas, DENIED)):
        assert await person.call("POST", path, user_id=str(person.id)) == refusal
        assert await person.call("POST", path, user_id=str(mei.id)) == refusal
    for stranger in (jonas.id, uuid4()):
        assert await priya.call("POST", path, user_id=str(stranger)) == UNKNOWN_MEMBER
    assert await priya.call("POST", path, user_id=str(priya.id)) == NOT_ELIGIBLE
    assert standing(owner, northwind.id) == before

    set_status = "UPDATE memberships SET status = %s WHERE principal_id = %s"
    for status, refusal in (("suspended", NOT_ELIGIBLE), ("removed", UNKNOWN_MEMBER)):
        owner.execute(set_status, [status, mei.id])
        assert await priya.call("POST", path, user_id=str(mei.id)) == refusal
    owner.execute("UPDATE principals SET status = 'disabled' WHERE id = %s", [tomas.id])
    assert await priya.call("POST", path, user_id=str(tomas.id)) == NOT_ELIGIBLE
    appointment = await priya.call("PATCH", f"/{northwind.id}/members/{tomas.id}", role="owner")
    assert appointment == NOT_ELIGIBLE
    assert standing(owner, northwind.id)[priya.id] == ("owner", "active")
    assert rows(owner, "SELECT 1 FROM security_events WHERE action = 'ownership.transferred'") == []


async def test_simultaneous_transfers_leave_one_owner(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    path = f"/{northwind.id}/ownership/transfer"
    with owner.transaction():
        owner.execute("SELECT FROM organizations WHERE id = %s FOR UPDATE", [northwind.id])
        attempts = asyncio.gather(
            *(
                northwind.priya.call("POST", path, user_id=str(person.id))
                for person in (northwind.tomas, northwind.mei)
            )
        )
        await until_waiting(owner, 2)
    assert sorted(status for status, _ in await attempts) == [200, 403]
    roles = [role for role, _ in standing(owner, northwind.id).values()]
    assert roles.count("owner") == 1


async def test_a_recipient_who_is_removed_during_a_transfer_gets_nothing(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    path, mei = f"/{northwind.id}/ownership/transfer", northwind.mei
    with owner.transaction():
        owner.execute("SELECT FROM organizations WHERE id = %s FOR UPDATE", [northwind.id])
        transfer = asyncio.create_task(northwind.priya.call("POST", path, user_id=str(mei.id)))
        await until_waiting(owner, 1)
        owner.execute("UPDATE memberships SET status = 'removed' WHERE principal_id = %s", [mei.id])
    assert await transfer == UNKNOWN_MEMBER
    assert standing(owner, northwind.id)[northwind.priya.id] == ("owner", "active")


# Security events


async def test_nothing_happens_without_its_event(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    company = OrganizationId(UUID(northwind.id))
    jonas = ActiveSession(PrincipalId(northwind.jonas.id), None)
    access = await authorize(session, PrincipalId(northwind.priya.id), company)

    async def create(recipient: UUID) -> tuple[UUID, str]:
        details, token = await create_invitation(
            session,
            access,
            role=Role.MEMBER,
            lifetime=LIFETIME,
            recipient_id=PrincipalId(recipient),
        )
        return details.id, token

    invitation_id, token = await create(northwind.jonas.id)
    snapshot = (
        "SELECT (SELECT array_agg(m::text ORDER BY m::text) FROM memberships m), "
        "(SELECT array_agg(i::text) FROM invitations i), (SELECT count(*) FROM security_events)"
    )
    before = rows(owner, snapshot)
    owner.execute("REVOKE INSERT (action) ON security_events FROM navis_runtime")
    for operation in (
        lambda: create(uuid4()),
        lambda: accept_invitation(session, jonas, token),
        lambda: revoke_invitation(session, access, invitation_id),
        lambda: transfer_ownership(session, access, PrincipalId(northwind.mei.id)),
    ):
        with pytest.raises(DBAPIError):
            await operation()
    assert rows(owner, snapshot) == before
    owner.execute("GRANT INSERT (action) ON security_events TO navis_runtime")
    assert (await accept_invitation(session, jonas, token)).role is Role.MEMBER


async def test_a_context_that_is_out_of_date_is_refused(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    """The second check, for a role that was lost after `authorize`."""
    claimed = AccessContext(
        PrincipalId(northwind.mei.id), OrganizationId(UUID(northwind.id)), Role.OWNER
    )
    before = standing(owner, northwind.id)
    with pytest.raises(OrganizationAccessDeniedError):
        await transfer_ownership(session, claimed, PrincipalId(northwind.tomas.id))
    assert standing(owner, northwind.id) == before


# What the database refuses by itself

JOIN = (
    "INSERT INTO memberships (organization_id, principal_id, role, status) "
    "VALUES (:organization, :actor, 'member', 'active')"
)
INVITE = (
    "INSERT INTO invitations "
    "(organization_id, digest, recipient_id, role, invited_by, expires_at) "
    "VALUES (:organization, '\\x00', :actor, 'member', :actor, now() + interval '1 day')"
)


async def test_the_database_admits_only_as_the_invitation_says(
    northwind: Northwind, meet: Meet, session: AsyncSession, owner: psycopg.Connection
) -> None:
    company, jonas, nadia = UUID(northwind.id), northwind.jonas.id, (await meet("nadia")).id
    token = (await invite(northwind.priya, northwind.id, user_id=str(jonas)))["token"]
    others = {"other": nadia, "foreign": UUID(northwind.contoso)}
    for actor, statement, presented in (
        (jonas, JOIN, None),
        (jonas, JOIN, "another token"),
        (nadia, JOIN, token),
        (jonas, JOIN.replace(":actor", ":other"), token),
        (jonas, JOIN.replace("'member'", "'admin'"), token),
        (jonas, JOIN.replace("'member'", "'owner'"), token),
        (jonas, JOIN.replace("'active'", "'suspended'"), token),
        (jonas, JOIN.replace(":organization", ":foreign"), token),
    ):
        write = attempt(session, company, actor, statement, token=presented, others=others)
        await refused(write)
    owner.execute("UPDATE invitations SET expires_at = now()")
    await refused(attempt(session, company, jonas, JOIN, token=token))
    # The same statement works in time, so the refusals above mean something.
    owner.execute("UPDATE invitations SET expires_at = now() + interval '1 hour'")
    assert await attempt(session, company, jonas, JOIN, token=token) == 1


async def test_the_database_shows_invitations_only_to_managers_and_holders(
    northwind: Northwind, session: AsyncSession
) -> None:
    company, contoso = UUID(northwind.id), UUID(northwind.contoso)
    priya, mei, jonas = northwind.priya.id, northwind.mei.id, northwind.jonas.id
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    await invite(northwind.priya, northwind.id, email="someone@example.com")
    for statement in ("SELECT id FROM invitations", "DELETE FROM invitations"):
        for organization_id, actor in ((company, mei), (company, jonas), (contoso, jonas)):
            assert await attempt(session, organization_id, actor, statement) == 0
    count = "SELECT id FROM invitations"
    assert await attempt(session, contoso, jonas, count, token=token) == 1
    assert await attempt(session, company, priya, count) == 2


async def test_the_database_refuses_forged_and_changed_invitations(
    northwind: Northwind, session: AsyncSession, owner: psycopg.Connection
) -> None:
    company, priya, mei = UUID(northwind.id), northwind.priya.id, northwind.mei.id
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    others = {"other": northwind.tomas.id, "foreign": UUID(northwind.contoso)}
    postpone = "UPDATE invitations SET expires_at = now() + interval '1 year'"
    for actor, statement, presented in (
        (mei, INVITE, None),
        (priya, INVITE.replace("'member', :actor", "'member', :other"), None),
        (priya, INVITE.replace(":organization", ":foreign"), None),
        (priya, "UPDATE invitations SET role = 'admin'", None),
        (northwind.jonas.id, postpone, token),
    ):
        write = attempt(session, company, actor, statement, token=presented, others=others)
        await refused(write)
    assert await attempt(session, company, priya, postpone) == 0
    assert await attempt(session, company, priya, INVITE) == 1
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("UPDATE invitations SET role = 'owner'")


async def test_an_invitation_belongs_to_the_organization_of_its_author(
    northwind: Northwind, owner: psycopg.Connection
) -> None:
    await invite(northwind.priya, northwind.id, email="nadia@example.com")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner.execute("UPDATE invitations SET organization_id = %s", [northwind.contoso])


async def test_a_removed_member_cannot_return_through_an_open_invitation(
    northwind: Northwind, meet: Meet, owner: psycopg.Connection
) -> None:
    (nadia,) = await meet.again("nadia")
    token = (await invite(northwind.priya, northwind.id, email="nadia@example.com"))["token"]
    join(owner, northwind.id, nadia, "member")
    await northwind.priya.call("PATCH", f"/{northwind.id}/members/{nadia.id}", status="removed")
    assert await nadia.accept(token) == REMOVED
    assert await nadia.call("GET", f"/{northwind.id}") == DENIED
