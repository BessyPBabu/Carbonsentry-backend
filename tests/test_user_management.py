"""Regression tests for the user management fixes (branch fix/user-management)."""
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.hashers import MD5PasswordHasher
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Organization, User
from communication.routing import websocket_urlpatterns
from communication.services import issue_ws_ticket
from vendors.models import Industry, Vendor

LOGIN_URL = "/api/accounts/auth/login/"
FORGOT_URL = "/api/accounts/auth/password/forgot/"
RESET_URL = "/api/accounts/auth/password/reset/"
CHANGE_URL = "/api/accounts/auth/password/change/"
REGISTER_URL = "/api/accounts/organizations/register/"
RESEND_VERIFY_URL = "/api/accounts/organizations/resend-verification/"
USERS_URL = "/api/accounts/users/"
ADD_URL = "/api/accounts/users/add/"
VENDORS_URL = "/api/vendors/"

SEND_MAIL = "accounts.utils.email_verification.send_mail"
TASK_DELAY = "celery.app.task.Task.delay"
GOOD_PASSWORD = "Zebra!Quartz7Lamp"
TEMP_PASSWORD = "Temp!Quartz7Lamp"
INVITEE_EMAIL = "newhire@testcorp.com"
LINK = re.compile(r"/reset-password/([\w-]+)/([\w-]+)")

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


def resend_url(user):
    return f"{USERS_URL}{user.id}/resend-invite/"


def invite(client, **extra):
    """Add a user through the API and return the stored row."""
    payload = {"full_name": "New Hire", "email": INVITEE_EMAIL, "role": "officer", **extra}
    res = client.post(ADD_URL, payload)
    assert res.status_code == 201, res.data
    return User.objects.get(email=INVITEE_EMAIL)


def last_link():
    uid, token = LINK.search(mail.outbox[-1].body).groups()
    return {"uid": uid, "token": token}


def set_password(link, password=GOOD_PASSWORD):
    return APIClient().post(RESET_URL, {**link, "password": password})


