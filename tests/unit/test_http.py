"""The HTTP contract shared by every endpoint: IDs, errors, limits and CORS."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any, LiteralString, cast
from uuid import UUID

import httpx
import pytest
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError

from navis.app.factory import create_app
from navis.platform.errors import ServiceUnavailableError
from navis.platform.logging import current_request_id
from tests.support.app import LogReader, make_client, make_settings

ORIGIN = "https://app.example.com"


class Item(BaseModel):
    name: str
    size: int


def build(**overrides: Any) -> FastAPI:
    """The real application plus a few endpoints that misbehave on purpose."""
    app = create_app(make_settings(**overrides))

    @app.post("/items")
    async def create(item: Item) -> Item:
        return item

    @app.post("/raw")
    async def raw(request: Request) -> int:
        return len(await request.body())

    @app.get("/limited")
    async def limited(size: Annotated[int, Query(le=10)]) -> int:
        return size

    @app.get("/crash")
    async def crash() -> None:
        raise RuntimeError("connect postgresql://navis:hunter2@db/navis failed")

    @app.get("/crash-midway")
    async def crash_midway() -> StreamingResponse:
        async def stream() -> AsyncIterator[bytes]:
            yield b"partial"
            raise RuntimeError("broke while streaming")

        return StreamingResponse(stream())

    @app.get("/unavailable")
    async def unavailable() -> None:
        try:
            raise ConnectionError("password=hunter2 rejected")
        except ConnectionError as error:
            raise ServiceUnavailableError("Try again later.") from error

    @app.get("/http-error")
    async def http_error(status: int) -> None:
        raise HTTPException(status, "internal hostname db-7", headers={"Retry-After": "5"})

    @app.get("/whoami")
    async def whoami() -> str | None:
        await asyncio.sleep(0)
        return current_request_id()

    @app.post("/secret")
    async def secret(password: Annotated[int, Body(embed=True)]) -> int:
        return password

    return app


async def call(app: FastAPI, method: str, path: str, **options: Any) -> httpx.Response:
    async with make_client(app) as client:
        return await client.request(method, path, **options)


def assert_problem(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "about:blank"
    assert body["status"] == status
    assert body["code"] == code
    assert body["request_id"] == response.headers["x-request-id"]
    return body


# --- Request identity -------------------------------------------------------------


async def test_every_response_has_a_unique_request_id() -> None:
    app = build()
    first, second = await call(app, "GET", "/whoami"), await call(app, "GET", "/whoami")
    assert first.json() == first.headers["x-request-id"]
    assert first.headers["x-correlation-id"] == first.headers["x-request-id"]
    assert UUID(first.json()) != UUID(second.json())


async def test_correlation_id_is_propagated_but_request_id_cannot_be_chosen() -> None:
    headers = {"X-Correlation-ID": "job-42", "X-Request-ID": "forged"}
    response = await call(build(), "GET", "/whoami", headers=headers)
    assert response.headers["x-correlation-id"] == "job-42"
    assert response.headers["x-request-id"] != "forged"


@pytest.mark.parametrize("value", ["has space", "a" * 129, 'quote"', "semi;colon"])
async def test_unsafe_correlation_ids_are_replaced(value: str) -> None:
    response = await call(build(), "GET", "/whoami", headers={"X-Correlation-ID": value})
    assert response.headers["x-correlation-id"] == response.headers["x-request-id"]


async def test_requests_are_logged_without_the_query_string(logs: LogReader) -> None:
    response = await call(build(), "GET", "/limited?size=1&code=hunter2")
    (event,) = [event for event in logs() if event["message"] == "request_completed"]
    assert event["method"] == "GET"
    assert event["path"] == "/limited"
    assert event["status"] == 200
    assert event["duration_ms"] >= 0
    assert event["request_id"] == response.headers["x-request-id"]
    assert "hunter2" not in str(logs())


async def test_successful_health_probes_are_logged_only_at_debug(logs: LogReader) -> None:
    await call(build(), "GET", "/health/live")
    (event,) = [event for event in logs() if event["message"] == "request_completed"]
    assert event["severity"] == "debug"


# --- Error contract ---------------------------------------------------------------


async def test_unknown_route() -> None:
    assert_problem(await call(build(), "GET", "/nope"), 404, "not_found")


async def test_wrong_method_keeps_the_allow_header() -> None:
    response = await call(build(), "DELETE", "/items")
    assert_problem(response, 405, "method_not_allowed")
    assert response.headers["allow"] == "POST"


async def test_validation_errors_name_the_field() -> None:
    response = await call(build(), "POST", "/items", json={"name": "a", "size": "big"})
    body = assert_problem(response, 422, "validation_error")
    (error,) = body["errors"]
    assert error["location"] == ["body", "size"]
    assert error["code"] == "int_parsing"


async def test_validation_errors_do_not_echo_the_input(logs: LogReader) -> None:
    response = await call(build(), "POST", "/secret", json={"password": "hunter2"})
    assert_problem(response, 422, "validation_error")
    assert "hunter2" not in response.text
    assert "hunter2" not in str(logs())


async def test_the_number_of_reported_validation_errors_is_bounded() -> None:
    app = build()

    @app.post("/numbers")
    async def numbers(values: list[int]) -> int:
        return len(values)

    response = await call(app, "POST", "/numbers", json=["x"] * 10_000)
    assert len(assert_problem(response, 422, "validation_error")["errors"]) == 100


async def test_names_chosen_by_the_client_are_hidden_in_validation_errors() -> None:
    """Otherwise one long name, repeated in every error, makes a small request a huge response."""
    app = build()

    @app.post("/nested")
    async def nested(values: dict[str, list[int]]) -> int:
        return len(values)

    response = await call(app, "POST", "/nested", json={"k" * 10_000: ["x"] * 100})
    errors = assert_problem(response, 422, "validation_error")["errors"]
    assert errors[7]["location"] == ["body", "<field>", 7]
    assert len(response.content) < 50_000


async def test_malformed_json_is_a_validation_error() -> None:
    response = await call(
        build(), "POST", "/items", content=b"{", headers={"Content-Type": "application/json"}
    )
    assert_problem(response, 422, "validation_error")


async def test_unexpected_errors_are_hidden_from_clients_and_logged_once(logs: LogReader) -> None:
    response = await call(build(), "GET", "/crash")
    body = assert_problem(response, 500, "internal_server_error")
    assert body["detail"] == "An unexpected error occurred."
    (event,) = [event for event in logs() if event["message"] == "unhandled_exception"]
    assert event["severity"] == "error"
    assert event["request_id"] == body["request_id"]
    assert event["exception"][0]["type"] == "RuntimeError"
    assert "hunter2" not in response.text + str(logs())


async def test_a_failure_after_the_response_started_is_not_disguised(logs: LogReader) -> None:
    with pytest.raises(RuntimeError, match="broke while streaming"):
        await call(build(), "GET", "/crash-midway")
    assert "unhandled_exception" in [event["message"] for event in logs()]


async def test_operational_errors_log_the_cause_but_do_not_return_it(logs: LogReader) -> None:
    response = await call(build(), "GET", "/unavailable")
    body = assert_problem(response, 503, "service_unavailable")
    assert body["detail"] == "Try again later."
    (event,) = [event for event in logs() if event["message"] == "request_failed"]
    assert event["error_type"] == "ConnectionError"
    assert "hunter2" not in response.text + str(logs())


async def test_http_exceptions_expose_detail_only_for_client_errors() -> None:
    app = build()
    client_error = await call(app, "GET", "/http-error?status=409")
    assert assert_problem(client_error, 409, "conflict")["detail"] == "internal hostname db-7"
    assert client_error.headers["retry-after"] == "5"
    server_error = await call(app, "GET", "/http-error?status=502")
    assert assert_problem(server_error, 502, "bad_gateway")["detail"] == "Bad Gateway"


@pytest.mark.parametrize(
    ("status", "code", "detail"),
    [(499, "bad_request", "internal hostname db-7"), (520, "internal_server_error", None)],
)
async def test_non_standard_statuses_are_kept(status: int, code: str, detail: str | None) -> None:
    response = await call(build(), "GET", f"/http-error?status={status}")
    body = assert_problem(response, status, code)
    assert body["detail"] == (detail or body["title"])


async def test_http_exceptions_for_server_errors_are_logged_once_with_their_reason(
    logs: LogReader,
) -> None:
    app = build()

    @app.get("/upstream")
    async def upstream() -> None:
        try:
            raise ConnectionError("cannot reach postgresql://navis:hunter2@db-7/navis")
        except ConnectionError as error:
            raise HTTPException(502, {"reason": "db-7", "password": "hunter2"}) from error

    response = await call(app, "GET", "/upstream", headers={"X-Correlation-ID": "job-42"})
    body = assert_problem(response, 502, "bad_gateway")
    assert "db-7" not in response.text
    (event,) = [event for event in logs() if event["severity"] == "error"]
    assert event["message"] == "request_failed"
    assert event["error_code"] == "bad_gateway"
    assert event["error_type"] == "ConnectionError"
    assert "db-7" not in str(event)
    assert "error" not in event
    assert "detail" not in event
    assert event["request_id"] == body["request_id"]
    assert event["correlation_id"] == "job-42"
    assert "hunter2" not in response.text + str(logs())


async def test_paths_and_unknown_methods_have_bounded_safe_log_labels(logs: LogReader) -> None:
    app = build()

    @app.get("/documents/{name}")
    async def document(name: str) -> int:
        return len(name)

    await call(app, "GET", "/documents/private-customer-text")
    await call(app, "GET", "/missing/private-customer-text")
    await call(app, "PRIVATE-CUSTOMER-TEXT", "/health/live")
    events = [event for event in logs() if event["message"] == "request_completed"]
    assert [event["path"] for event in events[:2]] == ["/documents/{name}", "<unmatched>"]
    assert events[2]["method"] == "OTHER"
    assert "private-customer-text" not in str(events).lower()


@pytest.mark.parametrize("custom_code", [False, True])
async def test_custom_validation_errors_never_repeat_input(
    custom_code: bool, logs: LogReader
) -> None:
    app = build()

    class Secret(BaseModel):
        model_config = ConfigDict(extra="forbid")
        password: str

        @field_validator("password")
        @classmethod
        def validate_password(cls, value: str) -> str:
            if custom_code:
                raise PydanticCustomError(
                    cast("LiteralString", value), "rejected {value}", {"value": value}
                )
            raise ValueError(f"rejected {value}")

    @app.post("/validate")
    async def validate(body: Secret) -> str:
        return body.password

    response = await call(
        app,
        "POST",
        "/validate",
        json={"password": "private-customer-text", "private-field-name": "x"},
    )
    errors = assert_problem(response, 422, "validation_error")["errors"]
    assert errors[0]["location"] == ["body", "password"]
    assert errors[0]["code"] == ("invalid_value" if custom_code else "value_error")
    assert errors[1]["location"] == ["body", "<field>"]
    assert "private-" not in response.text + str(logs())


async def test_validation_errors_name_nested_fields_but_not_client_chosen_keys() -> None:
    app = build()

    class Address(BaseModel):
        street: str = Field(alias="streetName")

    class Person(BaseModel):
        address: Address
        scores: dict[str, int]

    @app.post("/people")
    async def people(body: list[Person]) -> int:
        return len(body)

    person = {"address": {}, "scores": {"private-customer-text": "x"}}
    response = await call(app, "POST", "/people", json=[person])
    errors = assert_problem(response, 422, "validation_error")["errors"]
    assert [error["location"] for error in errors] == [
        ["body", 0, "address", "streetName"],
        ["body", 0, "scores", "<field>"],
    ]
    assert "private-customer-text" not in response.text


async def test_http_exceptions_for_client_errors_are_not_logged_as_failures(
    logs: LogReader,
) -> None:
    await call(build(), "GET", "/http-error?status=409")
    assert "request_failed" not in [event["message"] for event in logs()]


@pytest.mark.parametrize("status", [204, 304])
async def test_statuses_that_forbid_a_body_have_none(status: int) -> None:
    response = await call(build(), "GET", f"/http-error?status={status}")
    assert response.status_code == status
    assert response.content == b""
    assert "content-type" not in response.headers


# --- Body limit -------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/raw", "/items"])
@pytest.mark.parametrize("chunked", [False, True])
async def test_oversized_bodies_are_rejected(path: str, chunked: bool) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(11):
            yield b"x" * 10

    content = chunks() if chunked else b"x" * 110
    response = await call(
        build(max_request_body_bytes=100),
        "POST",
        path,
        content=content,
        headers={"Content-Type": "application/json"},
    )
    assert_problem(response, 413, "content_too_large")


async def test_a_declared_oversized_body_is_refused_before_the_endpoint_runs() -> None:
    app, ran = build(max_request_body_bytes=100), False

    @app.post("/ignores-the-body")
    async def endpoint() -> None:
        nonlocal ran
        ran = True

    assert_problem(
        await call(app, "POST", "/ignores-the-body", content=b"x" * 101), 413, "content_too_large"
    )
    assert not ran


async def test_a_body_exactly_at_the_limit_is_accepted() -> None:
    response = await call(build(max_request_body_bytes=100), "POST", "/raw", content=b"x" * 100)
    assert response.json() == 100


# --- CORS -------------------------------------------------------------------------


async def test_cors_is_off_by_default() -> None:
    response = await call(build(), "GET", "/whoami", headers={"Origin": ORIGIN})
    assert "access-control-allow-origin" not in response.headers


async def test_cors_allows_only_listed_origins() -> None:
    app = build(cors_allowed_origins=(ORIGIN,))
    allowed = await call(app, "GET", "/whoami", headers={"Origin": ORIGIN})
    assert allowed.headers["access-control-allow-origin"] == ORIGIN
    assert "access-control-allow-credentials" not in allowed.headers
    denied = await call(app, "GET", "/whoami", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in denied.headers


async def test_browsers_can_read_error_responses() -> None:
    app = build(cors_allowed_origins=(ORIGIN,))
    response = await call(app, "GET", "/crash", headers={"Origin": ORIGIN})
    assert_problem(response, 500, "internal_server_error")
    assert response.headers["access-control-allow-origin"] == ORIGIN
