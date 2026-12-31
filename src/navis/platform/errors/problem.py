"""The public error body."""

from collections.abc import Mapping, Sequence
from http import HTTPStatus

from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from navis.platform.logging import current_request_id

PROBLEM_MEDIA_TYPE = "application/problem+json"


class FieldProblem(BaseModel):
    location: list[str | int] = Field(description="Path to the invalid input")
    code: str = Field(description="Stable validation rule identifier")
    message: str


class ProblemDetails(BaseModel):
    """RFC 9457 Problem Details, extended with `code`, `request_id` and `errors`."""

    type: str = "about:blank"
    title: str = Field(description="The standard phrase for the HTTP status")
    status: int
    detail: str
    code: str = Field(description="Stable identifier for programmatic handling")
    request_id: str | None = Field(default=None, description="Quote this when reporting a problem")
    errors: list[FieldProblem] | None = None


def standard_status(status: int) -> HTTPStatus:
    """RFC 9110 treats an unknown code, such as 499, like the x00 code of its class."""
    return HTTPStatus(status if status in HTTPStatus else status // 100 * 100)


def problem_response(
    status: int,
    *,
    code: str,
    detail: str,
    errors: Sequence[FieldProblem] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    problem = ProblemDetails(
        title=standard_status(status).phrase,
        status=status,
        detail=detail,
        code=code,
        request_id=current_request_id(),
        errors=list(errors) if errors is not None else None,
    )
    return JSONResponse(
        problem.model_dump(mode="json", exclude_none=True),
        status_code=status,
        headers=dict(headers) if headers else None,
        media_type=PROBLEM_MEDIA_TYPE,
    )
