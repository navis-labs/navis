"""Endpoints for the caller's own credentials in one organization."""

from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI
from pydantic import BaseModel, Field

from navis.iam.access import Permission
from navis.iam.human_credentials import (
    MAX_LIFETIME,
    HumanCredentialDetails,
    issue_human_credential,
    list_human_credentials,
    renew_human_credential,
    revoke_human_credential,
)
from navis.iam.organization_http import (
    NO_REPETITION,
    After,
    CurrentHumanAccess,
    PageSize,
    RequestBody,
    forbid_caching,
)
from navis.platform.database import SessionDep

router = APIRouter(
    prefix="/v1/organizations/{organization_id}/credentials",
    tags=["credentials"],
    dependencies=[Depends(forbid_caching)],
)

Lifetime = Annotated[int, Field(ge=300, le=int(MAX_LIFETIME.total_seconds()))]


def install_human_credentials(app: FastAPI) -> None:
    app.include_router(router)


class NewOwnCredential(RequestBody):
    permissions: Annotated[set[Permission], Field(min_length=1), NO_REPETITION] = Field(
        description="At most the caller's own"
    )
    expires_in_seconds: Lifetime


class Renewal(RequestBody):
    expires_in_seconds: Lifetime


class OwnCredentialView(BaseModel):
    id: UUID
    permissions: list[Permission]
    issued_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    is_active: bool


class IssuedOwnCredential(OwnCredentialView):
    token: str = Field(description="Shown only once")


class OwnCredentialPage(BaseModel):
    items: list[OwnCredentialView]
    next: UUID | None


@router.post("", status_code=HTTPStatus.CREATED)
async def issue_own(
    body: NewOwnCredential, access: CurrentHumanAccess, session: SessionDep
) -> IssuedOwnCredential:
    """Issue a credential to yourself. Requires a login session."""
    details, token = await issue_human_credential(
        session,
        access,
        permissions=body.permissions,
        lifetime=timedelta(seconds=body.expires_in_seconds),
    )
    return IssuedOwnCredential(**_view(details).model_dump(), token=token)


@router.post("/renew", status_code=HTTPStatus.CREATED)
async def renew_own(
    body: Renewal, access: CurrentHumanAccess, session: SessionDep
) -> IssuedOwnCredential:
    """Replace the credential that sends this request. It stops working at once."""
    details, token = await renew_human_credential(
        session, access, lifetime=timedelta(seconds=body.expires_in_seconds)
    )
    return IssuedOwnCredential(**_view(details).model_dump(), token=token)


@router.get("")
async def list_own_credentials(
    access: CurrentHumanAccess, session: SessionDep, limit: PageSize = 50, after: After = None
) -> OwnCredentialPage:
    """All credentials that you ever had here, without their tokens."""
    found = await list_human_credentials(session, access, limit=limit + 1, after=after)
    items = [_view(item) for item in found[:limit]]
    return OwnCredentialPage(items=items, next=items[-1].id if len(found) > limit else None)


@router.delete("/{credential_id}", status_code=HTTPStatus.NO_CONTENT)
async def revoke_own(credential_id: UUID, access: CurrentHumanAccess, session: SessionDep) -> None:
    """Revoke one of your credentials, for good."""
    await revoke_human_credential(session, access, credential_id)


def _view(credential: HumanCredentialDetails) -> OwnCredentialView:
    return OwnCredentialView(
        id=credential.id,
        permissions=sorted(credential.permissions),
        issued_at=credential.issued_at,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
        is_active=credential.is_active,
    )
