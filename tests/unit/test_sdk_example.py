"""The identity example, against a local server that answers like a real one."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest

from tests.support.answers import Answer, identity, organization

EXAMPLE = Path(__file__).parents[2] / "packages" / "sdk" / "examples" / "identity.py"
TOKEN = "navis_example-secret"


def load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("identity_example", EXAMPLE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


example = load_example()


def environment(server: str) -> dict[str, str]:
    return {"NAVISLABS_SERVER": server, "NAVISLABS_CREDENTIAL": TOKEN}


def serve(handler: type[Answer], who: dict[str, Any], company: dict[str, Any]) -> None:
    handler.answers = {
        "/v1/identity": (200, json.dumps(who).encode()),
        f"/v1/organizations/{UUID(int=2)}": (200, json.dumps(company).encode()),
    }


def test_a_human_credential_shows_the_human_and_their_role(
    answer: tuple[str, type[Answer]], capsys: pytest.CaptureFixture[str]
) -> None:
    server, handler = answer
    serve(handler, identity(), organization())

    assert example.main(environment(server)) == 0

    shown = capsys.readouterr()
    assert "Identity: Priya Raman (human" in shown.out
    assert "A human credential acts as the human" in shown.out
    assert "Organization: Example Company (shared" in shown.out
    assert "Role: owner" in shown.out
    assert "Permissions now: organization:read" in shown.out
    assert TOKEN not in shown.out + shown.err
    assert [path for path, _ in handler.seen] == [
        "/v1/identity",
        f"/v1/organizations/{UUID(int=2)}",
    ]


def test_an_agent_credential_shows_the_agent_with_no_role(
    answer: tuple[str, type[Answer]], capsys: pytest.CaptureFixture[str]
) -> None:
    server, handler = answer
    access = identity()["access"] | {"role": None}
    serve(
        handler,
        identity(type="agent", display_name="Release bot", access=access),
        organization(role=None),
    )

    assert example.main(environment(server)) == 0

    shown = capsys.readouterr()
    assert "Identity: Release bot (agent" in shown.out
    assert "acts as the agent itself, in one organization, with no role" in shown.out
    assert "Role: none" in shown.out
    assert TOKEN not in shown.out + shown.err


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "invalid_credential", "did not accept this credential"),
        (403, "permission_denied", "may not read its identity"),
    ],
)
def test_a_refusal_is_explained_without_the_credential(
    answer: tuple[str, type[Answer]],
    capsys: pytest.CaptureFixture[str],
    status: int,
    code: str,
    expected: str,
) -> None:
    server, handler = answer
    handler.status = status
    handler.headers_sent = {"X-Request-ID": "request-1"}
    handler.body = json.dumps({"code": code, "detail": f"No: Bearer {TOKEN}"}).encode()

    assert example.main(environment(server)) == 1

    shown = capsys.readouterr()
    assert expected in shown.err
    assert code in shown.err
    assert "request-1" in shown.err
    assert TOKEN not in shown.out + shown.err


@pytest.mark.parametrize(
    "values",
    [{}, {"NAVISLABS_SERVER": "https://navis.example.com"}, {"NAVISLABS_CREDENTIAL": TOKEN}],
)
def test_missing_environment_names_what_to_set(
    capsys: pytest.CaptureFixture[str], values: dict[str, str]
) -> None:
    assert example.main(values) == 2

    shown = capsys.readouterr()
    assert "NAVISLABS_" in shown.err
    assert TOKEN not in shown.out + shown.err


def test_identity_without_organization_read_is_refused_safely(
    answer: tuple[str, type[Answer]], capsys: pytest.CaptureFixture[str]
) -> None:
    server, handler = answer
    handler.headers_sent = {"X-Request-ID": "request-2"}
    handler.answers = {
        "/v1/identity": (200, json.dumps(identity()).encode()),
        f"/v1/organizations/{UUID(int=2)}": (
            403,
            json.dumps({"code": "permission_denied", "detail": f"No: Bearer {TOKEN}"}).encode(),
        ),
    }

    assert example.main(environment(server)) == 1

    shown = capsys.readouterr()
    assert "credential was accepted" in shown.err
    assert "organization:read" in shown.err
    assert "permission_denied" in shown.err
    assert "request-2" in shown.err
    assert TOKEN not in shown.out + shown.err
    assert [path for path, _ in handler.seen] == [
        "/v1/identity",
        f"/v1/organizations/{UUID(int=2)}",
    ]
