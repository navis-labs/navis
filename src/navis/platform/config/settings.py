"""Application settings.

`Settings` is a plain validated value: constructing it reads only its arguments, so
tests are never affected by the developer's shell. `load_settings` is the single
place that reads the process environment.
"""

import os
import re
from enum import StrEnum
from ipaddress import ip_address
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from dotenv import load_dotenv
from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

ENV_PREFIX = "NAVIS_"
TEST_DATABASE_PREFIX = "navis_test"

_POSTGRES_DRIVERS = frozenset({"postgresql", "postgresql+psycopg"})
# The driver accepts many more. Some redirect the connection, some are rejected by Neon's
# pooler, and "autocommit" would silently turn off transactions and their time limits.
_ALLOWED_URL_OPTIONS = frozenset(
    {"sslmode", "sslrootcert", "sslcert", "sslkey", "sslcrl", "channel_binding"}
)
# libpq reads these itself, on top of the URL. They can redirect or break a connection.
LIBPQ_OVERRIDES = ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE")

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOSTNAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")

# Neon is the production database. Its pooled hostname is the direct one with a suffix on
# the first label: ep-name-123456-pooler.us-east-2.aws.neon.tech
_NEON_DOMAIN = ".neon.tech"
_NEON_HOSTNAME = re.compile(
    rf"(?P<endpoint>ep-[a-z0-9-]*?[a-z0-9])(?P<pooler>-pooler)?(?P<region>(?:\.{_LABEL})+)\.neon\.tech"
)

_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOGIN_CALLBACK_PATH = "/v1/auth/callback"
_THIRTY_DAYS = 30 * 24 * 60 * 60

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class ConfigurationError(Exception):
    """Configuration is missing or unsafe. The message never contains values."""


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class DatabaseProvider(StrEnum):
    NEON = "neon"
    POSTGRESQL = "postgresql"


