"""Process entry point: `navis-api`.

Everything that affects the whole process, such as reading the environment and
configuring logging, happens here and not in the application factory.
"""

import uvicorn
from fastapi import FastAPI

from navis.app.factory import create_app
from navis.platform.config import ConfigurationError, load_settings
from navis.platform.logging import configure_logging


def build() -> FastAPI:
    """Create the configured application. Also runs in each reload child process."""
    settings = load_settings()
    configure_logging(settings)
    return create_app(settings)


def main() -> None:
    try:
        settings = load_settings()
    except ConfigurationError as error:
        raise SystemExit(str(error)) from None
    configure_logging(settings)
    uvicorn.run(
        "navis.app.server:build",
        factory=True,
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
        # To scale, run more processes. Otherwise Uvicorn reads WEB_CONCURRENCY and starts
        # that many, multiplying the database connections.
        workers=1,
        # Our logging is already configured, and the middleware logs requests.
        log_config=None,
        access_log=False,
        server_header=False,
        timeout_graceful_shutdown=settings.shutdown_timeout_seconds,
    )


if __name__ == "__main__":
    main()
