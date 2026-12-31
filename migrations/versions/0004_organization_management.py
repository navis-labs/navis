"""Organization management: creation, status, removal of members, security events

Also makes sessions end for good when an account is disabled. Everyone must log in again.

Revision ID: 0004_organization_management
Revises: 0003_human_login
Created: 2026-12-29 00:00:00+00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_organization_management"
down_revision: str | None = "0003_human_login"
branch_labels: str | None = None
depends_on: str | None = None

CURRENT_ROLE = """
CREATE OR REPLACE FUNCTION iam_current_role() RETURNS text
LANGUAGE sql STABLE PARALLEL SAFE
BEGIN ATOMIC
    SELECT memberships.role::text
    FROM memberships JOIN principals ON principals.id = memberships.principal_id {join}
    WHERE memberships.organization_id = iam_current_organization_id()
      AND memberships.principal_id = iam_current_principal_id()
      AND memberships.status = 'active' AND principals.status = 'active' {condition};
END
"""
MANAGES_MEMBERSHIP = """
    organization_id = iam_current_organization_id()
    AND (
        iam_current_role() = 'owner'
        OR (iam_current_role() = 'admin' AND memberships.role <> 'owner')
    )
"""
MAY_ENTER = """
    EXISTS (
        SELECT FROM memberships
        WHERE memberships.organization_id = organizations.id
          AND memberships.principal_id = iam_current_principal_id()
          AND memberships.status = 'active'
    )
