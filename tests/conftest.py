import json
import logging
from collections.abc import Generator, Iterator
from io import StringIO
from typing import Any

import pytest
import structlog

from navis.platform.logging import configure_logging
from tests.support import deadline
from tests.support.app import LogReader, make_settings
from tests.support.redaction import redact


@pytest.fixture(autouse=True)
def logs() -> Iterator[LogReader]:
    """Run the real logging pipeline and return a function that reads its output."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    stream = StringIO()
    configure_logging(make_settings(log_level="DEBUG"), stream)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.reset_defaults()


def pytest_itemcollected(item: pytest.Item) -> None:
    deadline.install(item)


@pytest.hookimpl(tryfirst=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> object:
    limit = deadline.start(item, settings.timeout)
    plugin = item.config.pluginmanager.get_plugin("timeout")
    assert plugin is not None
    return plugin.pytest_timeout_set_timer(item, settings._replace(timeout=limit))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport() -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    report.sections = [(title, redact(content)) for title, content in report.sections]
    if report.failed and (text := redact(report.longreprtext)) != report.longreprtext:
        report.longrepr = text
    return report


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """A skipped test proves nothing, so a run with skips is a failed run."""
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None and reporter.stats.get("skipped"):
        reporter.write_line("Skipped tests are not allowed in this project.", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
