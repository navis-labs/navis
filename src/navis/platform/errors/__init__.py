"""Standard error responses (RFC 9457 Problem Details)."""

from navis.platform.errors.exceptions import AppError, ServiceUnavailableError
from navis.platform.errors.handlers import register_exception_handlers
from navis.platform.errors.openapi import PROBLEM_RESPONSES, install_problem_openapi
from navis.platform.errors.problem import problem_response

__all__ = [
    "PROBLEM_RESPONSES",
    "AppError",
    "ServiceUnavailableError",
    "install_problem_openapi",
    "problem_response",
    "register_exception_handlers",
]
