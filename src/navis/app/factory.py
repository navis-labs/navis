"""Assemble the application."""

from importlib.metadata import version

from fastapi import FastAPI
from fastapi.middleware import Middleware
from fastapi.middleware.cors import CORSMiddleware

from navis.app.lifecycle import build_lifespan
from navis.iam.api import (
    install_agents,
    install_authentication,
    install_human_credentials,
    install_invitations,
    install_organizations,
)
from navis.platform import health
from navis.platform.config import Settings
from navis.platform.errors import (
    PROBLEM_RESPONSES,
    install_problem_openapi,
    register_exception_handlers,
)
from navis.platform.middleware import (
    CORRELATION_ID_HEADER,
    REQUEST_ID_HEADER,
    BodyLimitMiddleware,
    RequestContextMiddleware,
    UnhandledErrorMiddleware,
)


def create_app(settings: Settings) -> FastAPI:
    """Build an application from explicit settings, with no I/O and no global state."""
    app = FastAPI(
        title="NavisLabs API",
        version=version("navis"),
        lifespan=build_lifespan(settings),
        middleware=_middleware(settings),
        responses=PROBLEM_RESPONSES,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        # Tracing is deferred. FastAPI's built-in telemetry is on by default and would
        # record exception messages without our redaction.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )
    register_exception_handlers(app)
    install_problem_openapi(app)
    app.include_router(health.router)
    install_authentication(app, settings)
    install_organizations(app, settings)
    install_invitations(app, settings)
    install_agents(app)
    install_human_credentials(app)
    return app


def _middleware(settings: Settings) -> list[Middleware]:
    """Outermost first. Request context wraps everything, so every response has an ID."""
    middleware = [Middleware(RequestContextMiddleware)]
    if settings.cors_allowed_origins:
        middleware.append(
            Middleware(
                CORSMiddleware,
                allow_origins=settings.cors_allowed_origins,
                allow_credentials=settings.cors_allow_credentials,
                allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                allow_headers=["Authorization", "Content-Type", CORRELATION_ID_HEADER],
                expose_headers=[REQUEST_ID_HEADER, CORRELATION_ID_HEADER],
            )
        )
    middleware += [
        Middleware(UnhandledErrorMiddleware),
        Middleware(BodyLimitMiddleware, max_bytes=settings.max_request_body_bytes),
    ]
    return middleware
