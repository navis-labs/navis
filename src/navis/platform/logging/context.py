"""Request-scoped logging context, isolated per task by context variables."""

from collections.abc import Generator
from contextlib import contextmanager
from uuid import UUID

from structlog.contextvars import (
    bind_contextvars,
    bound_contextvars,
    get_contextvars,
    unbind_contextvars,
)

_CALLER = ("principal_id", "authenticated_by", "organization_id")


@contextmanager
def request_context(*, request_id: str, correlation_id: str) -> Generator[None]:
    """Attach both IDs to every log line written inside the block."""
    with bound_contextvars(request_id=request_id, correlation_id=correlation_id):
        try:
            yield
        finally:
            unbind_contextvars(*_CALLER)


def identify_caller(principal_id: UUID, *, authenticated_by: UUID | None = None) -> None:
    """Name who was authenticated, and with which credential, in the rest of the request's log.

    The events in the database tell who changed something. This tells who read something.
    """
    bind_contextvars(principal_id=str(principal_id))
    if authenticated_by is not None:
        bind_contextvars(authenticated_by=str(authenticated_by))


def identify_organization(organization_id: UUID) -> None:
    """Name the organization that the request asks for, whether or not the caller may enter it."""
    bind_contextvars(organization_id=str(organization_id))


def current_request_id() -> str | None:
    return get_contextvars().get("request_id")
