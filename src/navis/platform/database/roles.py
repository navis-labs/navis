"""Whether the database login is safe for requests, as decided in ADR 0006."""

# False if the login, or any role it belongs to, could bypass row-level security: directly, by
# creating another role, or as the owner of an object.
LOGIN_IS_RESTRICTED = """
NOT EXISTS (
    SELECT FROM pg_roles AS held
    WHERE pg_has_role(session_user, held.oid, 'MEMBER')
      AND (held.rolsuper OR held.rolbypassrls OR held.rolcreaterole OR held.rolcreatedb
           OR held.rolreplication OR starts_with(held.rolname::text, 'pg_')
           OR EXISTS (SELECT FROM pg_shdepend
                      WHERE refclassid = 'pg_authid'::regclass
                        AND refobjid = held.oid AND deptype = 'o'))
)
"""


class UnsafeDatabaseRoleError(Exception):
    """The login has more privileges than requests need."""

    def __init__(self) -> None:
        super().__init__("the database login could bypass row-level security")
