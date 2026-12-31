"""Login endpoints, session cookies, and the dependency that authenticates a request."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response, Security
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field

from navis.iam.access import (
    Access,
    AccessContext,
    AgentAccess,
    Permission,
    PrincipalId,
    Role,
)
from navis.iam.agents import get_agent_name
from navis.iam.authentication import authenticate_token
from navis.iam.discovery import get_profile
from navis.iam.errors import (
    AmbiguousAuthenticationError,
    AuthenticationRequiredError,
    InvalidLoginError,
    LoginNotConfiguredError,
    UntrustedOriginError,
)
from navis.iam.human_credentials import authenticate_credential
from navis.iam.login import LOGIN_LIFETIME, finish_login, start_login
from navis.iam.oidc import OidcProvider
from navis.iam.sessions import ActiveSession, SessionLifetime, authenticate, close_session
from navis.iam.tokens import read_token
from navis.platform.config import Settings
from navis.platform.database import SessionDep

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# The callback URL contains the code, which must not travel on in a Referer header.
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

# Describes the header in the OpenAPI document. `read_bearer` reads it.
BEARER = HTTPBearer(
    scheme_name="Credential", description="The credential of an agent or a human", auto_error=False
)

router = APIRouter(prefix="/v1", tags=["identity"])


@dataclass(frozen=True, slots=True)
class Login:
    provider: OidcProvider
    success_url: str


@dataclass(frozen=True, slots=True)
class Authentication:
    login: Login | None
    lifetime: SessionLifetime
    trusted_origins: frozenset[str]
    uses_https: bool

    def read_cookie(self, request: Request, name: Literal["login", "session"]) -> str | None:
        return request.cookies.get(self._cookie_name(name))

    def set_cookie(
        self, response: Response, name: Literal["login", "session"], value: str, age: timedelta
    ) -> None:
        response.set_cookie(
            self._cookie_name(name),
            value,
            max_age=int(age.total_seconds()),
            path="/",
            secure=self.uses_https,
            httponly=True,
            # Not strict: the callback arrives from the provider's site.
            samesite="lax",
        )

    def delete_cookie(self, response: Response, name: Literal["login", "session"]) -> None:
        self.set_cookie(response, name, "", timedelta(0))

    def refuse_untrusted_origin(self, request: Request) -> None:
        """Browsers name the page that sends a request, and pages cannot change that."""
        if request.method in _SAFE_METHODS:
            return
        if request.headers.get("Origin") not in self.trusted_origins:
            raise UntrustedOriginError

    def _cookie_name(self, name: str) -> str:
        # Browsers accept this prefix only from the exact host over HTTPS, so that no other
        # subdomain can plant a cookie.
        return f"__Host-navis_{name}" if self.uses_https else f"navis_{name}"


def install_authentication(app: FastAPI, settings: Settings) -> None:
    login = None
    issuer, client_id = settings.oidc_issuer, settings.oidc_client_id
    redirect_uri, success_url = settings.oidc_redirect_uri, settings.login_success_url
    if issuer and client_id and redirect_uri and success_url:
        provider = OidcProvider(
            issuer=issuer,
            client_id=client_id,
            client_secret=settings.oidc_client_secret,
            redirect_uri=redirect_uri,
        )
        login = Login(provider, success_url)
    app.state.authentication = Authentication(
        login=login,
        lifetime=SessionLifetime(
            idle=timedelta(seconds=settings.session_idle_timeout_seconds),
            absolute=timedelta(seconds=settings.session_absolute_timeout_seconds),
        ),
        trusted_origins=settings.trusted_browser_origins,
        uses_https=redirect_uri is None or redirect_uri.startswith("https://"),
    )
    app.include_router(router)


def _get_authentication(request: Request) -> Authentication:
    return cast("Authentication", request.app.state.authentication)


AuthenticationDep = Annotated[Authentication, Depends(_get_authentication)]


def _get_login(authentication: AuthenticationDep) -> Login:
    if authentication.login is None:
        raise LoginNotConfiguredError
    return authentication.login


LoginDep = Annotated[Login, Depends(_get_login)]


def read_bearer(request: Request, authentication: Authentication) -> str | None:
    """The credential in the Authorization header. Refuses a request with two identities."""
    values = [value.partition(" ") for value in request.headers.getlist("Authorization")]
    tokens = [token.strip() for scheme, _, token in values if scheme.lower() == "bearer"]
    if not tokens:
        return None
    if len(tokens) > 1 or authentication.read_cookie(request, "session") is not None:
        raise AmbiguousAuthenticationError
    return tokens[0]


def read_session(request: Request, authentication: Authentication) -> str:
    """The token of the login session. Refuses changes that another site triggers."""
    if read_bearer(request, authentication) is not None:
        raise AuthenticationRequiredError
    authentication.refuse_untrusted_origin(request)
    token = authentication.read_cookie(request, "session")
    if token is None:
        raise AuthenticationRequiredError
    return token


async def authenticate_human(
    request: Request, authentication: AuthenticationDep, session: SessionDep
) -> ActiveSession:
    token = read_session(request, authentication)
    return await authenticate(session, token, authentication.lifetime)


CurrentSession = Annotated[ActiveSession, Depends(authenticate_human)]


async def _get_human(current: CurrentSession) -> PrincipalId:
    return current.principal_id


# The human who sent the request. An endpoint with this parameter requires a session, and refuses
# changes that another site triggers.
CurrentHuman = Annotated[PrincipalId, Depends(_get_human)]


@dataclass(frozen=True, slots=True)
class Identity:
    principal_id: PrincipalId
    access: AccessContext | None  # what their credential allows. None for a login session


async def _identify(
    request: Request,
    authentication: AuthenticationDep,
    session: SessionDep,
    _documented: Annotated[object, Security(BEARER)],
) -> Identity:
    token = read_bearer(request, authentication)
    match None if token is None else read_token(token):
        case ("human", _) if token is not None:
            access = await authenticate_credential(session, token)
            return Identity(access.principal_id, access)
        case _:
            human = await authenticate_human(request, authentication, session)
            return Identity(human.principal_id, None)


# The human who sent the request, with a login session or a credential of their own.
CurrentIdentity = Annotated[Identity, Depends(_identify)]


class CredentialSummary(BaseModel):
    id: UUID
    organization_id: UUID = Field(description="The only organization that it opens")
    permissions: list[Permission] = Field(description="What it allows now")
    expires_at: datetime


class Me(BaseModel):
    id: UUID
    display_name: str
    credential: CredentialSummary | None = Field(description="Null for a login session")


class OrganizationAccess(BaseModel):
    organization_id: UUID = Field(description="The only organization that the credential opens")
    role: Role | None = Field(description="Null for agents, which have none")
    permissions: list[Permission] = Field(description="What the credential allows now")
    credential_id: UUID
    expires_at: datetime


class Principal(BaseModel):
    id: UUID
    type: Literal["human", "agent"]
    display_name: str
    access: OrganizationAccess | None = Field(
        description="Null for a login session, which can enter every organization of its human"
    )


@router.get("/auth/login", status_code=HTTPStatus.FOUND, response_class=RedirectResponse)
async def log_in(
    login: LoginDep, authentication: AuthenticationDep, session: SessionDep
) -> RedirectResponse:
    """Send the browser to the login provider."""
    started = await start_login(session, login.provider)
    response = RedirectResponse(started.authorization_url, HTTPStatus.FOUND, _PRIVATE)
    authentication.set_cookie(response, "login", started.browser_secret, LOGIN_LIFETIME)
    return response


@router.get("/auth/callback", status_code=HTTPStatus.FOUND, response_class=RedirectResponse)
async def complete_login(
    request: Request,
    login: LoginDep,
    authentication: AuthenticationDep,
    session: SessionDep,
    state: Annotated[str, Query(max_length=128)],
    code: Annotated[str | None, Query(max_length=4096)] = None,
) -> RedirectResponse:
    """Receive the browser back from the login provider and start a session."""
    browser_secret = authentication.read_cookie(request, "login")
    if browser_secret is None:
        raise InvalidLoginError
    token = await finish_login(
        session,
        login.provider,
        authentication.lifetime,
        state=state,
        browser_secret=browser_secret,
        code=code,
    )
    if (previous := authentication.read_cookie(request, "session")) is not None:
        await close_session(session, previous)
    response = RedirectResponse(login.success_url, HTTPStatus.FOUND, _PRIVATE)
    authentication.delete_cookie(response, "login")
    authentication.set_cookie(response, "session", token, authentication.lifetime.absolute)
    return response


@router.post("/auth/logout", status_code=HTTPStatus.NO_CONTENT)
async def log_out(
    request: Request, authentication: AuthenticationDep, session: SessionDep
) -> Response:
    """End the session. Succeeds without one too, so that it can be repeated."""
    authentication.refuse_untrusted_origin(request)
    if (token := authentication.read_cookie(request, "session")) is not None:
        await close_session(session, token)
    response = Response(status_code=HTTPStatus.NO_CONTENT, headers=_PRIVATE)
    authentication.delete_cookie(response, "session")
    return response


@router.get("/me")
async def me(identity: CurrentIdentity, session: SessionDep, response: Response) -> Me:
    """The human who sent the request."""
    response.headers.update(_PRIVATE)
    profile = await get_profile(session, identity.principal_id)
    return Me(
        id=profile.id, display_name=profile.display_name, credential=_summarize(identity.access)
    )


@router.get("/identity")
async def identity(
    request: Request,
    authentication: AuthenticationDep,
    session: SessionDep,
    response: Response,
    _documented: Annotated[object, Security(BEARER)],
) -> Principal:
    """The human or agent who sent the request, however they authenticated."""
    response.headers.update(_PRIVATE)
    if (token := read_bearer(request, authentication)) is None:
        principal_id = (await authenticate_human(request, authentication, session)).principal_id
        access = None
    else:
        access = await authenticate_token(session, token)
        principal_id = access.principal_id
    match access:
        case AgentAccess():
            name = await get_agent_name(session, access)
        case _:
            name = (await get_profile(session, principal_id)).display_name
    return Principal(
        id=principal_id,
        type="human" if access is None else access.kind,
        display_name=name,
        access=_describe(access),
    )


def _describe(access: Access | None) -> OrganizationAccess | None:
    if access is None or access.credential is None:
        return None
    return OrganizationAccess(
        organization_id=access.organization_id,
        role=access.role if isinstance(access, AccessContext) else None,
        permissions=sorted(access.permissions),
        credential_id=access.credential.id,
        expires_at=access.credential.expires_at,
    )


def _summarize(access: AccessContext | None) -> CredentialSummary | None:
    if access is None or access.credential is None:
        return None
    return CredentialSummary(
        id=access.credential.id,
        organization_id=access.organization_id,
        permissions=sorted(access.permissions),
        expires_at=access.credential.expires_at,
    )
