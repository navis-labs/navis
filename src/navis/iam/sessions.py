"""Browser sessions. The browser holds a random token, and the database only its digest."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from secrets import token_urlsafe
from typing import Any
from uuid import uuid7

from sqlalchemy import ColumnElement, DateTime, Row, delete, func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import AccessContext, OrganizationId, PrincipalId, Role
from navis.iam.errors import (
    AccountDisabledError,
    AuthenticationRequiredError,
    OrganizationAccessDeniedError,
)
from navis.iam.models import (
    BrowserSession,
    ExternalIdentity,
    HumanIdentity,
    LoginAttempt,
    Principal,
    PrincipalKind,
    PrincipalStatus,
)
from navis.iam.oidc import HumanClaims
from navis.iam.transactions import (
    credential_transaction,
    digest,
    enter_as_human,
    identify,
    login_transaction,
)
from navis.platform.logging import identify_caller

_PURGE_LOCK = 7310442002
_PURGE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class SessionLifetime:
    idle: timedelta
    absolute: timedelta


@dataclass(frozen=True, slots=True)
class ActiveSession:
    principal_id: PrincipalId
    verified_email_digest: bytes | None


async def open_session(
    session: AsyncSession, claims: HumanClaims, lifetime: SessionLifetime
) -> str:
    """Log a verified person in and return the new session's token.

    The first login creates the person. All of it is saved, or none.
    """
    token = token_urlsafe(32)
    known = select(ExternalIdentity.principal_id).where(
        ExternalIdentity.issuer == claims.issuer, ExternalIdentity.subject == claims.subject
    )
    async with login_transaction(session, claims.issuer, claims.subject):
        await purge_expired(session, BrowserSession)
        principal_id = await session.scalar(known)
        epoch = 0
        if principal_id is None:
            principal_id = PrincipalId(uuid7())
            await identify(session, principal_id, token)
            await create_human(session, principal_id, claims.display_name)
            await session.execute(
                insert(ExternalIdentity).values(
                    issuer=claims.issuer, subject=claims.subject, principal_id=principal_id
                )
            )
        else:
            await identify(session, principal_id, token)
            query = select(Principal.status, Principal.session_epoch)
            status, epoch = (await session.execute(query.where(Principal.id == principal_id))).one()
            if status is not PrincipalStatus.ACTIVE:
                raise AccountDisabledError
        await session.execute(
            insert(BrowserSession).values(
                digest=digest(token),
                principal_id=principal_id,
                expires_at=func.now() + lifetime.idle,
                absolute_expires_at=func.now() + lifetime.absolute,
                principal_epoch=epoch,
                verified_email_digest=(
                    None if claims.verified_email is None else digest(claims.verified_email)
                ),
            )
        )
    return token


async def authenticate(
    session: AsyncSession, token: str, lifetime: SessionLifetime
) -> ActiveSession:
    """Return who holds this session, and keep it alive."""
    current, _ = await _authenticate(session, token, lifetime)
    return ActiveSession(current.principal_id, current.verified_email_digest)


async def authenticate_member(
    session: AsyncSession, token: str, lifetime: SessionLifetime, organization_id: OrganizationId
) -> AccessContext:
    """`authenticate` and `authorize` in one transaction."""
    current, role = await _authenticate(session, token, lifetime, organization_id)
    if role is None:
        raise OrganizationAccessDeniedError
    return AccessContext(current.principal_id, organization_id, role)


async def _authenticate(
    session: AsyncSession,
    token: str,
    lifetime: SessionLifetime,
    organization_id: OrganizationId | None = None,
) -> tuple[Row[*tuple[Any, ...]], Role | None]:
    """The session, and the role that its human has in the organization, if one is given."""
    renewed: ColumnElement[datetime] = func.least(
        func.now() + lifetime.idle,
        BrowserSession.absolute_expires_at,
        type_=DateTime(timezone=True),
    )
    query = (
        select(
            BrowserSession.principal_id,
            BrowserSession.verified_email_digest,
            # Not on every request: that would turn each read into a write.
            (renewed > BrowserSession.expires_at + lifetime.idle / 10).label("is_due"),
        )
        .join(Principal, Principal.id == BrowserSession.principal_id)
        .where(
            BrowserSession.digest == digest(token),
            BrowserSession.expires_at > func.now(),
            Principal.status == PrincipalStatus.ACTIVE,
            Principal.session_epoch == BrowserSession.principal_epoch,
        )
    )
    async with credential_transaction(session, token):
        if organization_id is None:
            current, role = (await session.execute(query)).one_or_none(), None
        else:
            holder = query.add_columns(literal(organization_id).label("organization_id"))
            current, role = await enter_as_human(session, holder) or (None, None)
        if current is None:
            raise AuthenticationRequiredError
        if current.is_due:
            await session.execute(
                update(BrowserSession)
                .where(BrowserSession.digest == digest(token))
                .values(expires_at=renewed)
                .execution_options(synchronize_session=False)
            )
    identify_caller(current.principal_id)
    return current, role


async def close_session(session: AsyncSession, token: str) -> None:
    async with credential_transaction(session, token):
        await session.execute(
            delete(BrowserSession)
            .where(BrowserSession.digest == digest(token))
            .execution_options(synchronize_session=False)
        )


async def purge_expired(session: AsyncSession, table: type[LoginAttempt | BrowserSession]) -> None:
    """Delete some expired rows. Each login does this, so no scheduled job is needed."""
    # Two purges could wait for each other's rows, so only one runs at a time.
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(_PURGE_LOCK))):
        return
    expired = (
        select(table.digest)
        .where(table.expires_at <= func.now())
        .order_by(table.expires_at)
        .limit(_PURGE_LIMIT)
    )
    await session.execute(
        delete(table).where(table.digest.in_(expired)).execution_options(synchronize_session=False)
    )


async def create_human(session: AsyncSession, principal_id: PrincipalId, display_name: str) -> None:
    await session.execute(
        insert(Principal).values(
            id=principal_id, kind=PrincipalKind.HUMAN, status=PrincipalStatus.ACTIVE
        )
    )
    await session.execute(
        insert(HumanIdentity).values(
            principal_id=principal_id, kind="human", display_name=display_name
        )
    )
