from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from navis.platform.database import DatabaseDep, DatabaseUnavailableError
from navis.platform.errors import ServiceUnavailableError

router = APIRouter(prefix="/health", tags=["health"])


class Liveness(BaseModel):
    status: Literal["alive"] = "alive"


class Readiness(BaseModel):
    status: Literal["ready"] = "ready"


@router.get("/live")
async def live() -> Liveness:
    """The process is running. Deliberately checks no dependency."""
    return Liveness()


@router.get("/ready")
async def ready(database: DatabaseDep) -> Readiness:
    """The process can serve requests, which requires PostgreSQL and a safe login."""
    try:
        await database.check()
    except DatabaseUnavailableError as error:
        raise ServiceUnavailableError("The service is not ready.") from error
    return Readiness()
