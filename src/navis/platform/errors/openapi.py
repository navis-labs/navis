"""Describe the error contract in the OpenAPI document."""

from typing import Any

from fastapi import FastAPI

from navis.platform.errors.problem import PROBLEM_MEDIA_TYPE, ProblemDetails

# Declaring "default" also stops FastAPI documenting its own 422 body, which we replace.
PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    "default": {"model": ProblemDetails, "description": "Any error, as Problem Details"}
}


def install_problem_openapi(app: FastAPI) -> None:
    """Publish errors under the media type they are really sent with.

    FastAPI documents every response model as `application/json`.
    """
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        schema = generate()  # cached by FastAPI, so the rewrite must be repeatable
        for operations in schema.get("paths", {}).values():
            for method, operation in operations.items():
                if method not in {
                    "get",
                    "put",
                    "post",
                    "delete",
                    "options",
                    "head",
                    "patch",
                    "trace",
                }:
                    continue
                for response in operation.get("responses", {}).values():
                    content = response.get("content", {})
                    documented = content.get("application/json", {})
                    if documented.get("schema") == {"$ref": "#/components/schemas/ProblemDetails"}:
                        content.setdefault(PROBLEM_MEDIA_TYPE, documented)
                        del content["application/json"]
        return schema

    app.openapi = openapi