class DeploymentMode(StrEnum):
    SELF_HOSTED = "self-hosted"
    CLOUD = "cloud"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_ignore_empty=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    environment: Environment
    service_name: str = Field(default="navis-api", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    log_level: LogLevel = "INFO"

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    reload: bool = False
    shutdown_timeout_seconds: int = Field(default=20, ge=1, le=300)

    docs_enabled: bool = False
    cors_allowed_origins: Annotated[tuple[str, ...], NoDecode] = ()
    cors_allow_credentials: bool = False
    max_request_body_bytes: int = Field(default=1_048_576, ge=1)

    # Login works with one OpenID Connect provider. Without an issuer it is turned off.
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    # Absent for a public client, which PKCE alone protects.
    oidc_client_secret: SecretStr | None = None
    oidc_redirect_uri: str | None = None
    login_success_url: str | None = None
    session_idle_timeout_seconds: int = Field(default=28_800, ge=60, le=_THIRTY_DAYS)
    session_absolute_timeout_seconds: int = Field(default=604_800, ge=60, le=_THIRTY_DAYS)

    # Who may create organizations: IDs of humans as in /v1/me, or everyone who can log in.
    organization_creators: Annotated[Literal["everyone"] | tuple[UUID, ...], NoDecode] = ()

    # Cloud has no local bootstrap: everyone logs in.
    deployment_mode: DeploymentMode = DeploymentMode.SELF_HOSTED

    invitation_lifetime_seconds: int = Field(default=604_800, ge=300, le=_THIRTY_DAYS)

    # Production accepts only Neon unless a self-hosted deployment says otherwise.
    database_provider: DatabaseProvider = DatabaseProvider.NEON
    # Runtime traffic. On Neon this is the pooled endpoint.
    database_url: SecretStr
    # Migrations only. On Neon this is the direct endpoint. The API never uses it, so
    # it is optional and API processes should not be given it.
    direct_database_url: SecretStr | None = None
    # `navis-admin` only. API processes should not be given it either.
    operator_database_url: SecretStr | None = None
    # Small on purpose: Neon already pools, so this only keeps a few TLS connections warm.
    database_pool_size: int = Field(default=10, ge=1, le=20)
    # Overflow connections are closed after each use. Under steady load that means opening one
    # for almost every request.
    database_max_overflow: int = Field(default=0, ge=0, le=20)
    # Every process has its own pool. These two let startup check that all pools together fit.
    process_count: int = Field(default=1, ge=1)
    database_connection_budget: int | None = Field(default=None, ge=1)
    database_pool_timeout_seconds: float = Field(default=10, gt=0, le=60)
    # Below the five idle minutes after which Neon suspends a compute by default.
    database_pool_recycle_seconds: int = Field(default=240, ge=30)
    # Long enough for a suspended Neon compute to start.
    database_connect_timeout_seconds: int = Field(default=10, ge=2, le=60)
    database_statement_timeout_ms: int = Field(default=30_000, ge=100)
    database_health_timeout_seconds: float = Field(default=2, gt=0, le=30)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)

    @property
    def sqlalchemy_url(self) -> URL:
        """The runtime database URL, pinned to the psycopg 3 driver."""
        return _with_driver(self.database_url)

    @property
    def migration_url(self) -> URL:
        """The direct database URL. Never falls back to the runtime URL."""
        if self.direct_database_url is None:
            raise ConfigurationError(
                "NAVIS_DIRECT_DATABASE_URL is required to run migrations. "
                "Connect straight to PostgreSQL, not through a pooler. On Neon, that is the "
                "endpoint without -pooler in its hostname."
            )
        return _with_driver(self.direct_database_url)

    def for_operator(self) -> Settings:
        """The same settings with the operator's login, which requests never use."""
        if self.deployment_mode is DeploymentMode.CLOUD:
            raise ConfigurationError(
                "This is not available when NAVIS_DEPLOYMENT_MODE is cloud. Log in instead."
            )
        if self.operator_database_url is None:
            raise ConfigurationError("NAVIS_OPERATOR_DATABASE_URL is required for this command.")
        return self.model_copy(update={"database_url": self.operator_database_url})

    @property
    def database_connections_per_process(self) -> int:
        """The most connections one process opens, including the one for readiness checks."""
        return self.database_pool_size + self.database_max_overflow + 1

    @property
    def trusted_browser_origins(self) -> frozenset[str]:
        """Whose pages may change something with the user's session cookie."""
        origins = self.cors_allowed_origins if self.cors_allow_credentials else ()
        if self.oidc_redirect_uri is None:
            return frozenset(origins)
        own = urlsplit(self.oidc_redirect_uri)
        return frozenset({*origins, _canonical_origin(f"{own.scheme}://{own.netloc}")})

    @field_validator("cors_allowed_origins", "organization_creators", mode="before")
    @classmethod
    def _split_list(cls, value: object) -> object:
        if isinstance(value, str) and value != "everyone":
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value

    @field_validator("cors_allowed_origins")
    @classmethod
    def _validate_origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_canonical_origin(origin) for origin in origins))

    @field_validator("oidc_issuer", "oidc_redirect_uri", "login_success_url")
    @classmethod
    def _validate_login_url(cls, value: str | None) -> str | None:
        if value is not None and not is_secure_url(value):
            raise ValueError("must be an https URL, or http on this machine, without credentials")
        return value

    @field_validator("oidc_issuer", "oidc_redirect_uri")
    @classmethod
    def _refuse_query(cls, value: str | None) -> str | None:
        if value is not None and "?" in value:
            raise ValueError("must not have a query")
        return value

    @field_validator("database_url", "direct_database_url", "operator_database_url")
    @classmethod
    def _validate_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        try:
            url = make_url(value.get_secret_value())
        except ArgumentError, ValueError:
            # `from None`: the original message may quote the URL and its password.
            raise ValueError("must be a valid PostgreSQL URL") from None
        if url.drivername not in _POSTGRES_DRIVERS:
            raise ValueError("must start with postgresql://")
        # libpq reads a comma as a list of hosts to try, and PGHOST when there is no host.
        if not _is_host(url.host or ""):
            raise ValueError("must name exactly one valid host")
        if not url.database:
            raise ValueError("must name a database")
        if forbidden := sorted(url.query.keys() - _ALLOWED_URL_OPTIONS):
            raise ValueError(f"must not set these options: {', '.join(forbidden)}")
        if repeated := sorted(k for k, v in url.query.items() if not isinstance(v, str)):
            raise ValueError(f"must not repeat these options: {', '.join(repeated)}")
        return value

    @model_validator(mode="after")
    def _validate_environment_rules(self) -> Self:
        problems = [
            *self._deployment_problems(),
            *self._test_database_problems(),
            *self._authentication_problems(),
            *self._neon_problems(),
            *self._budget_problems(),
            *self._login_problems(),
        ]
        if self.environment is Environment.PRODUCTION:
            problems += self._production_problems()
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def _deployment_problems(self) -> list[str]:
        if self.deployment_mode is DeploymentMode.CLOUD and self.operator_database_url is not None:
            return ["NAVIS_OPERATOR_DATABASE_URL must not be set in cloud mode"]
        return []

    def _test_database_problems(self) -> list[str]:
        for url in self._database_urls().values():
            is_test_database = (url.database or "").startswith(TEST_DATABASE_PREFIX)
            if self.environment is Environment.TEST and not is_test_database:
                return [f"test mode requires a database named {TEST_DATABASE_PREFIX}*"]
            if self.environment is not Environment.TEST and is_test_database:
                return [f"a {TEST_DATABASE_PREFIX}* database may only be used in test mode"]
        return []

    def _authentication_problems(self) -> list[str]:
        return [
            f"{name} must authenticate the server: use sslmode=verify-full, "
            "or sslmode=require with channel_binding=require"
            for name, url in self._database_urls().items()
            if not _is_loopback(url.host) and not _authenticates_server(url)
        ]

    def _budget_problems(self) -> list[str]:
        needed = self.process_count * self.database_connections_per_process
        if self.database_connection_budget is None or needed <= self.database_connection_budget:
            return []
        return [
            "all processes together may open more than NAVIS_DATABASE_CONNECTION_BUDGET: "
            "NAVIS_PROCESS_COUNT x (NAVIS_DATABASE_POOL_SIZE + NAVIS_DATABASE_MAX_OVERFLOW + 1)"
        ]

    def _login_problems(self) -> list[str]:
        problems: list[str] = []
        required = {
            "NAVIS_OIDC_ISSUER": self.oidc_issuer,
            "NAVIS_OIDC_CLIENT_ID": self.oidc_client_id,
            "NAVIS_OIDC_REDIRECT_URI": self.oidc_redirect_uri,
            "NAVIS_LOGIN_SUCCESS_URL": self.login_success_url,
        }
        missing = [name for name, value in required.items() if value is None]
        if missing and (len(missing) < len(required) or self.oidc_client_secret is not None):
            problems.append(f"login also requires {', '.join(missing)}")
        redirect_uri = self.oidc_redirect_uri
        if redirect_uri is not None and not redirect_uri.endswith(_LOGIN_CALLBACK_PATH):
            problems.append(f"NAVIS_OIDC_REDIRECT_URI must end with {_LOGIN_CALLBACK_PATH}")
        if self.session_idle_timeout_seconds > self.session_absolute_timeout_seconds:
            problems.append(
                "NAVIS_SESSION_IDLE_TIMEOUT_SECONDS must not exceed "
                "NAVIS_SESSION_ABSOLUTE_TIMEOUT_SECONDS"
            )
        return problems

    def _neon_problems(self) -> list[str]:
        """Check Neon URLs in every environment, so mistakes surface before production."""
        runtime = self.sqlalchemy_url
        problems = [
            f"{name} must use a hostname in Neon's format, such as "
            "ep-name-123456-pooler.us-east-2.aws.neon.tech"
            for name, url in self._database_urls().items()
            if _is_neon(url) and not _neon_hostname(url)
        ]
        if problems:
            return problems
        if _is_neon(runtime) and not _is_neon_pooled(runtime):
            problems.append("NAVIS_DATABASE_URL must use Neon's pooled endpoint (-pooler)")
        if self.operator_database_url is not None:
            operator = _with_driver(self.operator_database_url)
            if _is_neon(operator) and _location(operator) != _location(runtime):
                problems.append(
                    "NAVIS_DATABASE_URL and NAVIS_OPERATOR_DATABASE_URL must be the same "
                    "Neon endpoint and database"
                )
        if self.direct_database_url is not None:
            direct = self.migration_url
            if _is_neon_pooled(direct):
                problems.append("NAVIS_DIRECT_DATABASE_URL must use Neon's direct endpoint")
            elif _is_neon(direct) and _location(direct) != _location(runtime):
                problems.append(
                    "NAVIS_DATABASE_URL and NAVIS_DIRECT_DATABASE_URL must be the same "
                    "Neon endpoint and database"
                )
        return problems

    def _database_urls(self) -> dict[str, URL]:
        urls = {"NAVIS_DATABASE_URL": self.sqlalchemy_url}
        if self.direct_database_url is not None:
            urls["NAVIS_DIRECT_DATABASE_URL"] = self.migration_url
        if self.operator_database_url is not None:
            urls["NAVIS_OPERATOR_DATABASE_URL"] = _with_driver(self.operator_database_url)
        return urls

    def _production_problems(self) -> list[str]:
        problems = [
            f"production requires {name} to be a Neon PostgreSQL endpoint, "
            "or NAVIS_DATABASE_PROVIDER=postgresql when self-hosting"
            for name, url in self._database_urls().items()
            if self.database_provider is DatabaseProvider.NEON and not _is_neon(url)
        ]
        is_self_hosted = self.database_provider is DatabaseProvider.POSTGRESQL
        if is_self_hosted and self.database_connection_budget is None:
            problems.append("self-hosted production requires NAVIS_DATABASE_CONNECTION_BUDGET")
        if self.docs_enabled:
            problems.append("production requires NAVIS_DOCS_ENABLED=false")
        if self.reload:
            problems.append("production requires NAVIS_RELOAD=false")
        if any(not origin.startswith("https://") for origin in self.cors_allowed_origins):
            problems.append("production requires https origins in NAVIS_CORS_ALLOWED_ORIGINS")
        login_urls = (self.oidc_issuer, self.oidc_redirect_uri, self.login_success_url)
        if any(url is not None and not url.startswith("https://") for url in login_urls):
            problems.append("production requires https URLs for login")
        return problems


