"""Email addresses, which IAM uses only to recognize the recipient of an invitation."""

import re

_MAX_LENGTH = 254
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_ADDRESS = re.compile(rf"[a-z0-9.!#$%&'*+/=?^_`{{|}}~-]{{1,64}}@{_LABEL}(?:\.{_LABEL})+")


def normalize_email(value: str) -> str | None:
    """The address in lowercase, or None if it is not one.

    ASCII only: some other letters become ASCII ones in lowercase, so that two addresses of
    different people would match.
    """
    if not value.isascii() or len(value) > _MAX_LENGTH:
        return None
    address = value.lower()
    return address if _ADDRESS.fullmatch(address) else None
