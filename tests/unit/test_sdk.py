"""The SDK against a server that misbehaves. `test_clients.py` uses the real one."""

import json
import logging
import threading
import traceback
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from navis_sdk import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    Navis,
    NavisError,
    PermissionDeniedError,
    ServerTimeoutError,
    ServerUnreachableError,
    UnexpectedResponseError,
)
from tests.support.answers import Answer, answering, identity

SECRET = "s" * 43
TOKEN = f"navis_human_{'0' * 32}_{SECRET}"
type Served = tuple[str, type[Answer]]


def everything_about(error: BaseException) -> str:
    """What a crash report could contain, with all errors behind this one."""
    known: list[BaseException] = []
    waiting: list[BaseException | None] = [error]
    while waiting:
        if (current := waiting.pop()) is not None and current not in known:
            known.append(current)
            waiting += [current.__cause__, current.__context__]
    # An error of the HTTP library would bring the request along, with the credential in it.
    assert all(isinstance(item, NavisError) for item in known)
    details = [f"{item!r} {vars(item)}" for item in known]
    return "".join(traceback.format_exception(error)) + "".join(details)


# What is sent, and where


@pytest.mark.parametrize(
    "server",
    [
        "http://navis.example.com",
        "http://127.0.0.1.example.com",
        "http://localhost.example.com",
        "http://10.0.0.1",
        "navis.example.com",
        "https://",
        "https://user:password@navis.example.com",
        "https://navis.example.com/v1",
        "https://navis.example.com?x=1",
        "https://navis.example.com#x",
        "https://navis.example.com\\@attacker.example",
        "https://navis.example.com\n",
        "https://navis.example.com:99999",
        "file:///etc/passwd",
        "",
    ],
)
def test_an_unsafe_address_is_refused(server: str) -> None:
    with pytest.raises(ConfigurationError, match="must look like"):
        Navis(server, TOKEN)


@pytest.mark.parametrize(
    "server",
    [
        "https://navis.example.com/",
        "https://navis.example.com:8443",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
    ],
)
def test_any_other_address_is_the_callers_choice(server: str) -> None:
    with Navis(server, TOKEN) as navis:
        assert navis.server == server.removesuffix("/")


@pytest.mark.parametrize(
    "credential", ["", "hunter2", f"{TOKEN}\n", f"{TOKEN}\r\nX: y", f"{TOKEN}é"]
)
def test_what_is_no_credential_is_refused_without_repeating_it(credential: str) -> None:
    with pytest.raises(ConfigurationError) as refusal:
        Navis("https://navis.example.com", credential)
    assert not credential or credential not in str(refusal.value)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_never_followed(answer: Served, status: int) -> None:
    server, handler = answer
    with answering() as (elsewhere, other), Navis(server, TOKEN) as navis:
        for target in (elsewhere, server):
            handler.status, handler.headers_sent = status, {"Location": f"{target}/v1/identity"}
            handler.seen.clear()
            with pytest.raises(UnexpectedResponseError, match=str(status)):
                navis.identity()
            assert len(handler.seen) == 1
        assert other.seen == []


@pytest.mark.parametrize(
    "path",
    [
        "https://attacker.example/",
        "//attacker.example/",
        "@attacker.example",
        "v1/identity",
        "/v1/\x00",
        "http://[",
        ":1/v1",
        "",
    ],
)
def test_no_path_leads_to_another_server(answer: Served, path: str) -> None:
    server, handler = answer
    with Navis(server, TOKEN) as navis, pytest.raises(ConfigurationError):
        navis.request("GET", path)
    assert handler.seen == []


def test_an_organization_is_named_by_an_id_only(answer: Served) -> None:
    server, handler = answer
    with Navis(server, TOKEN) as navis, pytest.raises(ValueError, match="badly formed"):
        navis.organization("../me")  # pyright: ignore[reportArgumentType]
    assert handler.seen == []


def test_a_proxy_never_sees_a_request_without_encryption(
    answer: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, handler = answer
    handler.body = json.dumps(identity()).encode()
    with answering() as (proxy, seen_by_proxy):
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy)
        with Navis(server, TOKEN) as navis:
            navis.identity()
        assert seen_by_proxy.seen == []
    assert handler.seen == [("/v1/identity", f"Bearer {TOKEN}")]


# What comes back


