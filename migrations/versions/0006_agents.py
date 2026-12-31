"""Agents of an organization, and their credentials

Revision ID: 0006_agents
Revises: 0005_invitations
Created: 2026-12-29 00:00:00+00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_agents"
down_revision: str | None = "0005_invitations"
branch_labels: str | None = None
depends_on: str | None = None

TABLES = ("agents", "agent_credentials")

EARLIER_ACTIONS = (
    "'organization.created', 'organization.updated', 'membership.updated', "
    "'membership.created', 'ownership.transferred', "
    "'invitation.created', 'invitation.accepted', 'invitation.revoked'"
)
ACTIONS = (
    f"{EARLIER_ACTIONS}, 'agent.registered', 'agent.updated', "
    "'credential.issued', 'credential.revoked'"
)
# What an agent can be allowed at all. Never to manage anything.
GRANTABLE = "permissions <@ ARRAY['organization:read', 'members:read']::text[]"


# iam_current_role() reads organizations, whose policy for agents reads agent_credentials. So the
# policies here must not call it when a credential was presented, and CASE guarantees the order.
def _as_human(condition: str) -> str:
    return (
        "organization_id = iam_current_organization_id() AND CASE "
        f"WHEN iam_current_credential() IS NULL THEN (SELECT iam_current_role()) {condition} "
        "ELSE false END"
    )


READS = _as_human("IS NOT NULL")
MANAGES = _as_human("IN ('owner', 'admin')")

# Before the function below, which reads through them.
POLICIES = (
    "CREATE POLICY self ON agents FOR SELECT USING (principal_id = iam_current_principal_id())",
    f"CREATE POLICY tenant ON agents FOR SELECT USING ({READS})",
    f"""
    CREATE POLICY tenant_insert ON agents FOR INSERT
    WITH CHECK ({MANAGES} AND created_by = iam_current_principal_id())
    """,
    f"CREATE POLICY tenant_update ON agents FOR UPDATE USING ({MANAGES})",
    """
    CREATE POLICY registration ON principals FOR INSERT
    WITH CHECK (
        kind = 'agent' AND status = 'active' AND iam_current_role() IN ('owner', 'admin')
    )
    """,
    # Whoever presents the credential sees this one, before the organization is known.
    """
    CREATE POLICY bearer ON agent_credentials FOR SELECT
    USING (digest = iam_current_credential())
    """,
    f"CREATE POLICY tenant ON agent_credentials FOR SELECT USING ({MANAGES})",
    f"""
    CREATE POLICY tenant_insert ON agent_credentials FOR INSERT
    WITH CHECK ({MANAGES} AND issued_by = iam_current_principal_id())
    """,
    # Revocation is the only change, and final.
    f"""
    CREATE POLICY revocation ON agent_credentials FOR UPDATE
    USING ({MANAGES} AND revoked_at IS NULL)
    WITH CHECK (
        {MANAGES} AND revoked_at IS NOT NULL AND revoked_by = iam_current_principal_id()
    )
    """,
    """
    CREATE POLICY agent ON organizations FOR SELECT
    USING (
        id = iam_current_organization_id() AND status = 'active'
        AND CASE WHEN iam_current_credential() IS NULL THEN false ELSE EXISTS (
            SELECT FROM agent_credentials
            WHERE agent_credentials.digest = iam_current_credential()
              AND agent_credentials.organization_id = organizations.id
              AND agent_credentials.agent_id = iam_current_principal_id()
              AND agent_credentials.revoked_at IS NULL
              AND agent_credentials.expires_at > now()
        ) END
    )
    """,
)
# NULL unless the credential presented is valid and the agent, its organization and the human who
# issued the credential are active. The epoch ends it for good if that human was ever disabled.
CURRENT_PERMISSIONS = """
CREATE FUNCTION iam_current_agent_permissions() RETURNS text[]
LANGUAGE sql STABLE PARALLEL SAFE
BEGIN ATOMIC
    SELECT ARRAY(
        SELECT unnest(agents.permissions)
        INTERSECT
        SELECT unnest(credentials.permissions)
    )
    FROM agent_credentials AS credentials
    JOIN agents ON agents.principal_id = credentials.agent_id
    JOIN principals AS agent ON agent.id = credentials.agent_id
    JOIN principals AS issuer ON issuer.id = credentials.issued_by
    JOIN organizations ON organizations.id = credentials.organization_id
    WHERE credentials.digest = iam_current_credential()
      AND credentials.agent_id = iam_current_principal_id()
      AND credentials.organization_id = iam_current_organization_id()
      AND credentials.revoked_at IS NULL AND credentials.expires_at > now()
      AND agents.status = 'active' AND agent.status = 'active'
      AND issuer.status = 'active' AND issuer.session_epoch = credentials.issuer_epoch
      AND organizations.status = 'active';
