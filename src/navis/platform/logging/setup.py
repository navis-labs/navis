"""Logging setup.

Standard-library logging is the single pipeline, so our own events and those from
third-party libraries get the same fields, redaction and JSON format.
"""

import logging
import sys
from typing import TextIO, cast

import structlog
from structlog.stdlib import BoundLogger, ProcessorFormatter
from structlog.typing import EventDict, Processor, WrappedLogger

from navis.platform.config import Settings
from navis.platform.logging.redaction import exception_metadata, redact

# Below WARNING these log SQL statements, full URLs and tokens, which can contain customer data
# or credentials in shapes that redaction cannot recognise.
_UNSAFE_BELOW_WARNING = ("sqlalchemy", "httpx", "httpx2", "httpcore", "httpcore2", "authlib")
# Names only our own revisions, and is the record of what a release did to the database.
_MIGRATION_LOGGER = "alembic.runtime.migration"


class _NavisHandler(logging.StreamHandler[TextIO]):
    def handleError(self, record: logging.LogRecord) -> None:  # noqa: ARG002, N802
        # logging's fallback prints the original message and arguments to stderr.
        sys.stderr.write('{"message":"log_render_failed"}\n')


def get_logger(name: str) -> BoundLogger:
    return structlog.stdlib.get_logger(name)


def configure_logging(settings: Settings, stream: TextIO | None = None) -> None:
    """Configure process-wide logging. Safe to call more than once."""

    def add_service(_: WrappedLogger, __: str, event: EventDict) -> EventDict:
        event["service"] = settings.service_name
        event["environment"] = settings.environment.value
        return event

    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        add_service,
    ]
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            *shared,
            ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )

    handler = _NavisHandler(stream or sys.stdout)
    handler.setFormatter(
        ProcessorFormatter(
            foreign_pre_chain=[_foreign_event, *shared],
            processors=[
                ProcessorFormatter.remove_processors_meta,
                _safe_exception,
                structlog.processors.EventRenamer("message"),
                _rename_level,
                _redact_event,
                structlog.processors.JSONRenderer(),
            ],
        )
    )

    root = logging.getLogger()
    # This process owns logging. Existing library handlers would emit the raw record
    # before our formatter could protect it.
    for existing in list(root.handlers):
        root.removeHandler(existing)
    for existing_logger in logging.root.manager.loggerDict.values():
        if isinstance(existing_logger, logging.Logger):
            existing_logger.handlers.clear()
            existing_logger.propagate = True
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for name in _UNSAFE_BELOW_WARNING:
        logging.getLogger(name).setLevel(logging.WARNING)
    # Reconfiguring in Uvicorn's factory must not re-enable its raw access logger.
    logging.getLogger("uvicorn.access").disabled = True


def _rename_level(_: WrappedLogger, __: str, event: EventDict) -> EventDict:
    event["severity"] = event.pop("level", "info")
    return event


def _redact_event(_: WrappedLogger, __: str, event: EventDict) -> EventDict:
    return cast("EventDict", redact(event))


def _foreign_event(_: WrappedLogger, __: str, event: EventDict) -> EventDict:
    record = cast("logging.LogRecord", event["_record"])
    if record.name != _MIGRATION_LOGGER:
        # Library messages are arbitrary free text, even at WARNING. Regexes cannot
        # distinguish customer content from useful diagnostics. The source identifies them.
        event["event"] = "library_log"
        event["source"] = f"{record.module}:{record.lineno}"
    if isinstance(record.msg, BaseException):  # Uvicorn reports a port in use this way
        event.setdefault("exc_info", record.msg)
    event.pop("stack_info", None)
    return event


def _safe_exception(_: WrappedLogger, __: str, event: EventDict) -> EventDict:
    info = event.pop("exc_info", None)
    event.pop("stack_info", None)
    error = None
    if isinstance(info, BaseException):
        error = info
    elif isinstance(info, tuple):
        parts = cast("tuple[object, ...]", info)
        error = parts[1] if len(parts) == 3 else None
    elif info:
        error = sys.exc_info()[1]
    if isinstance(error, BaseException):
        event["exception"] = exception_metadata(error)
    return event