def _with_driver(value: SecretStr) -> URL:
    url = make_url(value.get_secret_value())
    # An explicit port stops libpq from reading PGPORT.
    return url.set(drivername="postgresql+psycopg", port=url.port or 5432)


def _is_host(value: str) -> bool:
    try:
        ip_address(value)
    except ValueError:
        return len(value) <= 253 and _HOSTNAME.fullmatch(value.lower()) is not None
    return True


def _is_loopback(host: str | None) -> bool:
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return (host or "").lower() == "localhost"


def _is_neon(url: URL) -> bool:
    return (url.host or "").lower().endswith(_NEON_DOMAIN)


def _neon_hostname(url: URL) -> re.Match[str] | None:
    return _NEON_HOSTNAME.fullmatch((url.host or "").lower())


def _is_neon_pooled(url: URL) -> bool:
    hostname = _neon_hostname(url)
    return hostname is not None and hostname["pooler"] is not None


def _location(url: URL) -> tuple[str | None, str | None, str | None]:
    """Identify a Neon database regardless of which endpoint type the URL uses."""
    hostname = _neon_hostname(url)
    if hostname is None:
        return None, None, url.database
    return hostname["endpoint"], hostname["region"], url.database


def _authenticates_server(url: URL) -> bool:
    """Encryption alone does not prove who the server is.

    `verify-full` checks its certificate. Channel binding makes it prove that it knows
    the password's verifier, over this exact TLS connection.
    """
    mode = url.query.get("sslmode")
    return mode == "verify-full" or (
        mode == "require" and url.query.get("channel_binding") == "require"
    )


