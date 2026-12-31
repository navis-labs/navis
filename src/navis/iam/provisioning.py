"""What operators of a self-hosted deployment can do without a login provider."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid7

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import AccessContext, OrganizationId, PrincipalId, Role
from navis.iam.errors import AlreadyBootstrappedError, NotRecoverableError
from navis.iam.human_credentials import (
    HumanCredentialDetails,
    insert_credential,
    revoke_matching,
)
from navis.iam.models import Deployment, HumanCredential, OrganizationKind
from navis.iam.organizations import insert_organization
from navis.iam.sessions import create_human
from navis.iam.transactions import enter_as_owner, provisioning_transaction


@dataclass(frozen=True, slots=True)
class ProvisionedOwner:
    principal_id: PrincipalId
    organization_id: OrganizationId
    credential: HumanCredentialDetails


async def bootstrap(
    session: AsyncSession,
    *,
    display_name: str,
    organization_name: str,
    kind: OrganizationKind,
    lifetime: timedelta,
) -> tuple[ProvisionedOwner, str]:
    """Create a new human who owns a new organization, once, and return their credential."""
    principal_id, organization_id = PrincipalId(uuid7()), OrganizationId(uuid7())
    async with provisioning_transaction(session):
        if await session.scalar(select(Deployment.id)) is not None:
            raise AlreadyBootstrappedError
        await enter_as_owner(session, principal_id, organization_id)
        await create_human(session, principal_id, display_name)
        await insert_organization(
            session, organization_id, principal_id, kind=kind, name=organization_name
        )
        await session.execute(
            insert(Deployment).values(organization_id=organization_id, principal_id=principal_id)
        )
        return await _issue(session, principal_id, organization_id, lifetime)


async def recover_owner(
    session: AsyncSession, *, lifetime: timedelta
) -> tuple[ProvisionedOwner, str]:
    """Replace all credentials of the owner whom `bootstrap` created. Gives nobody a role."""
    query = select(Deployment.principal_id, Deployment.organization_id)
    async with provisioning_transaction(session):
        owner = (await session.execute(query)).one_or_none()
        if owner is None:
            raise NotRecoverableError
        role = await enter_as_owner(session, owner.principal_id, owner.organization_id)
        if role is not Role.OWNER:
            raise NotRecoverableError
        await revoke_matching(
            session,
            owner.principal_id,
            HumanCredential.principal_id == owner.principal_id,
            HumanCredential.organization_id == owner.organization_id,
        )
        return await _issue(session, owner.principal_id, owner.organization_id, lifetime)


async def _issue(
    session: AsyncSession,
    principal_id: PrincipalId,
    organization_id: OrganizationId,
    lifetime: timedelta,
) -> tuple[ProvisionedOwner, str]:
    access = AccessContext(principal_id, organization_id, Role.OWNER)
    details, token = await insert_credential(
        session, principal_id, organization_id, permissions=access.permissions, lifetime=lifetime
    )
    return ProvisionedOwner(principal_id, organization_id, details), token
