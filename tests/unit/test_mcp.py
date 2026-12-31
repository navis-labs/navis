"""`navis mcp` as a separate process, asked by a real MCP client. The NavisLabs server is not real:
`test_clients.py` uses that one.
"""

import json
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from navis_cli import storage
from navis_cli.storage import Login
from tests.support.answers import Answer, identity
from tests.support.mcp import NAVIS, ask, ask_in_vain, tools
from tests.support.process import Computer

SECRET = "s" * 43
TOKEN = f"navis_agent_{'0' * 32}_{SECRET}"
type Served = tuple[str, type[Answer]]


@pytest.fixture
def computer(tmp_path: Path) -> Computer:
    return Computer(tmp_path)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_client_finds_two_tools_that_only_read(
    computer: Computer, tmp_path: Path, mode: str
) -> None:
    """With the newest revision of the protocol, and with the handshake of older clients."""
    command = StdioServerParameters(command=NAVIS, args=["mcp"], env=computer.environment)
    with (tmp_path / "errors").open("w") as log:
        async with Client(stdio_client(command, errlog=log), mode=mode) as client:
            assert client.server_info is not None
            assert client.server_info.name == "navis"
            found = (await client.list_tools()).tools
            assert sorted(tool.name for tool in found) == ["get_organization", "whoami"]
            for tool in found:
                assert tool.annotations is not None
                assert tool.annotations.read_only_hint
                assert tool.input_schema.get("properties", {}) == {}
                assert "credential_id" not in json.dumps(tool.output_schema)


async def test_only_what_a_tool_needs_is_shown(
    computer: Computer, tmp_path: Path, answer: Served
) -> None:
    server, handler = answer
    handler.body = json.dumps(identity(secret="internal")).encode()
    variables = {"NAVISLABS_SERVER": server, "NAVISLABS_CREDENTIAL": TOKEN}
    async with tools(computer.environment | variables, tmp_path / "errors") as client:
        shown = await ask(client, "whoami", organization_id="another", credential="x")
    assert shown == {
        "id": identity()["id"],
        "type": "human",
        "display_name": "Priya Raman",
        "organization_id": identity()["access"]["organization_id"],
        "role": "owner",
        "permissions": ["organization:read"],
        "credential_expires_at": "2030-01-01T00:00:00Z",
    }
    assert handler.seen == [("/v1/identity", f"Bearer {TOKEN}")]


async def test_errors_are_explained_without_secrets(
    computer: Computer, tmp_path: Path, answer: Served
) -> None:
    server, handler = answer
    errors = tmp_path / "errors"
    shown: list[str] = []
    for variables, reason in (
        ({}, "use navis login"),
        ({"NAVISLABS_CREDENTIAL": TOKEN}, "or neither"),
        ({"NAVISLABS_SERVER": server}, "or neither"),
        ({"NAVISLABS_SERVER": server, "NAVISLABS_CREDENTIAL": "${SECRET}"}, "not a NavisLabs"),
        ({"NAVISLABS_SERVER": "http://a.example", "NAVISLABS_CREDENTIAL": TOKEN}, "must look"),
        ({"NAVISLABS_SERVER": "http://127.0.0.1:1", "NAVISLABS_CREDENTIAL": TOKEN}, "cannot reach"),
    ):
        async with tools(computer.environment | variables, errors) as client:
            shown.append(await ask_in_vain(client, "whoami"))
            assert reason in shown[-1]
    assert handler.seen == []

    variables = {"NAVISLABS_SERVER": server, "NAVISLABS_CREDENTIAL": TOKEN}
    async with tools(computer.environment | variables, errors) as client:
        for status, body, reason in (
            (302, b"", "status 302"),
            (200, b"<html>", "did not answer like"),
            (200, b'{"id": 1}', "did not answer like"),
            (401, json.dumps({"code": "x", "detail": f"No {TOKEN}"}).encode(), "[credential] [x]"),
        ):
            handler.status, handler.body = status, body
            handler.headers_sent = {"Location": "/elsewhere"} if status == 302 else {}
            for tool in ("whoami", "get_organization"):
                shown.append(await ask_in_vain(client, tool))
                assert reason in shown[-1]
        handler.status, handler.body = 200, json.dumps(identity()).encode()
        assert (await ask(client, "whoami"))["display_name"] == "Priya Raman"  # and recovers
    assert SECRET not in "".join(shown) + errors.read_text()


async def test_a_stored_login_is_never_mixed_with_the_environment(
    computer: Computer, tmp_path: Path, answer: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, handler = answer
    for name in ("XDG_CONFIG_HOME", "PYTHON_KEYRING_BACKEND"):
        monkeypatch.setenv(name, computer.environment[name])
    handler.body = json.dumps(identity()).encode()
    stored = TOKEN.replace("agent", "human")
    (tmp_path / "navis").mkdir()
    (tmp_path / "navis" / "config.json").write_text(json.dumps({"server": server}))
    (tmp_path / "navis" / "credential").write_text(stored)
    assert storage.load() == Login(server, stored)
    errors = tmp_path / "errors"
    async with tools(computer.environment, errors) as client:
        await ask(client, "whoami")
    other = {"NAVISLABS_SERVER": "http://127.0.0.1:1"}
    async with tools(computer.environment | other, errors) as client:
        await ask_in_vain(client, "whoami")
    assert handler.seen == [("/v1/identity", f"Bearer {stored}")]