def test_an_answer_with_more_than_expected_is_understood(answer: Served) -> None:
    server, handler = answer
    handler.body = json.dumps(identity(type="service", new_field=[1])).encode()
    with Navis(server, TOKEN) as navis:
        found = navis.identity()
    assert (found.id, found.type, found.display_name) == (UUID(int=1), "service", "Priya Raman")
    assert found.access.permissions == {"organization:read"}
    assert found.access.expires_at == datetime(2030, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html>",
        b"null",
        b"[]",
        b"{}",
        b"\xff",
        b"[" * 100_000,
        json.dumps(identity(id="1")).encode(),
        json.dumps(identity(id=7)).encode(),
        json.dumps(identity(display_name=None)).encode(),
        json.dumps(identity(access=None)).encode(),
        json.dumps(identity(access=identity()["access"] | {"permissions": "all"})).encode(),
        json.dumps(identity(access=identity()["access"] | {"permissions": [1]})).encode(),
        json.dumps(identity(access=identity()["access"] | {"expires_at": "soon"})).encode(),
    ],
)
def test_a_malformed_answer_is_reported(answer: Served, body: bytes) -> None:
    server, handler = answer
    handler.body = body
    with Navis(server, TOKEN) as navis, pytest.raises(UnexpectedResponseError) as failure:
        navis.identity()
    assert SECRET not in everything_about(failure.value)


@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ({"Content-Length": "100"}, b"{", ServerUnreachableError),  # the connection breaks
        (
            {"Content-Encoding": "gzip"},
            b"not compressed",
            UnexpectedResponseError,
        ),
    ],
)
def test_a_broken_transfer_is_reported(
    answer: Served, headers: dict[str, str], body: bytes, expected: type[NavisError]
) -> None:
    server, handler = answer
    handler.headers_sent, handler.body = headers, body
    with Navis(server, TOKEN) as navis, pytest.raises(expected) as failure:
        navis.identity()
    assert SECRET not in everything_about(failure.value)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, ApiError),
        (401, AuthenticationError),
        (403, PermissionDeniedError),
        (404, ApiError),
        (503, ApiError),
        (599, ApiError),
    ],
)
def test_a_refusal_says_why_and_never_repeats_the_credential(
    answer: Served, status: int, expected: type[ApiError]
) -> None:
    server, handler = answer
    handler.status, handler.headers_sent = status, {"X-Request-ID": "request-1"}
    problem = {"code": "some_code", "detail": f"No: Bearer {TOKEN} {'x' * 9999}"}
    handler.body = json.dumps(problem).encode()
    with Navis(server, TOKEN) as navis, pytest.raises(ApiError) as failure:
        navis.identity()
    error = failure.value
    assert type(error) is expected
    assert (error.status, error.code, error.request_id) == (status, "some_code", "request-1")
    assert error.detail.startswith("No: Bearer [credential]")
    assert len(str(error)) < 600
    assert SECRET not in everything_about(error)


@pytest.mark.parametrize("body", [b"", b"Bad gateway", b"[]", b'{"code": 1, "detail": "x"}'])
def test_a_refusal_from_something_else_is_no_api_error(answer: Served, body: bytes) -> None:
    server, handler = answer
    handler.status, handler.body = 502, body
    with Navis(server, TOKEN) as navis, pytest.raises(UnexpectedResponseError, match="502"):
        navis.identity()


# Connections


def test_a_silent_server_ends_in_a_timeout(answer: Served) -> None:
    server, handler = answer
    handler.silence = threading.Event()
    try:
        with (
            Navis(server, TOKEN, timeout=0.2) as navis,
            pytest.raises(ServerTimeoutError, match="too long") as failure,
        ):
            navis.identity()
    finally:
        handler.silence.set()
    assert SECRET not in everything_about(failure.value)


def test_an_unreachable_server_is_reported() -> None:
    with (
        Navis("http://127.0.0.1:1", TOKEN) as navis,
        pytest.raises(ServerUnreachableError) as failure,
    ):
        navis.identity()
    assert type(failure.value) is ServerUnreachableError
    assert SECRET not in everything_about(failure.value)


def test_a_closed_client_sends_nothing(answer: Served) -> None:
    server, handler = answer
    with Navis(server, TOKEN) as navis:
        pass
    navis.close()  # again, which is harmless
    with pytest.raises(RuntimeError, match="closed"):
        navis.identity()
    assert handler.seen == []


def test_neither_the_client_nor_the_log_shows_the_credential(
    answer: Served, caplog: pytest.LogCaptureFixture
) -> None:
    server, handler = answer
    handler.body = json.dumps(identity()).encode()
    with caplog.at_level(logging.DEBUG), Navis(server, TOKEN) as navis:
        navis.identity()
        assert repr(navis) == f"Navis({server!r})"
    assert SECRET not in caplog.text


def test_threads_can_share_a_client(answer: Served) -> None:
    server, handler = answer
    handler.body = json.dumps(identity()).encode()
    found: list[Any] = []
    with Navis(server, TOKEN) as navis:
        threads = [
            threading.Thread(target=lambda: found.append(navis.identity())) for _ in range(20)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
    assert len(found) == 20
    assert len(set(found)) == 1
