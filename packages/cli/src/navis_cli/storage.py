"""Where the command line keeps the server's address and the credential for it."""

import json
import os
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex
from typing import Any

import keyring
from keyring.errors import KeyringError

_SERVICE = "navis"


@dataclass(frozen=True, slots=True)
class Login:
    server: str
    token: str = field(repr=False)


def load() -> Login | None:
    server = load_server()
    if server is None:
        return None
    path = _directory() / "credential"
    token = path.read_text().strip() if path.exists() else _from_keyring(server)
    return Login(server, token) if token else None


def load_server() -> str | None:
    """Kept after logout, so that the next login needs no address."""
    path = _directory() / "config.json"
    if not path.exists():
        return None
    config: dict[str, Any] = json.loads(path.read_text())
    return config.get("server")


def save(login: Login) -> bool:
    """Replace what is stored. Returns whether the system's keyring holds the credential."""
    forget()
    _write("config.json", json.dumps({"server": login.server}))
    with suppress(KeyringError):
        keyring.set_password(_SERVICE, login.server, login.token)
    if _from_keyring(login.server) == login.token:
        return True
    _write("credential", login.token)
    return False


def forget() -> None:
    (_directory() / "credential").unlink(missing_ok=True)
    server = load_server()
    if server is not None and _from_keyring(server) is not None:
        keyring.delete_password(_SERVICE, server)


def _from_keyring(server: str) -> str | None:
    try:
        return keyring.get_password(_SERVICE, server)
    except KeyringError:  # for example on a server without a desktop
        return None


def _directory() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "navis"


def _write(name: str, content: str) -> None:
    """Only the owner can read the file, from the moment that it exists."""
    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = directory / f".{name}.{token_hex(8)}"
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(content)
    temporary.replace(directory / name)
