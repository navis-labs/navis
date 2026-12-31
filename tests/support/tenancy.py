"""A table of two organizations that exists only in tests."""

from typing import LiteralString
from uuid import UUID

TENANT_A = UUID("aaaaaaaa-0000-4000-8000-000000000000")
TENANT_B = UUID("bbbbbbbb-0000-4000-8000-000000000000")
TENANT_NOTES = [(TENANT_A, 1, "a1"), (TENANT_A, 2, "a2"), (TENANT_B, 3, "b1")]

# NULL in a new connection, but empty in one where an earlier transaction has set it.
CURRENT_ORGANIZATION: LiteralString = (
    "NULLIF(current_setting('navis.organization_id', true), '')::uuid"
)

CREATE_TENANT_NOTES: LiteralString = f"""
CREATE TABLE tenant_notes (
    organization_id uuid NOT NULL,
    id int NOT NULL,
    body text NOT NULL,
    PRIMARY KEY (organization_id, id)
);
ALTER TABLE tenant_notes ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON tenant_notes
    USING (organization_id = {CURRENT_ORGANIZATION})
    WITH CHECK (organization_id = {CURRENT_ORGANIZATION});
"""
