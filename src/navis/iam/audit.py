"""Records of security-relevant changes, saved in the same transaction as the change itself."""

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import OrganizationId, PrincipalId
from navis.iam.models import AgentCredential, HumanCredential, SecurityAction, SecurityEvent
from navis.platform.logging import current_request_id


async def record_event(
    session: AsyncSession,
    action: SecurityAction,
    *,
    organization_id: OrganizationId,
    actor_id: PrincipalId,
    target_id: PrincipalId | None = None,
    invitation_id: UUID | None = None,
    credential_id: UUID | None = None,
    human_credential_id: UUID | None = None,
    changes: Mapping[str, tuple[str | None, str]] | None = None,
) -> None:
    """Call this while the actor still has a role, so before a change that may end it.

    `changes` maps a field to its old and new value. Never pass a credential or an email address.
    """
    await session.execute(
        insert(SecurityEvent)
        .values(
            organization_id=organization_id,
            actor_id=actor_id,
            action=action,
            target_id=target_id,
            invitation_id=invitation_id,
            credential_id=credential_id,
            human_credential_id=human_credential_id,
            request_id=_request_id(),
            changes={
                field: {"from": old, "to": new} for field, (old, new) in (changes or {}).items()
            },
        )
        .inline()  # returns no ID, because the application may not read events
    )


async def record_revocations(
    session: AsyncSession,
    credential: type[AgentCredential | HumanCredential],
    actor_id: PrincipalId,
    matching: Sequence[ColumnElement[bool]],
) -> None:
    """One event for every matching credential, however many there are. Call it before revoking."""
    table = SecurityEvent.__table__.c
    if issubclass(credential, AgentCredential):
        action, holder = SecurityAction.CREDENTIAL_REVOKED, credential.agent_id
        reference = table.credential_id
    else:
        action, holder = SecurityAction.HUMAN_CREDENTIAL_REVOKED, credential.principal_id
        reference = table.human_credential_id
    await session.execute(
        insert(SecurityEvent)
        .from_select(
            [
                table.organization_id,
                table.actor_id,
                table.action,
                table.target_id,
                reference,
                table.request_id,
                table.changes,
            ],
            select(
                credential.organization_id,
                literal(actor_id, table.actor_id.type),
                literal(action, table.action.type),
                holder,
                credential.id,
                literal(_request_id(), table.request_id.type),
                literal({}, table.changes.type),
            ).where(*matching),
        )
        .inline()
    )


def _request_id() -> UUID | None:
    request_id = current_request_id()
    return None if request_id is None else UUID(request_id)
