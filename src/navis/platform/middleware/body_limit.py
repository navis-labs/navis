"""Reject oversized request bodies.

FastAPI has a built-in limit, but it runs outside all middleware and replies in
plain text, so its response has no request ID and breaks the error contract.
"""

from http import HTTPStatus

from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from navis.platform.errors import problem_response

_STATUS = HTTPStatus.CONTENT_TOO_LARGE
_DETAIL = "The request body is too large."


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdecimal() and int(declared) > self._max_bytes:
            response = problem_response(_STATUS, code=_STATUS.name.lower(), detail=_DETAIL)
            await response(scope, receive, send)
            return

        received = 0

        # Chunked requests declare no length, so the bytes are counted as they arrive.
        async def counted_receive() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self._max_bytes:
                raise HTTPException(_STATUS, _DETAIL)
            return message

        await self._app(scope, counted_receive, send)
