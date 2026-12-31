"""A server that answers whatever a test wants, over a real connection."""

import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID


class Answer(BaseHTTPRequestHandler):
    """Set the class attributes to choose the answer."""

    seen: list[tuple[str, str | None]]
    status, body = 200, b"{}"
    headers_sent: dict[str, str]
    silence: threading.Event | None = None  # do not answer before it is set

    def do_GET(self) -> None:
        self.seen.append((self.path, self.headers["Authorization"]))
        if self.silence is not None:
            self.silence.wait(20)
        self.send_response(self.status)
        for name, value in ({"Content-Length": str(len(self.body))} | self.headers_sent).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Quiet."""


class _Server(ThreadingHTTPServer):
    request_queue_size = 50  # many clients can connect at once


@contextmanager
def answering() -> Generator[tuple[str, type[Answer]]]:
    handler = type("Handler", (Answer,), {"seen": [], "headers_sent": {}})
    with _Server(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}", handler
        server.shutdown()


def identity(**changes: Any) -> dict[str, Any]:
    """What GET /v1/identity answers."""
    return {
        "id": str(UUID(int=1)),
        "type": "human",
        "display_name": "Priya Raman",
        "access": {
            "organization_id": str(UUID(int=2)),
            "role": "owner",
            "permissions": ["organization:read"],
            "credential_id": str(UUID(int=3)),
            "expires_at": "2030-01-01T00:00:00Z",
        },
    } | changes
