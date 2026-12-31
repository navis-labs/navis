"""FastAPI dependencies for database access."""

from collections.abc import AsyncGenerator
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from navis.platform.database.database import Database


def get_database(request: Request) -> Database:
    return cast("Database", request.app.state.database)


DatabaseDep = Annotated[Database, Depends(get_database)]


async def get_session(database: DatabaseDep) -> AsyncGenerator[AsyncSession]:
    """Provide one session per request.

    It never commits: a commit here could fail after the response was chosen, and
    would hide the transaction boundary from the service that owns it.
    """
    async with database.session() as session:
        yield session


# "function" closes the session before the response is sent. Otherwise a client that reads
# slowly would keep a pooled connection. Streaming responses and background tasks outlive
# the endpoint, so they take DatabaseDep and open a session of their own.
SessionDep = Annotated[AsyncSession, Depends(get_session, scope="function")]
