"""The connection to a server."""

import re
from collections.abc import Callable
from ipaddress import ip_address
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit
from uuid import UUID

import httpx2

from navis_sdk.errors import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    NavisError,
    PermissionDeniedError,
    ServerTimeoutError,
    ServerUnreachableError,
    UnexpectedResponseError,
)
from navis_sdk.models import Identity, Organization

# The rest of the format is the server's business, so that it can change.
_CREDENTIAL = re.compile(r"navis_[A-Za-z0-9_-]+")
_LONGEST_TEXT = 500
_REFUSALS = {401: AuthenticationError, 403: PermissionDeniedError}


class Navis:
    """Uses one server as the human or agent that `credential` belongs to.

    Keeps nothing that the server said, so every call sees what the credential allows then.
    """

    def __init__(self, server: str, credential: str, *, timeout: float = 30) -> None:
        """`timeout` limits, in seconds, how long the server may stay silent."""
        self.server = _check_server(server)
        if _CREDENTIAL.fullmatch(credential) is None:
            raise ConfigurationError("that is not a NavisLabs credential. They start with navis_")
        self._credential = credential
        self._http = httpx2.Client(
            base_url=self.server,
            headers={"Authorization": f"Bearer {credential}", "Accept": "application/json"},
            timeout=timeout,
            follow_redirects=False,
            # A proxy must not see a request that is not encrypted.
            trust_env=self.server.startswith("https://"),
        )

    def __repr__(self) -> str:
        return f"Navis({self.server!r})"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def identity(self) -> Identity:
        """Who the credential belongs to, and what it allows now."""
        return self._parse(Identity.parse, self.request("GET", "/v1/identity"))

    def organization(self, organization_id: UUID | None = None) -> Organization:
        """The organization that the credential opens. The server refuses to show any other."""
        if organization_id is None:
            organization_id = self.identity().access.organization_id
        # UUID() again, because a caller without a type checker can pass a path.
        path = f"/v1/organizations/{UUID(str(organization_id))}"
        return self._parse(Organization.parse, self.request("GET", path))

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """Call an endpoint that has no method here. Returns the JSON of its answer."""
        if not path.startswith("/") or path.startswith("//"):
            raise ConfigurationError("the path must start with a single /")
        try:
            request = self._http.build_request(method, path, json=body)
        except httpx2.InvalidURL:
            raise ConfigurationError("that is not a path") from None
        if _origin(str(request.url)) != _origin(self.server):
            raise ConfigurationError("that path leads to another server")
        failure: NavisError
        # Raised after the except blocks: the original errors hold the request and its credential.
        try:
            response = self._http.send(request)
        except httpx2.TimeoutException:
            failure = ServerTimeoutError(f"{self.server} took too long to answer")
        except httpx2.TransportError as error:
            failure = ServerUnreachableError(f"cannot reach {self.server} ({type(error).__name__})")
        except httpx2.RequestError:  # for example a body that cannot be decompressed
            failure = self._unexpected()
        else:
            return self._read(response)
        raise failure

    def _read(self, response: httpx2.Response) -> Any:
        if response.is_success and not response.content:
            return None
        try:
            answer = response.json()
        except (ValueError, RecursionError):
            answer = None
        if response.is_success and answer is not None:
            return answer
        match answer:
            case {"code": str() as code, "detail": str() as detail} if response.is_error:
                raise _REFUSALS.get(response.status_code, ApiError)(
                    response.status_code,
                    self._redact(code),
                    self._redact(detail),
                    self._redact(response.headers.get("X-Request-ID", "")) or None,
                )
            case _:
                raise self._unexpected(response.status_code)

    def _parse[T](self, parse: Callable[[Any], T], answer: Any) -> T:
        try:
            return parse(answer)
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        raise self._unexpected()

    def _unexpected(self, status: int | None = None) -> UnexpectedResponseError:
        reason = "" if status is None else f" (status {status})"
        return UnexpectedResponseError(
            f"{self.server} did not answer like a NavisLabs server{reason}"
        )

    def _redact(self, text: str) -> str:
        """Whatever answers may repeat what it was sent."""
        return text.replace(self._credential, "[credential]")[:_LONGEST_TEXT]


def _check_server(value: str) -> str:
    """Refuse an address where others could read the credential, or that is ambiguous."""
    server = value.removesuffix("/")
    # Without backslashes, spaces and the like, about which URL parsers disagree.
    if re.fullmatch(r"https?://[A-Za-z0-9.:\[\]-]+", server) is not None:
        try:
            scheme, host, _ = _origin(server)
        except ValueError:
            host = ""
        else:
            if host and (scheme == "https" or _is_loopback(host)):
                return server
    raise ConfigurationError(
        "the server must look like https://navis.example.com. "
        "http works only for a server on this computer"
    )


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname or "", port


def _is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"
