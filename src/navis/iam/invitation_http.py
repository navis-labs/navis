"""Invitation endpoints."""

from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Self, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from pydantic import AfterValidator, BaseModel, Field, SecretStr, model_validator

from navis.iam.access import PrincipalId, Role
from navis.iam.emails import normalize_email
from navis.iam.http import CurrentSession
from navis.iam.invitations import (
    InvitationDetails,
    accept_invitation,
    create_invitation,
    list_invitations,
    revoke_invitation,
)
from navis.iam.organization_http import (
    After,
    CurrentHumanAccess,
    OrganizationView,
    PageSize,
    RequestBody,
    forbid_caching,
)
from navis.platform.config import Settings
from navis.platform.database import SessionDep

router = APIRouter(prefix="/v1", tags=["invitations"], dependencies=[Depends(forbid_caching)])


def install_invitations(app: FastAPI, settings: Settings) -> None:
    app.state.invitation_lifetime = timedelta(seconds=settings.invitation_lifetime_seconds)
    app.include_router(router)


def _get_lifetime(request: Request) -> timedelta:
    return cast("timedelta", request.app.state.invitation_lifetime)


def _check_email(value: str) -> str:
    email = normalize_email(value)
    if email is None:
        raise ValueError("must be an email address in ASCII")
    return email


class NewInvitation(RequestBody):
    """For an email address that the recipient's login provider verifies, or for a user ID."""

    role: Role
    email: Annotated[str, AfterValidator(_check_email)] | None = None
    user_id: UUID | None = None

    @model_validator(mode="after")
    def _name_one_recipient(self) -> Self:
        if (self.email is None) == (self.user_id is None):
            raise ValueError("must name either an email address or a user")
        return self


def _check_token(token: SecretStr) -> SecretStr:
    if any("\ud800" <= character <= "\udfff" for character in token.get_secret_value()):
        raise ValueError("must be Unicode text")  # halves of characters have no digest
    return token


class InvitationToken(RequestBody):
    token: Annotated[SecretStr, Field(min_length=1, max_length=128), AfterValidator(_check_token)]


class InvitationView(BaseModel):
    id: UUID
    email: str | None
    user_id: UUID | None
    role: Role
    invited_by: UUID
    expires_at: datetime


class IssuedInvitation(InvitationView):
    token: str = Field(description="Shown only once")


class InvitationPage(BaseModel):
    items: list[InvitationView]
    next: UUID | None


@router.post("/organizations/{organization_id}/invitations", status_code=HTTPStatus.CREATED)
async def invite(
    body: NewInvitation,
    access: CurrentHumanAccess,
    lifetime: Annotated[timedelta, Depends(_get_lifetime)],
    session: SessionDep,
) -> IssuedInvitation:
    """Invite someone as a member or admin. Sends nothing: pass the token on yourself."""
    details, token = await create_invitation(
        session,
        access,
        role=body.role,
        lifetime=lifetime,
        email=body.email,
        recipient_id=None if body.user_id is None else PrincipalId(body.user_id),
    )
    return IssuedInvitation(**_view(details).model_dump(), token=token)


@router.get("/organizations/{organization_id}/invitations")
async def list_pending(
    access: CurrentHumanAccess, session: SessionDep, limit: PageSize = 50, after: After = None
) -> InvitationPage:
    """The invitations that can still be accepted."""
    found = await list_invitations(session, access, limit=limit + 1, after=after)
    items = [_view(item) for item in found[:limit]]
    return InvitationPage(items=items, next=items[-1].id if len(found) > limit else None)


@router.delete(
    "/organizations/{organization_id}/invitations/{invitation_id}",
    status_code=HTTPStatus.NO_CONTENT,
)
async def revoke(invitation_id: UUID, access: CurrentHumanAccess, session: SessionDep) -> None:
    await revoke_invitation(session, access, invitation_id)


@router.post("/invitations/accept")
async def accept(
    body: InvitationToken, human: CurrentSession, session: SessionDep
) -> OrganizationView:
    """Join the organization. The token works once, and only for its recipient."""
    joined = await accept_invitation(session, human, body.token.get_secret_value())
    return OrganizationView(
        id=joined.organization_id, kind=joined.kind, name=joined.name, role=joined.role
    )


def _view(details: InvitationDetails) -> InvitationView:
    return InvitationView(
        id=details.id,
        email=details.email,
        user_id=details.recipient_id,
        role=details.role,
        invited_by=details.invited_by,
        expires_at=details.expires_at,
    )