"""

ORGANIZATION_STATUS = (
    # iam_current_role() now reads organizations, so their SELECT policies can no longer call it.
    f"""
    ALTER POLICY tenant ON organizations
    USING (
        id = iam_current_organization_id() AND status = 'active' AND {MAY_ENTER}
        AND EXISTS (
            SELECT FROM principals
            WHERE principals.id = iam_current_principal_id() AND principals.status = 'active'
        )
    )
    """,
    f"""
    ALTER POLICY discovery ON organizations
    USING (iam_current_organization_id() IS NULL AND status = 'active' AND {MAY_ENTER})
    """,
    CURRENT_ROLE.format(
        join="JOIN organizations ON organizations.id = memberships.organization_id",
        condition="AND organizations.status = 'active'",
    ),
)
# now() is the start of the transaction and the application cannot choose created_at. So these
# apply only inside the transaction that creates the organization: nobody can claim an old one.
CREATION = (
    """
    CREATE POLICY creation ON organizations FOR SELECT
    USING (id = iam_current_organization_id() AND created_at = now())
    """,
    """
    CREATE POLICY creation_insert ON organizations FOR INSERT
    WITH CHECK (
        id = iam_current_organization_id()
        AND EXISTS (
            SELECT FROM principals
            WHERE principals.id = iam_current_principal_id()
              AND principals.kind = 'human' AND principals.status = 'active'
        )
    )
    """,
    # A function, because a policy on memberships that queries organizations would be recursive.
    """
    CREATE FUNCTION iam_is_creating_organization() RETURNS boolean
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN EXISTS (
        SELECT FROM organizations
        WHERE id = iam_current_organization_id() AND created_at = now()
    )
    """,
    """
    CREATE POLICY first_owner ON memberships FOR INSERT
    WITH CHECK (
        organization_id = iam_current_organization_id()
        AND principal_id = iam_current_principal_id()
        AND role = 'owner' AND status = 'active'
        AND iam_is_creating_organization()
    )
    """,
)
# Removal is final here: joining again needs an invitation.
REMOVAL = f"""
ALTER POLICY tenant_update ON memberships
USING ({MANAGES_MEMBERSHIP} AND memberships.status <> 'removed') WITH CHECK ({MANAGES_MEMBERSHIP})
"""
EVENTS = """
CREATE POLICY append ON security_events FOR INSERT
WITH CHECK (
    organization_id = iam_current_organization_id() AND actor_id = iam_current_principal_id()
    AND iam_current_role() IS NOT NULL
)
"""
# In the database, so that it cannot be forgotten by whoever changes the status, or how.
SESSION_EPOCH = (
    """
    CREATE FUNCTION iam_end_sessions() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN NEW.session_epoch := OLD.session_epoch + 1; RETURN NEW; END $$
    """,
    """
    CREATE TRIGGER end_sessions BEFORE UPDATE ON principals
    FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status)
    EXECUTE FUNCTION iam_end_sessions()
    """,
)
GRANTS = (
    "REVOKE EXECUTE ON FUNCTION iam_is_creating_organization, iam_end_sessions FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION iam_is_creating_organization TO navis_runtime",
    "GRANT INSERT (id, kind, name) ON organizations TO navis_runtime",
    "GRANT INSERT (organization_id, principal_id, role, status) ON memberships TO navis_runtime",
    "GRANT INSERT (principal_epoch) ON browser_sessions TO navis_runtime",
    # No SELECT, UPDATE or DELETE: requests can only add events.
    "GRANT INSERT (organization_id, actor_id, action, target_id, changes) ON security_events "
    "TO navis_runtime",
)


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("status", sa.String(16), server_default="active", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_organizations_status"), "organizations", "status IN ('active', 'suspended')"
    )
    _replace_membership_status("'active', 'suspended', 'removed'")

    op.add_column(
        "principals",
        sa.Column("session_epoch", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    # DELETE would obey row-level security and silently keep every row.
    op.execute("TRUNCATE browser_sessions")
    op.add_column("browser_sessions", sa.Column("principal_epoch", sa.Integer(), nullable=False))

    op.create_table(
        "security_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=True),
        sa.Column("changes", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "action IN ('organization.created', 'organization.updated', 'membership.updated')",
            name=op.f("ck_security_events_action"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_security_events_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["principals.id"], name=op.f("fk_security_events_actor_id_principals")
        ),
        sa.ForeignKeyConstraint(
            ["target_id"], ["principals.id"], name=op.f("fk_security_events_target_id_principals")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security_events")),
    )
    op.create_index(
        op.f("ix_security_events_organization_id_id"), "security_events", ["organization_id", "id"]
    )
    # In one message: each statement would wait for a round trip of its own while it holds locks.
    statements = (
        "ALTER TABLE security_events ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
        *ORGANIZATION_STATUS,
        *CREATION,
        REMOVAL,
        EVENTS,
        *SESSION_EPOCH,
        *GRANTS,
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def downgrade() -> None:
    """Fails if an organization is suspended or a member was removed: both would regain access."""
    op.create_check_constraint("no_suspended", "organizations", "status = 'active'")
    _replace_membership_status("'active', 'suspended'")

    op.drop_table("security_events")
    op.execute("DROP TRIGGER end_sessions ON principals")
    op.drop_column("browser_sessions", "principal_epoch")
    op.drop_column("principals", "session_epoch")

    statements = (
        (
            "REVOKE INSERT (organization_id, principal_id, role, status) ON memberships "
            "FROM navis_runtime"
        ),
        "REVOKE INSERT (id, kind, name) ON organizations FROM navis_runtime",
        "DROP POLICY first_owner ON memberships",
        "DROP POLICY creation ON organizations",
        "DROP POLICY creation_insert ON organizations",
        "DROP FUNCTION iam_is_creating_organization, iam_end_sessions",
        (
            f"ALTER POLICY tenant_update ON memberships "
            f"USING ({MANAGES_MEMBERSHIP}) WITH CHECK ({MANAGES_MEMBERSHIP})"
        ),
        CURRENT_ROLE.format(join="", condition=""),
        (
            "ALTER POLICY tenant ON organizations "
            "USING (id = iam_current_organization_id() AND iam_current_role() IS NOT NULL)"
        ),
        (
            f"ALTER POLICY discovery ON organizations "
            f"USING (iam_current_organization_id() IS NULL AND {MAY_ENTER})"
        ),
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})
    op.drop_column("organizations", "status")


def _replace_membership_status(allowed: str) -> None:
    name = op.f("ck_memberships_status")
    op.drop_constraint(name, "memberships", type_="check")
    op.create_check_constraint(name, "memberships", f"status IN ({allowed})")
