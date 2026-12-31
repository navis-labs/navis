"""Invitations, and the security events of onboarding and ownership

Revision ID: 0005_invitations
Revises: 0004_organization_management
Created: 2026-12-29 00:00:00+00:00
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0005_invitations"
down_revision: str | None = "0004_organization_management"
branch_labels: str | None = None
depends_on: str | None = None

EARLIER_ACTIONS = "'organization.created', 'organization.updated', 'membership.updated'"
ACTIONS = (
    f"{EARLIER_ACTIONS}, 'membership.created', 'ownership.transferred', "
    "'invitation.created', 'invitation.accepted', 'invitation.revoked'"
)
MANAGES_INVITATIONS = (
    "organization_id = iam_current_organization_id() AND iam_current_role() IN ('owner', 'admin')"
)
HOLDS_INVITATION = "digest = iam_current_credential() AND expires_at > now()"

POLICIES = (
    f"CREATE POLICY tenant ON invitations FOR SELECT USING ({MANAGES_INVITATIONS})",
    f"CREATE POLICY tenant_delete ON invitations FOR DELETE USING ({MANAGES_INVITATIONS})",
    f"""
    CREATE POLICY tenant_insert ON invitations FOR INSERT
    WITH CHECK ({MANAGES_INVITATIONS} AND invited_by = iam_current_principal_id())
    """,
    # Whoever presents the token is not a member yet, and sees this one invitation.
    f"CREATE POLICY holder ON invitations FOR SELECT USING ({HOLDS_INVITATION})",
    # Lets them lock it, which PostgreSQL treats as an update, but not change it.
    f"""
    CREATE POLICY holder_lock ON invitations FOR UPDATE
    USING ({HOLDS_INVITATION}) WITH CHECK (false)
    """,
    f"CREATE POLICY holder_delete ON invitations FOR DELETE USING ({HOLDS_INVITATION})",
    """
    CREATE POLICY invited ON memberships FOR INSERT
    WITH CHECK (
        organization_id = iam_current_organization_id()
        AND principal_id = iam_current_principal_id()
        AND status = 'active'
        AND EXISTS (
            SELECT FROM invitations
            WHERE invitations.digest = iam_current_credential()
              AND invitations.expires_at > now()
              AND invitations.organization_id = memberships.organization_id
              AND invitations.role = memberships.role
              AND COALESCE(invitations.recipient_id, memberships.principal_id)
                  = memberships.principal_id
        )
    )
    """,
)
GRANTS = (
    "GRANT SELECT, DELETE, UPDATE (expires_at), "
    "INSERT (organization_id, digest, email, recipient_id, role, invited_by, expires_at) "
    "ON invitations TO navis_runtime",
    "GRANT INSERT (verified_email_digest) ON browser_sessions TO navis_runtime",
    "GRANT INSERT (invitation_id) ON security_events TO navis_runtime",
)


def upgrade() -> None:
    op.create_table(
        "invitations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("email", sa.String(254), nullable=True),
        sa.Column("recipient_id", sa.Uuid(), nullable=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("invited_by", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "num_nonnulls(email, recipient_id) = 1", name=op.f("ck_invitations_one_recipient")
        ),
        sa.CheckConstraint("role <> 'owner'", name=op.f("ck_invitations_not_owner")),
        sa.CheckConstraint(
            "role IN ('owner', 'admin', 'member')", name=op.f("ck_invitations_role")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invited_by"],
            ["memberships.organization_id", "memberships.principal_id"],
            name=op.f("fk_invitations_organization_id_invited_by_memberships"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitations")),
        sa.UniqueConstraint("digest", name=op.f("uq_invitations_digest")),
        sa.UniqueConstraint(
            "organization_id", "email", name=op.f("uq_invitations_organization_id_email")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "recipient_id",
            name=op.f("uq_invitations_organization_id_recipient_id"),
        ),
    )
    op.create_index(
        op.f("ix_invitations_organization_id_id"), "invitations", ["organization_id", "id"]
    )
    op.add_column(
        "browser_sessions", sa.Column("verified_email_digest", sa.LargeBinary(), nullable=True)
    )
    op.add_column("security_events", sa.Column("invitation_id", sa.Uuid(), nullable=True))
    _replace_actions(ACTIONS)

    # In one message: each statement would wait for a round trip of its own while it holds locks.
    statements = (
        "ALTER TABLE invitations ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
        *POLICIES,
        *GRANTS,
    )
    op.execute(";\n".join(statements), execution_options={"no_parameters": True})


def downgrade() -> None:
    """Fails if an event of a new kind was recorded, so that no history is lost by accident."""
    _replace_actions(EARLIER_ACTIONS)
    op.drop_column("security_events", "invitation_id")
    op.drop_column("browser_sessions", "verified_email_digest")
    op.execute("DROP POLICY invited ON memberships")
    op.drop_table("invitations")


def _replace_actions(allowed: str) -> None:
    name = op.f("ck_security_events_action")
    op.drop_constraint(name, "security_events", type_="check")
    op.create_check_constraint(name, "security_events", f"action IN ({allowed})")