END
"""
MEMBER_NAMES = """
CREATE POLICY agent ON human_identities FOR SELECT
USING (
    CASE WHEN iam_current_credential() IS NULL THEN false
    ELSE ARRAY['members:read']::text[] <@ (SELECT iam_current_agent_permissions()) END
    AND (
        SELECT true FROM memberships
        WHERE memberships.organization_id = iam_current_organization_id()
          AND memberships.principal_id = human_identities.principal_id
    )
)
"""
GRANTS = (
    "REVOKE EXECUTE ON FUNCTION iam_current_agent_permissions FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION iam_current_agent_permissions TO navis_runtime",
    "GRANT SELECT, "
    "INSERT (principal_id, kind, organization_id, name, permissions, sponsor_id, created_by), "
    "UPDATE (name, status, permissions, sponsor_id) ON agents TO navis_runtime",
    "GRANT SELECT, INSERT (id, organization_id, agent_id, digest, permissions, issued_by, "
    "issuer_epoch, expires_at), UPDATE (revoked_at, revoked_by) "
    "ON agent_credentials TO navis_runtime",
    "GRANT INSERT (credential_id, request_id) ON security_events TO navis_runtime",
)


def upgrade() -> None:
    op.create_table(
        "agents",
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), server_default="active", nullable=False),
        sa.Column("permissions", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("sponsor_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind = 'agent'", name=op.f("ck_agents_kind")),
        sa.CheckConstraint(r"name ~ '\S'", name=op.f("ck_agents_name")),
        sa.CheckConstraint(GRANTABLE, name=op.f("ck_agents_permissions")),
        sa.CheckConstraint("status IN ('active', 'suspended')", name=op.f("ck_agents_status")),
        sa.ForeignKeyConstraint(
            ["principal_id", "kind"],
            ["principals.id", "principals.kind"],
            name=op.f("fk_agents_principal_id_kind_principals"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_agents_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "sponsor_id"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_agents_organization_id_sponsor_id_memberships"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_agents_organization_id_created_by_memberships"),
        ),
        sa.PrimaryKeyConstraint("principal_id", name=op.f("pk_agents")),
        sa.UniqueConstraint(
            "organization_id", "principal_id", name=op.f("uq_agents_organization_id_principal_id")
        ),
    )
    op.create_table(
        "agent_credentials",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("permissions", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("issued_by", sa.Uuid(), nullable=False),
        sa.Column("issuer_epoch", sa.Integer(), nullable=False),
        sa.Column(
            "issued_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.Uuid(), nullable=True),
        sa.CheckConstraint(GRANTABLE, name=op.f("ck_agent_credentials_permissions")),
        sa.CheckConstraint(
            "(revoked_at IS NULL) = (revoked_by IS NULL)",
            name=op.f("ck_agent_credentials_revocation"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "agent_id"],
            ["agents.organization_id", "agents.principal_id"],
            name=op.f("fk_agent_credentials_organization_id_agent_id_agents"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "issued_by"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_agent_credentials_organization_id_issued_by_memberships"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "revoked_by"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_agent_credentials_organization_id_revoked_by_memberships"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_credentials")),
        sa.UniqueConstraint("digest", name=op.f("uq_agent_credentials_digest")),
    )
    op.create_index(
        op.f("ix_agent_credentials_agent_id_id"), "agent_credentials", ["agent_id", "id"]
    )
    # Finds what a member who leaves has issued.
    op.create_index(
        op.f("ix_agent_credentials_organization_id_issued_by"),
        "agent_credentials",
        ["organization_id", "issued_by"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.add_column("security_events", sa.Column("credential_id", sa.Uuid(), nullable=True))
    op.add_column("security_events", sa.Column("request_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_security_events_credential_id_agent_credentials"),
        "security_events",
        "agent_credentials",
        ["credential_id"],
        ["id"],
    )
    _replace_actions(ACTIONS)

    # In one message: each statement would wait for a round trip of its own while it holds locks.
    statements = (
        *(
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY"
            for table in TABLES
        ),
        *POLICIES,
        CURRENT_PERMISSIONS,
        MEMBER_NAMES,
        *GRANTS,
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def downgrade() -> None:
    """Fails if an agent was registered: its history cannot be kept without it."""
    _replace_actions(EARLIER_ACTIONS)
    op.drop_column("security_events", "request_id")
    op.drop_column("security_events", "credential_id")
    statements = (
        "DROP POLICY agent ON human_identities",
        "DROP POLICY agent ON organizations",
        "DROP POLICY registration ON principals",
        "DROP FUNCTION iam_current_agent_permissions",
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})
    for table in reversed(TABLES):
        op.drop_table(table)


def _replace_actions(allowed: str) -> None:
    name = op.f("ck_security_events_action")
    op.drop_constraint(name, "security_events", type_="check")
    op.create_check_constraint(name, "security_events", f"action IN ({allowed})")
