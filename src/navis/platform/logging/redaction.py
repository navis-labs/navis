"""Secret redaction, applied to every log event as the last step before rendering.

Values stored under sensitive keys are dropped, and approved text fields are scrubbed
for known shapes. Exceptions use allowlisted metadata instead of text. Regex redaction
is a safety net; code must still avoid logging secrets or payloads.
"""

import re
from collections.abc import Mapping, Sequence, Set
from pathlib import PurePath
from typing import Any, cast

import psycopg

REDACTED = "[REDACTED]"

# Keys are compared lowercase with separators removed: "X-Api-Key" becomes "xapikey".
_SENSITIVE_ANYWHERE = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "authorization",
    "cookie",
    "apikey",
    "privatekey",
    "credential",
)
# Suffix only, so that measurements such as "token_count" stay readable.
_SENSITIVE_SUFFIXES = (
    "token",
    "tokens",
    "jwt",
    "jwts",
    "pwd",
    "sessionid",
    "databaseurl",
    "dsn",
)

# Collections nested deeper than this are not worth logging.
_MAX_DEPTH = 10

# A quoted value, up to its real end: quotes inside it are escaped. In JSON that was itself
# quoted, the opening quote is escaped too. Without an end, everything left is the value.
_QUOTED = r"b?\\*(?:\"(?:[^\"\\]|\\[\s\S])*\"?|'(?:[^'\\]|\\[\s\S])*'?)"
_ASSIGNED = r"(?:\\*[\"'])?\s*[:=]\s*"
_SENSITIVE_NAME = (
    r"(?:password|passwd|passphrase|pwd|secret|jwt|session[_-]?id|api[_-]?key|private[_-]?key"
    # Numbers of tokens are measurements, not secrets.
    rf"|credentials?|token|tokens(?!{_ASSIGNED}\d+(?![\w-])))"
)

# Clients control some of this text, such as the request path. Never start a pattern with
# a repetition: it rescans the text from every position and can block the event loop.
_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:password@host
    (re.compile(r"://[^\s/]*@"), f"://{REDACTED}@"),
    # Authorization and Cookie headers. Their values contain commas, spaces and quotes.
    (
        re.compile(rf"(?P<name>(?:authorization|cookie){_ASSIGNED})(?:{_QUOTED}|[^\r\n}}]+)", re.I),
        rf"\g<name>{REDACTED}",
    ),
    (
        re.compile(r"(?P<scheme>\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}", re.I),
        rf"\g<scheme>{REDACTED}",
    ),
    # password=..., "api_key": "...", access_token=...
    (
        re.compile(
            rf"(?P<name>{_SENSITIVE_NAME}{_ASSIGNED})"
            rf"(?:{_QUOTED}|\[[^\]]*\]?|[^\s;&\"'}}\)]+)",
            re.I,
        ),
        rf"\g<name>{REDACTED}",
    ),
    # PostgreSQL quotes row values in DETAIL, for example on constraint violations. The
    # values may span lines, so redact up to the next part of the message.
    (
        re.compile(
            r"(?P<name>\bDETAIL:\s*).+?(?=\n(?:HINT|QUERY|CONTEXT|LINE \d+):|\n\[SQL|\n\n|\Z)",
            re.DOTALL,
        ),
        rf"\g<name>{REDACTED}",
    ),
)


def redact_text(text: str) -> str:
    for pattern, replacement in _TEXT_RULES:
        text = pattern.sub(replacement, text)
    return text


def redact(value: object) -> object:
    """Return a JSON-friendly copy of `value` with secrets removed."""
    return _redact(value, ())


def exception_metadata(error: BaseException) -> list[dict[str, Any]]:
    """Allowlisted diagnostics: never format messages, SQL, source lines or locals."""
    result: list[dict[str, Any]] = []
    pending = [error]
    seen: set[int] = set()
    while pending and len(result) < 8:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        item: dict[str, Any] = {"type": type(current).__name__}
        if (
            isinstance(current, psycopg.Error)
            and current.sqlstate is not None
            and re.fullmatch(r"[A-Z0-9]{5}", current.sqlstate)
        ):
            item["sqlstate"] = current.sqlstate
        if isinstance(current, OSError) and isinstance(current.errno, int):
            item["errno"] = current.errno
        frames: list[dict[str, str | int]] = []
        traceback = current.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            frames.append(
                {
                    "file": PurePath(code.co_filename).name,
                    "function": code.co_name,
                    "line": traceback.tb_lineno,
                }
            )
            frames = frames[-20:]
            traceback = traceback.tb_next
        item["frames"] = frames
        result.append(item)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(cast("BaseExceptionGroup[BaseException]", current).exceptions[:8])
        cause = current.__cause__ or (
            current.__context__ if not current.__suppress_context__ else None
        )
        if cause is not None:
            pending.append(cause)
    return result


def _redact(value: object, ancestors: tuple[int, ...]) -> object:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, bytes | bytearray):
        return f"<{len(value)} bytes>"
    if isinstance(value, BaseException):
        return exception_metadata(value)
    identity = id(value)
    if not isinstance(value, Mapping | Sequence | Set):
        return f"<{type(value).__name__}>"
    if identity in ancestors:
        return "<circular reference>"
    if len(ancestors) == _MAX_DEPTH:
        return "<nested too deeply>"
    ancestors += (identity,)
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {
            str(key): REDACTED if _is_sensitive(str(key), item) else _redact(item, ancestors)
            for key, item in mapping.items()
        }
    return [_redact(item, ancestors) for item in cast("Sequence[object] | Set[object]", value)]


def _is_sensitive(key: str, value: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if normalized.endswith("tokens") and isinstance(value, int | float):
        return False  # a count, such as "max_tokens"
    return normalized.endswith(_SENSITIVE_SUFFIXES) or any(
        word in normalized for word in _SENSITIVE_ANYWHERE
    )
