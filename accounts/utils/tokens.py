from django.contrib.auth.hashers import make_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.crypto import salted_hmac
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)


def blacklist_user_tokens(user):
    """Revoke every outstanding refresh token of the user."""
    tokens = OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True)
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=token) for token in tokens],
        ignore_conflicts=True,
    )


def placeholder_password_hash(email, password):
    """
    Same salt for every placeholder of an email, so a failed login can match any
    number of them with a single hash and always costs the same.
    """
    salt = salted_hmac("accounts.placeholder", email).hexdigest()[:22]
    return make_password(password, salt=salt)


class AccountTokenGenerator(PasswordResetTokenGenerator):
    """
    Set-password links also die when the user is disabled or re-invited.
    Fields are appended only when set, so other users' links stay valid.
    """

    def _make_hash_value(self, user, timestamp):
        value = super()._make_hash_value(user, timestamp)
        if user.disabled_at:
            value += f"|disabled:{user.disabled_at.isoformat()}"
        if user.invite_sent_at:
            value += f"|invited:{user.invite_sent_at.isoformat()}"
        return value


account_token_generator = AccountTokenGenerator()
