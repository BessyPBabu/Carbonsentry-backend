"""Regression tests for the auth / organization fixes (branch fix/auth-org)."""
import re
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import mail
from django.core.cache import cache
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Organization, User
from accounts.utils.email_verification import hash_token
from communication.routing import websocket_urlpatterns
from communication.services import issue_ws_ticket
from vendors.models import Industry, Vendor

LOGIN_URL = "/api/accounts/auth/login/"
REFRESH_URL = "/api/accounts/auth/token/refresh/"
FORGOT_URL = "/api/accounts/auth/password/forgot/"
RESET_URL = "/api/accounts/auth/password/reset/"
CHANGE_URL = "/api/accounts/auth/password/change/"
REGISTER_URL = "/api/accounts/organizations/register/"
RESEND_URL = "/api/accounts/organizations/resend-verification/"
VERIFY_URL = "/api/accounts/organizations/verify-email/"
ORG_ME_URL = "/api/accounts/organizations/me/"
ME_URL = "/api/accounts/users/me/"
USERS_URL = "/api/accounts/users/"
ADD_URL = "/api/accounts/users/add/"
VENDORS_URL = "/api/vendors/"

SEND_MAIL = "accounts.utils.email_verification.send_mail"
GOOD_PASSWORD = "Zebra!Quartz7Lamp"
# Satisfies the custom strength rules but is on Django's common-password list
COMMON_PASSWORD = "P@ssw0rd"

REGISTER_PAYLOAD = {
    "name": "Fresh Org",
    "industry": "Technology",
    "country": "India",
    "admin_email": "founder@freshorg.com",
    "password": GOOD_PASSWORD,
}


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


def user_url(user):
    return f"{USERS_URL}{user.id}/"


def admin_reset_url(user):
    return f"{USERS_URL}{user.id}/reset-password/"


def reset_payload(user, password=GOOD_PASSWORD):
    return {
        "uid": urlsafe_base64_encode(force_bytes(user.id)),
        "token": PasswordResetTokenGenerator().make_token(user),
        "password": password,
    }


def make_user(org, email, **extra):
    extra.setdefault("role", User.Role.OFFICER)
    extra.setdefault("is_active", True)
    return User.objects.create_user(
        email=email, password="Member@1234", organization=org, **extra
    )


@pytest.fixture
def invitee(verified_org):
    return User.objects.create_user(
        email="invitee@testcorp.com",
        password=None,
        role=User.Role.PENDING,
        intended_role=User.Role.OFFICER,
        organization=verified_org,
        is_active=True,
        must_change_password=True,
    )


# ── 1, 2: admin password reset ────────────────────────────────────────────────

@pytest.mark.django_db
class TestAdminPasswordReset:

    def test_admin_reset_active_user_stays_active(self, admin_client, officer_user):
        res = admin_client.post(admin_reset_url(officer_user))

        officer_user.refresh_from_db()
        assert res.status_code == 200
        assert officer_user.is_active is True

    def test_admin_reset_pending_invitee_stays_pending(self, admin_client, invitee):
        res = admin_client.post(admin_reset_url(invitee))

        invitee.refresh_from_db()
        assert res.status_code == 200
        assert (invitee.role, invitee.is_active) == (User.Role.PENDING, True)

    def test_admin_reset_email_failure_is_reported_and_keeps_password(
        self, admin_client, officer_user
    ):
        with patch(SEND_MAIL, side_effect=OSError("smtp down")):
            res = admin_client.post(admin_reset_url(officer_user))

        officer_user.refresh_from_db()
        assert res.status_code == 200
        assert res.data["email_status"] == "failed"
        assert officer_user.check_password("Officer@1234")
        assert officer_user.must_change_password is False


# ── 3, 11: registration ───────────────────────────────────────────────────────

