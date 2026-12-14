"""Officer <-> vendor chat: socket credentials, history visibility and log hygiene."""
import logging
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Organization, User
from communication.models import ChatToken, Message
from communication.routing import websocket_urlpatterns
from vendors.models import Industry, Vendor

pytestmark = pytest.mark.django_db(transaction=True)

API = "/api/communication"
TICKET_URL = f"{API}/ws-ticket/"
OTP_URL = f"{API}/verify-otp/"
CHATS_URL = f"{API}/chats/"
INVITE_URL = f"{API}/invite/"
SUBPROTOCOL = "carbonsentry.chat"


def history_url(token):
    return f"{API}/vendor-history/{token}/"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def industry():
    return Industry.objects.create(name="Technology")


def make_vendor(org, industry, name):
    return Vendor.objects.create(
        organization=org, name=name, industry=industry, country="India",
        contact_email=f"{name.lower()}@vendor.test",
    )


@pytest.fixture
def vendor(verified_org, industry):
    return make_vendor(verified_org, industry, "Alpha")


@pytest.fixture
def other_vendor(verified_org, industry):
    return make_vendor(verified_org, industry, "Beta")


@pytest.fixture
def foreign_vendor(industry):
    org = Organization.objects.create(
        name="Other Org", industry="Retail", country="India",
        primary_email="admin@other.test", is_verified=True,
        email_verification_token="b" * 64,
    )
    return make_vendor(org, industry, "Gamma")


def make_link(vendor, officer):
    return ChatToken.objects.create(
        vendor=vendor, created_by=officer, sent_to_email=vendor.contact_email,
    )


@pytest.fixture
def link(vendor, officer_user):
    return make_link(vendor, officer_user)


def verify_otp(link, code=None):
    return APIClient().post(
        OTP_URL, {"token": str(link.token), "otp_code": code or link.otp_code}, format="json",
    )


def secret_for(link):
    return verify_otp(link).data["session_secret"]


def wrong_code(link):
    return "000000" if link.otp_code != "000000" else "111111"


def add_messages(vendor, count, **fields):
    """Explicit increasing timestamps: auto_now_add can tie on Windows."""
    start = timezone.now() - timedelta(days=1)
    fields.setdefault("sender_type", "vendor")
    for i in range(count):
        message = Message.objects.create(vendor=vendor, content=f"m{i:03d}", **fields)
        Message.objects.filter(pk=message.pk).update(created_at=start + timedelta(seconds=i))


def get_history(link, secret, **params):
    headers = {"HTTP_X_CHAT_SESSION": secret} if secret else {}
    return APIClient().get(history_url(link.token), params, **headers)


def connect(vendor, query, subprotocols=None):
    async def run():
        socket = WebsocketCommunicator(
            URLRouter(websocket_urlpatterns), f"/ws/chat/{vendor.id}/?{query}",
            subprotocols=subprotocols,
        )
        accepted, detail = await socket.connect()
        if accepted:
            await socket.disconnect()
        return accepted, detail

    return async_to_sync(run)()


def connect_vendor(vendor, link, secret):
    offered = [SUBPROTOCOL, secret] if secret else [SUBPROTOCOL]
    return connect(vendor, f"chat_token={link.token}", offered)


def ticket_for(client, vendor):
    return client.post(TICKET_URL, {"vendor_id": str(vendor.id)}, format="json").data["ticket"]


# ── WebSocket ticket ─────────────────────────────────────────────────────────

def test_ws_ticket_officer_own_vendor_opens_socket(officer_client, vendor):
    ticket = ticket_for(officer_client, vendor)

    assert connect(vendor, f"ticket={ticket}")[0] is True


def test_ws_ticket_other_org_vendor_returns_404(officer_client, foreign_vendor):
    response = officer_client.post(TICKET_URL, {"vendor_id": str(foreign_vendor.id)}, format="json")

    assert response.status_code == 404


@pytest.mark.parametrize("client_name", ["admin_client", "viewer_client"])
def test_ws_ticket_non_officer_returns_403(request, client_name, vendor):
    client = request.getfixturevalue(client_name)

    response = client.post(TICKET_URL, {"vendor_id": str(vendor.id)}, format="json")

    assert response.status_code == 403


def test_ws_ticket_second_use_is_refused(officer_client, vendor):
    ticket = ticket_for(officer_client, vendor)
    connect(vendor, f"ticket={ticket}")

    assert connect(vendor, f"ticket={ticket}") == (False, 4001)


def test_ws_ticket_expired_is_refused(officer_client, vendor):
    ticket = ticket_for(officer_client, vendor)
    later = time.time() + 31

    with patch("django.core.cache.backends.locmem.time.time", return_value=later):
        result = connect(vendor, f"ticket={ticket}")

    assert result == (False, 4001)


