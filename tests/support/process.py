"""The real commands, as separate processes."""

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from navis.platform.config import Settings


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def environment(**variables: str) -> dict[str, str]:
    """Ours without any setting of whoever runs the tests, neither NAVIS_* nor NAVISLABS_*."""
    inherited = {k: v for k, v in os.environ.items() if not k.upper().startswith("NAVIS")}
    return inherited | variables


def wait_until_ready(base_url: str, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 30
    while process.poll() is None and time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/health/ready").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    process.kill()
    output, _ = process.communicate()
    pytest.fail(f"the server did not become ready (exit {process.returncode}):\n{output}")


class Computer:
    """Runs the commands as someone who has a home directory of their own, and no keyring."""

    def __init__(self, home: Path, **variables: str) -> None:
        self.home = home
        self.environment = environment(
            XDG_CONFIG_HOME=str(home), PYTHON_KEYRING_BACKEND="keyring.backends.fail.Keyring"
        )
        self.environment |= variables

    async def run(
        self, module: str, *arguments: str, stdin: str = ""
    ) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-m", module, *arguments]
        pipe = asyncio.subprocess.PIPE
        process = await asyncio.create_subprocess_exec(
            *command, env=self.environment, stdin=pipe, stdout=pipe, stderr=pipe
        )
        try:
            output, errors = await process.communicate(stdin.encode())
        finally:
            if process.returncode is None:  # the test was cancelled
                process.kill()
                await process.communicate()
        assert process.returncode is not None
        return subprocess.CompletedProcess(
            command, process.returncode, output.decode(), errors.decode()
        )

    async def navis(self, *arguments: str, stdin: str = "", fails: bool = False) -> str:
        """What the command printed, or its error message if it has to fail."""
        result = await self.run("navis_cli.main", *arguments, stdin=stdin)
        if not fails:
            assert result.returncode == 0, result.stderr
            return result.stdout
        assert (result.returncode, result.stdout) == (1, "")
        assert "Traceback" not in result.stderr
        return result.stderr


@contextmanager
def serving(
    settings: Settings, log: Path, port: int | None = None, **variables: str
) -> Generator[str]:
    port = port or free_port()
    with log.open("a") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "navis.app.server"],
            env=environment(
                NAVIS_ENVIRONMENT="test",
                NAVIS_DATABASE_URL=settings.database_url.get_secret_value(),
                NAVIS_DATABASE_HEALTH_TIMEOUT_SECONDS="10",
                NAVIS_PORT=str(port),
                **variables,
            ),
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            wait_until_ready(f"http://127.0.0.1:{port}", process)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.terminate()
            try:
                process.wait(20)
            finally:
                process.kill()  # does nothing if it has stopped


def admin_variables(settings: Settings, operator: Settings) -> dict[str, str]:
    return {
        "NAVIS_ENVIRONMENT": "test",
        "NAVIS_DATABASE_URL": settings.database_url.get_secret_value(),
        "NAVIS_OPERATOR_DATABASE_URL": operator.database_url.get_secret_value(),
    }