@pytest.mark.django_db
class TestRegistration:

    def test_register_smtp_failure_still_returns_201(self, anon_client):
        with patch(SEND_MAIL, side_effect=OSError("smtp down")):
            res = anon_client.post(REGISTER_URL, REGISTER_PAYLOAD)

        assert res.status_code == 201
        assert "email_sent" not in res.data

    def test_register_duplicate_email_is_indistinguishable_from_new(
        self, anon_client, admin_user
    ):
        fresh = anon_client.post(REGISTER_URL, REGISTER_PAYLOAD)

        duplicate = anon_client.post(
            REGISTER_URL,
            {**REGISTER_PAYLOAD, "name": "Another Org", "admin_email": admin_user.email},
        )

        assert duplicate.status_code == fresh.status_code == 201
        assert {**duplicate.data, "email": None} == {**fresh.data, "email": None}
        assert not Organization.objects.get(name="Another Org").users.exists()


# ── 4: resend verification ────────────────────────────────────────────────────

@pytest.fixture
def pending_org(unverified_org):
    """Unverified organization with its admin, registered three days ago."""
    User.objects.create_user(
        email="admin@unverified.com",
        password="Admin@1234",
        role=User.Role.ADMIN,
        organization=unverified_org,
        is_active=False,
    )
    Organization.objects.filter(pk=unverified_org.pk).update(
        created_at=timezone.now() - timedelta(days=3)
    )
    return unverified_org


def emailed_token():
    return re.search(r"/verify-email/([\w-]+)", mail.outbox[-1].body).group(1)


@pytest.mark.django_db
class TestResendVerification:

    def test_resend_old_org_new_token_verifies(self, anon_client, pending_org):
        res = anon_client.post(RESEND_URL, {"email": "admin@unverified.com"})

        assert res.status_code == 200
        verify = anon_client.get(f"{VERIFY_URL}{emailed_token()}/")
        pending_org.refresh_from_db()
        assert verify.status_code == 200
        assert pending_org.is_verified is True

    def test_resend_invalidates_previous_token(self, anon_client, pending_org):
        anon_client.post(RESEND_URL, {"email": "admin@unverified.com"})
        pending_org.refresh_from_db()

        res = anon_client.get(f"{VERIFY_URL}{pending_org._raw_token}/")

        assert pending_org.email_verification_token != hash_token(pending_org._raw_token)
        assert res.status_code == 400
        pending_org.refresh_from_db()
        assert pending_org.is_verified is False

    def test_verify_link_older_than_24h_since_sent_is_rejected(
        self, anon_client, pending_org
    ):
        anon_client.post(RESEND_URL, {"email": "admin@unverified.com"})
        token = emailed_token()
        Organization.objects.filter(pk=pending_org.pk).update(
            created_at=timezone.now(),
            email_verification_sent_at=timezone.now() - timedelta(hours=25),
        )

        res = anon_client.get(f"{VERIFY_URL}{token}/")

        assert res.status_code == 400
        assert res.data["error"] == "Verification link expired"

    @pytest.mark.parametrize("email", ["nobody@example.com", "admin@testcorp.com"])
    def test_resend_unknown_or_verified_email_returns_same_response(
        self, anon_client, pending_org, admin_user, email
    ):
        eligible = anon_client.post(RESEND_URL, {"email": "admin@unverified.com"})
        mail.outbox = []

        res = anon_client.post(RESEND_URL, {"email": email})

        assert (res.status_code, res.data) == (eligible.status_code, eligible.data)
        assert res.status_code == 200
        assert mail.outbox == []


# ── 5, 6: login ───────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestLogin:

    def test_login_wrong_password_unverified_org_returns_401_without_email(
        self, anon_client, unverified_org
    ):
        make_user(unverified_org, "staff@unverified.com", is_active=False)

        res = anon_client.post(
            LOGIN_URL, {"email": "staff@unverified.com", "password": "Wrong@9999"}
        )

        assert res.status_code == 401
        assert "admin@unverified.com" not in str(res.data)

    def test_login_null_email_returns_client_error(self, anon_client):
        res = anon_client.post(
            LOGIN_URL, {"email": None, "password": "Whatever@1"}, format="json"
        )

        assert res.status_code == 400

    def test_login_disabled_account_right_password_says_disabled(
        self, anon_client, inactive_user
    ):
        res = anon_client.post(
            LOGIN_URL, {"email": inactive_user.email, "password": "Inactive@1234"}
        )

        assert res.status_code == 401
        assert "disabled" in str(res.data["detail"]).lower()

    def test_login_disabled_account_wrong_password_is_generic(
        self, anon_client, inactive_user
    ):
        res = anon_client.post(
            LOGIN_URL, {"email": inactive_user.email, "password": "Wrong@9999"}
        )

        assert res.status_code == 401
        assert res.data["detail"] == "Invalid email or password"


