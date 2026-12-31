"""Turn unexpected exceptions into a safe 500 response."""

from http import HTTPStatus

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from navis.platform.errors import problem_response
from navis.platform.logging import get_logger

logger = get_logger(__name__)


class UnhandledErrorMiddleware:
    """Log the exception once, with its request ID, and reveal nothing to the client.

    Starlette's own catch-all runs outside all middleware, so its response would
    have no request ID or CORS headers.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        response_started = False

        async def track_start(message: Message) -> None:
            nonlocal response_started
            response_started = response_started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self._app(scope, receive, track_start)
        except Exception:
            logger.exception("unhandled_exception")
            if response_started:
                # Too late for an error body. The server must drop the connection so
                # the client does not mistake a partial response for a complete one.
                raise
            response = problem_response(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                code="internal_server_error",
                detail="An unexpected error occurred.",
            )
            await response(scope, receive, send)
