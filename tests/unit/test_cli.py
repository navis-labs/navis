"""The commands `navis` and `navis-admin` without a server or database."""

import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import NoKeyringError

from navis.app import admin
from navis_cli import main, storage
from navis_cli.storage import Login
from tests.support.answers import Answer, identity
from tests.support.app import UNREACHABLE_DATABASE_URL

TOKEN = f"navis_human_{'0' * 32}_{'s' * 43}"
SERVER = "https://navis.example.com"


class MemoryKeyring(KeyringBackend):
    priority = 1  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]

    def __init__(self) -> None:
        super().__init__()
        self.held: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.held.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.held[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        del self.held[service, username]


class NoKeyring(MemoryKeyring):
    """What keyring does on a server without a desktop."""

    def get_password(self, service: str, username: str) -> str | None:
        raise NoKeyringError(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        raise NoKeyringError(service, username, password)


class ForgetfulKeyring(MemoryKeyring):
    def set_password(self, service: str, username: str, password: str) -> None:
        """Accepts everything and keeps nothing, like keyring's own null backend."""


@pytest.fixture(autouse=True)
def memory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[MemoryKeyring]:
    """Tests never touch the keyring or the files of whoever runs them."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    before, memory = keyring.get_keyring(), MemoryKeyring()
    keyring.set_keyring(memory)
    yield memory
    keyring.set_keyring(before)


def run(monkeypatch: pytest.MonkeyPatch, *arguments: str, stdin: str = "") -> None:
    monkeypatch.setattr(sys, "argv", ["navis", *arguments])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    main.main()


# Storage


def test_a_credential_is_kept_in_the_keyring(memory: MemoryKeyring, tmp_path: Path) -> None:
    assert storage.save(Login(SERVER, TOKEN))
    assert storage.load() == Login(SERVER, TOKEN)
    assert memory.held == {("navis", SERVER): TOKEN}
    assert [path.name for path in (tmp_path / "navis").iterdir()] == ["config.json"]
    storage.save(Login("https://other.example.com", TOKEN))
    assert memory.held == {("navis", "https://other.example.com"): TOKEN}
    storage.forget()
    assert memory.held == {}
    assert storage.load() is None
    assert storage.load_server() == "https://other.example.com"


@pytest.mark.parametrize("backend", [NoKeyring, ForgetfulKeyring])
def test_without_a_keyring_only_the_owner_can_read_the_file(
    backend: type[MemoryKeyring], tmp_path: Path
) -> None:
    keyring.set_keyring(backend())
    previous = os.umask(0)
    try:
        assert not storage.save(Login(SERVER, TOKEN))
    finally:
        os.umask(previous)
    directory = tmp_path / "navis"
    modes = {path.name: path.stat().st_mode & 0o777 for path in [directory, *directory.iterdir()]}
    assert modes == {"navis": 0o700, "config.json": 0o600, "credential": 0o600}
    assert TOKEN not in (directory / "config.json").read_text()
    assert storage.load() == Login(SERVER, TOKEN)
    storage.forget()
    assert not (directory / "credential").exists()


# Commands


@pytest.mark.parametrize(
    "server",
    [
        "http://navis.example.com",
        "navis.example.com",
        "https://user:password@navis.example.com",
        f"{SERVER}/v1",
        f"{SERVER}?x=1",
        f"{SERVER}#x",
        "file:///etc/passwd",
    ],
)
def test_a_credential_is_never_sent_to_an_unsafe_address(
    monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    with pytest.raises(SystemExit, match="must look like"):
        run(monkeypatch, "login", "--server", server, stdin=TOKEN)


@pytest.mark.parametrize("secret", ["", "hunter2", TOKEN.replace("human", "agent"), f"{TOKEN}\x00"])
def test_anything_else_is_not_sent_at_all(
    monkeypatch: pytest.MonkeyPatch, answer: tuple[str, type[Answer]], secret: str
) -> None:
    server, handler = answer
    with pytest.raises(SystemExit, match="They start with navis_") as refusal:
        run(monkeypatch, "login", "--server", server, stdin=secret)
    assert not secret or secret not in str(refusal.value)
    assert handler.seen == []


def test_a_server_is_named_and_never_assumed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit, match="name your server"):
        run(monkeypatch, "login", stdin=TOKEN)
    with pytest.raises(SystemExit, match="not logged in"):
        run(monkeypatch, "whoami")


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (302, b"", "did not answer like a NavisLabs server (status 302)"),
        (200, b"<html>", "did not answer like"),
        (502, b'"x"', "did not answer like a NavisLabs server (status 502)"),
        (401, b'{"code": "invalid_credential", "detail": "No \\u001b[2J"}', "No \ufffd[2J [inv"),
    ],
)
def test_a_login_that_fails_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
    memory: MemoryKeyring,
    answer: tuple[str, type[Answer]],
    status: int,
    body: bytes,
    message: str,
) -> None:
    server, handler = answer
    handler.status, handler.body = status, body
    # Requests without encryption stay on this computer, whatever the environment says.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    with pytest.raises(SystemExit) as failure:
        run(monkeypatch, "login", "--server", server, stdin=TOKEN)
    assert message in str(failure.value)
    assert TOKEN not in str(failure.value)
    assert handler.seen == [("/v1/identity", f"Bearer {TOKEN}")]  # and no redirect was followed
    assert memory.held == {}


def test_names_cannot_control_the_terminal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: tuple[str, type[Answer]],
) -> None:
    server, handler = answer
    handler.body = json.dumps(identity(display_name="Eve\x1b]0;x\x07\nroot")).encode()
    run(monkeypatch, "login", "--server", f"{server}/", stdin=f"{TOKEN}\n")
    assert capsys.readouterr().out == f"Logged in to {server} as Eve\ufffd]0;x\ufffd\ufffdroot.\n"


def test_an_unreachable_server_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit, match="cannot reach"):
        run(monkeypatch, "login", "--server", "http://127.0.0.1:1", stdin=TOKEN)


# The operator's command


@pytest.mark.parametrize(
    ("variables", "reason"),
    [
        ({}, "NAVIS_OPERATOR_DATABASE_URL is required"),
        ({"NAVIS_DEPLOYMENT_MODE": "cloud"}, "not available when NAVIS_DEPLOYMENT_MODE is cloud"),
        (
            {
                "NAVIS_DEPLOYMENT_MODE": "cloud",
                "NAVIS_OPERATOR_DATABASE_URL": UNREACHABLE_DATABASE_URL,
            },
            "must not be set in cloud mode",
        ),
        (
            {"NAVIS_OPERATOR_DATABASE_URL": UNREACHABLE_DATABASE_URL},
            "The database did not answer",
        ),
    ],
)
@pytest.mark.parametrize(
    "command", [["recover-owner"], ["bootstrap", "--name", "Priya", "--organization", "Workshop"]]
)
def test_the_operators_command_refuses(
    command: list[str], variables: dict[str, str], reason: str
) -> None:
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("NAVIS_")}
    result = subprocess.run(
        [sys.executable, "-m", "navis.app.admin", *command],
        env=inherited
        | {"NAVIS_ENVIRONMENT": "test", "NAVIS_DATABASE_URL": UNREACHABLE_DATABASE_URL}
        | variables,
        capture_output=True,
        text=True,
        timeout=50,
        check=False,
    )
    assert (result.returncode, result.stdout) == (1, "")
    assert reason in result.stderr
    assert "Traceback" not in result.stderr
    assert "unit-test" not in result.stderr  # the password in the URL


@pytest.mark.parametrize(
    "arguments",
    [
        ["bootstrap"],
        ["bootstrap", "--name", " ", "--organization", "Workshop"],
        ["bootstrap", "--name", "Priya\n", "--organization", "a\nb"],
        ["recover-owner", "--days", "0"],
        ["recover-owner", "--days", "91"],
        ["recover-owner", "--days", "x"],
        ["recover-owner", "--name", "Someone else"],
    ],
)
def test_the_operators_command_checks_its_arguments(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["navis-admin", *arguments])
    with pytest.raises(SystemExit) as refusal:
        admin.main()
    assert refusal.value.code == 2