# ── 7, 8, 13: forgot / reset by link ──────────────────────────────────────────

@pytest.mark.django_db
class TestForgotAndReset:

    @pytest.mark.parametrize("email", ["officer@testcorp.com", "nobody@example.com"])
    def test_forgot_password_response_does_not_depend_on_account(
        self, anon_client, officer_user, email
    ):
        res = anon_client.post(FORGOT_URL, {"email": email})

        assert res.status_code == 200
        assert res.data == {
            "message": "If an account exists with this email, you will receive a reset link"
        }

    def test_forgot_password_send_failure_returns_same_response(
        self, anon_client, officer_user
    ):
        with patch(SEND_MAIL, side_effect=OSError("smtp down")):
            res = anon_client.post(FORGOT_URL, {"email": officer_user.email})

        assert res.status_code == 200
        assert res.data == {
            "message": "If an account exists with this email, you will receive a reset link"
        }

    def test_reset_link_deactivated_user_stays_inactive(self, anon_client, inactive_user):
        res = anon_client.post(RESET_URL, reset_payload(inactive_user))

        inactive_user.refresh_from_db()
        assert res.status_code == 400
        assert inactive_user.is_active is False

    @pytest.mark.parametrize("age_hours, expected", [(23, 200), (25, 400)])
    def test_reset_token_age_around_24h_limit(
        self, anon_client, officer_user, age_hours, expected
    ):
        issued_at = datetime.now() - timedelta(hours=age_hours)
        with patch.object(PasswordResetTokenGenerator, "_now", return_value=issued_at):
            payload = reset_payload(officer_user)

        res = anon_client.post(RESET_URL, payload)

        assert res.status_code == expected


# ── 9: admin adds users ───────────────────────────────────────────────────────

@pytest.mark.django_db
class TestAddUser:
    PAYLOAD = {"full_name": "New Person", "email": "new@testcorp.com", "role": "officer"}

    def test_add_user_with_password_is_active(self, admin_client):
        res = admin_client.post(ADD_URL, {**self.PAYLOAD, "password": GOOD_PASSWORD})

        assert res.status_code == 201
        assert User.objects.get(email="new@testcorp.com").is_active is True

    def test_add_user_invite_failure_returns_email_status_failed(self, admin_client):
        with patch(SEND_MAIL, side_effect=OSError("smtp down")):
            res = admin_client.post(ADD_URL, self.PAYLOAD)

        assert res.status_code == 201
        assert res.data["email_status"] == "failed"


# ── 10: must-change-password enforcement ──────────────────────────────────────

@pytest.fixture
def must_change_admin_client(admin_user, anon_client):
    admin_user.must_change_password = True
    admin_user.save()
    token = RefreshToken.for_user(admin_user).access_token
    anon_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return anon_client


@pytest.mark.django_db
class TestMustChangePassword:

    @pytest.mark.parametrize("url", [VENDORS_URL, USERS_URL])
    def test_must_change_user_protected_endpoint_returns_403(
        self, must_change_admin_client, url
    ):
        res = must_change_admin_client.get(url)

        assert res.status_code == 403

    @pytest.mark.parametrize("url", [ME_URL, ORG_ME_URL])
    def test_must_change_user_profile_reads_return_200(
        self, must_change_admin_client, url
    ):
        res = must_change_admin_client.get(url)

        assert res.status_code == 200


# ── 12: Django password validators, as field errors ───────────────────────────

