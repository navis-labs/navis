"""Translate exceptions into Problem Details responses.

Unexpected exceptions are handled by `UnhandledErrorMiddleware`, which runs inside
the request context so that the response and the log line share a request ID.
"""

from functools import lru_cache
from http import HTTPStatus
from typing import Any, cast

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from navis.platform.database import is_unavailable
from navis.platform.errors.exceptions import AppError, ServiceUnavailableError
from navis.platform.errors.problem import FieldProblem, problem_response, standard_status
from navis.platform.logging import exception_metadata, get_logger

logger = get_logger(__name__)

# A small body can contain hundreds of thousands of errors.
_MAX_FIELD_PROBLEMS = 100
# Clients choose some names in a location: dictionary keys and unknown fields.
_MAX_LOCATION_DEPTH = 20
_VALIDATION_MESSAGES = {
    "missing": "Field required.",
    "extra_forbidden": "Unexpected field.",
    "int_parsing": "Input must be a valid integer.",
    "int_type": "Input must be an integer.",
    "float_parsing": "Input must be a valid number.",
    "float_type": "Input must be a number.",
    "bool_parsing": "Input must be a valid boolean.",
    "bool_type": "Input must be a boolean.",
    "string_type": "Input must be a string.",
    "string_too_short": "Input is too short.",
    "string_too_long": "Input is too long.",
    "list_type": "Input must be a list.",
    "dict_type": "Input must be an object.",
    "json_invalid": "Invalid JSON.",
    "greater_than": "Input is below the allowed range.",
    "greater_than_equal": "Input is below the allowed range.",
    "less_than": "Input is above the allowed range.",
    "less_than_equal": "Input is above the allowed range.",
    "literal_error": "Input is not an allowed value.",
    "enum": "Input is not an allowed value.",
    "value_error": "Invalid value.",
    "assertion_error": "Invalid value.",
}


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(HTTPException, _handle_http_exception)
    app.add_exception_handler(SQLAlchemyError, _handle_database_error)


async def _handle_app_error(_: Request, error: Exception) -> Response:
    error = cast("AppError", error)
    if error.status.is_server_error:
        _log_failure(error, code=error.code)
    return problem_response(
        error.status, code=error.code, detail=error.detail, headers=error.headers
    )


async def _handle_validation_error(request: Request, error: Exception) -> Response:
    error = cast("RequestValidationError", error)
    names = _public_names(request.app)
    # Messages and custom error codes can contain rejected values, not just `input`.
    errors = [
        FieldProblem(
            location=_safe_location(item["loc"], names),
            code=item["type"] if item["type"] in _VALIDATION_MESSAGES else "invalid_value",
            message=_VALIDATION_MESSAGES.get(item["type"], "Invalid value."),
        )
        for item in error.errors()[:_MAX_FIELD_PROBLEMS]
    ]
    return problem_response(
        HTTPStatus.UNPROCESSABLE_CONTENT,
        code="validation_error",
        detail="The request is invalid. See errors for the affected fields.",
        errors=errors,
    )


async def _handle_http_exception(_: Request, error: Exception) -> Response:
    error = cast("HTTPException", error)
    status = standard_status(error.status_code)
    if status in {HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED}:
        return Response(status_code=status, headers=error.headers)
    # The type hint says str, but FastAPI allows any detail.
    detail = cast("object", error.detail)
    code = status.name.lower()
    if status.is_server_error:
        _log_failure(error, code=code)
    is_public = isinstance(detail, str) and not status.is_server_error
    return problem_response(
        error.status_code,
        code=code,
        detail=cast("str", detail) if is_public else status.phrase,
        headers=error.headers,
    )


async def _handle_database_error(request: Request, error: Exception) -> Response:
    if not is_unavailable(cast("SQLAlchemyError", error)):
        raise error
    unavailable = ServiceUnavailableError("The service is temporarily unavailable.")
    unavailable.__cause__ = error
    return await _handle_app_error(request, unavailable)


def _log_failure(error: Exception, *, code: str) -> None:
    metadata = exception_metadata(error)
    logger.error(
        "request_failed",
        error_code=code,
        error_type=metadata[-1]["type"],
        exc_info=error,
    )


@lru_cache(maxsize=1)
def _public_names(app: FastAPI) -> frozenset[str]:
    """Every name that the API documents. Any other name in a location came from the client."""
    schema = app.openapi()
    models = schema.get("components", {}).get("schemas", {}).values()
    names = {name for model in models for name in model.get("properties", {})}
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            if isinstance(operation, dict):
                parameters = cast("dict[str, Any]", operation).get("parameters", [])
                names |= {item["name"] for item in parameters if "name" in item}
    return frozenset(names | {"body", "query", "path", "header", "cookie"})


def _safe_location(location: tuple[str | int, ...], names: frozenset[str]) -> list[str | int]:
    return [
        part if part in names or (isinstance(part, int) and 0 <= part <= 1_000_000) else "<field>"
        for part in location[:_MAX_LOCATION_DEPTH]
    ]