def test_ws_ticket_for_another_vendor_is_refused(officer_client, vendor, other_vendor):
    ticket = ticket_for(officer_client, vendor)

    assert connect(other_vendor, f"ticket={ticket}") == (False, 4001)


def test_ws_jwt_query_parameter_is_refused(officer_user, vendor):
    jwt = RefreshToken.for_user(officer_user).access_token

    assert connect(vendor, f"token={jwt}")[0] is False


# ── Vendor socket ────────────────────────────────────────────────────────────

def test_vendor_socket_link_and_secret_is_accepted(vendor, link):
    result = connect_vendor(vendor, link, secret_for(link))

    assert result == (True, SUBPROTOCOL)


@pytest.mark.parametrize("secret", [None, "forged~secret~value"])
def test_vendor_socket_missing_or_wrong_secret_is_refused(vendor, link, secret):
    verify_otp(link)

    assert connect_vendor(vendor, link, secret) == (False, 4002)


def test_vendor_socket_other_links_secret_is_refused(vendor, officer_user, link):
    verify_otp(link)
    other_secret = secret_for(make_link(vendor, officer_user))

    assert connect_vendor(vendor, link, other_secret) == (False, 4002)


def test_vendor_socket_expired_secret_is_refused(vendor, link):
    secret = secret_for(link)
    later = time.time() + 8 * 3600 + 1

    with patch("django.core.signing.time.time", return_value=later):
        result = connect_vendor(vendor, link, secret)

    assert result == (False, 4002)


def test_vendor_socket_never_receives_officer_identity_or_internal_notes(
    officer_client, officer_user, vendor, link
):
    secret = secret_for(link)
    ticket = ticket_for(officer_client, vendor)

    async def run():
        app = URLRouter(websocket_urlpatterns)
        vendor_ws = WebsocketCommunicator(
            app, f"/ws/chat/{vendor.id}/?chat_token={link.token}",
            subprotocols=[SUBPROTOCOL, secret],
        )
        officer_ws = WebsocketCommunicator(app, f"/ws/chat/{vendor.id}/?ticket={ticket}")
        for socket in (vendor_ws, officer_ws):
            assert (await socket.connect())[0]
            await socket.receive_json_from()
        await officer_ws.send_json_to({"content": "private", "message_type": "internal_note"})
        await officer_ws.send_json_to({"content": "public"})
        first = await vendor_ws.receive_from()
        silent = await vendor_ws.receive_nothing(timeout=0.2)
        await vendor_ws.disconnect()
        await officer_ws.disconnect()
        return first, silent

    first, silent = async_to_sync(run)()

    assert '"public"' in first and silent
    assert officer_user.email not in first and officer_user.full_name not in first


# ── OTP ──────────────────────────────────────────────────────────────────────

def test_verify_otp_wrong_code_on_verified_link_returns_failure(link):
    verify_otp(link)

    response = verify_otp(link, wrong_code(link))

    assert response.status_code == 400
    assert "session_secret" not in response.data


def test_verify_otp_five_wrong_codes_on_verified_link_locks_it(link):
    verify_otp(link)
    for _ in range(5):
        verify_otp(link, wrong_code(link))

    response = verify_otp(link)

    link.refresh_from_db()
    assert (response.status_code, link.is_revoked) == (400, True)


def test_verify_otp_correct_code_returns_session_secret(link):
    assert verify_otp(link).data.get("session_secret")


# ── Vendor history ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("case", ["missing", "wrong", "other_link", "revoked", "expired"])
def test_vendor_history_without_valid_session_returns_403(vendor, officer_user, link, case):
    secret = secret_for(link)
    if case == "missing":
        secret = None
    elif case == "wrong":
        secret = "forged~secret~value"
    elif case == "other_link":
        secret = secret_for(make_link(vendor, officer_user))
    elif case == "revoked":
        ChatToken.objects.filter(pk=link.pk).update(is_revoked=True)
    else:
        ChatToken.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(hours=1))

    assert get_history(link, secret).status_code == 403


def test_vendor_history_first_page_is_latest_50_newest_first(vendor, link):
    add_messages(vendor, 60)

    response = get_history(link, secret_for(link))

    assert [m["content"] for m in response.data["results"]] == [f"m{i:03d}" for i in range(59, 9, -1)]


def test_vendor_history_page_two_returns_older_messages(vendor, link):
    add_messages(vendor, 60)

    response = get_history(link, secret_for(link), page=2)

    assert [m["content"] for m in response.data["results"]] == [f"m{i:03d}" for i in range(9, -1, -1)]


def test_vendor_history_excludes_internal_notes_and_other_vendors(
    vendor, other_vendor, officer_user, link
):
    Message.objects.create(vendor=vendor, sender_type="vendor", content="mine")
    Message.objects.create(
        vendor=vendor, sender_type="officer", sender=officer_user,
        message_type="internal_note", content="note",
    )
    Message.objects.create(vendor=other_vendor, sender_type="vendor", content="theirs")

    response = get_history(link, secret_for(link))

    assert [m["content"] for m in response.data["results"]] == ["mine"]


