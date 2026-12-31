"""Masks the credentials of a test run in pytest's reports.

A safety net, not a guarantee: its limits are listed in docs/development/testing.md.
"""

import re

# pytest shortens long values, so a report can contain only a part of a password.
_PART = 6
_parts: set[str] = set()


def hide(secret: str) -> None:
    """Mask this value, and any part of it, in every later report."""
    _parts.update(secret[start : start + _PART] for start in range(len(secret) - _PART + 1))


def redact(text: str) -> str:
    if not _parts:
        return text
    known = "|".join(map(re.escape, _parts))
    # Known parts overlap, so a run of them is masked as one value, up to the end of the last.
    return re.sub(rf"(?:(?={known}).)+.{{{_PART - 1}}}", "***", text, flags=re.DOTALL)
