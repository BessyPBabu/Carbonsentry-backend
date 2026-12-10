from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS
from rest_framework_simplejwt.authentication import JWTAuthentication

# Reachable by a user who still has to change their password
ALLOWED_PREFIXES = (
    "/api/accounts/auth/",
    "/api/accounts/organizations/register/",
    "/api/accounts/organizations/verify-email/",
    "/api/accounts/organizations/resend-verification/",
)
ALLOWED_READ_PATHS = (
    "/api/accounts/users/me/",
    "/api/accounts/organizations/me/",
)


class PasswordChangeEnforcingJWTAuthentication(JWTAuthentication):
    """
    Enforced at authentication time because views that declare their own
    permission_classes bypass DEFAULT_PERMISSION_CLASSES.
    """

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None or not result[0].must_change_password:
            return result

        path = request.path_info
        if path.startswith(ALLOWED_PREFIXES) or (
            request.method in SAFE_METHODS and path in ALLOWED_READ_PATHS
        ):
            return result

        raise PermissionDenied("You must change your password before continuing.")
