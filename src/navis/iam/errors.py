from http import HTTPStatus
from types import MappingProxyType

from navis.platform.errors import AppError


class OrganizationAccessDeniedError(AppError):
    """Deliberately does not say whether the organization exists."""

    status = HTTPStatus.FORBIDDEN
    code = "organization_access_denied"

    def __init__(self) -> None:
        super().__init__("You do not have access to this organization.")


class PermissionDeniedError(AppError):
    status = HTTPStatus.FORBIDDEN
    code = "permission_denied"

    def __init__(self) -> None:
        super().__init__("Your role does not allow this action.")


class MemberNotFoundError(AppError):
    status = HTTPStatus.NOT_FOUND
    code = "member_not_found"

    def __init__(self) -> None:
        super().__init__("This organization has no such member.")


class LastOwnerError(AppError):
    status = HTTPStatus.CONFLICT
    code = "last_owner"

    def __init__(self) -> None:
        super().__init__("An organization must keep at least one active owner.")


class AuthenticationRequiredError(AppError):
    """Also for an expired session and a disabled account, which look the same from outside."""

    status = HTTPStatus.UNAUTHORIZED
    code = "authentication_required"

    def __init__(self) -> None:
        super().__init__("Log in to continue.")


class InvalidLoginError(AppError):
    status = HTTPStatus.BAD_REQUEST
    code = "invalid_login"

    def __init__(self) -> None:
        super().__init__("This login failed, expired or was already used. Start again.")


class AccountDisabledError(AppError):
    status = HTTPStatus.FORBIDDEN
    code = "account_disabled"

    def __init__(self) -> None:
        super().__init__("This account is disabled.")


class UntrustedOriginError(AppError):
    status = HTTPStatus.FORBIDDEN
    code = "untrusted_origin"

    def __init__(self) -> None:
        super().__init__("This request did not come from a trusted page.")


class LoginNotConfiguredError(AppError):
    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "login_not_configured"

    def __init__(self) -> None:
        super().__init__("Login is not configured on this server.")


class IdentityProviderUnavailableError(AppError):
    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "identity_provider_unavailable"

    def __init__(self) -> None:
        super().__init__("The login provider is not available. Try again later.")


class OrganizationCreationDeniedError(AppError):
    status = HTTPStatus.FORBIDDEN
    code = "organization_creation_denied"

    def __init__(self) -> None:
        super().__init__("You may not create organizations on this server.")


class AlreadyInvitedError(AppError):
    status = HTTPStatus.CONFLICT
    code = "already_invited"

    def __init__(self) -> None:
        super().__init__("This person already has an invitation. Revoke it to send another.")


class AlreadyMemberError(AppError):
    status = HTTPStatus.CONFLICT
    code = "already_member"

    def __init__(self) -> None:
        super().__init__("This person is already a member of the organization.")


class MembershipRemovedError(AppError):
    status = HTTPStatus.CONFLICT
    code = "membership_removed"

    def __init__(self) -> None:
        super().__init__("This person was removed from the organization and cannot join it again.")


class InvitationNotFoundError(AppError):
    status = HTTPStatus.NOT_FOUND
    code = "invitation_not_found"

    def __init__(self) -> None:
        super().__init__("This organization has no such invitation.")


class InvalidInvitationError(AppError):
    status = HTTPStatus.BAD_REQUEST
    code = "invalid_invitation"

    def __init__(self) -> None:
        super().__init__(
            "This invitation is not valid, has expired, or was already used or revoked."
        )


class VerifiedEmailRequiredError(AppError):
    status = HTTPStatus.FORBIDDEN
    code = "verified_email_required"

    def __init__(self) -> None:
        super().__init__(
            "Your login provider did not confirm your email address. "
            "Log in again, or ask for an invitation to your user ID."
        )


class WrongRecipientError(AppError):
    status = HTTPStatus.FORBIDDEN
    code = "wrong_recipient"

    def __init__(self) -> None:
        super().__init__("This invitation is for someone else.")


class MemberNotEligibleError(AppError):
    status = HTTPStatus.CONFLICT
    code = "member_not_eligible"

    def __init__(self) -> None:
        super().__init__("Only another active member with an enabled account can become an owner.")


class InvalidCredentialError(AppError):
    status = HTTPStatus.UNAUTHORIZED
    code = "invalid_credential"
    headers = MappingProxyType({"WWW-Authenticate": "Bearer"})

    def __init__(self) -> None:
        super().__init__("This credential is not valid, has expired or was revoked.")


class AmbiguousAuthenticationError(AppError):
    status = HTTPStatus.BAD_REQUEST
    code = "ambiguous_authentication"

    def __init__(self) -> None:
        super().__init__("Send either one credential or a login session, not both.")


class AgentNotFoundError(AppError):
    status = HTTPStatus.NOT_FOUND
    code = "agent_not_found"

    def __init__(self) -> None:
        super().__init__("This organization has no such agent.")


class AgentSuspendedError(AppError):
    status = HTTPStatus.CONFLICT
    code = "agent_suspended"

    def __init__(self) -> None:
        super().__init__("This agent is suspended. Reactivate it first.")


class SponsorNotEligibleError(AppError):
    status = HTTPStatus.CONFLICT
    code = "sponsor_not_eligible"

    def __init__(self) -> None:
        super().__init__("Only an active member can be responsible for an agent.")


class CredentialNotFoundError(AppError):
    status = HTTPStatus.NOT_FOUND
    code = "credential_not_found"

    def __init__(self) -> None:
        super().__init__("There is no such credential, or it was already revoked.")


class CredentialLimitError(AppError):
    status = HTTPStatus.CONFLICT
    code = "credential_limit_reached"

    def __init__(self) -> None:
        super().__init__("Too many credentials are active. Revoke one first.")


class ScopeExceededError(AppError):
    status = HTTPStatus.CONFLICT
    code = "scope_exceeded"

    def __init__(self) -> None:
        super().__init__("A credential cannot allow more than its holder may do.")


class ProvisioningError(Exception):
    """An operator's command was refused. The message is for the operator."""


class AlreadyBootstrappedError(ProvisioningError):
    def __init__(self) -> None:
        super().__init__(
            "This deployment already has its first owner. "
            "To replace their credentials, use recover-owner."
        )


class NotRecoverableError(ProvisioningError):
    def __init__(self) -> None:
        super().__init__(
            "Only the owner whom bootstrap created can be recovered, "
            "while they are still an active owner of that organization."
        )
