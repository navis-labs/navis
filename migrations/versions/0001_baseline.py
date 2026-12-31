"""Baseline

Starts the migration history. It creates nothing: the platform has no tables of its
own, and each module adds its schema in later revisions.

Revision ID: 0001_baseline
Revises:
Created: 2026-12-12 00:00:00+00:00
"""

revision: str = "0001_baseline"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