class _EnvironmentSettings(Settings):
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (env_settings,)


def load_settings() -> Settings:
    """Build settings from `NAVIS_*` environment variables, or explain what is wrong.

    For local development, `.env` in the working directory supplies them when
    NAVIS_ENVIRONMENT is not set. Hosted processes set it, so they never read the file.
    """
    if not os.environ.get(f"{ENV_PREFIX}ENVIRONMENT"):
        load_dotenv(".env", interpolate=False)  # a password may contain "$"
    known = {f"{ENV_PREFIX}{name.upper()}" for name in Settings.model_fields}
    present = {name.upper() for name in os.environ if name.upper().startswith(ENV_PREFIX)}
    problems = [f"{name}: unknown variable" for name in sorted(present - known)]
    problems += [
        f"{name}: must not be set, because it changes where or how the database is reached"
        for name in LIBPQ_OVERRIDES
        if os.environ.get(name)
    ]
    try:
        # Required fields come from the environment, which type checkers cannot see.
        settings = _EnvironmentSettings()  # pyright: ignore[reportCallIssue]
    except ValidationError as error:
        problems += [
            _describe(item["loc"], item["msg"]) for item in error.errors(include_input=False)
        ]
    else:
        if not problems:
            return settings
    raise ConfigurationError("Invalid configuration:\n" + "\n".join(f"  - {p}" for p in problems))


def _describe(location: tuple[int | str, ...], message: str) -> str:
    message = message.removeprefix("Value error, ")
    return f"{ENV_PREFIX}{str(location[0]).upper()}: {message}" if location else message


def is_secure_url(value: str) -> bool:
    """Whether a request to this URL is encrypted or stays on this machine."""
    # Browsers and urlsplit disagree about what these characters mean.
    if not value.isascii() or not value.isprintable() or any(c in value for c in " \\#"):
        return False
    try:
        parts = urlsplit(value)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return False
    is_allowed = parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(host))
    return is_allowed and _is_host(host) and port != 0 and "@" not in parts.netloc


def _canonical_origin(origin: str) -> str:
    """Write an origin exactly as browsers send it: lowercase, without the default port."""
    try:
        parts = urlsplit(origin.lower())
        host, port = parts.hostname or "", parts.port
    except ValueError:  # the message would repeat the value
        host, port, parts = "", None, urlsplit("")
    default_port = _DEFAULT_PORTS.get(parts.scheme)
    if default_port is not None and port != 0 and _is_host(host):
        base = f"{parts.scheme}://" + (f"[{host}]" if ":" in host else host)
        canonical = base if port in {None, default_port} else f"{base}:{port}"
        # Anything else in the original, such as a path or a user, makes it differ.
        if origin.lower() in {canonical, f"{base}:{default_port}"}:
            return canonical
    raise ValueError(
        "every origin must look like https://app.example.com, "
        "with no wildcard, path or trailing slash"
    )
