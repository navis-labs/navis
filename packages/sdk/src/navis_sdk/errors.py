"""What can go wrong. No message or attribute contains the credential."""


class NavisError(Exception):
    """Every error that this package raises on purpose."""


class ConfigurationError(NavisError):
    """The address or the credential cannot be used. Nothing was sent."""


class ServerUnreachableError(NavisError):
    """The connection failed. A request that changes something may still have arrived."""


class ServerTimeoutError(ServerUnreachableError):
    """The server took too long."""


class UnexpectedResponseError(NavisError):
    """The answer is not one that a NavisLabs server gives, for example a redirect."""


class ApiError(NavisError):
    """The server refused. Decide by `code`: `detail` is for people and can change."""

    def __init__(self, status: int, code: str, detail: str, request_id: str | None) -> None:
        super().__init__(f"{detail} [{code}]")
        self.status = status
        self.code = code
        self.detail = detail
        self.request_id = request_id  # finds the request in the server's log


class AuthenticationError(ApiError):
    """The credential is wrong, expired or revoked, or does not work for this endpoint."""


class PermissionDeniedError(ApiError):
    """The server knows who sent the request, and they may not do this."""
