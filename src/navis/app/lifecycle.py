"""Open shared resources at startup and close them at shutdown."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI

from navis.platform.config import Settings
from navis.platform.database import Database, DatabaseUnavailableError
from navis.platform.logging import get_logger

logger = get_logger(__name__)


def build_lifespan(settings: Settings) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        database = Database(settings)
        app.state.database = database
        try:
            # An outage must not cause a crash loop: start anyway and report not ready.
            try:
                await database.check()
            except DatabaseUnavailableError as error:
                logger.warning("database_unavailable_at_startup", exc_info=error)
            logger.info("application_started")
            yield
        except Exception:
            # Uvicorn reports this as text, which our logging withholds.
            logger.exception("application_failed")
            raise
        finally:
            await database.close()
            logger.info("application_stopped")

    return lifespan
