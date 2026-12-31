"""Base class for expected failures that are reported to API clients."""

from collections.abc import Mapping
from http import HTTPStatus
from types import MappingProxyType
from typing import ClassVar


class AppError(Exception):
    """An expected failure with a stable public code.

    Modules subclass this and set `status` and `code`. `detail` is sent to the
    client, so it must never contain internal information. Attach the internal
    reason with `raise ... from error`; it is logged but not returned.
    """

    status: ClassVar[HTTPStatus]
    code: ClassVar[str]
    headers: ClassVar[Mapping[str, str]] = MappingProxyType({})

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class ServiceUnavailableError(AppError):
    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "service_unavailable"