def bearer(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client


def disable_and_enable(client, user):
    assert client.patch(user_url(user), {"is_active": False}).status_code == 200
    assert client.patch(user_url(user), {"is_active": True}).status_code == 200


@pytest.fixture
def chat_vendor(verified_org):
    industry = Industry.objects.create(name="Technology")
    return Vendor.objects.create(
        organization=verified_org, name="Acme", industry=industry,
        country="India", contact_email="ops@acme.com",
    )


def ws_communicator(ticket, vendor):
    return WebsocketCommunicator(
        URLRouter(websocket_urlpatterns), f"/ws/chat/{vendor.id}/?ticket={ticket}"
    )


# ── Invite and pending role ──────────────────────────────────────────────────

@pytest.mark.django_db
class TestInvite:

    @pytest.mark.parametrize("extra", [{}, {"password": TEMP_PASSWORD}])
    def test_add_user_any_password_option_creates_pending_account(self, admin_client, extra):
        user = invite(admin_client, **extra)

        assert (user.role, user.intended_role, user.must_change_password) == (
            "user", "officer", True,
        )

    def test_invite_email_new_user_states_role_email_and_link(self, admin_client):
        invite(admin_client, role="viewer")

        body = mail.outbox[-1].body
        assert "Role: Viewer" in body
        assert INVITEE_EMAIL in body
        assert LINK.search(body)

    def test_invite_email_delivered_sets_status_sent(self, admin_client):
        user = invite(admin_client)

        assert user.email_status == "sent"

    def test_invite_email_smtp_failure_sets_status_failed(self, admin_client):
        with patch(SEND_MAIL, side_effect=OSError("smtp down")):
            user = invite(admin_client)

        assert user.email_status == "failed"

    def test_set_password_link_pending_user_confirms_intended_role(self, admin_client):
        user = invite(admin_client)
        role_before = user.role

        res = set_password(last_link())

        user.refresh_from_db()
        assert res.status_code == 200
        assert (role_before, user.role) == ("user", "officer")

    def test_set_password_link_rejected_password_does_not_promote(self, admin_client):
        user = invite(admin_client)

        res = set_password(last_link(), password="abc")

        user.refresh_from_db()
        assert res.status_code == 400
        assert user.role == "user"

    def test_forced_change_pending_user_confirms_intended_role(self, admin_client):
        user = invite(admin_client, password=TEMP_PASSWORD)
        role_before = user.role

        res = bearer(user).post(
            CHANGE_URL, {"current_password": TEMP_PASSWORD, "new_password": GOOD_PASSWORD}
        )

        user.refresh_from_db()
        assert res.status_code == 200
        assert (role_before, user.role) == ("user", "officer")

    def test_forced_change_rejected_password_does_not_promote(self, admin_client):
        user = invite(admin_client, password=TEMP_PASSWORD)

        res = bearer(user).post(
            CHANGE_URL, {"current_password": TEMP_PASSWORD, "new_password": "abc"}
        )

        user.refresh_from_db()
        assert res.status_code == 400
        assert user.role == "user"

    def test_business_api_pending_user_returns_403(self, admin_client):
        user = invite(admin_client, password=TEMP_PASSWORD)

        res = bearer(user).get(VENDORS_URL)

        assert res.status_code == 403

    def test_edit_pending_user_role_changes_intended_role_without_promoting(self, admin_client):
        user = invite(admin_client)

        res = admin_client.patch(user_url(user), {"role": "viewer"})

        user.refresh_from_db()
        assert res.status_code == 200
        assert (user.role, user.intended_role) == ("user", "viewer")

    @pytest.mark.parametrize("role", ["officer", "viewer"])
    def test_user_list_role_filter_includes_pending_invitees(self, admin_client, role):
        invite(admin_client, role=role)

        res = admin_client.get(USERS_URL, {"role": role})

        rows = [(u["email"], u["role"], u["intended_role"]) for u in res.data["results"]]
        assert (INVITEE_EMAIL, "user", role) in rows


@pytest.mark.django_db(transaction=True)
def test_websocket_pending_user_connect_is_closed_4001(admin_client, chat_vendor):
    user = invite(admin_client, password=TEMP_PASSWORD)
    token = issue_ws_ticket(user, chat_vendor)

    async def run():
        communicator = ws_communicator(token, chat_vendor)
        result = await communicator.connect()
        await communicator.disconnect()
        return result

    assert async_to_sync(run)() == (False, 4001)


# ── Resend invite ────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestResendInvite:

    def test_resend_invite_pending_user_new_link_sets_password(self, admin_client):
        user = invite(admin_client)

        res = admin_client.post(resend_url(user))
        accepted = set_password(last_link())

        assert (res.status_code, accepted.status_code) == (200, 200)
        assert len(mail.outbox) == 2

    def test_resend_invite_pending_user_old_link_is_rejected(self, admin_client):
        user = invite(admin_client)
        old_link = last_link()
        # the Windows clock is coarse: make sure the resend gets a later timestamp
        later = timezone.now() + timedelta(seconds=1)
        with patch("django.utils.timezone.now", return_value=later):
            assert admin_client.post(resend_url(user)).status_code == 200

        res = set_password(old_link)

        assert res.status_code == 400

    @pytest.mark.parametrize("changes", [
        {"role": "officer", "intended_role": ""},
        {"is_active": False},
    ], ids=["not_pending", "disabled"])
    def test_resend_invite_ineligible_user_returns_400(self, admin_client, changes):
        user = invite(admin_client)
        User.objects.filter(pk=user.pk).update(**changes)

        res = admin_client.post(resend_url(user))

        assert res.status_code == 400
        assert len(mail.outbox) == 1

    def test_resend_invite_other_organization_user_returns_404(self, admin_client):
        other = Organization.objects.create(
            name="Other Co", industry="Technology", country="India",
            primary_email="boss@other.com", is_verified=True,
        )
        outsider = User.objects.create_user(
            email="x@other.com", password=None, organization=other,
            role="user", intended_role="officer", is_active=True,
        )

        res = admin_client.post(resend_url(outsider))

        assert res.status_code == 404
        assert res.data == {"error": "User not found"}
        assert mail.outbox == []

    @pytest.mark.parametrize("client_name, expected", [
        ("officer_client", 403), ("viewer_client", 403), ("anon_client", 401),
    ])
    def test_resend_invite_non_admin_is_refused(self, request, invitee_row, client_name, expected):
        client = request.getfixturevalue(client_name)

        res = client.post(resend_url(invitee_row))

        assert res.status_code == expected

    def test_forgot_password_pending_user_resends_invite(self, admin_client):
        invite(admin_client)

        APIClient().post(FORGOT_URL, {"email": INVITEE_EMAIL})

        assert len(mail.outbox) == 2
        assert "Role: Compliance Officer" in mail.outbox[-1].body


@pytest.fixture
def invitee_row(verified_org):
    return User.objects.create_user(
        email=INVITEE_EMAIL, password=None, organization=verified_org,
        role="user", intended_role="officer", is_active=True,
    )


# ── Disable ──────────────────────────────────────────────────────────────────

@pytest.mark.django_db
class TestDisable:

    def test_disable_pending_user_kills_invite_link_immediately(self, admin_client):
        user = invite(admin_client)
        link = last_link()
        admin_client.patch(user_url(user), {"is_active": False})

        res = set_password(link)

        assert res.status_code == 400

    def test_disable_then_enable_pending_user_old_invite_link_stays_dead(self, admin_client):
        user = invite(admin_client)
        link = last_link()
        disable_and_enable(admin_client, user)

        res = set_password(link)

        assert res.status_code == 400

    def test_disable_then_enable_active_user_old_reset_link_stays_dead(
        self, admin_client, officer_user
    ):
        link = {
            "uid": urlsafe_base64_encode(force_bytes(officer_user.id)),
            "token": PasswordResetTokenGenerator().make_token(officer_user),
        }
        disable_and_enable(admin_client, officer_user)

        res = set_password(link)

        assert res.status_code == 400

    def test_disable_user_blacklists_refresh_tokens(self, admin_client, officer_user):
        jti = RefreshToken.for_user(officer_user)["jti"]

        admin_client.patch(user_url(officer_user), {"is_active": False})

        outstanding = OutstandingToken.objects.get(jti=jti)
        assert BlacklistedToken.objects.filter(token=outstanding).exists()

    def test_disable_user_existing_access_token_returns_401(self, admin_client, officer_user):
        client = bearer(officer_user)

        admin_client.patch(user_url(officer_user), {"is_active": False})

        assert client.get(VENDORS_URL).status_code == 401

    def test_edit_other_admin_unchanged_role_is_accepted(self, admin_client, verified_org):
        other_admin = User.objects.create_user(
            email="admin2@testcorp.com", password=TEMP_PASSWORD, role="admin",
            organization=verified_org, is_active=True, full_name="Second Admin",
        )

        res = admin_client.patch(
            user_url(other_admin), {"full_name": "Renamed Admin", "role": "admin"}
        )

        other_admin.refresh_from_db()
        assert res.status_code == 200
        assert (other_admin.full_name, other_admin.role) == ("Renamed Admin", "admin")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("direction", ["send", "receive"])
def test_websocket_open_socket_user_disabled_is_closed_4001(
    officer_user, chat_vendor, direction
):
    token = issue_ws_ticket(officer_user, chat_vendor)

    async def run():
        communicator = ws_communicator(token, chat_vendor)
        await communicator.connect()
        await communicator.receive_json_from()  # connection_established
        await User.objects.filter(pk=officer_user.pk).aupdate(is_active=False)
        if direction == "send":
            await communicator.send_json_to({"content": "hello"})
        else:
            await get_channel_layer().group_send(f"chat_vendor_{chat_vendor.id}", {
                "type": "chat_message", "id": "1", "content": "secret",
                "message_type": "vendor_message", "sender_type": "vendor",
                "sender_name": "Acme", "created_at": "2026-01-01T00:00:00Z",
            })
        output = await communicator.receive_output()
        await communicator.disconnect()
        return output

    output = async_to_sync(run)()

    assert (output["type"], output.get("code")) == ("websocket.close", 4001)


# ── Account email goes through Celery ────────────────────────────────────────

def _register_new():
    return APIClient().post(REGISTER_URL, REGISTER_PAYLOAD)


def _register_existing():
    return APIClient().post(
        REGISTER_URL, {**REGISTER_PAYLOAD, "admin_email": "admin@testcorp.com"}
    )


def _forgot_existing():
    return APIClient().post(FORGOT_URL, {"email": "admin@testcorp.com"})


def _forgot_unknown():
    return APIClient().post(FORGOT_URL, {"email": "ghost@nowhere.com"})


def _resend_verification():
    return APIClient().post(RESEND_VERIFY_URL, {"email": "ghost@nowhere.com"})


ANONYMOUS_REQUESTS = [
    _register_new, _register_existing, _forgot_existing, _forgot_unknown, _resend_verification,
]


@pytest.mark.django_db
class TestEmailIsQueued:

    @pytest.mark.parametrize("request_email", ANONYMOUS_REQUESTS)
    def test_anonymous_request_queues_task_and_sends_no_mail(self, admin_user, request_email):
        with patch(TASK_DELAY) as delay, patch(SEND_MAIL) as send:
            res = request_email()

        assert res.status_code in (200, 201)
        delay.assert_called_once()
        send.assert_not_called()

    @pytest.mark.parametrize("path", ["add", "reset-password"])
    def test_admin_request_queues_task_and_sends_no_mail(
        self, admin_client, officer_user, path
    ):
        url, payload = {
            "add": (ADD_URL, {"full_name": "Two", "email": "two@testcorp.com", "role": "viewer"}),
            "reset-password": (f"{USERS_URL}{officer_user.id}/reset-password/", {}),
        }[path]

        with patch(TASK_DELAY) as delay, patch(SEND_MAIL) as send:
            res = admin_client.post(url, payload)

        assert res.status_code in (200, 201)
        delay.assert_called_once()
        send.assert_not_called()

    def test_resend_invite_request_queues_task_and_sends_no_mail(
        self, admin_client, invitee_row
    ):
        with patch(TASK_DELAY) as delay, patch(SEND_MAIL) as send:
            res = admin_client.post(resend_url(invitee_row))

        assert res.status_code == 200
        delay.assert_called_once()
        send.assert_not_called()

    @pytest.mark.parametrize("request_email", ANONYMOUS_REQUESTS)
    def test_anonymous_request_broker_down_does_not_return_500(self, admin_user, request_email):
        with patch(TASK_DELAY, side_effect=OSError("redis down")) as delay:
            res = request_email()

        assert res.status_code in (200, 201)
        delay.assert_called_once()

    def test_add_user_broker_down_sets_status_failed(self, admin_client):
        with patch(TASK_DELAY, side_effect=OSError("redis down")):
            user = invite(admin_client)

        assert user.email_status == "failed"

    def test_admin_reset_email_failure_keeps_password_and_reports_failed(
        self, admin_client, officer_user
    ):
        with patch(SEND_MAIL, side_effect=OSError("smtp down")):
            res = admin_client.post(f"{USERS_URL}{officer_user.id}/reset-password/")

        officer_user.refresh_from_db()
        assert officer_user.check_password("Officer@1234")
        assert (res.status_code, res.data.get("email_status")) == (200, "failed")


# ── Registration does not reveal existing accounts ───────────────────────────

EMAILS = ["founder@freshorg.com", "admin@testcorp.com"]
EMAIL_IDS = ["new_email", "existing_email"]


@pytest.mark.django_db
class TestRegistrationIsIndistinguishable:

    def test_register_existing_email_response_matches_new_email(self, admin_user):
        new = _register_new()

        existing = APIClient().post(
            REGISTER_URL,
            {**REGISTER_PAYLOAD, "name": "Other Name", "admin_email": admin_user.email},
        )

        assert existing.status_code == new.status_code == 201
        assert {**existing.data, "email": None} == {**new.data, "email": None}

    @pytest.mark.parametrize("email", EMAILS, ids=EMAIL_IDS)
    def test_register_same_name_twice_second_attempt_returns_400(self, admin_user, email):
        payload = {**REGISTER_PAYLOAD, "admin_email": email}
        first = APIClient().post(REGISTER_URL, payload)

        second = APIClient().post(REGISTER_URL, payload)

        assert (first.status_code, second.status_code) == (201, 400)

    @pytest.mark.parametrize("email", EMAILS, ids=EMAIL_IDS)
    def test_login_probe_after_register_returns_not_verified_403(self, admin_user, email):
        password = "Probe!Quartz7Lamp"
        APIClient().post(
            REGISTER_URL, {**REGISTER_PAYLOAD, "admin_email": email, "password": password}
        )

        res = APIClient().post(LOGIN_URL, {"email": email, "password": password})

        assert res.status_code == 403
        assert res.data == {
            "error": "Organization not verified",
            "message": "Please verify your organization email address before logging in.",
            "email": email,
        }


# ── Failed login cost ────────────────────────────────────────────────────────

def register_duplicate(email, number):
    cache.clear()  # the register throttle is not what is under test
    res = APIClient().post(REGISTER_URL, {
        **REGISTER_PAYLOAD, "name": f"Duplicate Org {number}",
        "admin_email": email, "password": f"Probe!Quartz7Lamp{number}",
    })
    assert res.status_code == 201, res.data


@pytest.mark.django_db
class TestFailedLogin:

    @pytest.mark.parametrize("duplicates", [0, 3], ids=["no_placeholder", "three_placeholders"])
    @pytest.mark.parametrize("email", EMAILS, ids=["unknown_email", "existing_email"])
    def test_login_wrong_password_hashes_the_same_number_of_times(
        self, admin_user, email, duplicates
    ):
        for number in range(duplicates):
            register_duplicate(email, number)

        with patch.object(
            MD5PasswordHasher, "encode", autospec=True, side_effect=MD5PasswordHasher.encode
        ) as encode:
            res = APIClient().post(LOGIN_URL, {"email": email, "password": "Wrong!Quartz7Lamp"})

        assert res.status_code == 401
        # one for the account check (real or dummy), one for all placeholders
        assert encode.call_count == 2

    def test_login_first_of_six_duplicate_passwords_returns_403(self, admin_user):
        for number in range(6):
            register_duplicate(admin_user.email, number)

        res = APIClient().post(
            LOGIN_URL, {"email": admin_user.email, "password": "Probe!Quartz7Lamp0"}
        )

        assert res.status_code == 403


# ── Legacy invitee data migration ────────────────────────────────────────────

BEFORE = ("accounts", "0004_pending_role_and_disable")
AFTER = ("accounts", "0005_convert_pending_invitees")


def migrate_to(target):
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    executor.loader.build_graph()
    return executor.loader.project_state([target]).apps.get_model("accounts", "User")


@pytest.fixture
def restore_schema():
    yield
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


def legacy_row(email, password="!unusable", **fields):
    org = Organization.objects.get_or_create(
        name="Legacy Org",
        defaults={"industry": "Technology", "country": "India", "primary_email": "a@legacy.com"},
    )[0]
    fields = {"role": "officer", "is_active": False, **fields}
    return User.objects.create(
        email=email, password=password, organization_id=org.id, **fields
    )


def snapshot(model, email):
    row = model.objects.get(email=email)
    return row.role, row.intended_role, row.is_active


@pytest.mark.django_db(transaction=True)
def test_migration_forward_legacy_invitee_becomes_pending(restore_schema):
    migrate_to(BEFORE)
    legacy_row("invitee@legacy.com")
    legacy_row("disabled@legacy.com", password="md5$x$y")

    model = migrate_to(AFTER)

    assert snapshot(model, "invitee@legacy.com") == ("user", "officer", True)
    assert snapshot(model, "disabled@legacy.com") == ("officer", "", False)


@pytest.mark.django_db(transaction=True)
def test_migration_backward_pending_users_get_their_role_back(restore_schema):
    migrate_to(AFTER)
    pending = {"role": "user", "intended_role": "viewer", "is_active": True}
    legacy_row("nopassword@legacy.com", **pending)
    legacy_row("temppassword@legacy.com", password="md5$x$y", **pending)

    model = migrate_to(BEFORE)

    assert snapshot(model, "nopassword@legacy.com") == ("viewer", "viewer", False)
    assert snapshot(model, "temppassword@legacy.com") == ("viewer", "viewer", True)
