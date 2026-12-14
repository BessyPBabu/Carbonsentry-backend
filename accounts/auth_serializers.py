import logging

from django.contrib.auth import authenticate
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework.exceptions import APIException, AuthenticationFailed

from .models import Organization, User
from .utils.tokens import placeholder_password_hash


logger = logging.getLogger("accounts.auth")


class OrganizationNotVerified(APIException):
    status_code = 403


def _not_verified(email):
    return OrganizationNotVerified({
        "error": "Organization not verified",
        "message": "Please verify your organization email address before logging in.",
        "email": email,
    })


def _reject_credentials(email, password):
    """
    A repeat registration with an existing email must look like a new one: its
    password gets the same "not verified" answer a new admin would get.
    """
    # exactly one hash, whether or not any placeholder exists
    reserved = Organization.objects.filter(
        primary_email=email,
        is_verified=False,
        reserved_password=placeholder_password_hash(email, password),
    )
    if reserved.exists():
        raise _not_verified(email)
    raise AuthenticationFailed("Invalid email or password")


class EmailTokenObtainPairSerializer(TokenObtainPairSerializer):
    username_field = "email"

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        
        token['role'] = user.role
        token['organization_id'] = str(user.organization_id)
        return token

    def validate(self, attrs):
        email = attrs.get("email", "").lower().strip()
        password = attrs.get("password")

        # Verify the password before revealing anything about the account.
        # authenticate() cannot be used first: it also rejects inactive users.
        candidate = User.objects.select_related("organization").filter(email=email).first()
        if candidate is None:
            User().set_password(password)  # same hashing cost as a real account
            _reject_credentials(email, password)
        if not candidate.check_password(password):
            _reject_credentials(email, password)

        if not candidate.organization.is_verified:
            logger.warning(
                "login_blocked.org_not_verified | email=%s org_id=%s",
                email, candidate.organization_id,
            )
            raise _not_verified(candidate.organization.primary_email)

        if not candidate.is_active:
            raise AuthenticationFailed("This account has been disabled. Contact your administrator.")

        user = authenticate(
            request=self.context.get("request"),
            username=email,
            password=password,
        )

        if not user:
            raise AuthenticationFailed("Invalid email or password")

        data = super().validate({
            "email": email,
            "password": password,
        })

        data["role"] = user.role
        data["must_change_password"] = user.must_change_password
        data["organization_id"] = str(user.organization_id)
        return data
