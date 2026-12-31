"""A real OpenID Connect provider on this machine, for tests that control what it answers.

It checks what a real one checks: client credentials, redirect URI, PKCE and single use of codes.
"""

import json
import time
from base64 import b64decode, urlsafe_b64encode
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import token_urlsafe
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from joserfc import jwt
from joserfc.jwk import ECKey, KeySet, OctKey, RSAKey

CLIENT_ID = "navis-tests"
CLIENT_SECRET = f"{token_urlsafe(16)}/+"  # the symbols must survive encoding
REDIRECT_URI = "http://127.0.0.1:8000/v1/auth/callback"
_FIRST_KEY = RSAKey.generate_key(2048, {"kid": "first"})


@dataclass
class FakeProvider:
    issuer: str = ""
    keys: list[RSAKey | ECKey] = field(default_factory=lambda: [_FIRST_KEY])
    # Replace or, with None, remove what the provider would normally send.
    claims: dict[str, Any] = field(default_factory=dict[str, Any])
    metadata: dict[str, Any] = field(default_factory=dict[str, Any])
    token_response: dict[str, Any] = field(default_factory=dict[str, Any])
    algorithm: str = "RS256"
    signing_key: RSAKey | ECKey | OctKey | None = None
    # Answers for a path instead of the normal ones.
    broken: dict[str, Response] = field(default_factory=dict[str, Response])
    while_answering: Callable[[], Awaitable[None]] | None = None
    requests: list[str] = field(default_factory=list[str])
    issued: list[str] = field(default_factory=list[str])  # every secret, to look for leaks
    _codes: dict[str, tuple[dict[str, str], dict[str, Any] | None]] = field(
        default_factory=dict[str, tuple[dict[str, str], dict[str, Any] | None]]
    )

    def approve(
        self, authorization_url: str, claims: dict[str, Any] | None = None
    ) -> dict[str, str]:
        """The user logs in: return the parameters that the callback receives.

        `claims` replace those of the provider, so that several people can log in at once.
        """
        url = urlsplit(authorization_url)
        assert authorization_url.startswith(f"{self.issuer}/authorize?")
        asked = {name: value for name, (value,) in parse_qs(url.query).items()}
        assert asked["response_type"] == "code"
        assert asked["client_id"] == CLIENT_ID
        assert asked["redirect_uri"] == REDIRECT_URI
        assert asked["code_challenge_method"] == "S256"
        assert "openid" in asked["scope"].split()
        code = token_urlsafe(16)
        self._codes[code] = asked, claims
        self.issued += [code, asked["state"], asked["nonce"]]
        return {"code": code, "state": asked["state"], "session_state": "ignored"}

    def id_token(self, nonce: str, claims: dict[str, Any] | None = None) -> str:
        now = int(time.time())
        everything = {
            "iss": self.issuer,
            "sub": "user-1",
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "nonce": nonce,
            "name": "Olivia Owner",
            "email": "olivia@example.com",
        } | (self.claims if claims is None else claims)
        key = self.signing_key or self.keys[-1]
        header = {"alg": self.algorithm, "kid": key.kid}
        present = {name: value for name, value in everything.items() if value is not None}
        return jwt.encode(header, present, key, algorithms=[self.algorithm])

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/keys",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
        } | self.metadata

    def redeem(self, form: dict[str, str], authorization: str) -> Response:
        expected = f"{CLIENT_ID}:{CLIENT_SECRET}"
        given = unquote(b64decode(authorization.removeprefix("Basic ")).decode())
        if given != expected:
            return _json({"error": "invalid_client"}, 401)
        asked, claims = self._codes.pop(form.get("code", ""), (None, None))
        verifier = sha256(form.get("code_verifier", "").encode()).digest()
        challenge = urlsafe_b64encode(verifier).decode().rstrip("=")
        if (
            asked is None
            or form["grant_type"] != "authorization_code"
            or form["redirect_uri"] != asked["redirect_uri"]
            or challenge != asked["code_challenge"]
        ):
            return _json({"error": "invalid_grant", "error_description": "secret-detail"}, 400)
        body = {
            "access_token": token_urlsafe(16),
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": self.id_token(asked["nonce"], claims),
        } | self.token_response
        self.issued += [str(body["access_token"]), str(body["id_token"]), form["code_verifier"]]
        return _json({name: value for name, value in body.items() if value is not None})


def _json(content: Any, status: int = 200) -> Response:
    return Response(json.dumps(content), status, media_type="application/json")


def _application(provider: FakeProvider) -> FastAPI:
    app = FastAPI(openapi_url=None)

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def answer(path: str, request: Request) -> Response:
        provider.requests.append(path)
        if provider.while_answering is not None:
            await provider.while_answering()
        if path in provider.broken:
            return provider.broken[path]
        if path == ".well-known/openid-configuration":
            return _json(provider.discovery())
        if path == "keys":
            return _json(KeySet(list(provider.keys)).as_dict(private=False))
        if path == "token":
            form = parse_qs((await request.body()).decode())
            return provider.redeem(
                {name: value for name, (value,) in form.items()},
                request.headers.get("Authorization", ""),
            )
        return Response(status_code=404)

    return app


class _Server(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        """pytest handles signals."""


@asynccontextmanager
async def running_provider() -> AsyncGenerator[FakeProvider]:
    provider = FakeProvider()
    config = uvicorn.Config(
        _application(provider), port=0, log_config=None, lifespan="off", ws="none"
    )
    server = _Server(config)
    config.load()
    server.lifespan = config.lifespan_class(config)
    await server.startup()
    port = server.servers[0].sockets[0].getsockname()[1]
    provider.issuer = f"http://127.0.0.1:{port}"
    try:
        yield provider
    finally:
        server.force_exit = True  # do not wait for idle connections
        await server.shutdown()


def oidc_settings(provider: FakeProvider) -> dict[str, Any]:
    return {
        "oidc_issuer": provider.issuer,
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": CLIENT_SECRET,
        "oidc_redirect_uri": REDIRECT_URI,
        "login_success_url": "http://localhost:3000/home",
    }


@asynccontextmanager
async def another_browser(browser: httpx.AsyncClient) -> AsyncGenerator[httpx.AsyncClient]:
    """The same application, without the cookies."""
    transport = browser._transport  # pyright: ignore[reportPrivateUsage]
    if not isinstance(transport, httpx.ASGITransport):
        transport = None  # connections are not shared: closing one browser would close them
    async with httpx.AsyncClient(
        transport=transport, base_url=browser.base_url, timeout=30
    ) as client:
        yield client


async def start(
    browser: httpx.AsyncClient, provider: FakeProvider, claims: dict[str, Any] | None = None
) -> dict[str, str]:
    """Begin a login and approve it: return what the provider sends back."""
    response = await browser.get("/v1/auth/login")
    assert response.status_code == 302
    return provider.approve(response.headers["Location"], claims)


async def log_in(
    browser: httpx.AsyncClient, provider: FakeProvider, claims: dict[str, Any] | None = None
) -> httpx.Response:
    answer = await start(browser, provider, claims)
    return await browser.get("/v1/auth/callback", params=answer)
