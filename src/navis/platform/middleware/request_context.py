"""Give every request an identity and write one log line about it."""

import re
import time
from http import HTTPStatus
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from navis.platform.logging import get_logger, request_context

REQUEST_ID_HEADER = "X-Request-ID"
CORRELATION_ID_HEADER = "X-Correlation-ID"

# Client-supplied, so restricted to characters that are harmless in logs and headers.
_VALID_CORRELATION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")

logger = get_logger(__name__)


class RequestContextMiddleware:
    """Assign a request ID and a correlation ID.

    The request ID is always generated here, so it is unique and cannot be forged.
    The correlation ID may come from the caller and links work across services.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        request_id = str(uuid4())
        supplied = Headers(scope=scope).get(CORRELATION_ID_HEADER, "")
        correlation_id = supplied if _VALID_CORRELATION_ID.fullmatch(supplied) else request_id
        status: int | None = None

        async def send_with_ids(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
                headers[CORRELATION_ID_HEADER] = correlation_id
            await send(message)

        started = time.perf_counter()
        with request_context(request_id=request_id, correlation_id=correlation_id):
            try:
                await self._app(scope, receive, send_with_ids)
            finally:
                _log_request(scope, status, duration=time.perf_counter() - started)


def _log_request(scope: Scope, status: int | None, *, duration: float) -> None:
    route = scope.get("route")
    path = route.path if isinstance(route, Route) else "<unmatched>"
    method = scope["method"]
    if method not in {
        "GET",
        "HEAD",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "OPTIONS",
        "TRACE",
        "CONNECT",
    }:
        method = "OTHER"
    # Successful probes arrive every few seconds and would bury real traffic.
    is_healthy_probe = path in {"/health/live", "/health/ready"} and status == HTTPStatus.OK
    log = logger.debug if is_healthy_probe else logger.info
    log(
        "request_completed",
        method=method,
        path=path,
        status=status,
        duration_ms=round(duration * 1000, 2),
    )
