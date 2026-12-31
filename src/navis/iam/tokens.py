"""The format of the credentials that agents and humans send as bearer tokens."""

import re
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID, uuid7

type Holder = Literal["agent", "human"]

# The prefix lets secret scanners recognize a leaked token, and the ID tells which one it is.
_TOKEN = re.compile(r"navis_(agent|human)_([0-9a-f]{32})_[A-Za-z0-9_-]{43}")


def new_token(holder: Holder) -> tuple[UUID, str]:
    """The ID of a new credential, and the secret that its holder sends."""
    credential_id = uuid7()
    return credential_id, f"navis_{holder}_{credential_id.hex}_{token_urlsafe(32)}"


def read_token(token: str) -> tuple[Holder, UUID] | None:
    """What a token claims to be. Only the database knows whether that is true."""
    match = _TOKEN.fullmatch(token)
    if match is None:
        return None
    return "human" if match[1] == "human" else "agent", UUID(match[2])
