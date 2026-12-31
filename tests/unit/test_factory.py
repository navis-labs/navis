import json
import subprocess
import sys
from typing import Any, get_type_hints

import pytest
from fastapi import FastAPI
from fastapi.telemetry import TelemetryConfig

from navis.app import factory
from navis.app.factory import create_app
from navis.platform.database import Database
from navis.platform.errors import install_problem_openapi
from navis.platform.errors.problem import ProblemDetails
from tests.support.app import LogReader, make_client, make_settings, running

IMPORT_WITHOUT_IO = """
import socket, sys

def refuse(*args, **kwargs):
    raise AssertionError("importing the application opened a connection")

socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = refuse

import navis.app.server
from navis.app.factory import create_app
from navis.platform.config import Settings

create_app(Settings(environment="development", database_url="postgresql://u:p@db.invalid/navis?sslmode=verify-full"))
"""


def test_importing_and_building_needs_no_environment_or_network() -> None:
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_WITHOUT_IO],
        env={},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_applications_are_independent() -> None:
    settings = make_settings()
    first, second = create_app(settings), create_app(settings)
    assert first is not second
    assert first.openapi() == second.openapi()


async def test_liveness_works_without_a_database() -> None:
    async with running(create_app(make_settings())) as client:
        response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


async def test_a_startup_failure_is_logged_with_its_type(
    monkeypatch: pytest.MonkeyPatch, logs: LogReader
) -> None:
    async def broken(_: Database) -> None:
        raise ValueError("customer-name")

    monkeypatch.setattr(Database, "check", broken)
    with pytest.raises(ValueError, match="customer-name"):
        async with running(create_app(make_settings())):
            pass
    (failure,) = [event for event in logs() if event["message"] == "application_failed"]
    assert failure["exception"][0]["type"] == "ValueError"
    assert "customer-name" not in str(failure)


async def test_docs_are_served_only_when_enabled() -> None:
    async with make_client(create_app(make_settings())) as client:
        assert (await client.get("/openapi.json")).status_code == 404
        assert (await client.get("/docs")).status_code == 404
    async with make_client(create_app(make_settings(docs_enabled=True))) as client:
        assert (await client.get("/openapi.json")).status_code == 200
        assert (await client.get("/docs")).status_code == 200


def test_openapi_documents_the_error_contract() -> None:
    app = create_app(make_settings())
    schema = app.openapi()
    assert app.openapi() == schema  # the second call is served from FastAPI's cache
    assert {(path, method) for path, item in schema["paths"].items() for method in item} == {
        ("/health/live", "get"),
        ("/health/ready", "get"),
        ("/v1/auth/login", "get"),
        ("/v1/auth/callback", "get"),
        ("/v1/auth/logout", "post"),
        ("/v1/me", "get"),
        ("/v1/identity", "get"),
        ("/v1/organizations", "post"),
        ("/v1/organizations", "get"),
        ("/v1/organizations/{organization_id}", "get"),
        ("/v1/organizations/{organization_id}", "patch"),
        ("/v1/organizations/{organization_id}/members", "get"),
        ("/v1/organizations/{organization_id}/members/{user_id}", "patch"),
        ("/v1/organizations/{organization_id}/ownership/transfer", "post"),
        ("/v1/organizations/{organization_id}/invitations", "post"),
        ("/v1/organizations/{organization_id}/invitations", "get"),
        ("/v1/organizations/{organization_id}/invitations/{invitation_id}", "delete"),
        ("/v1/invitations/accept", "post"),
        ("/v1/agents/me", "get"),
        ("/v1/organizations/{organization_id}/credentials", "post"),
        ("/v1/organizations/{organization_id}/credentials", "get"),
        ("/v1/organizations/{organization_id}/credentials/renew", "post"),
        ("/v1/organizations/{organization_id}/credentials/{credential_id}", "delete"),
        ("/v1/organizations/{organization_id}/agents", "post"),
        ("/v1/organizations/{organization_id}/agents", "get"),
        ("/v1/organizations/{organization_id}/agents/{agent_id}", "get"),
        ("/v1/organizations/{organization_id}/agents/{agent_id}", "patch"),
        ("/v1/organizations/{organization_id}/agents/{agent_id}/credentials", "post"),
        ("/v1/organizations/{organization_id}/agents/{agent_id}/credentials", "get"),
        (
            "/v1/organizations/{organization_id}/agents/{agent_id}/credentials/{credential_id}",
            "delete",
        ),
    }
    for item in schema["paths"].values():
        for operation in item.values():
            assert operation["responses"]["default"]["content"] == {
                "application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"}
                }
            }
    assert "HTTPValidationError" not in schema["components"]["schemas"]


