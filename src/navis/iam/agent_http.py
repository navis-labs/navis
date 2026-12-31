"""Agent endpoints. Humans manage agents, and an agent can ask who it is."""

from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Security
from pydantic import BaseModel, Field, model_validator

from navis.iam.access import AgentAccess, AgentPermission, Permission, PrincipalId
from navis.iam.agents import (
    AgentDetails,
    get_agent,
    get_agent_name,
    list_agents,
    register_agent,
    update_agent,
)
from navis.iam.credentials import (
    CredentialDetails,
    authenticate_agent,
    issue_credential,
    list_credentials,
    revoke_credential,
)
from navis.iam.errors import InvalidCredentialError
from navis.iam.http import BEARER, AuthenticationDep, read_bearer
from navis.iam.models import AgentStatus
from navis.iam.organization_http import (
    NO_REPETITION,
    After,
    CurrentHumanAccess,
    Name,
    PageSize,
    RequestBody,
    forbid_caching,
)
from navis.platform.database import SessionDep

_YEAR = 365 * 86_400

router = APIRouter(prefix="/v1", tags=["agents"], dependencies=[Depends(forbid_caching)])


def install_agents(app: FastAPI) -> None:
    app.include_router(router)


async def _authenticate(
    request: Request,
    authentication: AuthenticationDep,
    session: SessionDep,
    _documented: Annotated[object, Security(BEARER)],
) -> AgentAccess:
    token = read_bearer(request, authentication)
    if token is None:
        raise InvalidCredentialError
    return await authenticate_agent(session, token)


# The agent that sent the request, for endpoints that serve no human.
CurrentAgent = Annotated[AgentAccess, Depends(_authenticate)]


AgentPermissions = Annotated[set[AgentPermission], NO_REPETITION]


class NewAgent(RequestBody):
    name: Name
    permissions: AgentPermissions


class AgentChange(RequestBody):
    name: Name | None = None
    status: AgentStatus | None = None
    permissions: AgentPermissions | None = None
    sponsor_id: UUID | None = None

    @model_validator(mode="after")
    def _change_something(self) -> Self:
        if all(value is None for _, value in self):
            raise ValueError("must change something")
        return self


class NewCredential(RequestBody):
    permissions: AgentPermissions = Field(description="At most those of the agent")
    expires_in_seconds: int = Field(ge=300, le=_YEAR)


class AgentView(BaseModel):
    id: UUID
    name: str
    status: AgentStatus
    permissions: list[Permission]
    sponsor_id: UUID = Field(description="The human responsible for the agent now")
    created_by: UUID
    created_at: datetime


class AgentPage(BaseModel):
    items: list[AgentView]
    next: UUID | None


class CredentialView(BaseModel):
    id: UUID
    permissions: list[Permission]
    issued_by: UUID
    issued_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: UUID | None
    is_active: bool = Field(description="Not expired or revoked, and its issuer is not disabled")


class IssuedCredential(CredentialView):
    token: str = Field(description="Shown only once")


class CredentialPage(BaseModel):
    items: list[CredentialView]
    next: UUID | None


class AgentSelf(BaseModel):
    id: UUID
    name: str
    organization_id: UUID
    permissions: list[Permission] = Field(description="What this credential allows now")
    credential_id: UUID
    credential_expires_at: datetime


@router.get("/agents/me")
async def identify(agent: CurrentAgent, session: SessionDep) -> AgentSelf:
    """The agent whose credential was sent."""
    return AgentSelf(
        id=agent.principal_id,
        name=await get_agent_name(session, agent),
        organization_id=agent.organization_id,
        permissions=sorted(agent.permissions),
        credential_id=agent.credential.id,
        credential_expires_at=agent.credential.expires_at,
    )


@router.post("/organizations/{organization_id}/agents", status_code=HTTPStatus.CREATED)
async def register(body: NewAgent, access: CurrentHumanAccess, session: SessionDep) -> AgentView:
    """Register an agent, which the organization owns. It needs a credential to do anything."""
    created = await register_agent(session, access, name=body.name, permissions=body.permissions)
    return _view(created)


@router.get("/organizations/{organization_id}/agents")
async def list_all(
    access: CurrentHumanAccess, session: SessionDep, limit: PageSize = 50, after: After = None
) -> AgentPage:
    """The agents, including suspended ones."""
    found = await list_agents(
        session, access, limit=limit + 1, after=None if after is None else PrincipalId(after)
    )
    items = [_view(item) for item in found[:limit]]
    return AgentPage(items=items, next=items[-1].id if len(found) > limit else None)


@router.get("/organizations/{organization_id}/agents/{agent_id}")
async def read(agent_id: UUID, access: CurrentHumanAccess, session: SessionDep) -> AgentView:
    return _view(await get_agent(session, access, PrincipalId(agent_id)))


@router.patch("/organizations/{organization_id}/agents/{agent_id}")
async def change(
    agent_id: UUID, body: AgentChange, access: CurrentHumanAccess, session: SessionDep
) -> AgentView:
    """Change an agent. Suspending it revokes its credentials, and reactivating restores none."""
    changed = await update_agent(
        session,
        access,
        PrincipalId(agent_id),
        name=body.name,
        status=body.status,
        permissions=body.permissions,
        sponsor_id=None if body.sponsor_id is None else PrincipalId(body.sponsor_id),
    )
    return _view(changed)


@router.post(
    "/organizations/{organization_id}/agents/{agent_id}/credentials",
    status_code=HTTPStatus.CREATED,
)
async def issue(
    agent_id: UUID, body: NewCredential, access: CurrentHumanAccess, session: SessionDep
) -> IssuedCredential:
    """Issue a credential. Two can be active, so that one can replace the other."""
    details, token = await issue_credential(
        session,
        access,
        PrincipalId(agent_id),
        permissions=body.permissions,
        lifetime=timedelta(seconds=body.expires_in_seconds),
    )
    return IssuedCredential(**_view_credential(details).model_dump(), token=token)


@router.get("/organizations/{organization_id}/agents/{agent_id}/credentials")
async def list_issued(
    agent_id: UUID,
    access: CurrentHumanAccess,
    session: SessionDep,
    limit: PageSize = 50,
    after: After = None,
) -> CredentialPage:
    """All credentials that were ever issued, without their tokens."""
    found = await list_credentials(
        session, access, PrincipalId(agent_id), limit=limit + 1, after=after
    )
    items = [_view_credential(item) for item in found[:limit]]
    return CredentialPage(items=items, next=items[-1].id if len(found) > limit else None)


@router.delete(
    "/organizations/{organization_id}/agents/{agent_id}/credentials/{credential_id}",
    status_code=HTTPStatus.NO_CONTENT,
)
async def revoke(
    agent_id: UUID, credential_id: UUID, access: CurrentHumanAccess, session: SessionDep
) -> None:
    await revoke_credential(session, access, PrincipalId(agent_id), credential_id)


def _view(agent: AgentDetails) -> AgentView:
    return AgentView(
        id=agent.id,
        name=agent.name,
        status=agent.status,
        permissions=sorted(agent.permissions),
        sponsor_id=agent.sponsor_id,
        created_by=agent.created_by,
        created_at=agent.created_at,
    )


def _view_credential(credential: CredentialDetails) -> CredentialView:
    return CredentialView(
        id=credential.id,
        permissions=sorted(credential.permissions),
        issued_by=credential.issued_by,
        issued_at=credential.issued_at,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
        revoked_by=credential.revoked_by,
        is_active=credential.is_active,
    )
