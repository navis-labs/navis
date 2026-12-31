"""Organization endpoints, and the dependency that authorizes a request for one."""

import unicodedata
from http import HTTPStatus
from typing import Annotated, Self, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response, Security
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    model_validator,
)

from navis.iam.access import (
    Access,
    AccessContext,
    CreationPolicy,
    OrganizationId,
    PrincipalId,
    Role,
)
from navis.iam.authentication import authenticate_token
from navis.iam.discovery import list_memberships
from navis.iam.errors import OrganizationAccessDeniedError, PermissionDeniedError
from navis.iam.http import (
    BEARER,
    AuthenticationDep,
    CurrentHuman,
    CurrentIdentity,
    read_bearer,
    read_session,
)
from navis.iam.models import MembershipStatus, OrganizationKind
from navis.iam.organizations import (
    MemberDetails,
    create_organization,
    get_organization,
    list_members,
    rename_organization,
    transfer_ownership,
    update_membership,
)
from navis.iam.sessions import authenticate_member
from navis.platform.config import Settings
from navis.platform.database import SessionDep
from navis.platform.logging import identify_organization

# Control characters, line separators and lone surrogates. PostgreSQL cannot store some of them.
_NOT_IN_NAMES = frozenset({"Cc", "Zl", "Zp", "Cs"})


def forbid_caching(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/v1/organizations", tags=["organizations"], dependencies=[Depends(forbid_caching)]
)


def install_organizations(app: FastAPI, settings: Settings) -> None:
    creators = settings.organization_creators
    app.state.creation_policy = CreationPolicy(
        creators if isinstance(creators, str) else frozenset(map(PrincipalId, creators))
    )
    app.include_router(router)


def _get_creation_policy(request: Request) -> CreationPolicy:
    return cast("CreationPolicy", request.app.state.creation_policy)


async def _authorize(
    organization_id: UUID,
    request: Request,
    authentication: AuthenticationDep,
    session: SessionDep,
    _documented: Annotated[object, Security(BEARER)],
) -> Access:
    organization = OrganizationId(organization_id)
    identify_organization(organization)
    if (token := read_bearer(request, authentication)) is not None:
        access = await authenticate_token(session, token)
        if access.organization_id != organization:
            raise OrganizationAccessDeniedError
        return access
    token = read_session(request, authentication)
    return await authenticate_member(session, token, authentication.lifetime, organization)


# What the human or agent who sent the request may do in the organization that the path names.
# Requires `organization_id` in the path.
CurrentAccess = Annotated[Access, Depends(_authorize)]


async def _require_human(access: CurrentAccess) -> AccessContext:
    if not isinstance(access, AccessContext):
        raise PermissionDeniedError
    return access


# The same, for what only humans may do.
CurrentHumanAccess = Annotated[AccessContext, Depends(_require_human)]


def _check_name(name: str) -> str:
    if any(unicodedata.category(character) in _NOT_IN_NAMES for character in name):
        raise ValueError("must be one line of text")
    return name


Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    AfterValidator(_check_name),
]
PageSize = Annotated[int, Query(ge=1, le=100)]
After = Annotated[UUID | None, Query(description="The `next` of the previous page")]


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _refuse_repetition(value: object, parse: ValidatorFunctionWrapHandler) -> object:
    parsed = parse(value)
    if isinstance(value, list) and len(cast("list[object]", value)) != len(parsed):
        raise ValueError("must not name anything more than once")
    return parsed


# For a set in a request. The OpenAPI document says that its entries are unique.
NO_REPETITION = WrapValidator(_refuse_repetition)


class NewOrganization(RequestBody):
    kind: OrganizationKind
    name: Name


class OrganizationChange(RequestBody):
    name: Name


class OwnershipTransfer(RequestBody):
    user_id: UUID


class MemberChange(RequestBody):
    role: Role | None = None
    status: MembershipStatus | None = None

    @model_validator(mode="after")
    def _change_something(self) -> Self:
        if self.role is None and self.status is None:
            raise ValueError("must change the role or the status")
        return self


class OrganizationView(BaseModel):
    id: UUID
    kind: OrganizationKind
    name: str
    role: Role | None  # the caller's. Agents have none


class MemberView(BaseModel):
    id: UUID
    display_name: str
    role: Role
    status: MembershipStatus


class OrganizationPage(BaseModel):
    items: list[OrganizationView]
    next: UUID | None


class MemberPage(BaseModel):
    items: list[MemberView]
    next: UUID | None


@router.post("", status_code=HTTPStatus.CREATED)
async def create(
    body: NewOrganization,
    human: CurrentHuman,
    policy: Annotated[CreationPolicy, Depends(_get_creation_policy)],
    session: SessionDep,
) -> OrganizationView:
    """Create an organization that the caller owns, if this deployment lets them."""
    created = await create_organization(session, human, policy, kind=body.kind, name=body.name)
    return OrganizationView(
        id=created.organization_id, kind=created.kind, name=created.name, role=created.role
    )


@router.get("")
async def list_own(
    identity: CurrentIdentity, session: SessionDep, limit: PageSize = 50, after: After = None
) -> OrganizationPage:
    """The organizations that the caller can enter. A credential opens only its own."""
    found = await list_memberships(
        session,
        identity.principal_id,
        limit=limit + 1,
        after=None if after is None else OrganizationId(after),
        only=None if identity.access is None else identity.access.organization_id,
    )
    items = [
        OrganizationView(id=item.organization_id, kind=item.kind, name=item.name, role=item.role)
        for item in found[:limit]
    ]
    return OrganizationPage(items=items, next=items[-1].id if len(found) > limit else None)


@router.get("/{organization_id}")
async def read(access: CurrentAccess, session: SessionDep) -> OrganizationView:
    found = await get_organization(session, access)
    role = access.role if isinstance(access, AccessContext) else None
    return OrganizationView(id=found.id, kind=found.kind, name=found.name, role=role)


@router.patch("/{organization_id}")
async def change(
    body: OrganizationChange, access: CurrentHumanAccess, session: SessionDep
) -> OrganizationView:
    """Rename an organization. Requires an admin or owner."""
    changed = await rename_organization(session, access, body.name)
    return OrganizationView(id=changed.id, kind=changed.kind, name=changed.name, role=access.role)


@router.get("/{organization_id}/members")
async def list_directory(
    access: CurrentAccess, session: SessionDep, limit: PageSize = 50, after: After = None
) -> MemberPage:
    """The members, including suspended ones."""
    found = await list_members(
        session, access, limit=limit + 1, after=None if after is None else PrincipalId(after)
    )
    items = [_view_member(item) for item in found[:limit]]
    return MemberPage(items=items, next=items[-1].id if len(found) > limit else None)


@router.patch("/{organization_id}/members/{user_id}")
async def change_member(
    user_id: UUID, body: MemberChange, access: CurrentHumanAccess, session: SessionDep
) -> MemberView:
    """Change a member's role or status. `removed` is final. Only owners may change owners."""
    changed = await update_membership(
        session, access, PrincipalId(user_id), role=body.role, status=body.status
    )
    return _view_member(changed)


@router.post("/{organization_id}/ownership/transfer")
async def transfer(
    body: OwnershipTransfer, access: CurrentHumanAccess, session: SessionDep
) -> MemberView:
    """Make another active member an owner. The caller, an owner until now, becomes an admin."""
    return _view_member(await transfer_ownership(session, access, PrincipalId(body.user_id)))


def _view_member(member: MemberDetails) -> MemberView:
    return MemberView(
        id=member.principal_id,
        display_name=member.display_name,
        role=member.role,
        status=member.status,
    )
