import asyncio
import logging
import time
from io import StringIO
from typing import Any
from uuid import UUID

import pytest

from navis.platform.logging import (
    configure_logging,
    get_logger,
    identify_caller,
    identify_organization,
    request_context,
)
from navis.platform.logging.redaction import REDACTED, redact, redact_text
from tests.support.app import LogReader, make_settings


def test_events_have_the_documented_fields(logs: LogReader) -> None:
    with request_context(request_id="r-1", correlation_id="c-1"):
        get_logger("navis.example").info("something_happened", count=3)
    (event,) = logs()
    assert event.pop("timestamp").endswith("Z")
    assert event == {
        "message": "something_happened",
        "severity": "info",
        "logger": "navis.example",
        "service": "navis-api",
        "environment": "test",
        "request_id": "r-1",
        "correlation_id": "c-1",
        "count": 3,
    }


def test_a_caller_is_named_until_the_end_of_their_request(logs: LogReader) -> None:
    human, credential, organization = UUID(int=1), UUID(int=2), UUID(int=3)
    log = get_logger("navis.example")
    with request_context(request_id="r-1", correlation_id="c-1"):
        identify_organization(organization)
        identify_caller(human, authenticated_by=credential)
        log.info("first")
    with request_context(request_id="r-2", correlation_id="c-2"):
        log.info("second")
    log.info("outside")
    first, *others = logs()
    names = ("principal_id", "authenticated_by", "organization_id")
    assert [first[name] for name in names] == [str(human), str(credential), str(organization)]
    assert not [name for event in others for name in names if name in event]


def test_third_party_logs_use_the_same_pipeline(logs: LogReader) -> None:
    with request_context(request_id="r-1", correlation_id="c-1"):
        logging.getLogger("some.library").warning("password=%s", "hunter2")
    (event,) = logs()
    assert event["logger"] == "some.library"
    assert event["request_id"] == "r-1"
    assert event["message"] == "library_log"
    assert event["source"].startswith("test_logging:")
    assert "hunter2" not in str(event)


def test_migration_progress_is_readable(logs: LogReader) -> None:
    logging.getLogger("alembic.runtime.migration").info("Running %s", "upgrade a -> b")
    (event,) = logs()
    assert event["message"] == "Running upgrade a -> b"


def test_an_exception_logged_as_the_message_keeps_its_type_and_errno(logs: LogReader) -> None:
    logging.getLogger("uvicorn.error").error(OSError(98, "cannot bind for customer-name"))
    (event,) = logs()
    assert event["message"] == "library_log"
    assert event["exception"] == [{"type": "OSError", "errno": 98, "frames": []}]
    assert "customer-name" not in str(event)


async def test_concurrent_tasks_do_not_share_context(logs: LogReader) -> None:
    async def work(name: str) -> None:
        with request_context(request_id=name, correlation_id=name):
            await asyncio.sleep(0)
            get_logger("test").info("done", expected=name)

    await asyncio.gather(*(work(f"r-{n}") for n in range(20)))
    get_logger("test").info("outside")
    *inside, outside = [event for event in logs() if event["logger"] == "test"]
    assert len(inside) == 20
    assert all(event["request_id"] == event["expected"] for event in inside)
    assert "request_id" not in outside


def test_exception_metadata_excludes_messages_source_lines_and_locals(logs: LogReader) -> None:
    try:
        raise RuntimeError("cannot reach postgresql://navis:hunter2@db/navis")
    except RuntimeError:
        get_logger("test").exception("failed")
    (event,) = logs()
    (error,) = event["exception"]
    assert error["type"] == "RuntimeError"
    assert error["frames"][-1]["file"] == "test_logging.py"
    assert "hunter2" not in str(event)


def test_library_warnings_and_exception_groups_cannot_echo_customer_content(
    logs: LogReader,
) -> None:
    secret = "a confidential customer sentence"
    try:
        raise ExceptionGroup(secret, [ValueError(secret), RuntimeError(secret)])
    except ExceptionGroup:
        logging.getLogger("sqlalchemy.pool").exception("error: %s", secret, stack_info=True)
    (event,) = logs()
    assert event["message"] == "library_log"
    assert {error["type"] for error in event["exception"]} == {
        "ExceptionGroup",
        "ValueError",
        "RuntimeError",
    }
    assert secret not in str(event)


@pytest.mark.usefixtures("logs")
def test_preexisting_handlers_cannot_bypass_the_safe_pipeline() -> None:
    raw, safe = StringIO(), StringIO()
    library = logging.getLogger("isolated.library")
    library.addHandler(logging.StreamHandler(raw))
    library.propagate = False
    logging.getLogger().addHandler(logging.StreamHandler(raw))
    configure_logging(make_settings(), safe)
    configure_logging(make_settings(), safe)
    library.warning("private customer sentence")
    assert raw.getvalue() == ""
    assert "private customer sentence" not in safe.getvalue()
    assert len(safe.getvalue().splitlines()) == 1


@pytest.mark.usefixtures("logs")
def test_logging_failures_do_not_dump_raw_records(capsys: pytest.CaptureFixture[str]) -> None:
    class Unprintable:
        def __str__(self) -> str:
            raise ValueError("private-customer-text")

    # pytest installs its own capture handlers after fixture setup.
    configure_logging(make_settings(), StringIO())
    logging.getLogger("broken.library").error("private-customer-text %s", Unprintable())
    captured = capsys.readouterr()
    assert captured.err == '{"message":"log_render_failed"}\n'
    assert "private-customer-text" not in captured.out