def test_openapi_preserves_custom_responses_and_path_metadata() -> None:
    app = FastAPI()

    @app.get("/plain", responses={"default": {"description": "No response body"}})
    async def plain() -> int:
        return 1

    @app.get(
        "/custom",
        responses={
            "default": {"content": {"application/json": {"schema": {"type": "string"}}}},
            400: {
                "model": ProblemDetails,
                "content": {"application/problem+json": {"example": {"status": 400}}},
            },
        },
    )
    async def custom() -> int:
        return 1

    @app.get("/no-default")
    async def no_default() -> int:
        return 1

    original = app.openapi()
    original["paths"]["/plain"]["parameters"] = []
    original["paths"]["/plain"]["summary"] = "Path metadata"
    install_problem_openapi(app)
    schema = app.openapi()
    assert "content" not in schema["paths"]["/plain"]["get"]["responses"]["default"]
    responses = schema["paths"]["/custom"]["get"]["responses"]
    assert responses["default"]["content"]["application/json"]["schema"] == {"type": "string"}
    assert responses["400"]["content"] == {"application/problem+json": {"example": {"status": 400}}}
    assert app.openapi() == schema
    app.openapi_schema = None
    assert app.openapi()["paths"]["/custom"] == schema["paths"]["/custom"]


def test_every_telemetry_switch_is_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also fails when a FastAPI upgrade adds a switch that needs a decision."""
    passed: dict[str, Any] = {}

    class Recorder(FastAPI):
        def __init__(self, **options: Any) -> None:
            passed.update(options["telemetry"])
            super().__init__(**options)

    monkeypatch.setattr(factory, "FastAPI", Recorder)
    create_app(make_settings())
    switches = [name for name, kind in get_type_hints(TelemetryConfig).items() if kind is bool]
    assert len(switches) == 5
    assert passed == dict.fromkeys(switches, False)


# Providers are global and can be installed only once, hence a process for each run.
TELEMETRY = """
import asyncio, json, logging, sys
from unittest.mock import MagicMock

import httpx
from fastapi import FastAPI
from opentelemetry import _logs, metrics, trace

tracers, meters, loggers = MagicMock(), MagicMock(), MagicMock()
trace.set_tracer_provider(tracers)
metrics.set_meter_provider(meters)
_logs.set_logger_provider(loggers)

switches = json.loads(sys.argv[1])
if switches is None:
    from navis.app.factory import create_app
    from tests.support.app import make_settings

    app = create_app(make_settings())
else:
    app = FastAPI(telemetry=switches)

@app.get("/crash")
async def crash():
    raise RuntimeError("password=hunter2")

async def main():
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.get("/crash?token=hunter2")
    # No exporter is installed, so FastAPI warns if a real startup tries to add one.
    warnings, messages = [], iter(["lifespan.startup", "lifespan.shutdown"])
    logging.getLogger("fastapi").warning = lambda text, *_: warnings.append(text)

    async def receive():
        return {"type": next(messages)}

    async def send(message):
        assert message["type"].endswith(".complete")

    await app({"type": "lifespan", "state": {}}, receive, send)
    return any("automatic telemetry" in text for text in warnings)

export_attempted = asyncio.run(main())
tracer = tracers.get_tracer.return_value
spans = tracer.start_span.call_args_list + tracer.start_as_current_span.call_args_list
logs = loggers.get_logger.return_value.emit.call_args_list
print(json.dumps({
    "tracing": len(spans) > 0,
    "operation_spans": len(spans) > 1,
    "metrics": meters.get_meter.return_value.create_histogram.called,
    "logs": len(logs) > 0,
    "auto_configure": export_attempted,
    "leaks": "hunter2" in repr(spans) + repr(logs),
}))
"""


def observe_telemetry(switches: dict[str, bool] | None) -> dict[str, bool]:
    """Report what reaches the telemetry providers, or an exporter named in the environment."""
    result = subprocess.run(
        [sys.executable, "-c", TELEMETRY, json.dumps(switches)],
        env={
            "PYTHONPATH": ":".join(sys.path),
            "FASTAPI_OTEL_AUTO_CONFIGURE": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_the_application_exports_no_telemetry_even_when_the_environment_asks_for_it() -> None:
    assert not any(observe_telemetry(None).values())


@pytest.mark.parametrize(
    ("enabled", "leaks"),
    [
        (["tracing"], True),
        (["metrics"], False),
        (["logs"], True),
        (["tracing", "operation_spans"], True),
        (["metrics", "auto_configure"], False),
    ],
)
def test_each_telemetry_switch_has_the_effect_that_we_turn_off(
    enabled: list[str], leaks: bool
) -> None:
    """Without this, the test above could pass because it observes nothing."""
    names = ["tracing", "metrics", "logs", "operation_spans", "auto_configure"]
    observed = observe_telemetry({name: name in enabled for name in names})
    assert observed == {name: name in enabled for name in names} | {"leaks": leaks}