@pytest.mark.django_db
class TestPasswordValidators:

    def test_register_common_password_returns_field_error(self, anon_client):
        res = anon_client.post(
            REGISTER_URL, {**REGISTER_PAYLOAD, "password": COMMON_PASSWORD}
        )

        assert res.status_code == 400
        assert "common" in str(res.data["password"]).lower()

    def test_reset_common_password_returns_field_error(self, anon_client, officer_user):
        res = anon_client.post(RESET_URL, reset_payload(officer_user, COMMON_PASSWORD))

        assert res.status_code == 400
        assert "common" in str(res.data["password"]).lower()

    def test_change_common_password_returns_field_error(self, officer_client):
        res = officer_client.post(
            CHANGE_URL,
            {"current_password": "Officer@1234", "new_password": COMMON_PASSWORD},
        )

        assert res.status_code == 400
        assert "common" in str(res.data["new_password"]).lower()

    def test_add_user_common_password_returns_field_error(self, admin_client):
        res = admin_client.post(
            ADD_URL, {**TestAddUser.PAYLOAD, "password": COMMON_PASSWORD}
        )

        assert res.status_code == 400
        assert "common" in str(res.data["password"]).lower()

    def test_edit_user_common_password_returns_field_error(
        self, admin_client, officer_user
    ):
        res = admin_client.patch(user_url(officer_user), {"password": COMMON_PASSWORD})

        assert res.status_code == 400
        assert "common" in str(res.data["password"]).lower()


# ── 14: refresh tokens revoked on password change by someone else ─────────────

@pytest.mark.django_db
class TestRefreshTokenRevocation:

    def _assert_revoked(self, client, refresh):
        # check the blacklist itself: a 401 alone could come from deactivation
        assert BlacklistedToken.objects.filter(token__jti=refresh["jti"]).exists()
        client.credentials()
        res = client.post(REFRESH_URL, {"refresh": str(refresh)})
        assert res.status_code == 401

    def test_reset_by_link_blacklists_refresh_token(self, anon_client, officer_user):
        refresh = RefreshToken.for_user(officer_user)

        res = anon_client.post(RESET_URL, reset_payload(officer_user))

        assert res.status_code == 200
        self._assert_revoked(anon_client, refresh)

    def test_admin_reset_blacklists_refresh_token(self, admin_client, officer_user):
        refresh = RefreshToken.for_user(officer_user)

        res = admin_client.post(admin_reset_url(officer_user))

        assert res.status_code == 200
        self._assert_revoked(admin_client, refresh)

    def test_admin_edit_password_blacklists_refresh_token(
        self, admin_client, officer_user
    ):
        refresh = RefreshToken.for_user(officer_user)

        res = admin_client.patch(user_url(officer_user), {"password": GOOD_PASSWORD})

        assert res.status_code == 200
        self._assert_revoked(admin_client, refresh)


# ── 15: admin cannot lock themselves out ──────────────────────────────────────

@pytest.mark.django_db
class TestAdminSelfProtection:

    @pytest.mark.parametrize(
        "field, value", [("is_active", False), ("role", "officer")]
    )
    def test_admin_self_deactivate_or_demote_returns_400(
        self, admin_client, admin_user, field, value
    ):
        res = admin_client.patch(user_url(admin_user), {field: value}, format="json")

        admin_user.refresh_from_db()
        assert res.status_code == 400
        assert field in res.data
        assert admin_user.is_active is True
        assert admin_user.role == User.Role.ADMIN

    def test_admin_self_edit_with_unchanged_role_succeeds(
        self, admin_client, admin_user
    ):
        res = admin_client.patch(
            user_url(admin_user), {"full_name": "Renamed Admin", "role": "admin"}
        )

        assert res.status_code == 200

    def test_admin_self_delete_returns_400(self, admin_client, admin_user):
        res = admin_client.delete(user_url(admin_user))

        assert res.status_code == 400
        assert User.objects.filter(pk=admin_user.pk).exists()


# ── 16: user list filters ─────────────────────────────────────────────────────

@pytest.fixture
def user_directory(admin_user, verified_org):
    other_org = Organization.objects.create(
        name="Other Corp",
        industry="Technology",
        country="India",
        primary_email="admin@other.com",
        is_verified=True,
    )
    make_user(verified_org, "zed@testcorp.com", full_name="Zed")
    make_user(verified_org, "bob@testcorp.com", full_name="Bob", role=User.Role.VIEWER)
    make_user(verified_org, "carl@testcorp.com", full_name="Carl", is_active=False)
    make_user(other_org, "eve@other.com", full_name="Eve")
    make_user(other_org, "mal@other.com", full_name="Mal", role=User.Role.VIEWER,
              is_active=False)


