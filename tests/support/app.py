"""Build settings, applications and clients without touching the environment."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from navis.platform.config import Settings

type LogReader = Callable[[], list[dict[str, Any]]]

# Nothing listens on port 1. Unit tests must never reach a database.
UNREACHABLE_DATABASE_URL = "postgresql://navis:unit-test@127.0.0.1:1/navis_test_unit"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "database_url": UNREACHABLE_DATABASE_URL,
        **overrides,
    }
    return Settings(**values)


def make_client(app: FastAPI) -> httpx.AsyncClient:
    """Call the app in this event loop, without running its lifespan."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@asynccontextmanager
async def running(app: FastAPI) -> AsyncGenerator[httpx.AsyncClient]:
    """Run the application's real startup and shutdown around a client."""
    async with app.router.lifespan_context(app), make_client(app) as client:
        yield client
