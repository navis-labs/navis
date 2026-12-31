"""The OpenID Connect client against a provider that signs real tokens."""

import asyncio
import gzip
from collections.abc import AsyncGenerator
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import Response
from joserfc.jwk import ECKey, OctKey, RSAKey
from pydantic import SecretStr

from navis.iam import oidc
from navis.iam.api import IdentityProviderUnavailableError, InvalidLoginError
from navis.iam.oidc import HumanClaims, OidcProvider
from tests.support.app import LogReader
from tests.support.oidc import (
    CLIENT_ID,
    CLIENT_SECRET,
    REDIRECT_URI,
    FakeProvider,
    running_provider,
)

VERIFIER = "v" * 43
PAST, FUTURE = 1_000_000_000, 4_000_000_000
DISCOVERY = ".well-known/openid-configuration"


@pytest.fixture
async def provider() -> AsyncGenerator[FakeProvider]:
    async with running_provider() as provider:
        yield provider


@pytest.fixture
def client(provider: FakeProvider) -> OidcProvider:
    return OidcProvider(
        issuer=provider.issuer,
        client_id=CLIENT_ID,
        client_secret=SecretStr(CLIENT_SECRET),
        redirect_uri=REDIRECT_URI,
    )


async def log_in(
    provider: FakeProvider, client: OidcProvider, verifier: str = VERIFIER, nonce: str = "nonce-1"
) -> HumanClaims:
    url = await client.authorization_url(state="state-1", nonce="nonce-1", code_verifier=VERIFIER)
    return await client.redeem(provider.approve(url)["code"], code_verifier=verifier, nonce=nonce)


async def test_the_browser_is_sent_with_state_nonce_and_a_hashed_verifier(
    client: OidcProvider,
) -> None:
    url = await client.authorization_url(state="state-1", nonce="nonce-1", code_verifier=VERIFIER)
    sent = parse_qs(urlsplit(url).query)
    assert sent["state"] == ["state-1"]
    assert sent["nonce"] == ["nonce-1"]
    assert sent["code_challenge_method"] == ["S256"]
    assert VERIFIER not in url
    assert CLIENT_SECRET not in url


async def test_a_valid_login_identifies_the_human(
    provider: FakeProvider, client: OidcProvider
) -> None:
    assert await log_in(provider, client) == HumanClaims(provider.issuer, "user-1", "Olivia Owner")
    await log_in(provider, client)
    assert provider.requests.count(DISCOVERY) == provider.requests.count("keys") == 1


@pytest.mark.parametrize("algorithm", ["PS256", "ES256"])
async def test_other_asymmetric_algorithms_work(
    provider: FakeProvider, client: OidcProvider, algorithm: str
) -> None:
    provider.algorithm = algorithm
    if algorithm == "ES256":
        provider.keys = [ECKey.generate_key("P-256", {"kid": "curve"})]
    assert (await log_in(provider, client)).subject == "user-1"


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://attacker.example"},
        {"iss": None},
        {"aud": "another-client"},
        {"aud": None},
        {"aud": [CLIENT_ID, "another-client"]},
        {"aud": [CLIENT_ID, "another-client"], "azp": "another-client"},
        {"azp": "another-client"},
        {"exp": PAST},
        {"exp": None},
        {"exp": "never"},
        {"iat": None},
        {"iat": FUTURE},
        {"nbf": FUTURE},
        {"nonce": "another-login"},
        {"nonce": None},
        {"at_hash": "wrong"},
        {"sub": None},
        {"sub": ""},
        {"sub": 7},
        {"sub": "x" * 256},
        {"sub": "nul\0byte"},
        {"sub": "ünïcode"},
    ],
    ids=str,
)
async def test_a_token_with_wrong_claims_is_refused(
    provider: FakeProvider, client: OidcProvider, claims: dict[str, Any], logs: LogReader
) -> None:
    provider.claims = claims
    with pytest.raises(InvalidLoginError):
        await log_in(provider, client)
    assert "login_rejected" in [event["message"] for event in logs()]


