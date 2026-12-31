"""Credentials with which humans use the API, and the bootstrap of a self-hosted deployment

Requires the role navis_operator (ADR 0006).

Revision ID: 0007_human_credentials
Revises: 0006_agents
Created: 2026-12-29 00:00:00+00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_human_credentials"
down_revision: str | None = "0006_agents"
branch_labels: str | None = None
depends_on: str | None = None

EARLIER_ACTIONS = (
    "'organization.created', 'organization.updated', 'membership.updated', "
    "'membership.created', 'ownership.transferred', "
    "'invitation.created', 'invitation.accepted', 'invitation.revoked', "
    "'agent.registered', 'agent.updated', 'credential.issued', 'credential.revoked'"
)
ACTIONS = f"{EARLIER_ACTIONS}, 'human_credential.issued', 'human_credential.revoked'"

CURRENT_ROLE = """
CREATE OR REPLACE FUNCTION iam_current_role() RETURNS text
LANGUAGE sql STABLE PARALLEL SAFE
BEGIN ATOMIC
    SELECT memberships.role::text
    FROM memberships JOIN principals ON principals.id = memberships.principal_id
    JOIN organizations ON organizations.id = memberships.organization_id
    WHERE memberships.organization_id = iam_current_organization_id()
      AND memberships.principal_id = iam_current_principal_id()
      AND memberships.status = 'active' AND principals.status = 'active'
      AND organizations.status = 'active' {condition};
END
"""
# Whoever presents a credential has a role only while it is valid. The epochs end it for good if
# the account or the membership was ever suspended.
VALID_CREDENTIAL = """
      AND (iam_current_human_credential() IS NULL OR EXISTS (
          SELECT FROM human_credentials AS credentials
          WHERE credentials.digest = iam_current_human_credential()
            AND credentials.principal_id = memberships.principal_id
            AND credentials.organization_id = memberships.organization_id
            AND credentials.principal_epoch = principals.session_epoch
            AND credentials.membership_epoch = memberships.session_epoch
            AND credentials.revoked_at IS NULL AND credentials.expires_at > now()
      ))
"""
CONTEXT_FUNCTION = """
CREATE FUNCTION iam_current_human_credential() RETURNS bytea
LANGUAGE sql STABLE PARALLEL SAFE
RETURN decode(NULLIF(current_setting('navis.human_credential', true), ''), 'hex')
"""
# Defaults of security_events, so that no caller can forget or forge them.
EVENT_FUNCTIONS = (
    """
    CREATE FUNCTION iam_current_human_credential_id() RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE
    BEGIN ATOMIC
        SELECT id FROM human_credentials WHERE digest = iam_current_human_credential();
    END
    """,
    """
    CREATE FUNCTION iam_current_operator() RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN CASE WHEN pg_has_role(session_user, 'navis_operator', 'MEMBER')
                THEN session_user::text END
    """,
)

# iam_current_role() reads human_credentials, so their SELECT policies cannot call it.
OWN = """
    principal_id = iam_current_principal_id()
    AND organization_id = iam_current_organization_id()
