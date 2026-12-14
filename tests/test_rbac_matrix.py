"""
RBAC permission matrix: every /api/ route x method x role.

Expected values state the intended policy:
  * viewer: 403 on every unsafe method of authenticated endpoints
    (logout and password change excepted)
  * pending "user": 403 everywhere except /api/accounts/auth/*, GET users/me
    and organizations/me (public endpoints that ignore or allow it are listed)
  * another organisation: 404 for org A objects, never org A data
  * report approve: admin only; compliance operations and chat: officer only
  * audit logs: admin and officer only
  * global config writes: platform staff (is_staff) only
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import URLPattern, URLResolver, get_resolver, resolve
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Organization, User
from ai_validation.models import (
    DocumentValidation, ManualReviewQueue, VendorRiskProfile,
)
from audit_logs.models import AuditLog
from communication.models import ChatToken, Message
from communication.routing import websocket_urlpatterns
from communication.services import issue_session_secret, issue_ws_ticket
from reports.models import Report
from vendors.models import Document, DocumentType, Industry, Vendor

ACTORS = ("admin", "officer", "viewer", "pending", "outsider", "anon")
METHODS = ("get", "post", "put", "patch", "delete")


# ── World: org A objects plus an unrelated org B ─────────────────────────────

def _user(org, email, role, **extra):
    return User.objects.create_user(
        email=email, password="Passw0rd!23", role=role, organization=org,
        is_active=True, full_name="Some Person", **extra,
    )


def _client(user):
    client = APIClient()
    if user is not None:
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}"
        )
    return client


@pytest.fixture(autouse=True)
def _no_throttling_carryover():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _no_outbound_services(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    with patch("vendors.services.email_campaign_service.EmailCampaignService.run"), \
         patch("vendors.services.email_service.EmailService.send"), \
         patch("communication.views.send_chat_invitation", return_value=True), \
         patch("reports.views.PDFExporter.export", return_value=b"%PDF-test"):
        yield


@pytest.fixture
def world(verified_org, admin_user, officer_user, viewer_user, tmp_path):
    org_b = Organization.objects.create(
        name="Other Org", industry="Retail", country="India",
        primary_email="admin@other.test", is_verified=True,
        email_verification_token="b" * 64,
    )
    users = {
        "admin": admin_user,
        "officer": officer_user,
        "viewer": viewer_user,
        "pending": _user(
            verified_org, "pending@testcorp.com", User.Role.PENDING,
            intended_role=User.Role.OFFICER,
        ),
        "outsider": _user(org_b, "officer@other.test", User.Role.OFFICER),
        "outsider_admin": _user(org_b, "admin@other.test", User.Role.ADMIN),
        "anon": None,
    }
    industry = Industry.objects.create(name="Technology", description="Tech")
    doc_type = DocumentType.objects.create(name="Emission Report", description="GHG")
    vendor = Vendor.objects.create(
        organization=verified_org, name="Acme Secret", industry=industry,
        country="India", contact_email="acme@secret.test",
        upload_token="upload-token-a",
        upload_token_expires_at=timezone.now() + timedelta(days=3650),
    )
    (tmp_path / "evidence.pdf").write_bytes(b"%PDF-1.4 secret")
    document = Document.objects.create(
        vendor=vendor, document_type=doc_type, status="pending", file="evidence.pdf",
    )
    validation = DocumentValidation.objects.create(
        document=document, status="completed", requires_manual_review=True,
    )
    review = ManualReviewQueue.objects.create(
        document_validation=validation, status="pending", priority="medium",
    )
    profile, _ = VendorRiskProfile.objects.get_or_create(
        vendor=vendor, defaults={"organization": verified_org},
    )
    report = Report.objects.create(
        organization=verified_org, vendor=vendor, report_type="vendor_risk",
        title="Acme Secret report", status="generated", generated_by=officer_user,
    )
    chat_token = ChatToken.objects.create(
        vendor=vendor, created_by=officer_user, sent_to_email="acme@secret.test",
    )
    Message.objects.create(vendor=vendor, sender_type="vendor", content="Acme Secret hello")
    audit = AuditLog.objects.create(
        organization=verified_org, actor=officer_user, action="user_login",
        entity_type="User", entity_id=str(officer_user.id),
    )
    return SimpleNamespace(
        org=verified_org, org_b=org_b, users=users, industry=industry,
        doc_type=doc_type, vendor=vendor, document=document,
        validation=validation, review=review, profile=profile, report=report,
        chat_token=chat_token, audit=audit,
        target=_user(verified_org, "target@testcorp.com", User.Role.OFFICER),
        invitee=_user(
            verified_org, "invitee@testcorp.com", User.Role.PENDING,
            intended_role=User.Role.VIEWER,
        ),
    )


# ── Matrix ───────────────────────────────────────────────────────────────────
# tuple order: admin, officer, viewer, pending, outsider, anon

def everyone(ok):
    """Any signed-in member of any organisation; viewer included."""
    return (ok, ok, ok, 403, ok, 401)


def member_object(ok=200):
    return (ok, ok, ok, 403, 404, 401)


def staff(ok, outsider=None):
    """Admin and officer only."""
    return (ok, ok, 403, 403, ok if outsider is None else outsider, 401)


def officer_only(ok, outsider=None):
    return (403, ok, 403, 403, ok if outsider is None else outsider, 401)


def admin_only(ok, outsider=None):
    return (ok, 403, 403, 403, ok if outsider is None else outsider, 401)


def public(status):
    return (status, status, status, 403, status, status)


# Responses for methods an endpoint does not implement, by endpoint class
UNIMPLEMENTED = {
    "member": (405, 405, 403, 403, 405, 401),
    "admin": (405, 403, 403, 403, 405, 401),
    "officer": (403, 405, 403, 403, 405, 401),
    "config": (403, 403, 403, 403, 403, 401),   # config writes: platform staff
    "own_session": (405, 405, 405, 405, 405, 401),
    "public": (405, 405, 405, 403, 405, 405),
    "open": (405, 405, 405, 405, 405, 405),     # pending may use /auth/*
    "link_session": (405, 405, 405, 405, 405, 405),  # JWT is ignored entirely
}
# Org A data is legitimately visible to whoever holds the link token
TOKEN_HOLDER_CLASSES = {"public", "open"}

ENDPOINTS = []


def endpoint(path, cls, **methods):
    """methods: name=(expected tuple, body or None)."""
    ENDPOINTS.append(SimpleNamespace(path=path, cls=cls, methods=methods))


A = "/api/accounts"
V = "/api/vendors"
AI = "/api/ai-validation"
C = "/api/communication"
L = "/api/audit_logs"
R = "/api/reports"

# accounts
endpoint(A + "/auth/login/", "open", post=((400,) * 6, {}))
endpoint(A + "/auth/logout/", "own_session", post=((400, 400, 400, 400, 400, 401), {}))
endpoint(A + "/auth/token/refresh/", "open", post=((400,) * 6, {}))
endpoint(A + "/auth/password/forgot/", "open", post=((400,) * 6, {}))
endpoint(A + "/auth/password/reset/", "open", post=((400,) * 6, {}))
endpoint(A + "/auth/password/change/", "own_session", post=((400, 400, 400, 400, 400, 401), {}))
# public sign-up endpoints: a pending bearer token is deliberately allow-listed
endpoint(A + "/organizations/register/", "open", post=((400,) * 6, {}))
endpoint(A + "/organizations/verify-email/bad-token/", "open", get=((400,) * 6, None))
endpoint(A + "/organizations/resend-verification/", "open", post=((400,) * 6, {}))
endpoint(A + "/organizations/me/", "admin",
         get=((200, 200, 200, 200, 200, 401), None),
         put=(admin_only(200), {}))
endpoint(A + "/users/me/", "member", get=((200, 200, 200, 200, 200, 401), None))
endpoint(A + "/users/", "admin", get=(admin_only(200), None))
endpoint(A + "/users/add/", "admin", post=(admin_only(400), {}))
endpoint(A + "/users/{target}/", "admin",
         get=(admin_only(200, 404), None),
         put=(admin_only(400, 404), {}),
         patch=(admin_only(200, 404), {"full_name": "Renamed Person"}),
         delete=(admin_only(204, 404), None))
endpoint(A + "/users/{target}/reset-password/", "admin", post=(admin_only(200, 404), {}))
endpoint(A + "/users/{invitee}/resend-invite/", "admin", post=(admin_only(200, 404), {}))

# vendors
endpoint(V + "/bulk-upload/", "officer", get=(officer_only(405), None), post=(officer_only(400), {}))
endpoint(V + "/send-emails/", "officer",
         get=(officer_only(405), None),
         post=(officer_only(200, 404), {"vendor_ids": ["{vendor}"]}))
endpoint(V + "/", "member", get=(everyone(200), None), post=(officer_only(400), {}))
endpoint(V + "/{vendor}/", "member", get=(member_object(), None),
         patch=(officer_only(200, 404), {"name": "Renamed Vendor"}))
endpoint(V + "/send-emails/11111111-1111-1111-1111-111111111111/", "officer",
         get=(officer_only(404), None))
endpoint(V + "/{vendor}/documents/", "member", get=(member_object(), None))
endpoint(V + "/documents/{document}/resend-link/", "officer",
         get=(officer_only(405), None), post=(officer_only(200, 404), {}))
endpoint(V + "/upload/upload-token-a/", "open",
         get=((200,) * 6, None), post=((400,) * 6, {}))
for _name in ("industries", "document-types", "industry-documents"):
    endpoint(V + f"/config/{_name}/", "config",
             get=(everyone(200), None), post=((403, 403, 403, 403, 403, 401), {}))
endpoint(V + "/documents/", "member", get=(everyone(200), None))
endpoint(V + "/documents/{document}/", "member", get=(member_object(), None))
for _kind in ("file", "download"):
    endpoint(V + "/documents/{document}/" + _kind + "/", "member",
             get=(member_object(), None))

# ai validation
endpoint(AI + "/validations/", "member", get=(everyone(200), None))
endpoint(AI + "/validations/trigger_validation/", "member",
         get=((405, 405, 405, 403, 405, 401), None),
         post=(officer_only(200, 404), {"document_id": "{document}"}))
endpoint(AI + "/validations/statistics/", "member", get=(officer_only(200), None))
endpoint(AI + "/validations/recent/", "member", get=(officer_only(200), None))
endpoint(AI + "/validations/{validation}/", "member", get=(member_object(), None))
endpoint(AI + "/validations/{validation}/audit_logs/", "member", get=(officer_only(200, 404), None))
endpoint(AI + "/risk-profiles/", "member", get=(everyone(200), None))
endpoint(AI + "/risk-profiles/dashboard_stats/", "member", get=(officer_only(200), None))
endpoint(AI + "/risk-profiles/high_risk/", "member", get=(officer_only(200), None))
endpoint(AI + "/risk-profiles/{profile}/", "member", get=(member_object(), None))
endpoint(AI + "/risk-profiles/{profile}/recalculate/", "member",
         get=((405, 405, 405, 403, 405, 401), None), post=(officer_only(200, 404), {}))
endpoint(AI + "/manual-reviews/", "officer", get=(officer_only(200), None))
endpoint(AI + "/manual-reviews/{review}/", "officer", get=(officer_only(200, 404), None))
endpoint(AI + "/manual-reviews/{review}/assign/", "officer",
         get=(officer_only(405), None),
         post=((403, 200, 403, 403, 404, 401), {}))
endpoint(AI + "/manual-reviews/{review}/resolve/", "officer",
         get=(officer_only(405), None),
         post=((403, 200, 403, 403, 404, 401), {"decision": "approved", "notes": "ok"}))
endpoint(AI + "/monitoring/", "admin", get=(admin_only(200), None))
endpoint(AI + "/emissions-overview/", "member", get=(staff(200), None))
endpoint(AI + "/thresholds/", "member", get=(everyone(200), None))

# communication
endpoint(C + "/chats/", "officer", get=(officer_only(200), None))
endpoint(C + "/chats/{vendor}/messages/", "officer", get=(officer_only(200, 404), None))
endpoint(C + "/invite/", "officer",
         get=(officer_only(405), None),
         post=(officer_only(201, 404), {"vendor_id": "{vendor}"}))
endpoint(C + "/tokens/{chat_token_id}/revoke/", "officer",
         get=(officer_only(405), None), post=(officer_only(200, 404), {}))
endpoint(C + "/validate/{chat_token}/", "public", get=(public(200), None))
endpoint(C + "/verify-otp/", "public", post=(public(400), {}))
endpoint(C + "/ws-ticket/", "officer",
         get=(officer_only(405), None),
         post=(officer_only(200, 404), {"vendor_id": "{vendor}"}))
endpoint(C + "/vendor-history/{chat_token}/", "link_session", get=(public(403), None))

# audit logs
endpoint(L + "/", "member", get=(staff(200), None))
endpoint(L + "/export_csv/", "member", get=(staff(200), None))
endpoint(L + "/action_choices/", "member", get=(staff(200), None))
endpoint(L + "/actors/", "member", get=(staff(200), None))
endpoint(L + "/{audit}/", "member", get=(staff(200, 404), None))

# reports
endpoint(R + "/", "member", get=(everyone(200), None))
endpoint(R + "/generate/", "member",
         get=((405, 405, 405, 403, 405, 401), None),
         post=(officer_only(201, 404), {"report_type": "vendor_risk", "title": "T",
                                        "vendor_id": "{vendor}"}))
# the fixture report is not approved yet, so a viewer cannot see it at all
endpoint(R + "/{report}/", "member",
         get=((200, 200, 404, 403, 404, 401), None),
         patch=(officer_only(200, 404), {"title": "Renamed"}),
         put=(officer_only(405), None),
         delete=(officer_only(204, 404), None))
endpoint(R + "/{report}/approve/", "member",
         get=((405, 405, 405, 403, 405, 401), None),
         patch=((400, 403, 403, 403, 404, 401), {}))  # not submitted yet
endpoint(R + "/{report}/submit/", "member",
         get=((405, 405, 405, 403, 405, 401), None),
         post=(officer_only(200, 404), {}))
endpoint(R + "/{report}/return/", "member",
         get=((405, 405, 405, 403, 405, 401), None),
         patch=((400, 403, 403, 403, 404, 401), {"approval_notes": "Fix"}))  # not submitted yet
endpoint(R + "/{report}/download_pdf/", "member",
         get=((200, 200, 404, 403, 404, 401), None))


CELLS = [
    pytest.param(ep, method, actor, id=f"{method.upper()} {ep.path} {actor}")
    for ep in ENDPOINTS for method in METHODS for actor in ACTORS
]


def _ids(world):
    return {
        "vendor": world.vendor.id, "document": world.document.id,
        "validation": world.validation.id, "review": world.review.id,
        "profile": world.profile.id, "report": world.report.id,
        "chat_token": world.chat_token.token, "chat_token_id": world.chat_token.id,
        "audit": world.audit.id, "target": world.target.id,
        "invitee": world.invitee.id,
    }


def _fill(value, ids):
    if isinstance(value, str):
        return value.format(**ids)
    if isinstance(value, list):
        return [_fill(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, ids) for k, v in value.items()}
    return value


def _is_admin_only_route(ep):
    return ep.cls == "admin" or ep.path.endswith(("/approve/", "/return/"))


@pytest.mark.django_db
@pytest.mark.parametrize("ep, method, actor", CELLS)
def test_permission_matrix_cell_returns_policy_status(world, ep, method, actor):
    ids = _ids(world)
    if method in ep.methods:
        expected_row, body = ep.methods[method]
    else:
        expected_row, body = UNIMPLEMENTED[ep.cls], {}
    user_key = "outsider_admin" if actor == "outsider" and _is_admin_only_route(ep) else actor
    client = _client(world.users[user_key])
    url = ep.path.format(**ids)

    if method == "get":
        response = client.get(url)
    else:
        response = getattr(client, method)(url, _fill(body, ids), format="json")

    assert response.status_code == expected_row[ACTORS.index(actor)]
    if actor == "outsider" and ep.cls not in TOKEN_HOLDER_CLASSES and response.status_code < 300:
        content = response.content.decode(errors="ignore")
        for secret in ("Acme Secret", "acme@secret.test", "Test Corp",
                       "@testcorp.com", str(world.vendor.id)):
            # an echo of the id the outsider typed into the URL is not a leak
            if secret not in url:
                assert secret not in content


def _api_routes(patterns=None, prefix=""):
    """Yield (route string, callback) for every URL pattern under /api/."""
    for p in get_resolver().url_patterns if patterns is None else patterns:
        piece = str(p.pattern)
        route = prefix + (piece.removeprefix("^") if prefix else piece)
        if isinstance(p, URLResolver):
            yield from _api_routes(p.url_patterns, route)
        elif isinstance(p, URLPattern) and route.startswith("api/"):
            yield route, p.callback


def test_matrix_covers_every_api_route():
    sample = "11111111-1111-1111-1111-111111111111"
    ids = {k: sample for k in (
        "vendor", "document", "validation", "review", "profile", "report",
        "chat_token", "chat_token_id", "audit", "target", "invitee")}
    covered = [resolve(ep.path.format(**ids)) for ep in ENDPOINTS]
    covered_routes = {m.route.rstrip("$") for m in covered}
    # router ".json"-style variants share the view and actions of the plain route
    covered_views = {(m.func.__dict__.get("cls"),
                      tuple(sorted((getattr(m.func, "actions", None) or {}).items())))
                     for m in covered}

    missing = sorted(
        route for route, callback in _api_routes()
        if route.rstrip("$") not in covered_routes
        and not ("format" in route and (
            callback.__dict__.get("cls"),
            tuple(sorted((getattr(callback, "actions", None) or {}).items())),
        ) in covered_views)
    )

    assert missing == []


# ── Behaviour ────────────────────────────────────────────────────────────────

@pytest.mark.django_db
@pytest.mark.parametrize("method, suffix", [
    ("post", ""), ("put", "{review}/"), ("patch", "{review}/"), ("delete", "{review}/"),
])
def test_manual_review_generic_write_by_officer_changes_nothing(world, method, suffix):
    url = AI + "/manual-reviews/" + suffix.format(review=world.review.id)
    body = {"status": "resolved", "priority": "low",
            "document_validation": str(world.validation.id)}

    response = getattr(_client(world.users["officer"]), method)(url, body, format="json")

    assert response.status_code == 405
    assert list(ManualReviewQueue.objects.values_list("status", "priority")) == [
        ("pending", "medium")]


@pytest.mark.django_db
def test_report_patch_protected_fields_are_ignored(world):
    other = Vendor.objects.create(
        organization=world.org_b, name="Foreign", industry=world.industry,
        country="India", contact_email="f@other.test",
    )
    body = {"vendor": str(other.id), "report_type": "document_audit",
            "date_from": "2001-01-01", "date_to": "2001-02-01",
            "approval_notes": "forged", "status": "approved"}

    response = _client(world.users["officer"]).patch(
        f"{R}/{world.report.id}/", body, format="json")

    assert response.status_code == 200
    world.report.refresh_from_db()
    assert (world.report.vendor_id, world.report.report_type, world.report.date_from,
            world.report.date_to, world.report.approval_notes, world.report.status) == (
        world.vendor.id, "vendor_risk", None, None, "", "generated")


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["patch", "delete"])
@pytest.mark.parametrize("actor", ["admin", "officer"])
def test_approved_report_write_is_rejected_and_report_unchanged(world, method, actor):
    Report.objects.filter(pk=world.report.pk).update(status="approved")

    response = getattr(_client(world.users[actor]), method)(
        f"{R}/{world.report.id}/", {"title": "Tampered"}, format="json")

    assert response.status_code == 403
    assert Report.objects.get(pk=world.report.pk).title == "Acme Secret report"


@pytest.mark.django_db
@pytest.mark.parametrize("actor, status, expected_read", [
    ("viewer", 403, False), ("admin", 403, False), ("officer", 200, True),
])
def test_chat_history_is_readable_by_officer_only(world, actor, status, expected_read):
    response = _client(world.users[actor]).get(f"{C}/chats/{world.vendor.id}/messages/")

    assert response.status_code == status
    assert Message.objects.get().is_read is expected_read


def _socket(world, user):
    ticket = issue_ws_ticket(user, world.vendor)
    return WebsocketCommunicator(
        URLRouter(websocket_urlpatterns), f"/ws/chat/{world.vendor.id}/?ticket={ticket}")


async def _send_and_collect(sender, listener):
    for socket in (listener, sender):
        connected, _ = await socket.connect()
        assert connected
        await socket.receive_json_from()  # connection_established
    await sender.send_json_to({"content": "from socket"})
    delivered = not await listener.receive_nothing(timeout=0.5)
    await sender.disconnect()
    await listener.disconnect()
    return delivered


@pytest.mark.django_db(transaction=True)
def test_websocket_officer_message_is_broadcast_to_another_officer(world):
    sender = _socket(world, world.users["officer"])
    listener = _socket(world, world.target)

    assert async_to_sync(_send_and_collect)(sender, listener) is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("actor", ["admin", "viewer"])
def test_websocket_refuses_non_officer(world, actor):
    socket = _socket(world, world.users[actor])

    async def connect():
        return await socket.connect()

    assert async_to_sync(connect)() == (False, 4003)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [
    {"role": User.Role.VIEWER}, {"must_change_password": True},
])
def test_websocket_closes_when_officer_loses_access(world, change):
    socket = _socket(world, world.users["officer"])
    before = Message.objects.count()

    async def run():
        await socket.connect()
        await socket.receive_json_from()
        await database_sync_to_async(
            User.objects.filter(pk=world.users["officer"].pk).update
        )(**change)
        await socket.send_json_to({"content": "after access change"})
        return await socket.receive_output()

    event = async_to_sync(run)()

    assert (event["type"], event["code"]) == ("websocket.close", 4001)
    assert Message.objects.count() == before


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["file", "download"])
@pytest.mark.parametrize("has_file", [True, False])
def test_document_media_for_other_org_user_returns_404(world, kind, has_file):
    if not has_file:
        Document.objects.filter(pk=world.document.pk).update(file="")

    response = _client(world.users["outsider"]).get(
        f"{V}/documents/{world.document.id}/{kind}/")

    assert response.status_code == 404


@pytest.mark.django_db
def test_recalculate_risk_for_other_org_profile_returns_404_without_calculating(world):
    with patch("ai_validation.services.risk_calculator.RiskCalculator.calculate") as calc:
        response = _client(world.users["outsider"]).post(
            f"{AI}/risk-profiles/{world.profile.id}/recalculate/")

    assert response.status_code == 404
    calc.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["assign", "resolve"])
def test_review_action_on_other_org_review_returns_404_and_leaves_it_pending(world, action):
    response = _client(world.users["outsider"]).post(
        f"{AI}/manual-reviews/{world.review.id}/{action}/",
        {"decision": "approved", "notes": "Checked"}, format="json")

    assert response.status_code == 404
    world.review.refresh_from_db()
    assert (world.review.status, world.review.assigned_to_id) == ("pending", None)
    assert Document.objects.get(pk=world.document.pk).status == "pending"


def _config_payload(world, name):
    if name == "industry-documents":
        return {"industry": str(world.industry.id), "document_type": str(world.doc_type.id),
                "mandatory": True}
    return {"name": "Brand New", "description": "x"}


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["industries", "document-types", "industry-documents"])
@pytest.mark.parametrize("is_staff, expected", [(False, 403), (True, 201)])
def test_config_create_requires_platform_staff(world, name, is_staff, expected):
    officer = world.users["officer"]
    officer.is_staff = is_staff
    officer.save(update_fields=["is_staff"])
    client = _client(officer)
    url = f"{V}/config/{name}/"
    before = len(client.get(url).data)

    response = client.post(url, _config_payload(world, name), format="json")

    assert response.status_code == expected
    assert len(client.get(url).data) == before + int(is_staff)


# ── Public upload file types ─────────────────────────────────────────────────

UPLOAD_URL = V + "/upload/upload-token-a/"


def _upload(world, filename, content=b"<script>alert(1)</script>"):
    Document.objects.filter(pk=world.document.pk).update(file="")
    return APIClient().post(UPLOAD_URL, {
        "document_id": str(world.document.id),
        "file": SimpleUploadedFile(filename, content),
    }, format="multipart")


@pytest.mark.django_db
@pytest.mark.parametrize("filename", ["x.html", "x.svg", "x.js", "x.pdf.html", "noextension"])
def test_public_upload_disallowed_extension_returns_400(world, filename):
    response = _upload(world, filename)

    assert response.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize("filename", ["x.html", "x.svg", "x.js", "x.pdf.html", "noextension"])
def test_public_upload_disallowed_extension_stores_nothing(world, tmp_path, filename):
    before = sorted(p.name for p in tmp_path.rglob("*"))

    _upload(world, filename)

    world.document.refresh_from_db()
    assert (world.document.file.name, world.document.status) == ("", "pending")
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


@pytest.mark.django_db
@pytest.mark.parametrize("ext", ["pdf", "PDF", "jpg", "jpeg", "png", "webp", "tiff", "tif"])
def test_public_upload_allowed_extension_is_stored(world, ext):
    magic = {"pdf": b"%PDF-1.4 ", "jpg": b"\xff\xd8\xff\xe0", "jpeg": b"\xff\xd8\xff\xe0",
             "png": b"\x89PNG\r\n\x1a\n", "webp": b"RIFF\x00\x00\x00\x00WEBPVP8 ",
             "tiff": b"II*\x00", "tif": b"II*\x00"}[ext.lower()]
    response = _upload(world, f"evidence.{ext}", magic + b"0" * 64)

    assert response.status_code == 200
    world.document.refresh_from_db()
    assert world.document.status == "uploaded"


def _serve(world, tmp_path, kind, name, content=b"<svg onload=alert(1)>"):
    (tmp_path / name).write_bytes(content)
    Document.objects.filter(pk=world.document.pk).update(file=name)
    return _client(world.users["officer"]).get(
        f"{V}/documents/{world.document.id}/{kind}/")


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["file", "download"])
@pytest.mark.parametrize("name", ["old.html", "old.svg", "old.xml", "old.unknown"])
def test_stored_disallowed_type_is_served_as_octet_stream_attachment(
        world, tmp_path, kind, name):
    response = _serve(world, tmp_path, kind, name)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/octet-stream"
    assert response["Content-Disposition"].startswith("attachment")


@pytest.mark.django_db
@pytest.mark.parametrize("name, content_type", [
    ("ok.pdf", "application/pdf"), ("ok.png", "image/png"), ("ok.jpg", "image/jpeg")])
def test_file_view_allowed_type_is_served_as_attachment(world, tmp_path, name, content_type):
    magic = {"ok.pdf": b"%PDF-1.4 ", "ok.png": b"\x89PNG\r\n\x1a\n", "ok.jpg": b"\xff\xd8\xff\xe0"}[name]
    response = _serve(world, tmp_path, "file", name, magic)

    assert (response["Content-Type"], response["Content-Disposition"].split(";")[0]) == (
        content_type, "attachment")


# ── Vendor chat socket after the token stops being valid ─────────────────────

def _invalidate(world, how):
    change = {"is_revoked": True} if how == "revoked" else {
        "expires_at": timezone.now() - timedelta(days=1)}
    ChatToken.objects.filter(pk=world.chat_token.pk).update(**change)


async def _after_invalidation(world, how, sender, vendor_socket):
    """Open both sockets, invalidate the token, then have `sender` send."""
    for socket in {vendor_socket, sender}:
        connected, _ = await socket.connect()
        assert connected
        await socket.receive_json_from()
    await database_sync_to_async(_invalidate)(world, how)
    await sender.send_json_to({"content": "after invalidation"})
    output = await vendor_socket.receive_output(timeout=1)
    for socket in {vendor_socket, sender}:
        await socket.disconnect()
    return output


def _vendor_socket(world):
    ChatToken.objects.filter(pk=world.chat_token.pk).update(otp_verified=True)
    return WebsocketCommunicator(
        URLRouter(websocket_urlpatterns),
        f"/ws/chat/{world.vendor.id}/?chat_token={world.chat_token.token}",
        subprotocols=["carbonsentry.chat", issue_session_secret(world.chat_token)[0]])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("how", ["revoked", "expired"])
def test_vendor_socket_send_with_invalid_token_closes_4002_and_saves_nothing(world, how):
    vendor_socket = _vendor_socket(world)

    output = async_to_sync(_after_invalidation)(world, how, vendor_socket, vendor_socket)

    assert output == {"type": "websocket.close", "code": 4002}
    assert not Message.objects.filter(content="after invalidation").exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("how", ["revoked", "expired"])
def test_vendor_socket_broadcast_with_invalid_token_closes_4002(world, how):
    vendor_socket = _vendor_socket(world)
    officer_socket = _socket(world, world.users["officer"])

    output = async_to_sync(_after_invalidation)(world, how, officer_socket, vendor_socket)

    assert output == {"type": "websocket.close", "code": 4002}