async def test_several_audiences_work_when_the_token_was_issued_to_us(
    provider: FakeProvider, client: OidcProvider
) -> None:
    provider.claims = {"aud": [CLIENT_ID, "another-client"], "azp": CLIENT_ID}
    assert (await log_in(provider, client)).subject == "user-1"


async def test_a_signature_by_another_key_is_refused(
    provider: FakeProvider, client: OidcProvider
) -> None:
    provider.signing_key = RSAKey.generate_key(2048, {"kid": "first"})
    with pytest.raises(InvalidLoginError):
        await log_in(provider, client)


async def test_a_token_signed_with_the_client_secret_is_refused(
    provider: FakeProvider, client: OidcProvider
) -> None:
    padded = CLIENT_SECRET.ljust(32, "x")
    provider.signing_key = OctKey.import_key(padded, {"kid": "first"})
    provider.algorithm = "HS256"
    with pytest.raises(InvalidLoginError):
        await log_in(provider, client)


@pytest.mark.parametrize("id_token", ["", "a.b.c", "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0."])
async def test_an_unsigned_or_malformed_token_is_refused(
    provider: FakeProvider, client: OidcProvider, id_token: str
) -> None:
    provider.token_response = {"id_token": id_token}
    with pytest.raises(InvalidLoginError):
        await log_in(provider, client)


async def test_the_provider_refuses_a_wrong_verifier_or_a_used_code(
    provider: FakeProvider, client: OidcProvider
) -> None:
    with pytest.raises(InvalidLoginError):
        await log_in(provider, client, verifier="w" * 43)
    url = await client.authorization_url(state="s", nonce="n", code_verifier=VERIFIER)
    code = provider.approve(url)["code"]
    await client.redeem(code, code_verifier=VERIFIER, nonce="n")
    with pytest.raises(InvalidLoginError):
        await client.redeem(code, code_verifier=VERIFIER, nonce="n")