@pytest.mark.django_db
class TestUserListFilters:

    @pytest.mark.parametrize(
        "params, expected",
        [
            ({"role": "viewer"}, {"bob@testcorp.com"}),
            ({"status": "inactive"}, {"carl@testcorp.com"}),
            (
                {"status": "active", "role": "officer"},
                {"zed@testcorp.com"},
            ),
        ],
    )
    def test_user_list_filter_returns_only_matching_own_org_users(
        self, admin_client, user_directory, params, expected
    ):
        res = admin_client.get(USERS_URL, params)

        assert {u["email"] for u in res.data["results"]} == expected

    @pytest.mark.parametrize("ordering", ["full_name", "email"])
    def test_user_list_ordering_sorts_own_org_users(
        self, admin_client, user_directory, ordering
    ):
        res = admin_client.get(USERS_URL, {"ordering": ordering})

        values = [u[ordering] for u in res.data["results"]]
        assert values == sorted(values)
        assert len(values) == 4


# ── 17: chat WebSocket authentication ─────────────────────────────────────────

@pytest.fixture
def chat_vendor(verified_org):
    industry = Industry.objects.create(name="Technology")
    return Vendor.objects.create(
        organization=verified_org, name="Chat Vendor", industry=industry,
        country="India", contact_email="chat@vendor.com",
    )


def ws_connect(user, vendor):
    """Return (accepted, close_code) for an officer-style ticket connection."""
    ticket = issue_ws_ticket(user, vendor)

    async def run():
        communicator = WebsocketCommunicator(
            URLRouter(websocket_urlpatterns), f"/ws/chat/{vendor.id}/?ticket={ticket}"
        )
        accepted, detail = await communicator.connect()
        if accepted:
            await communicator.disconnect()
        return accepted, detail

    return async_to_sync(run)()


@pytest.mark.django_db(transaction=True)
class TestChatConsumerJwt:

    def test_ws_connect_active_user_is_accepted(self, officer_user, chat_vendor):
        accepted, _ = ws_connect(officer_user, chat_vendor)

        assert accepted is True

    @pytest.mark.parametrize(
        "field, value", [("is_active", False), ("must_change_password", True)]
    )
    def test_ws_connect_blocked_user_closes_4001(
        self, officer_user, chat_vendor, field, value
    ):
        setattr(officer_user, field, value)
        officer_user.save()

        accepted, close_code = ws_connect(officer_user, chat_vendor)

        assert (accepted, close_code) == (False, 4001)


# ── 18, 19: forced password change tokens and refresh endpoint ────────────────

CHANGE_PAYLOAD = {"current_password": "Officer@1234", "new_password": GOOD_PASSWORD}


@pytest.mark.django_db
class TestPasswordChangeTokens:

    def test_change_password_blacklists_earlier_refresh_tokens(
        self, officer_client, officer_user, anon_client
    ):
        earlier = RefreshToken.for_user(officer_user)

        res = officer_client.post(CHANGE_URL, CHANGE_PAYLOAD)

        assert res.status_code == 200
        refreshed = anon_client.post(REFRESH_URL, {"refresh": str(earlier)})
        assert refreshed.status_code == 401

    def test_change_password_returns_usable_token_pair(
        self, officer_client, anon_client
    ):
        res = officer_client.post(CHANGE_URL, CHANGE_PAYLOAD)

        refreshed = anon_client.post(REFRESH_URL, {"refresh": res.data["refresh"]})
        anon_client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")
        me = anon_client.get(ME_URL)
        assert refreshed.status_code == 200
        assert me.status_code == 200

    def test_refresh_for_deleted_user_returns_401(self, anon_client, officer_user):
        refresh = RefreshToken.for_user(officer_user)
        officer_user.delete()
        anon_client.raise_request_exception = False

        res = anon_client.post(REFRESH_URL, {"refresh": str(refresh)})

        assert res.status_code == 401