"""
POLICIES = (
    # Whoever presents the credential sees this one, before anyone is known.
    """
    CREATE POLICY bearer ON human_credentials FOR SELECT
    USING (digest = iam_current_human_credential())
    """,
    f"CREATE POLICY own ON human_credentials FOR SELECT USING ({OWN})",
    f"""
    CREATE POLICY own_insert ON human_credentials FOR INSERT
    WITH CHECK ({OWN} AND iam_current_role() IS NOT NULL)
    """,
    # Revocation is the only change, and final.
    f"""
    CREATE POLICY revocation ON human_credentials FOR UPDATE
    USING ({OWN} AND revoked_at IS NULL) WITH CHECK ({OWN} AND revoked_at IS NOT NULL)
    """,
)
# Operators can create one human who owns one new organization, once. After that they can only
# replace the credentials of that human for that organization.
PROVISIONED_ONCE = ("principals", "human_identities", "organizations", "memberships")
OPERATOR_POLICIES = (
    "CREATE POLICY operator ON deployment FOR SELECT TO navis_operator USING (true)",
    f"CREATE POLICY operator_insert ON deployment FOR INSERT TO navis_operator WITH CHECK ({OWN})",
    """
    CREATE POLICY bootstrap ON principals FOR INSERT TO navis_operator
    WITH CHECK (id = iam_current_principal_id() AND kind = 'human' AND status = 'active')
    """,
    """
    CREATE POLICY bootstrap ON human_identities FOR INSERT TO navis_operator
    WITH CHECK (principal_id = iam_current_principal_id())
    """,
    *(
        f"""
        CREATE POLICY operator_once ON {table} AS RESTRICTIVE FOR INSERT TO navis_operator
        WITH CHECK (NOT EXISTS (SELECT FROM deployment))
        """
        for table in PROVISIONED_ONCE
    ),
    """
    CREATE POLICY operator_owner ON human_credentials AS RESTRICTIVE TO navis_operator
    USING (EXISTS (
        SELECT FROM deployment
        WHERE deployment.principal_id = human_credentials.principal_id
          AND deployment.organization_id = human_credentials.organization_id
    ))
    """,
)

CREDENTIAL_PRIVILEGES = (
    "SELECT, UPDATE (revoked_at), INSERT (id, principal_id, organization_id, digest, permissions, "
    "principal_epoch, membership_epoch, expires_at)"
)
OPERATOR_PRIVILEGES = (
    ("SELECT, INSERT (organization_id, principal_id)", "deployment"),
    ("SELECT, INSERT (id, kind, status)", "principals"),
    ("INSERT (principal_id, kind, display_name)", "human_identities"),
    ("SELECT, INSERT (id, kind, name)", "organizations"),
    ("SELECT, INSERT (organization_id, principal_id, role, status)", "memberships"),
    (
        "INSERT (organization_id, actor_id, action, target_id, changes, invitation_id, "
        "credential_id, human_credential_id, request_id)",
        "security_events",
    ),
    # Only because policies of the tables above read these columns.
    ("SELECT (digest, principal_id)", "browser_sessions"),
    ("SELECT (digest, organization_id, role, recipient_id, expires_at)", "invitations"),
    (
        "SELECT (digest, organization_id, agent_id, revoked_at, expires_at)",
        "agent_credentials",
    ),
)
GRANTS = (
    "REVOKE EXECUTE ON FUNCTION iam_current_human_credential, iam_current_human_credential_id, "
    "iam_current_operator FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION iam_current_human_credential, iam_current_human_credential_id, "
    "iam_current_operator TO navis_runtime, navis_operator",
    f"GRANT {CREDENTIAL_PRIVILEGES} ON human_credentials TO navis_runtime, navis_operator",
    "GRANT INSERT (human_credential_id) ON security_events TO navis_runtime",
    "GRANT USAGE ON SCHEMA public TO navis_operator",
    "GRANT EXECUTE ON FUNCTION iam_current_principal_id, iam_current_organization_id, "
    "iam_current_role, iam_current_credential, iam_current_issuer, iam_current_subject, "
    "iam_is_creating_organization, iam_current_agent_permissions TO navis_operator",
    *(
        f"GRANT {privileges} ON {table} TO navis_operator"
        for privileges, table in OPERATOR_PRIVILEGES
    ),
)


def upgrade() -> None:
    op.add_column(
        "memberships",
        sa.Column("session_epoch", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_table(
        "human_credentials",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("permissions", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("principal_epoch", sa.Integer(), nullable=False),
        sa.Column("membership_epoch", sa.Integer(), nullable=False),
        sa.Column(
            "issued_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id", "principal_id"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_human_credentials_organization_id_principal_id_memberships"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_human_credentials")),
        sa.UniqueConstraint("digest", name=op.f("uq_human_credentials_digest")),
    )
    op.create_index(
        op.f("ix_human_credentials_principal_id_organization_id_id"),
        "human_credentials",
        ["principal_id", "organization_id", "id"],
    )
    op.create_table(
        "deployment",
        sa.Column("id", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_deployment_only_one")),
        sa.ForeignKeyConstraint(
            ["organization_id", "principal_id"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_deployment_organization_id_principal_id_memberships"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployment")),
    )
    # In one message: each statement would wait for a round trip of its own while it holds locks.
    functions = (
        *(
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY"
            for table in ("human_credentials", "deployment")
        ),
        CONTEXT_FUNCTION,
        *EVENT_FUNCTIONS,
        CURRENT_ROLE.format(condition=VALID_CREDENTIAL),
        # The function of 0004, which raises session_epoch.
        """
        CREATE TRIGGER end_sessions BEFORE UPDATE ON memberships
        FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status)
        EXECUTE FUNCTION iam_end_sessions()
        """,
    )
    op.execute(";\n".join(functions), execution_options={"no_parameters": True})

    op.add_column("security_events", sa.Column("human_credential_id", sa.Uuid(), nullable=True))
    op.add_column("security_events", sa.Column("authenticated_by", sa.Uuid(), nullable=True))
    op.add_column("security_events", sa.Column("operator_login", sa.String(63), nullable=True))
    # Set afterwards, so that earlier events do not get them.
    op.alter_column(
        "security_events",
        "authenticated_by",
        server_default=sa.text("iam_current_human_credential_id()"),
    )
    op.alter_column(
        "security_events", "operator_login", server_default=sa.text("iam_current_operator()")
    )
    for column in ("human_credential_id", "authenticated_by"):
        op.create_foreign_key(
            op.f(f"fk_security_events_{column}_human_credentials"),
            "security_events",
            "human_credentials",
            [column],
            ["id"],
        )
    _replace_actions(ACTIONS)
    statements = (*POLICIES, *OPERATOR_POLICIES, *GRANTS)
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def downgrade() -> None:
    """Fails if a human credential was issued: its history cannot be kept without it."""
    _replace_actions(EARLIER_ACTIONS)
    op.drop_column("security_events", "operator_login")
    op.drop_column("security_events", "authenticated_by")
    op.drop_column("security_events", "human_credential_id")
    statements = (
        *(f"DROP POLICY operator_once ON {table}" for table in PROVISIONED_ONCE),
        "DROP POLICY bootstrap ON principals",
        "DROP POLICY bootstrap ON human_identities",
        CURRENT_ROLE.format(condition=""),
        "DROP FUNCTION iam_current_human_credential_id",
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})
    op.drop_table("human_credentials")
    op.drop_table("deployment")
    op.execute("DROP FUNCTION iam_current_human_credential, iam_current_operator")
    op.execute("DROP TRIGGER end_sessions ON memberships")
    op.drop_column("memberships", "session_epoch")
    statements = (
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM navis_operator",
        "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM navis_operator",
        "REVOKE ALL ON SCHEMA public FROM navis_operator",
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def _replace_actions(allowed: str) -> None:
    name = op.f("ck_security_events_action")
    op.drop_constraint(name, "security_events", type_="check")
    op.create_check_constraint(name, "security_events", f"action IN ({allowed})")
