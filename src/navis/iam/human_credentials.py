"""Credentials with which a human uses one organization from the command line or a program.

Humans hold them for themselves. Nobody can issue one for someone else.
"""

from collections.abc import Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import (
    AccessContext,
    OrganizationId,
    Permission,
    PresentedCredential,
    PrincipalId,
)
from navis.iam.audit import record_event, record_revocations
from navis.iam.errors import (
    CredentialLimitError,
    CredentialNotFoundError,
    InvalidCredentialError,
    PermissionDeniedError,
    ScopeExceededError,
)
from navis.iam.models import HumanCredential, Membership, Principal, SecurityAction
from navis.iam.tokens import new_token, read_token
from navis.iam.transactions import (
    digest,
    enter_as_human,
    human_credential_transaction,
    personal_transaction,
    tenant_transaction,
)
from navis.platform.logging import identify_caller

MAX_LIFETIME = timedelta(days=90)
_ACTIVE_LIMIT = 10  # for each human in each organization


@dataclass(frozen=True, slots=True)
class HumanCredentialDetails:
    id: UUID
    permissions: frozenset[Permission]
    issued_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    is_active: bool


async def authenticate_credential(session: AsyncSession, token: str) -> AccessContext:
    """Turn a presented token into what it allows, or refuse without saying why."""
    match read_token(token):
        case ("human", credential_id):
            pass
        case _:
            raise InvalidCredentialError
    query = select(
        HumanCredential.principal_id,
        HumanCredential.organization_id,
        HumanCredential.permissions,
        HumanCredential.expires_at,
        HumanCredential.digest,
    ).where(HumanCredential.id == credential_id)
    async with human_credential_transaction(session, token):
        entered = await enter_as_human(session, query)
    if entered is None:
        raise InvalidCredentialError
    found, role = entered
    if role is None or not compare_digest(found.digest, digest(token)):
        raise InvalidCredentialError
    presented = PresentedCredential(
        credential_id, _parse(found.permissions), found.expires_at, found.digest
    )
    identify_caller(found.principal_id, authenticated_by=credential_id)
    return AccessContext(found.principal_id, found.organization_id, role, credential=presented)


async def issue_human_credential(
    session: AsyncSession,
    access: AccessContext,
    *,
    permissions: Set[Permission],
    lifetime: timedelta,
) -> tuple[HumanCredentialDetails, str]:
    """Return a credential of the caller and its token, which cannot be read again.

    Requires a login session: whoever steals a credential cannot turn it into more of them.
    """
    if access.credential is not None:
        raise PermissionDeniedError
    if not permissions <= access.permissions:
        raise ScopeExceededError
    async with personal_transaction(session, access):
        active = await session.scalar(select(func.count()).where(*_own(access), _is_active()))
        if active is None or active >= _ACTIVE_LIMIT:
            raise CredentialLimitError
        return await insert_credential(
            session,
            access.principal_id,
            access.organization_id,
            permissions=permissions,
            lifetime=lifetime,
        )


async def renew_human_credential(
    session: AsyncSession, access: AccessContext, *, lifetime: timedelta
) -> tuple[HumanCredentialDetails, str]:
    """Replace the credential that the caller presented. The new one never allows more."""
    if access.credential is None:
        raise PermissionDeniedError
    async with personal_transaction(session, access):
        renewed = await insert_credential(
            session,
            access.principal_id,
            access.organization_id,
            permissions=access.permissions,
            lifetime=lifetime,
        )
        await revoke_matching(
            session, access.principal_id, HumanCredential.id == access.credential.id
        )
    return renewed


