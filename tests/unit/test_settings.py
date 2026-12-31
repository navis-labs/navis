import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl
from uuid import UUID

import pytest
from pydantic import ValidationError

from navis.platform.config import ConfigurationError, Environment, Settings, load_settings
from tests.support.app import make_settings

# Invented endpoints in Neon's documented format. Nothing in this file connects.
POOLED = "postgresql://navis:pw@ep-example-123456-pooler.us-east-2.aws.neon.tech/navis"
DIRECT = "postgresql://navis:pw@ep-example-123456.us-east-2.aws.neon.tech/navis"
NEON_TLS = "?sslmode=require&channel_binding=require"  # as copied from the Neon console
VERIFY = "?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt"

PRODUCTION: dict[str, Any] = {
    "environment": "production",
    "database_url": POOLED + NEON_TLS,
    "direct_database_url": DIRECT + NEON_TLS,
}


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """Neither the developer's shell nor their `.env`, and no changes that outlive the test."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.chdir(tmp_path)
    for name in [name for name in os.environ if name.upper().startswith("NAVIS_")]:
        monkeypatch.delenv(name)
    return monkeypatch


def test_explicit_settings_ignore_the_process_environment(environment: pytest.MonkeyPatch) -> None:
    environment.setenv("NAVIS_SERVICE_NAME", "from-the-shell")
    assert make_settings().service_name == "navis-api"


def test_load_settings_reads_the_environment(environment: pytest.MonkeyPatch) -> None:
    environment.setenv("NAVIS_ENVIRONMENT", "development")
    environment.setenv("NAVIS_DATABASE_URL", "postgresql://u:p@localhost/navis_dev")
    environment.setenv("NAVIS_CORS_ALLOWED_ORIGINS", "http://localhost:3000, https://a.example")
    environment.setenv("NAVIS_PORT", "")  # empty means "use the default"
    settings = load_settings()
    assert settings.environment is Environment.DEVELOPMENT
    assert settings.cors_allowed_origins == ("http://localhost:3000", "https://a.example")
    assert settings.port == 8000
    assert settings.sqlalchemy_url.drivername == "postgresql+psycopg"


LOCAL_FILE = """
NAVIS_ENVIRONMENT=development
NAVIS_SERVICE_NAME=from-the-file
NAVIS_PORT=9000
NAVIS_DATABASE_URL='postgresql://u:a$HOME@localhost/navis_dev?sslmode=require&channel_binding=require'
NEON_API_KEY=not-a-setting
"""


def test_a_local_file_supplies_settings_and_real_variables_win(
    environment: pytest.MonkeyPatch,
) -> None:
    Path(".env").write_text(LOCAL_FILE)
    environment.setenv("NAVIS_PORT", "9001")
    settings = load_settings()
    assert (settings.service_name, settings.port) == ("from-the-file", 9001)
    assert settings.sqlalchemy_url.password == "a$HOME"


def test_a_process_that_states_its_environment_never_reads_the_local_file(
    environment: pytest.MonkeyPatch,
) -> None:
    Path(".env").write_text(LOCAL_FILE)
    environment.setenv("NAVIS_ENVIRONMENT", "production")
    with pytest.raises(ConfigurationError, match="NAVIS_DATABASE_URL: Field required"):
        load_settings()


def test_load_settings_reports_every_problem_without_revealing_values(
    environment: pytest.MonkeyPatch,
) -> None:
    environment.setenv("NAVIS_DATABASE_URL", "mysql://user:hunter2@host/db")
    environment.setenv("NAVIS_DATABSE_POOL_SIZE", "9")
    with pytest.raises(ConfigurationError) as caught:
        load_settings()
    message = str(caught.value)
    assert "NAVIS_ENVIRONMENT: Field required" in message
    assert "NAVIS_DATABASE_URL: must start with postgresql://" in message
    assert "NAVIS_DATABSE_POOL_SIZE: unknown variable" in message
    assert "hunter2" not in message


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGOPTIONS", "PGSERVICE"])
def test_driver_variables_that_redirect_or_break_connections_are_rejected(
    environment: pytest.MonkeyPatch, name: str
) -> None:
    environment.setenv("NAVIS_ENVIRONMENT", "development")
    environment.setenv("NAVIS_DATABASE_URL", "postgresql://u:p@localhost/navis_dev")
    environment.setenv(name, "hunter2")
    with pytest.raises(ConfigurationError, match=f"{name}: must not be set") as caught:
        load_settings()
    assert "hunter2" not in str(caught.value)


def test_a_url_without_a_port_uses_the_default_port() -> None:
    """Otherwise the driver would take it from PGPORT."""
    settings = make_settings(database_url="postgresql://u:p@localhost/navis_test")
    assert settings.sqlalchemy_url.port == 5432


def test_environment_has_no_default() -> None:
    with pytest.raises(ValidationError, match="environment"):
        make_settings(environment=None)


@pytest.mark.parametrize("url", ["", "not a url", "postgresql://u:hunter2@host:port/db"])
def test_malformed_database_urls_are_rejected_without_being_echoed(url: str) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(database_url=url)
    assert "hunter2" not in str(caught.value)


def test_database_password_is_not_shown_by_repr() -> None:
    assert "unit-test" not in repr(make_settings())


def test_settings_cannot_be_changed_after_startup() -> None:
    with pytest.raises(ValidationError):
        make_settings().port = 1


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "https://*.example.com",
        "https://a.example/",
        "https://a.example/path",
        "https://user@a.example",
        "a.example",
        "null",
        "",
        "https://",
        "https://a.example?x=1",
        "https://a.example#x",
        "https://a.example:",
        "https://a.example:0",
        "https://a.example:99999",
        "https://a.example:port",
        "https://a.example,https://b.example",
        "https://a..example",
        "https://a.example.",
        "https://a b.example",
        "https://b\N{LATIN SMALL LETTER U WITH DIAERESIS}cher.example",
        "https://[::1",
        "ftp://a.example",
        "javascript:alert(1)",
    ],
)
def test_only_exact_cors_origins_are_allowed(origin: str) -> None:
    with pytest.raises(ValidationError, match="no wildcard"):
        make_settings(cors_allowed_origins=(origin,))


@pytest.mark.parametrize(
    ("configured", "sent_by_browsers"),
    [
        ("https://App.Example.com", "https://app.example.com"),
        ("HTTPS://app.example.com:443", "https://app.example.com"),
        ("http://localhost:80", "http://localhost"),
        ("http://localhost:3000", "http://localhost:3000"),
        ("https://app.example.com:80", "https://app.example.com:80"),
        ("http://[::1]:3000", "http://[::1]:3000"),
    ],
)
def test_cors_origins_are_stored_as_browsers_send_them(
    configured: str, sent_by_browsers: str
) -> None:
    settings = make_settings(cors_allowed_origins=f"{configured},{sent_by_browsers}")
    assert settings.cors_allowed_origins == (sent_by_browsers,)


def test_safe_production_settings_are_accepted() -> None:
    settings = make_settings(**PRODUCTION, cors_allowed_origins="https://app.example.com")
    assert settings.environment is Environment.PRODUCTION
    assert not settings.docs_enabled


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"database_url": "postgresql://u:p@db.example.com/navis" + VERIFY},
            "NAVIS_DATABASE_PROVIDER=postgresql",
        ),
        ({"direct_database_url": "postgresql://u:p@db.example.com/navis" + VERIFY}, "Neon"),
        ({"database_url": "postgresql://u:p@neon.tech.evil.example/navis" + VERIFY}, "Neon"),
        ({"docs_enabled": True}, "NAVIS_DOCS_ENABLED"),
        ({"reload": True}, "NAVIS_RELOAD"),
        ({"cors_allowed_origins": "http://app.example.com"}, "https origins"),
    ],
)
def test_unsafe_production_settings_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**{**PRODUCTION, **overrides})


SELF_HOSTED = "postgresql://navis:pw@db.internal.example/navis"


@pytest.mark.parametrize(
    "url",
    [
        SELF_HOSTED + VERIFY,
        SELF_HOSTED + NEON_TLS,
        "postgresql://navis:pw@127.0.0.1/navis",
        "postgresql://navis:pw@localhost/navis",
        "postgresql://navis:pw@[::1]/navis",
        POOLED + NEON_TLS,
    ],
)
def test_self_hosted_production_works_with_any_postgresql(url: str) -> None:
    settings = make_settings(
        environment="production",
        database_provider="postgresql",
        database_url=url,
        database_connection_budget=90,
    )
    assert settings.sqlalchemy_url.database == "navis"


@pytest.mark.parametrize("field", ["database_url", "direct_database_url", "operator_database_url"])
@pytest.mark.parametrize(
    ("url", "message"),
    [
        (SELF_HOSTED, "must authenticate the server"),
        (SELF_HOSTED + "?sslmode=require", "must authenticate the server"),
        ("postgresql://navis:pw@10.0.0.5/navis", "must authenticate the server"),
        ("postgresql://navis:pw@localhost.example/navis", "must authenticate the server"),
        ("mysql://navis:pw@db.internal.example/navis", "must start with postgresql"),
        ("postgresql://navis:pw@127.0.0.1/navis_test", "only be used in test mode"),
    ],
)
def test_self_hosted_production_is_still_strict(field: str, url: str, message: str) -> None:
    values = {"database_url": SELF_HOSTED + VERIFY, field: url}
    with pytest.raises(ValidationError, match=message):
        make_settings(environment="production", database_provider="postgresql", **values)


def test_production_does_not_need_the_direct_url_to_serve_requests() -> None:
    settings = make_settings(**{**PRODUCTION, "direct_database_url": None})
    with pytest.raises(ConfigurationError, match="NAVIS_DIRECT_DATABASE_URL is required"):
        _ = settings.migration_url


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize("options", [NEON_TLS, VERIFY])
def test_neon_urls_keep_their_tls_options(environment: str, options: str) -> None:
    settings = make_settings(
        environment=environment,
        database_url=POOLED + options,
        direct_database_url=DIRECT + options,
    )
    expected = dict(parse_qsl(options.removeprefix("?")))
    for url in (settings.sqlalchemy_url, settings.migration_url):
        assert url.drivername == "postgresql+psycopg"
        assert dict(url.query) == expected


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"database_url": DIRECT + NEON_TLS}, "must use Neon's pooled endpoint"),
        ({"direct_database_url": POOLED + NEON_TLS}, "must use Neon's direct endpoint"),
        ({"database_url": POOLED}, "NAVIS_DATABASE_URL must authenticate the server"),
        ({"direct_database_url": DIRECT}, "NAVIS_DIRECT_DATABASE_URL must authenticate"),
        ({"database_url": POOLED + "?sslmode=prefer"}, "must authenticate the server"),
        ({"database_url": POOLED + "?sslmode=require"}, "must authenticate the server"),
        ({"database_url": POOLED + "?sslmode=verify-ca"}, "must authenticate the server"),
        (
            {"database_url": POOLED + "?sslmode=prefer&channel_binding=require"},
            "must authenticate the server",
        ),
        (
            {"operator_database_url": DIRECT.replace("example", "other") + NEON_TLS},
            "NAVIS_OPERATOR_DATABASE_URL must be the same Neon endpoint",
        ),
        (
            {"operator_database_url": DIRECT},
            "NAVIS_OPERATOR_DATABASE_URL must authenticate",
        ),
        (
            {"direct_database_url": DIRECT.replace("example", "other") + NEON_TLS},
            "must be the same Neon endpoint and database",
        ),
        (
            {"direct_database_url": DIRECT.replace("/navis", "/staging") + NEON_TLS},
            "must be the same Neon endpoint and database",
        ),
    ],
)
def test_misconfigured_neon_urls_are_rejected(
    environment: str, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**{**PRODUCTION, "environment": environment, **overrides})


def test_requests_and_migrations_may_use_different_roles() -> None:
    runtime = POOLED.replace("navis:pw", "navis_login:other")
    settings = make_settings(**{**PRODUCTION, "database_url": runtime + NEON_TLS})
    assert settings.sqlalchemy_url.username == "navis_login"
    assert settings.migration_url.username == "navis"
    with pytest.raises(ValidationError, match="must be the same Neon endpoint and database"):
        make_settings(**{**PRODUCTION, "database_url": f"{runtime}_staging{NEON_TLS}"})


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize("field", ["database_url", "direct_database_url", "operator_database_url"])
@pytest.mark.parametrize(
    ("host", "message"),
    [
        ("ep-example-123456-pooler.evil.example,x.neon.tech", "exactly one valid host"),
        ("evil.example,ep-example-123456.us-east-2.aws.neon.tech", "exactly one valid host"),
        ("", "exactly one valid host"),
        ("ep-example-123456..aws.neon.tech", "exactly one valid host"),
        ("ep-example-123456.us-east-2.aws.neon.tech.", "exactly one valid host"),
        ("ep-example%2d123456.us-east-2.aws.neon.tech", "exactly one valid host"),
        ("evil.neon.tech", "must use a hostname in Neon's format"),
        ("ep-example-123456.neon.tech", "must use a hostname in Neon's format"),
        ("ep-.us-east-2.aws.neon.tech", "exactly one valid host"),
        ("ep-_.us-east-2.aws.neon.tech", "must use a hostname in Neon's format"),
        ("www.ep-example-123456.us-east-2.aws.neon.tech", "must use a hostname in Neon's format"),
    ],
)
def test_hosts_that_only_resemble_neon_are_rejected(
    environment: str, field: str, host: str, message: str
) -> None:
    url = f"postgresql://navis:hunter2@{host}/navis{NEON_TLS}"
    with pytest.raises(ValidationError, match=message) as caught:
        make_settings(**{**PRODUCTION, "environment": environment, field: url})
    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize(
    "region", ["us-east-2.aws", "c-2.eu-central-1.aws", "eastus2.azure", "US-East-2.AWS"]
)
def test_every_documented_neon_region_format_is_accepted(region: str) -> None:
    settings = make_settings(
        environment="production",
        database_url=f"postgresql://u:p@ep-a-1-pooler.{region}.neon.tech/navis{NEON_TLS}",
        direct_database_url=f"postgresql://u:p@ep-a-1.{region}.neon.tech/navis{NEON_TLS}",
    )
    assert settings.migration_url.host == f"ep-a-1.{region}.neon.tech"


def test_the_test_database_is_never_used_as_a_fallback(environment: pytest.MonkeyPatch) -> None:
    environment.setenv("NAVIS_ENVIRONMENT", "test")
    environment.setenv("TEST_DATABASE_URL", "postgresql://u:p@localhost/navis_test")
    with pytest.raises(ConfigurationError, match="NAVIS_DATABASE_URL: Field required"):
        load_settings()


@pytest.mark.parametrize("field", ["database_url", "direct_database_url", "operator_database_url"])
@pytest.mark.parametrize(
    "option",
    [
        "host",
        "hostaddr",
        "port",
        "dbname",
        "service",
        "options",
        "autocommit",
        "prepare_threshold",
        "application_name",
        "gssencmode",
        "require_auth",
        "SSLMODE",
    ],
)
def test_only_tls_options_are_allowed_in_a_url(field: str, option: str) -> None:
    """Others redirect or break the connection. With autocommit, a rollback undoes nothing."""
    with pytest.raises(ValidationError, match=f"must not set these options: {option}"):
        make_settings(**{field: f"postgresql://u:p@localhost/navis_test?{option}=true"})


@pytest.mark.parametrize(
    "options",
    [
        "sslmode=verify-full&sslmode=disable",
        "sslmode=require&channel_binding=require&channel_binding=disable",
        "sslmode=require&sslmode=require",
    ],
)
def test_repeated_url_options_are_rejected(options: str) -> None:
    with pytest.raises(ValidationError, match="must not repeat these options: "):
        make_settings(database_url=f"postgresql://u:p@localhost/navis_test?{options}")


@pytest.mark.parametrize("url", ["postgresql://u:p@localhost", "postgresql://u:p@localhost/"])
def test_a_database_name_is_required(url: str) -> None:
    with pytest.raises(ValidationError, match="must name a database"):
        make_settings(environment="development", database_url=url)


@pytest.mark.parametrize("environment", ["development", "test"])
@pytest.mark.parametrize("field", ["database_url", "direct_database_url", "operator_database_url"])
@pytest.mark.parametrize(
    "host", ["db.internal.example", "10.0.0.5", "postgres", "127.0.0.1.example"]
)
@pytest.mark.parametrize("options", ["", "?sslmode=require", "?sslmode=prefer"])
def test_remote_databases_need_verified_tls_outside_production_too(
    environment: str, field: str, host: str, options: str
) -> None:
    database = "navis_test" if environment == "test" else "navis_dev"
    values = {
        "database_url": f"postgresql://u:p@localhost/{database}",
        field: f"postgresql://u:p@{host}/{database}{options}",
    }
    with pytest.raises(ValidationError, match="must authenticate the server"):
        make_settings(environment=environment, **values)


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "127.0.0.1", "127.0.0.2", "[::1]"])
def test_a_database_on_this_machine_needs_no_tls(host: str) -> None:
    make_settings(environment="development", database_url=f"postgresql://u:p@{host}/navis_dev")


def test_a_remote_development_database_works_with_verified_tls() -> None:
    url = "postgresql://u:p@db.internal.example/navis_dev" + VERIFY
    make_settings(environment="development", database_url=url)


def test_the_connection_budget_covers_every_process() -> None:
    # Each process may open 5 + 4 connections for requests and 1 for readiness checks.
    pool = {"database_pool_size": 5, "database_max_overflow": 4, "process_count": 3}
    settings = make_settings(**pool, database_connection_budget=30)
    assert settings.database_connections_per_process == 10
    with pytest.raises(ValidationError, match="more than NAVIS_DATABASE_CONNECTION_BUDGET"):
        make_settings(**pool, database_connection_budget=29)


def test_self_hosted_production_must_state_its_connection_budget() -> None:
    values = {"database_provider": "postgresql", "database_url": SELF_HOSTED + VERIFY}
    with pytest.raises(ValidationError, match="requires NAVIS_DATABASE_CONNECTION_BUDGET"):
        make_settings(environment="production", **values)
    # Neon's pooler accepts thousands of clients, so there the budget is optional.
    make_settings(**PRODUCTION)


def test_test_mode_and_test_databases_go_together() -> None:
    with pytest.raises(ValidationError, match="test mode requires"):
        make_settings(database_url="postgresql://u:p@localhost/navis_dev")
    with pytest.raises(ValidationError, match="only be used in test mode"):
        make_settings(environment="development")


@pytest.mark.parametrize("document", [".env.example", "docs/operations/configuration.md"])
def test_every_setting_is_documented(document: str) -> None:
    text = (Path(__file__).resolve().parents[2] / document).read_text()
    documented = set(re.findall(r"NAVIS_[A-Z_]+", text))
    assert documented == {f"NAVIS_{name.upper()}" for name in Settings.model_fields}


LOGIN = {
    "oidc_issuer": "https://login.example.com/",
    "oidc_client_id": "navis",
    "oidc_redirect_uri": "https://API.example.com:443/v1/auth/callback",
    "login_success_url": "https://app.example.com/home?from=login",
}


def test_login_is_optional_and_works_in_production() -> None:
    assert make_settings().trusted_browser_origins == frozenset()
    settings = make_settings(**PRODUCTION | LOGIN)
    assert settings.oidc_issuer == "https://login.example.com/"  # compared exactly, so unchanged
    assert settings.trusted_browser_origins == {"https://api.example.com"}


@pytest.mark.parametrize("missing", LOGIN)
def test_login_settings_come_together(missing: str) -> None:
    values = {name: value for name, value in LOGIN.items() if name != missing}
    with pytest.raises(ValidationError, match=f"login also requires NAVIS_{missing.upper()}"):
        make_settings(**values)


def test_a_client_secret_alone_is_a_mistake() -> None:
    with pytest.raises(ValidationError, match="login also requires") as error:
        make_settings(oidc_client_secret="secret-value")
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("field", ["oidc_issuer", "oidc_redirect_uri", "login_success_url"])
@pytest.mark.parametrize(
    "url",
    [
        "http://login.example.com/v1/auth/callback",
        "http://localhost.example.com/v1/auth/callback",
        "https://user:secret-value@login.example.com/v1/auth/callback",
        "https://login.example.com\\@attacker.example/v1/auth/callback",
        "https://login.example.com/#/v1/auth/callback",
        "https:///v1/auth/callback",
        "https://login.example.com:99999/v1/auth/callback",
        "javascript:alert(1)//v1/auth/callback",
        "//login.example.com/v1/auth/callback",
        " https://login.example.com/v1/auth/callback",
        "https://login.example.com/\n/v1/auth/callback",
    ],
)
def test_unsafe_login_urls_are_rejected(field: str, url: str) -> None:
    with pytest.raises(ValidationError, match="must be an https URL") as error:
        make_settings(**LOGIN | {field: url})
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("field", ["oidc_issuer", "oidc_redirect_uri"])
def test_these_login_urls_have_no_query(field: str) -> None:
    with pytest.raises(ValidationError, match="must not have a query"):
        make_settings(**LOGIN | {field: "https://api.example.com/v1/auth/callback?next=x"})


def test_the_redirect_uri_must_reach_the_callback() -> None:
    with pytest.raises(ValidationError, match="must end with /v1/auth/callback"):
        make_settings(**LOGIN | {"oidc_redirect_uri": "https://api.example.com/callback"})


def test_login_without_tls_works_only_on_this_machine_and_never_in_production() -> None:
    local = LOGIN | {"oidc_issuer": "http://localhost:9000/realms/navis"}
    make_settings(**local)
    with pytest.raises(ValidationError, match="production requires https URLs for login"):
        make_settings(**PRODUCTION | local)


def test_a_session_cannot_be_idle_for_longer_than_it_lasts() -> None:
    with pytest.raises(ValidationError, match="must not exceed"):
        make_settings(session_idle_timeout_seconds=7200, session_absolute_timeout_seconds=3600)


def test_nobody_may_create_organizations_unless_the_deployment_says_so() -> None:
    assert make_settings().organization_creators == ()
    assert make_settings(organization_creators="everyone").organization_creators == "everyone"
    first, second = UUID(int=1), UUID(int=2)
    listed = make_settings(organization_creators=f"{first}, {second},")
    assert listed.organization_creators == (first, second)


@pytest.mark.parametrize("seconds", [0, 299, 30 * 86_400 + 1])
def test_invitations_last_neither_moments_nor_months(seconds: int) -> None:
    assert make_settings().invitation_lifetime_seconds == 7 * 86_400
    with pytest.raises(ValidationError):
        make_settings(invitation_lifetime_seconds=seconds)


@pytest.mark.parametrize(
    "value", ["*", "Everyone", "olivia@example.com", f"everyone,{UUID(int=1)}"]
)
def test_organization_creators_must_be_ids(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(organization_creators=value)
