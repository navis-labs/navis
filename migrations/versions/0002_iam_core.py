"""IAM core: principals, human identities, organizations and memberships

The role navis_runtime must exist: see docs/adr/0006-database-roles.md.

Revision ID: 0002_iam_core
Revises: 0001_baseline
Created: 2026-12-29 00:00:00+00:00
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0002_iam_core"
down_revision: str | None = "0001_baseline"
branch_labels: str | None = None
depends_on: str | None = None

TABLES = ("principals", "human_identities", "organizations", "memberships")

# Empty, not NULL, on a pooled connection where an earlier transaction has set it.
CONTEXT_FUNCTIONS = (
    """
    CREATE FUNCTION iam_current_principal_id() RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN NULLIF(current_setting('navis.principal_id', true), '')::uuid
    """,
    """
    CREATE FUNCTION iam_current_organization_id() RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE
    RETURN NULLIF(current_setting('navis.organization_id', true), '')::uuid
    """,
    # NULL unless both the principal and its membership are active.
    """
    CREATE FUNCTION iam_current_role() RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE
    BEGIN ATOMIC
        SELECT memberships.role::text
        FROM memberships JOIN principals ON principals.id = memberships.principal_id
        WHERE memberships.organization_id = iam_current_organization_id()
          AND memberships.principal_id = iam_current_principal_id()
          AND memberships.status = 'active' AND principals.status = 'active';
    END
    """,
)

# iam_current_role() reads principals and memberships, so their SELECT policies cannot call it.
# They use SELECT true, not EXISTS: PostgreSQL may answer EXISTS by reading all members, and a
# connection keeps that plan if it makes it before an organization is chosen.
POLICIES = (
    """
    CREATE POLICY self ON principals FOR SELECT
    USING (id = iam_current_principal_id())
    """,
    """
    CREATE POLICY tenant ON principals FOR SELECT
    USING (
        (
            SELECT true FROM memberships
            WHERE memberships.organization_id = iam_current_organization_id()
              AND memberships.principal_id = principals.id
        )
    )
    """,
    """
    CREATE POLICY self ON human_identities FOR SELECT
    USING (principal_id = iam_current_principal_id())
    """,
    """
    CREATE POLICY tenant ON human_identities FOR SELECT
    USING (
        (SELECT iam_current_role()) IS NOT NULL
        AND (
            SELECT true FROM memberships
            WHERE memberships.organization_id = iam_current_organization_id()
              AND memberships.principal_id = human_identities.principal_id
        )
    )
    """,
    """
    CREATE POLICY discovery ON organizations FOR SELECT
    USING (
        iam_current_organization_id() IS NULL
        AND EXISTS (
            SELECT FROM memberships
            WHERE memberships.organization_id = organizations.id
              AND memberships.principal_id = iam_current_principal_id()
              AND memberships.status = 'active'
        )
    )
    """,
    """
    CREATE POLICY tenant ON organizations FOR SELECT
    USING (id = iam_current_organization_id() AND iam_current_role() IS NOT NULL)
    """,
    """
    CREATE POLICY tenant_update ON organizations FOR UPDATE
    USING (id = iam_current_organization_id() AND iam_current_role() IN ('owner', 'admin'))
    """,
    """
    CREATE POLICY discovery ON memberships FOR SELECT
    USING (iam_current_organization_id() IS NULL AND principal_id = iam_current_principal_id())
    """,
    """
    CREATE POLICY tenant ON memberships FOR SELECT
    USING (organization_id = iam_current_organization_id())
    """,
    """
    CREATE POLICY tenant_update ON memberships FOR UPDATE
    USING (
        organization_id = iam_current_organization_id()
        AND (
            iam_current_role() = 'owner'
            OR (iam_current_role() = 'admin' AND memberships.role <> 'owner')
        )
    )
    """,
)

FUNCTION_NAMES = "iam_current_principal_id, iam_current_organization_id, iam_current_role"
GRANTS = (
    "GRANT USAGE ON SCHEMA public TO navis_runtime",
    f"REVOKE EXECUTE ON FUNCTION {FUNCTION_NAMES} FROM PUBLIC",
    f"GRANT EXECUTE ON FUNCTION {FUNCTION_NAMES} TO navis_runtime",
    f"GRANT SELECT ON {', '.join(TABLES)} TO navis_runtime",
    "GRANT UPDATE (name) ON organizations TO navis_runtime",
    "GRANT UPDATE (role, status) ON memberships TO navis_runtime",
)


def upgrade() -> None:
    op.create_table(
        "principals",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind IN ('human', 'agent')", name=op.f("ck_principals_kind")),
        sa.CheckConstraint("status IN ('active', 'disabled')", name=op.f("ck_principals_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_principals")),
        sa.UniqueConstraint("id", "kind", name=op.f("uq_principals_id_kind")),
    )
    op.create_table(
        "human_identities",
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.CheckConstraint("kind = 'human'", name=op.f("ck_human_identities_kind")),
        sa.ForeignKeyConstraint(
            ["principal_id", "kind"],
            ["principals.id", "principals.kind"],
            name=op.f("fk_human_identities_principal_id_kind_principals"),
        ),
        sa.PrimaryKeyConstraint("principal_id", name=op.f("pk_human_identities")),
    )
    op.create_table(
        "organizations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind IN ('personal', 'shared')", name=op.f("ck_organizations_kind")),
        sa.CheckConstraint(r"name ~ '\S'", name=op.f("ck_organizations_name")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
    )
    op.create_table(
        "memberships",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('owner', 'admin', 'member')", name=op.f("ck_memberships_role")
        ),
        sa.CheckConstraint("status IN ('active', 'suspended')", name=op.f("ck_memberships_status")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_memberships_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"],
            ["human_identities.principal_id"],
            name=op.f("fk_memberships_principal_id_human_identities"),
        ),
        sa.PrimaryKeyConstraint("organization_id", "principal_id", name=op.f("pk_memberships")),
    )
    op.create_index(
        op.f("ix_memberships_principal_id_organization_id"),
        "memberships",
        ["principal_id", "organization_id"],
    )

    # In one message: each statement would wait for a round trip of its own while it holds locks.
    statements = (
        *(
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY"
            for table in TABLES
        ),
        *CONTEXT_FUNCTIONS,
        *POLICIES,
        *GRANTS,
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def downgrade() -> None:
    statements = (
        "REVOKE USAGE ON SCHEMA public FROM navis_runtime",
        # Policies keep the tables and functions that they mention from being dropped.
        "DROP POLICY discovery ON organizations",
        "DROP POLICY tenant ON principals",
        "DROP FUNCTION iam_current_role CASCADE",
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})
    for table in reversed(TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION iam_current_principal_id, iam_current_organization_id")
