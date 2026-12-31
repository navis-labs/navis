"""The one place that turns a bearer token into what its holder may do."""

from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import AccessContext, AgentAccess
from navis.iam.credentials import authenticate_agent
from navis.iam.human_credentials import authenticate_credential
from navis.iam.tokens import read_token


async def authenticate_token(session: AsyncSession, token: str) -> AccessContext | AgentAccess:
    """Accept the credential of a human or an agent, or refuse without saying why."""
    match read_token(token):
        case ("human", _):
            return await authenticate_credential(session, token)
        case _:
            return await authenticate_agent(session, token)