def test_vendor_history_officer_message_hides_officer_identity(vendor, officer_user, link):
    Message.objects.create(vendor=vendor, sender_type="officer", sender=officer_user, content="hi")

    response = get_history(link, secret_for(link))

    body = response.content.decode()
    assert response.data["results"][0]["sender_name"] == "Compliance Officer"
    assert officer_user.email not in body and officer_user.full_name not in body
    assert str(officer_user.id) not in body


# ── Officer history and chat list ────────────────────────────────────────────

def test_officer_messages_first_page_is_latest_50_newest_first(officer_client, vendor):
    add_messages(vendor, 60)

    response = officer_client.get(f"{CHATS_URL}{vendor.id}/messages/")

    assert [m["content"] for m in response.data["results"]] == [f"m{i:03d}" for i in range(59, 9, -1)]


def test_chat_list_invited_vendor_without_messages_is_included(officer_client, vendor, link):
    response = officer_client.get(CHATS_URL)

    assert [r["vendor_id"] for r in response.data["results"]] == [str(vendor.id)]


def test_chat_list_query_count_is_constant_for_invited_vendors(
    officer_client, officer_user, verified_org, industry
):
    def invite(name):
        make_link(make_vendor(verified_org, industry, name), officer_user)

    def count_queries():
        with CaptureQueriesContext(connection) as captured:
            response = officer_client.get(CHATS_URL)
        return len(captured), response.data["count"]

    invite("One")
    small, _ = count_queries()
    for i in range(8):
        invite(f"More{i}")

    large, listed = count_queries()

    assert (large, listed) == (small, 9)


# ── Invite email failure ─────────────────────────────────────────────────────

def test_invite_email_failure_response_says_email_could_not_be_sent(officer_client, vendor):
    with patch("communication.services.send_mail", side_effect=OSError("SMTP down")):
        response = officer_client.post(INVITE_URL, {"vendor_id": str(vendor.id)}, format="json")

    assert response.data["email_sent"] is False
    assert "could not be sent" in response.data["message"]


# ── Logs never carry a full chat link token ──────────────────────────────────

@pytest.fixture
def logged():
    """Collect formatted records from the root and every non-propagating logger."""
    lines = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    handler = Collect(level=logging.DEBUG)
    loggers = [logging.getLogger()] + [
        item for item in logging.Logger.manager.loggerDict.values()
        if isinstance(item, logging.Logger) and not item.propagate
    ]
    app_loggers = [logging.getLogger(n) for n in ("communication", "django.request")]
    levels = [(item, item.level) for item in app_loggers]
    for item in loggers:
        item.addHandler(handler)
    for item in app_loggers:
        item.setLevel(logging.DEBUG)
    yield lines
    for item in loggers:
        item.removeHandler(handler)
    for item, level in levels:
        item.setLevel(level)


def assert_redacted(lines, link):
    text = "\n".join(lines)
    assert str(link.token)[:8] in text, "expected a log line for this link"
    assert str(link.token) not in text


def test_consumer_refusal_log_has_no_full_chat_token(vendor, link, logged):
    connect_vendor(vendor, link, "forged~secret~value")

    assert_redacted(logged, link)


def test_verify_otp_failure_log_has_no_full_chat_token(link, logged):
    for _ in range(5):
        verify_otp(link, wrong_code(link))

    assert_redacted(logged, link)


def test_invite_log_has_no_full_chat_token(officer_client, vendor, logged):
    officer_client.post(INVITE_URL, {"vendor_id": str(vendor.id)}, format="json")

    assert_redacted(logged, ChatToken.objects.get(vendor=vendor))


def test_django_request_403_log_has_no_full_chat_token(link, logged):
    get_history(link, None)

    assert_redacted(logged, link)


def test_django_request_404_log_has_no_full_chat_token(link, logged):
    APIClient().get(f"{history_url(link.token)}missing/")

    assert_redacted(logged, link)


def test_verify_otp_success_resets_attempts(link):
    ChatToken.objects.filter(pk=link.pk).update(otp_attempts=4)

    res = verify_otp(link)

    link.refresh_from_db()
    assert (res.status_code, link.otp_attempts) == (200, 0)


@pytest.mark.parametrize("query, is_read", [("?mark_read=0", False), ("", True)])
def test_officer_messages_mark_read_param(officer_client, vendor, query, is_read):
    message = Message.objects.create(vendor=vendor, sender_type="vendor", content="hi")

    res = officer_client.get(f"{CHATS_URL}{vendor.id}/messages/{query}")

    message.refresh_from_db()
    assert (res.status_code, message.is_read) == (200, is_read)