async def list_human_credentials(
    session: AsyncSession, access: AccessContext, *, limit: int, after: UUID | None = None
) -> list[HumanCredentialDetails]:
    """One page of all that the caller ever had here. For the next one, pass the last ID."""
    query = (
        select(
            HumanCredential.id,
            HumanCredential.permissions,
            HumanCredential.issued_at,
            HumanCredential.expires_at,
            HumanCredential.revoked_at,
            _is_active().label("is_active"),
        )
        .where(*_own(access))
        .order_by(HumanCredential.id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(HumanCredential.id > after)
    async with tenant_transaction(session, access):
        rows = (await session.execute(query)).all()
    return [
        HumanCredentialDetails(
            id=row.id,
            permissions=_parse(row.permissions),
            issued_at=row.issued_at,
            expires_at=row.expires_at,
            revoked_at=row.revoked_at,
            is_active=row.is_active,
        )
        for row in rows
    ]


async def revoke_human_credential(
    session: AsyncSession, access: AccessContext, credential_id: UUID
) -> None:
    async with personal_transaction(session, access):
        if not await revoke_matching(
            session, access.principal_id, *_own(access), HumanCredential.id == credential_id
        ):
            raise CredentialNotFoundError


async def insert_credential(
    session: AsyncSession,
    principal_id: PrincipalId,
    organization_id: OrganizationId,
    *,
    permissions: Set[Permission],
    lifetime: timedelta,
) -> tuple[HumanCredentialDetails, str]:
    """In a transaction whose context names both."""
    credential_id, token = new_token("human")
    principal_epoch = select(Principal.session_epoch).where(Principal.id == principal_id)
    membership_epoch = select(Membership.session_epoch).where(
        Membership.principal_id == principal_id, Membership.organization_id == organization_id
    )
    issued = (
        await session.execute(
            insert(HumanCredential)
            .values(
                id=credential_id,
                principal_id=principal_id,
                organization_id=organization_id,
                digest=digest(token),
                permissions=sorted(permissions),
                principal_epoch=principal_epoch.scalar_subquery(),
                membership_epoch=membership_epoch.scalar_subquery(),
                expires_at=func.now() + lifetime,
            )
            .returning(HumanCredential.issued_at, HumanCredential.expires_at)
        )
    ).one()
    await record_event(
        session,
        SecurityAction.HUMAN_CREDENTIAL_ISSUED,
        organization_id=organization_id,
        actor_id=principal_id,
        target_id=principal_id,
        human_credential_id=credential_id,
        changes={
            "permissions": (None, " ".join(sorted(permissions))),
            "expires_at": (None, issued.expires_at.isoformat()),
        },
    )
    details = HumanCredentialDetails(
        id=credential_id,
        permissions=frozenset(permissions),
        issued_at=issued.issued_at,
        expires_at=issued.expires_at,
        revoked_at=None,
        is_active=True,
    )
    return details, token


async def revoke_matching(
    session: AsyncSession, actor_id: PrincipalId, *conditions: ColumnElement[bool]
) -> bool:
    """Revoke for good whatever matches among the credentials of the current human."""
    matching = (HumanCredential.revoked_at.is_(None), *conditions)
    await record_revocations(session, HumanCredential, actor_id, matching)
    revoked = await session.scalars(
        update(HumanCredential)
        .where(*matching)
        .values(revoked_at=func.now())
        .returning(HumanCredential.id)
        .execution_options(synchronize_session=False)
    )
    return bool(revoked.all())


def _own(access: AccessContext) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return (
        HumanCredential.principal_id == access.principal_id,
        HumanCredential.organization_id == access.organization_id,
    )


def _is_active() -> ColumnElement[bool]:
    """As iam_current_role() judges the credential itself."""
    has_current_epochs = exists().where(
        Principal.id == HumanCredential.principal_id,
        Principal.session_epoch == HumanCredential.principal_epoch,
        Membership.principal_id == HumanCredential.principal_id,
        Membership.organization_id == HumanCredential.organization_id,
        Membership.session_epoch == HumanCredential.membership_epoch,
    )
    return and_(
        HumanCredential.revoked_at.is_(None),
        HumanCredential.expires_at > func.now(),
        has_current_epochs,
    )


def _parse(permissions: list[str]) -> frozenset[Permission]:
    """Ignores what this version does not know, such as a permission of a later one."""
    return frozenset(permission for permission in Permission if permission in permissions)
