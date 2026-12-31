"""The configured OpenID Connect provider: authorization code flow with PKCE."""

import asyncio
import time
from dataclasses import dataclass
from typing import Any, cast

import httpx2
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oidc.core import CodeIDToken
from joserfc import jwt
from joserfc.errors import InvalidKeyIdError, JoseError
from joserfc.jwk import KeySet
from pydantic import BaseModel, SecretStr

from navis.iam.emails import normalize_email
from navis.iam.errors import IdentityProviderUnavailableError, InvalidLoginError
from navis.platform.config import is_secure_url
from navis.platform.logging import get_logger

logger = get_logger(__name__)

# Asymmetric only: with HS256, whoever knows the client secret could sign identities.
_ALGORITHMS = ("RS256", "PS256", "ES256")
_CLOCK_SKEW_SECONDS = 30
_TIMEOUT_SECONDS = 10
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_CONFIGURATION_AGE_SECONDS = 3600
# Limits requests to a provider that is down, and those for a key that it does not have.
_REFRESH_INTERVAL_SECONDS = 5
_MAX_SUBJECT_LENGTH = 255
_MAX_NAME_LENGTH = 200


@dataclass(frozen=True, slots=True)
class HumanClaims:
    """Who logged in, according to a verified ID token."""

    issuer: str
    subject: str
    display_name: str
    verified_email: str | None = None


class _Metadata(BaseModel):
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    token_endpoint_auth_methods_supported: tuple[str, ...] = ("client_secret_basic",)


@dataclass(frozen=True, slots=True)
class _Configuration:
    metadata: _Metadata
    keys: KeySet
    loaded_at: float


class _BoundedClient(AsyncOAuth2Client):
    """Reads at most a fixed amount from any response, counted after decompression."""

    async def send(
        self,
        request: httpx2.Request,
        *,
        stream: bool = False,  # noqa: ARG002, the limit needs a stream either way
        auth: Any = httpx2.USE_CLIENT_DEFAULT,
        follow_redirects: Any = httpx2.USE_CLIENT_DEFAULT,
    ) -> httpx2.Response:
        response = await super().send(
            request, stream=True, auth=auth, follow_redirects=follow_redirects
        )
        body = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise httpx2.ReadError("response is too large", request=request)
        finally:
            await response.aclose()
        return httpx2.Response(response.status_code, content=bytes(body), request=request)