@pytest.mark.parametrize(
    "name",
    [
        "sqlalchemy.engine.Engine",
        "httpx",
        "httpcore.http11",
        "httpx2",
        "httpcore2.http11",
        "authlib.oauth2",
    ],
)
def test_libraries_that_log_statements_and_urls_are_silenced(logs: LogReader, name: str) -> None:
    logging.getLogger(name).info("SELECT secret_column")
    assert logs() == []


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "Authorization",
        "X-Api-Key",
        "access_token",
        "refreshToken",
        "client_secret",
        "Set-Cookie",
        "database_url",
        "private_key",
        "pwd",
        "db_pwd",
        "session_id",
        "sessionId",
        "access_tokens",
        "jwt",
        "id_jwt",
        "Cookie",
    ],
)
def test_sensitive_keys_are_redacted_at_any_depth(key: str) -> None:
    assert redact({"outer": [{key: "hunter2"}]}) == {"outer": [{key: REDACTED}]}


def test_ordinary_values_are_kept() -> None:
    value = {
        "token_count": 12,
        "max_tokens": 1000,
        "token_type": "bearer",
        "cwd": "/srv",
        "path": "/health/live",
        "ok": True,
        "ratio": 0.5,
        "none": None,
    }
    assert redact(value) == value
    assert redact_text("Listening on http://127.0.0.1:8000") == "Listening on http://127.0.0.1:8000"
    assert redact_text("max_tokens=1000, token_count: 5") == "max_tokens=1000, token_count: 5"
    assert redact(b"raw payload") == "<11 bytes>"


@pytest.mark.parametrize(
    "text",
    [
        "postgresql://navis:hunter2@db:5432/navis",
        "postgresql://navis:unescaped@hunter2@db:5432/navis",
        "Authorization: Bearer hunter2hunter2",
        "{'authorization': 'Basic hunter2hunter2'}",
        "sent Bearer hunter2.hunter2.hunter2 upstream",
        "host=db user=navis password=hunter2 dbname=navis",
        "password='hunter2 with spaces'",
        "password=ab,hunter2",
        "password='it\\'s hunter2'",
        r'{"password": "ab\"hunter2"}',
        r'body="{\"password\": \"hunter2\"}"',
        '{"password": "hunter2 cut off',
        "{'password': b'hunter2'}",
        "pwd=hunter2",
        "session_id=hunter2",
        "session-id: hunter2",
        "jwt=hunter2",
        "access_tokens=hunter2",
        "access_tokens=9hunter2",
        '{"access_tokens": ["a", "hunter2"]}',
        "Cookie: theme=dark; session=hunter2",
        "Set-Cookie: sid=hunter2; Path=/; HttpOnly",
        "{'cookie': 'sid=hunter2'}",
        'Authorization: Digest username="u", response="hunter2"',
        '{"api_key": "hunter2"}',
        "GET /callback?access_token=hunter2&x=1",
        "duplicate key\nDETAIL:  Key (email)=(hunter2@example.com) already exists.",
        "duplicate key\nDETAIL:  Key (body)=(line one\nhunter2) already exists.\n[SQL: INSERT]",
    ],
)
def test_secrets_inside_text_are_redacted(text: str) -> None:
    result = redact_text(text)
    assert "hunter2" not in result
    assert REDACTED in result


@pytest.mark.parametrize(
    "unit",
    [
        "a-",
        "a.",
        "a://",
        "token ",
        "basic ",
        "DETAIL: ",
        "tokens=[",
        "cookie",
        'pwd="\\',
        "pwd=\\",
        "tokens  ",
    ],
)
def test_redaction_time_does_not_explode_on_hostile_text(unit: str) -> None:
    started = time.perf_counter()
    redact_text(unit * 30_000)
    assert time.perf_counter() - started < 1


def test_fields_next_to_a_secret_are_kept() -> None:
    assert redact_text("host=db password=hunter2 dbname=navis") == (
        f"host=db password={REDACTED} dbname=navis"
    )
    assert redact_text('{"password": "hunter2", "user": "ada"}') == (
        f'{{"password": {REDACTED}, "user": "ada"}}'
    )


def test_circular_structures_can_be_logged(logs: LogReader) -> None:
    mapping: dict[str, Any] = {"name": "kept", "password": "hunter2"}
    mapping["self"] = mapping
    items: list[Any] = ["kept"]
    items += [items] * 50
    get_logger("test").info("circular", mapping=mapping, items=items)
    (event,) = logs()
    assert event["mapping"] == {
        "name": "kept",
        "password": REDACTED,
        "self": "<circular reference>",
    }
    assert event["items"] == ["kept", *["<circular reference>"] * 50]


def test_a_value_used_twice_is_not_circular() -> None:
    shared = {"id": 1}
    assert redact([shared, shared]) == [shared, shared]


def test_very_deep_structures_are_cut_off() -> None:
    value: list[Any] = ["hunter2"]
    for _ in range(100_000):
        value = [value]
    assert "<nested too deeply>" in str(redact(value))