async def test_new_signing_keys_are_picked_up_but_not_requested_without_limit(
    provider: FakeProvider, client: OidcProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    await log_in(provider, client)
    provider.keys = [RSAKey.generate_key(2048, {"kid": "second"})]
    with pytest.raises(IdentityProviderUnavailableError):
        await log_in(provider, client)
    assert provider.requests.count("keys") == 1

    monkeypatch.setattr(oidc, "_REFRESH_INTERVAL_SECONDS", 0)
    client._next_refresh = 0  # pyright: ignore[reportPrivateUsage]
    assert (await log_in(provider, client)).subject == "user-1"
    assert provider.requests.count("keys") == 2

    provider.signing_key = RSAKey.generate_key(2048, {"kid": "never-published"})
    with pytest.raises(InvalidLoginError):
        await log_in(provider, client)
    assert provider.requests.count("keys") == 3


@pytest.mark.parametrize(
    "metadata",
    [
        {"issuer": "https://attacker.example"},
        {"issuer": None},
        {"token_endpoint": "http://attacker.example/token"},
        {"jwks_uri": "file:///etc/passwd"},
        {"authorization_endpoint": "https://user@attacker.example/"},
        {"jwks_uri": None},
    ],
    ids=str,
)
async def test_unsafe_discovery_is_refused(
    provider: FakeProvider, client: OidcProvider, metadata: dict[str, Any]
) -> None:
    provider.metadata = metadata
    with pytest.raises(IdentityProviderUnavailableError):
        await log_in(provider, client)
    assert provider.requests == [DISCOVERY]


@pytest.mark.parametrize("path", [DISCOVERY, "keys", "token"])
@pytest.mark.parametrize(
    "answer",
    [
        Response(status_code=500),
        Response(status_code=302, headers={"Location": "/elsewhere"}),
        Response("not json"),
        Response("[]"),
        Response(b" " * 300_000),
        Response(gzip.compress(b" " * 50_000_000), headers={"Content-Encoding": "gzip"}),
    ],
    ids=["error", "redirect", "text", "list", "large", "compressed"],
)
async def test_a_broken_provider_is_reported_as_unavailable(
    provider: FakeProvider, client: OidcProvider, path: str, answer: Response
) -> None:
    provider.broken = {path: answer}
    with pytest.raises(IdentityProviderUnavailableError):
        await log_in(provider, client)
    assert "elsewhere" not in provider.requests


@pytest.mark.parametrize("answer", [{"id_token": None}, {"id_token": 7}])
async def test_a_response_without_an_id_token_is_not_a_login(
    provider: FakeProvider, client: OidcProvider, answer: dict[str, Any]
) -> None:
    provider.token_response = answer
    with pytest.raises(IdentityProviderUnavailableError):
        await log_in(provider, client)


async def test_a_wrong_client_secret_is_our_fault_and_not_the_users(
    provider: FakeProvider,
) -> None:
    client = OidcProvider(
        issuer=provider.issuer,
        client_id=CLIENT_ID,
        client_secret=SecretStr("wrong"),
        redirect_uri=REDIRECT_URI,
    )
    with pytest.raises(IdentityProviderUnavailableError):
        await log_in(provider, client)


async def test_an_unreachable_provider_is_not_asked_again_at_once() -> None:
    client = OidcProvider(
        issuer="http://127.0.0.1:1", client_id="x", client_secret=None, redirect_uri=REDIRECT_URI
    )
    causes: list[BaseException | None] = []
    for _ in range(2):
        with pytest.raises(IdentityProviderUnavailableError) as failure:
            await client.authorization_url(state="s", nonce="n", code_verifier=VERIFIER)
        causes.append(failure.value.__cause__)
    assert isinstance(causes[0], httpx2.ConnectError)
    assert causes[1] is None  # it opened no connection


async def test_a_slow_provider_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    async def silent(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(1)
        writer.close()

    monkeypatch.setattr(oidc, "_TIMEOUT_SECONDS", 0.1)
    async with await asyncio.start_server(silent, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = OidcProvider(
            issuer=f"http://127.0.0.1:{port}",
            client_id="x",
            client_secret=None,
            redirect_uri=REDIRECT_URI,
        )
        with pytest.raises(IdentityProviderUnavailableError):
            await client.authorization_url(state="s", nonce="n", code_verifier=VERIFIER)


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"name": " Zoë \0\n Q "}, "Zoë Q"),
        ({"name": "x" * 300}, "x" * 200),
        ({"name": "\0", "preferred_username": "zoe"}, "zoe"),
        ({"name": 7}, "Unnamed"),
        ({"name": None}, "Unnamed"),  # in particular, never the email address
    ],
)
async def test_the_display_name_is_cleaned(
    provider: FakeProvider, client: OidcProvider, claims: dict[str, Any], expected: str
) -> None:
    provider.claims = claims
    assert (await log_in(provider, client)).display_name == expected


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"email": "Zoe@Example.com", "email_verified": True}, "zoe@example.com"),
        ({"email_verified": None}, None),
        ({"email_verified": False}, None),
        ({"email_verified": "true"}, None),
        ({"email_verified": 1}, None),
        ({"email": None, "email_verified": True}, None),
        ({"email": ["zoe@example.com"], "email_verified": True}, None),
        ({"email": "zoe", "email_verified": True}, None),
    ],
)
async def test_an_email_address_counts_only_if_the_provider_verified_it(
    provider: FakeProvider, client: OidcProvider, claims: dict[str, Any], expected: str | None
) -> None:
    provider.claims = claims
    assert (await log_in(provider, client)).verified_email == expected


@pytest.mark.parametrize("claims", [{}, {"nonce": "secret-nonce"}, {"iss": "secret-issuer"}])
async def test_nothing_secret_reaches_the_logs_or_the_public_error(
    provider: FakeProvider, client: OidcProvider, claims: dict[str, Any], logs: LogReader
) -> None:
    provider.claims = claims
    provider.token_response = {} if claims else {"id_token": "secret-token"}
    with pytest.raises(InvalidLoginError) as failure:
        await log_in(provider, client)
    output = str(logs()) + failure.value.detail
    secrets = [*provider.issued, CLIENT_SECRET, sha256(VERIFIER.encode()).hexdigest()]
    assert not [secret for secret in secrets if secret in output]
    assert "secret-" not in output
