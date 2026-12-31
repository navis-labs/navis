"""From the login link to a session. No transaction is open while the provider is contacted."""

from dataclasses import dataclass
from datetime import timedelta
from secrets import token_urlsafe

from sqlalchemy import delete, func, insert
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.errors import InvalidLoginError
from navis.iam.models import LoginAttempt
from navis.iam.oidc import OidcProvider
from navis.iam.sessions import SessionLifetime, open_session, purge_expired
from navis.iam.transactions import credential_transaction, digest

LOGIN_LIFETIME = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class StartedLogin:
    authorization_url: str
    # For a cookie. It proves that the same browser finishes the login, and is the PKCE verifier,
    # which therefore is never stored here.
    browser_secret: str


async def start_login(session: AsyncSession, provider: OidcProvider) -> StartedLogin:
    state, nonce, browser_secret = token_urlsafe(32), token_urlsafe(32), token_urlsafe(32)
    url = await provider.authorization_url(state=state, nonce=nonce, code_verifier=browser_secret)
    async with credential_transaction(session, state):
        await purge_expired(session, LoginAttempt)
        await session.execute(
            insert(LoginAttempt).values(
                digest=digest(state),
                browser_digest=digest(browser_secret),
                nonce=nonce,
                expires_at=func.now() + LOGIN_LIFETIME,
            )
        )
    return StartedLogin(url, browser_secret)


async def finish_login(
    session: AsyncSession,
    provider: OidcProvider,
    lifetime: SessionLifetime,
    *,
    state: str,
    browser_secret: str,
    code: str | None,
) -> str:
    """Return the token of a new session. An attempt works once, whatever its outcome."""
    claim = (
        delete(LoginAttempt)
        .where(
            LoginAttempt.digest == digest(state),
            LoginAttempt.browser_digest == digest(browser_secret),
            LoginAttempt.expires_at > func.now(),
        )
        .returning(LoginAttempt.nonce)
        .execution_options(synchronize_session=False)
    )
    async with credential_transaction(session, state):
        nonce = await session.scalar(claim)
    if nonce is None or code is None:
        raise InvalidLoginError
    claims = await provider.redeem(code, code_verifier=browser_secret, nonce=nonce)
    return await open_session(session, claims, lifetime)