class OidcProvider:
    """Shared by all requests of a process. Contacts the provider only when a login needs it."""

    def __init__(
        self, *, issuer: str, client_id: str, client_secret: SecretStr | None, redirect_uri: str
    ) -> None:
        self._issuer = issuer
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._configuration: _Configuration | None = None
        self._next_refresh = 0.0
        self._lock = asyncio.Lock()

    async def authorization_url(self, *, state: str, nonce: str, code_verifier: str) -> str:
        """Where to send the browser."""
        metadata = (await self._configured()).metadata
        async with self._client(metadata) as client:
            url, _ = client.create_authorization_url(
                metadata.authorization_endpoint,
                state=state,
                nonce=nonce,
                code_verifier=code_verifier,
            )
        return url

    async def redeem(self, code: str, *, code_verifier: str, nonce: str) -> HumanClaims:
        """Exchange the code for an ID token and verify it. The tokens are then forgotten."""
        configuration = await self._configured()
        try:
            async with (
                asyncio.timeout(_TIMEOUT_SECONDS),
                self._client(configuration.metadata) as client,
            ):
                tokens = await client.fetch_token(
                    configuration.metadata.token_endpoint,
                    grant_type="authorization_code",
                    code=code,
                    code_verifier=code_verifier,
                )
        except AuthlibBaseError as error:
            if error.error == "invalid_grant":  # the code or the verifier is wrong
                raise _rejected(error) from error
            raise IdentityProviderUnavailableError from error
        except (httpx2.HTTPError, TimeoutError, ValueError) as error:
            raise IdentityProviderUnavailableError from error
        return await self._verify(cast("dict[str, object]", tokens), nonce, configuration)

    async def _verify(
        self, tokens: dict[str, object], nonce: str, configuration: _Configuration
    ) -> HumanClaims:
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str):
            raise IdentityProviderUnavailableError
        try:
            try:
                token = jwt.decode(id_token, configuration.keys, algorithms=list(_ALGORITHMS))
            except InvalidKeyIdError:  # the provider may have changed its keys
                configuration = await self._configured(newer_than=configuration.loaded_at)
                token = jwt.decode(id_token, configuration.keys, algorithms=list(_ALGORITHMS))
            claims = CodeIDToken(
                token.claims,
                token.header,
                options={"iss": {"essential": True, "value": self._issuer}},
                params={
                    "client_id": self._client_id,
                    "nonce": nonce,
                    "access_token": tokens.get("access_token"),
                },
            )
            claims.validate(leeway=_CLOCK_SKEW_SECONDS)
            return HumanClaims(
                self._issuer, _subject(claims), _display_name(claims), _verified_email(claims)
            )
        except (JoseError, AuthlibBaseError, ValueError) as error:
            raise _rejected(error) from error

    async def _configured(self, *, newer_than: float = 0) -> _Configuration:
        async with self._lock:
            now, current = time.monotonic(), self._configuration
            if (
                current is not None
                and current.loaded_at > newer_than
                and now - current.loaded_at < _MAX_CONFIGURATION_AGE_SECONDS
            ):
                return current
            if now < self._next_refresh:
                raise IdentityProviderUnavailableError
            self._next_refresh = now + _REFRESH_INTERVAL_SECONDS
            self._configuration = await self._load(now)
            return self._configuration

    async def _load(self, now: float) -> _Configuration:
        location = self._issuer.rstrip("/") + "/.well-known/openid-configuration"
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS), self._client() as client:
                metadata = _Metadata.model_validate(await _get_json(client, location))
                self._check(metadata)
                keys = KeySet.import_key_set(await _get_json(client, metadata.jwks_uri))
        except (
            httpx2.HTTPError,
            TimeoutError,
            JoseError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            raise IdentityProviderUnavailableError from error
        return _Configuration(metadata, keys, now)

    def _check(self, metadata: _Metadata) -> None:
        if metadata.issuer != self._issuer:
            raise ValueError("the provider names another issuer")
        scheme = self._issuer.partition(":")[0]
        for url in (metadata.authorization_endpoint, metadata.token_endpoint, metadata.jwks_uri):
            if not is_secure_url(url) or not url.startswith(f"{scheme}://"):
                raise ValueError("the provider names an unsafe endpoint")

    def _client(self, metadata: _Metadata | None = None) -> _BoundedClient:
        """A new client each time, because Authlib keeps the received tokens in it."""
        methods = () if metadata is None else metadata.token_endpoint_auth_methods_supported
        if self._client_secret is None:
            method, secret = "none", None
        else:
            uses_post = "client_secret_post" in methods and "client_secret_basic" not in methods
            method = "client_secret_post" if uses_post else "client_secret_basic"
            secret = self._client_secret.get_secret_value()
        return _BoundedClient(
            client_id=self._client_id,
            client_secret=secret,
            token_endpoint_auth_method=method,
            scope="openid profile email",
            redirect_uri=self._redirect_uri,
            code_challenge_method="S256",
            follow_redirects=False,
            timeout=_TIMEOUT_SECONDS,
        )


async def _get_json(client: AsyncOAuth2Client, url: str) -> Any:
    response = await client.get(url, auth=None)
    return response.raise_for_status().json()


def _rejected(error: Exception) -> InvalidLoginError:
    # Exceptions are logged without their messages, which can quote a token.
    logger.warning("login_rejected", exc_info=error)
    return InvalidLoginError()


def _subject(claims: CodeIDToken) -> str:
    subject = claims["sub"]
    if (
        not isinstance(subject, str)
        or not 0 < len(subject) <= _MAX_SUBJECT_LENGTH
        or not subject.isascii()
        or not subject.isprintable()
    ):
        raise ValueError("the subject does not follow the specification")
    return subject


def _verified_email(claims: CodeIDToken) -> str | None:
    email = claims.get("email")
    # Exactly true: a missing or unusual value is no evidence.
    if claims.get("email_verified") is not True or not isinstance(email, str):
        return None
    return normalize_email(email)


def _display_name(claims: CodeIDToken) -> str:
    for claim in ("name", "preferred_username"):
        value = claims.get(claim)
        if isinstance(value, str):
            printable = "".join(c if c.isprintable() else " " for c in value)
            if name := " ".join(printable.split())[:_MAX_NAME_LENGTH].strip():
                return name
    return "Unnamed"
