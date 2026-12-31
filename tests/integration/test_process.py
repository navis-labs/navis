"""The real `navis-api` process: boot, serve, log, stop."""

import json
import signal
import subprocess
import sys
from typing import Any

import httpx

from navis.platform.config import Settings
from tests.support.process import environment, free_port, wait_until_ready

COMMAND = [sys.executable, "-m", "navis.app.server"]


def test_the_server_boots_serves_and_stops_cleanly(settings: Settings) -> None:
    port = free_port()
    with subprocess.Popen(
        COMMAND,
        env=environment(
            NAVIS_ENVIRONMENT="test",
            NAVIS_DATABASE_URL=settings.database_url.get_secret_value(),
            NAVIS_PORT=str(port),
            # Set by some hosting platforms. Uvicorn would start that many processes, each
            # with its own connection pool.
            WEB_CONCURRENCY="3",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        try:
            base_url = f"http://127.0.0.1:{port}"
            wait_until_ready(base_url, process)
            response = httpx.get(f"{base_url}/missing", headers={"X-Correlation-ID": "boot-test"})
            assert response.status_code == 404
            assert "server" not in response.headers
            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=30)
        finally:
            process.kill()

    # Every line the process writes, including uvicorn's, is structured.
    events: list[dict[str, Any]] = [json.loads(line) for line in output.splitlines()]
    messages = [event["message"] for event in events]
    assert messages.count("application_started") == 1
    assert "application_stopped" in messages
    (request,) = [event for event in events if event.get("correlation_id") == "boot-test"]
    assert request["request_id"] == response.headers["x-request-id"]
    # Uvicorn finishes its shutdown, then re-raises the signal it was sent.
    assert process.returncode == -signal.SIGTERM


def test_invalid_configuration_stops_the_process_with_a_safe_message() -> None:
    result = subprocess.run(
        COMMAND,
        env=environment(
            NAVIS_ENVIRONMENT="production",
            NAVIS_DATABASE_URL="postgresql://navis:hunter2@ep-example-123456-pooler.us-east-2.aws.neon.tech/navis",
        ),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "sslmode" in result.stderr
    assert "Traceback" not in result.stderr
    assert "hunter2" not in result.stdout + result.stderr
