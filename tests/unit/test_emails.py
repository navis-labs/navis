import pytest

from navis.iam.emails import normalize_email


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("nadia@example.com", "nadia@example.com"),
        ("Nadia.Haddad+Navis@Mail.Example.COM", "nadia.haddad+navis@mail.example.com"),
        ("o'brien@xn--bcher-kva.example", "o'brien@xn--bcher-kva.example"),
    ],
)
def test_addresses_are_compared_in_lowercase(value: str, expected: str) -> None:
    assert normalize_email(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "nadia",
        "nadia@localhost",
        "@example.com",
        "nadia@@example.com",
        "nadia@example..com",
        "nadia@-example.com",
        " nadia@example.com",
        "nadia@example.com\n",
        "nadia@example.com,eve@example.com",
        "Nadia <nadia@example.com>",
        "nadia@example.com\0",
        "\u212aim@example.com",  # KELVIN SIGN, which is "k" in lowercase
        f"{'x' * 65}@example.com",
        f"nadia@{'x' * 250}.com",
    ],
)
def test_anything_else_is_refused(value: str) -> None:
    assert normalize_email(value) is None
