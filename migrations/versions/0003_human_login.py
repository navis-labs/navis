"""Human login: external identities, login attempts and browser sessions

None of these belongs to an organization. Each row is reachable only by someone who already knows
its key: the provider's subject, the state of a login, or the token of a session.

Revision ID: 0003_human_login
Revises: 0002_iam_core
Created: 2026-12-29 00:00:00+00:00
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0003_human_login"
down_revision: str | None = "0002_iam_core"
branch_labels: str | None = None
depends_on: str | None = None

TABLES = ("external_identities", "login_attempts", "browser_sessions")

CONTEXT_FUNCTIONS = (
    # The digest of the secret that the caller presented.
    """
    CREATE FUNCTION iam_current_credential() RETURNS bytea
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN decode(NULLIF(current_setting('navis.credential', true), ''), 'hex')
    """,
    """
    CREATE FUNCTION iam_current_issuer() RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN NULLIF(current_setting('navis.issuer', true), '')
    """,
    """
    CREATE FUNCTION iam_current_subject() RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN NULLIF(current_setting('navis.subject', true), '')
    """,
)

# Policies on principals may query browser_sessions, so those on browser_sessions must not query
# principals: PostgreSQL would report infinite recursion.
POLICIES = (
    """
    CREATE POLICY login ON external_identities FOR SELECT
    USING (issuer = iam_current_issuer() AND subject = iam_current_subject())
    """,
    """
    CREATE POLICY first_login ON external_identities FOR INSERT
    WITH CHECK (
        issuer = iam_current_issuer() AND subject = iam_current_subject()
        AND principal_id = iam_current_principal_id()
    )
    """,
    """
    CREATE POLICY first_login ON principals FOR INSERT
    WITH CHECK (
        id = iam_current_principal_id() AND kind = 'human' AND status = 'active'
        AND iam_current_subject() IS NOT NULL
    )
    """,
    """
    CREATE POLICY first_login ON human_identities FOR INSERT
    WITH CHECK (principal_id = iam_current_principal_id() AND iam_current_subject() IS NOT NULL)
    """,
    """
    CREATE POLICY session ON principals FOR SELECT
    USING (
        id = (SELECT principal_id FROM browser_sessions WHERE digest = iam_current_credential())
    )
    """,
    """
    CREATE POLICY credential ON login_attempts
    USING (digest = iam_current_credential())
    """,
    """
    CREATE POLICY expired ON login_attempts FOR SELECT
    USING (expires_at <= now())
    """,
    """
    CREATE POLICY expired_delete ON login_attempts FOR DELETE
    USING (expires_at <= now())
    """,
    """
    CREATE POLICY credential ON browser_sessions FOR SELECT
    USING (digest = iam_current_credential())
    """,
    """
    CREATE POLICY renewal ON browser_sessions FOR UPDATE
    USING (digest = iam_current_credential())
    """,
    """
    CREATE POLICY logout ON browser_sessions FOR DELETE
    USING (digest = iam_current_credential())
    """,
    # Only for the human whom the provider has just identified.
    """
    CREATE POLICY login ON browser_sessions FOR INSERT
    WITH CHECK (
        digest = iam_current_credential()
        AND principal_id = iam_current_principal_id()
        AND EXISTS (
            SELECT FROM external_identities
            WHERE external_identities.principal_id = browser_sessions.principal_id
        )
    )
    """,
    """
    CREATE POLICY expired ON browser_sessions FOR SELECT
    USING (expires_at <= now())
    """,
    """
    CREATE POLICY expired_delete ON browser_sessions FOR DELETE
    USING (expires_at <= now())
    """,
)

FUNCTION_NAMES = "iam_current_credential, iam_current_issuer, iam_current_subject"
# Columns that are not listed cannot be chosen by the application, or changed later.
PRIVILEGES = (
    ("INSERT (id, kind, status)", "principals"),
    ("INSERT (principal_id, kind, display_name)", "human_identities"),
    ("SELECT, INSERT (issuer, subject, principal_id)", "external_identities"),
    ("SELECT, INSERT, DELETE", "login_attempts"),
    (
        "SELECT, DELETE, INSERT (digest, principal_id, expires_at, absolute_expires_at), "
        "UPDATE (expires_at)",
        "browser_sessions",
    ),
)


def upgrade() -> None:
    op.create_table(
        "external_identities",
        sa.Column("issuer", sa.String(512), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"],
            ["human_identities.principal_id"],
            name=op.f("fk_external_identities_principal_id_human_identities"),
        ),
        sa.PrimaryKeyConstraint("issuer", "subject", name=op.f("pk_external_identities")),
        sa.UniqueConstraint("principal_id", name=op.f("uq_external_identities_principal_id")),
    )
    op.create_table(
        "login_attempts",
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("browser_digest", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("digest", name=op.f("pk_login_attempts")),
    )
    op.create_index(op.f("ix_login_attempts_expires_at"), "login_attempts", ["expires_at"])
    op.create_table(
        "browser_sessions",
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "expires_at <= absolute_expires_at", name=op.f("ck_browser_sessions_expiry")
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"],
            ["human_identities.principal_id"],
            name=op.f("fk_browser_sessions_principal_id_human_identities"),
        ),
        sa.PrimaryKeyConstraint("digest", name=op.f("pk_browser_sessions")),
    )
    op.create_index(op.f("ix_browser_sessions_expires_at"), "browser_sessions", ["expires_at"])

    # In one message: each statement would wait for a round trip of its own while it holds locks.
    statements = (
        *(
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY"
            for table in TABLES
        ),
        *CONTEXT_FUNCTIONS,
        *POLICIES,
        f"REVOKE EXECUTE ON FUNCTION {FUNCTION_NAMES} FROM PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {FUNCTION_NAMES} TO navis_runtime",
        *(f"GRANT {privileges} ON {table} TO navis_runtime" for privileges, table in PRIVILEGES),
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def downgrade() -> None:
    statements = (
        "REVOKE INSERT (id, kind, status) ON principals FROM navis_runtime",
        "REVOKE INSERT (principal_id, kind, display_name) ON human_identities FROM navis_runtime",
        "DROP POLICY session ON principals",
        "DROP POLICY first_login ON principals",
        "DROP POLICY first_login ON human_identities",
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})
    for table in reversed(TABLES):
        op.drop_table(table)
    op.execute(f"DROP FUNCTION {FUNCTION_NAMES}")
