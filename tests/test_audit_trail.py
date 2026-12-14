"""Module 10: what gets written to the audit trail, by whom, and who can read it."""
import csv
import io
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib import admin
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Organization, User
from ai_validation.models import DocumentValidation, ManualReviewQueue, VendorRiskProfile
from audit_logs.models import AuditLog
from audit_logs.services import log_action
from communication.models import ChatToken
from reports.models import Report
from vendors.models import Document, DocumentType, Industry, Vendor

pytestmark = pytest.mark.django_db

ACCOUNTS = "/api/accounts"
LOGS = "/api/audit_logs/"


@pytest.fixture(autouse=True)
def _clear_throttles():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def industry():
    return Industry.objects.create(name="Technology")


@pytest.fixture
def vendor(verified_org, industry):
    return Vendor.objects.create(
        organization=verified_org, name="Acme", industry=industry,
        country="India", contact_email="acme@vendor.test",
    )


@pytest.fixture
def document(vendor):
    return Document.objects.create(
        vendor=vendor, document_type=DocumentType.objects.create(name="Audit Doc"),
        status="uploaded", file="vendor_documents/2024/01/test.pdf",
    )


@pytest.fixture
def other_org():
    return Organization.objects.create(
        name="Other Org", industry="Retail", country="India",
        primary_email="admin@other.test", is_verified=True, email_verification_token="c" * 64,
    )


def entries(action):
    return list(AuditLog.objects.filter(action=action))


def only(action):
    found = entries(action)
    assert len(found) == 1, f"{action}: expected 1 entry, got {len(found)}"
    return found[0]


def dump():
    return " ".join(str(log.details) for log in AuditLog.objects.all())


def link_parts(user):
    from accounts.utils.tokens import account_token_generator

    return urlsafe_base64_encode(force_bytes(user.id)), account_token_generator.make_token(user)


# ── Authentication ───────────────────────────────────────────────────────────

def test_login_wrong_password_logs_failure_without_password(anon_client, officer_user):
    anon_client.post(f"{ACCOUNTS}/auth/login/", {"email": officer_user.email, "password": "Wr0ng-Secret!"})

    log = only("login_failed")
    assert log.actor is None
    assert log.details == {"email": officer_user.email, "reason": "invalid_credentials"}
    assert "Wr0ng-Secret!" not in dump()


def test_logout_logs_actor(officer_client, officer_user):
    refresh = str(RefreshToken.for_user(officer_user))

    res = officer_client.post(f"{ACCOUNTS}/auth/logout/", {"refresh": refresh}, format="json")

    assert res.status_code == 200
    assert only("user_logout").actor == officer_user


# ── Password flows ───────────────────────────────────────────────────────────

def test_forgot_password_logs_request_and_email_without_link(anon_client, officer_user, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        anon_client.post(f"{ACCOUNTS}/auth/password/forgot/", {"email": officer_user.email})

    assert only("password_reset_requested").actor is None
    assert only("email_sent").details == {"email_type": "password_reset", "recipient": officer_user.email}
    assert "http" not in dump() and "token" not in dump()


def test_password_reset_completion_logs_target_user(anon_client, officer_user):
    uid, token = link_parts(officer_user)

    res = anon_client.post(f"{ACCOUNTS}/auth/password/reset/",
                           {"uid": uid, "token": token, "password": "NewSecure@99"})

    assert res.status_code == 200
    assert only("password_reset_completed").actor == officer_user
    assert "NewSecure@99" not in dump() and token not in dump()


def test_forced_password_change_logs_change_and_confirmed_role(must_change_client, must_change_user):
    must_change_user.role = User.Role.PENDING
    must_change_user.intended_role = User.Role.OFFICER
    must_change_user.is_active = True
    must_change_user.save()

    res = must_change_client.post(
        f"{ACCOUNTS}/auth/password/change/",
        {"current_password": "Temp@1234", "new_password": "Zq9!vortex-Lime", "confirm_password": "Zq9!vortex-Lime"},
    )

    assert res.status_code == 200, res.data
    assert only("password_changed").actor == must_change_user
    assert only("user_role_confirmed").details["changes"]["role"] == {
        "before": User.Role.PENDING, "after": User.Role.OFFICER,
    }


def test_admin_password_reset_logs_admin_as_actor(admin_client, admin_user, officer_user, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        res = admin_client.post(f"{ACCOUNTS}/users/{officer_user.id}/reset-password/")

    assert res.status_code == 200, res.data
    assert only("password_reset_by_admin").actor == admin_user
    assert only("email_sent").details["email_type"] == "temporary_password"


# ── User lifecycle ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("start, action", [(True, "user_disabled"), (False, "user_enabled")])
def test_user_activation_change_logs_before_and_after(admin_client, officer_user, start, action):
    User.objects.filter(pk=officer_user.pk).update(is_active=start)

    res = admin_client.patch(f"{ACCOUNTS}/users/{officer_user.id}/", {"is_active": not start}, format="json")

    assert res.status_code == 200, res.data
    assert only(action).details["changes"]["is_active"] == {"before": start, "after": not start}
    assert entries("user_updated") == []


def test_delete_user_keeps_actor_identity_on_old_entries(admin_client, officer_user):
    log_action(action="vendor_created", entity_type="Vendor", entity_id="v1",
               actor=officer_user, organization=officer_user.organization)

    res = admin_client.delete(f"{ACCOUNTS}/users/{officer_user.id}/")

    assert res.status_code == 204
    assert only("user_deleted").details["target_email"] == officer_user.email
    row = admin_client.get(LOGS, {"action": "vendor_created"}).data["results"][0]
    assert (row["actor_email"], row["actor_name"]) == (officer_user.email, "Officer User")


# ── Vendors ──────────────────────────────────────────────────────────────────

def test_vendor_create_logs_requesting_officer(officer_client, officer_user, industry):
    res = officer_client.post("/api/vendors/", {
        "name": "New Co", "country": "India", "contact_email": "new@co.test", "industry": str(industry.id),
    }, format="json")

    assert res.status_code == 201, res.data
    log = only("vendor_created")
    assert log.actor == officer_user
    assert log.ip_address == "127.0.0.1"


def test_vendor_edit_logs_before_and_after(officer_client, officer_user, vendor):
    officer_client.patch(f"/api/vendors/{vendor.id}/", {"name": "Acme Two"}, format="json")

    log = only("vendor_updated")
    assert log.actor == officer_user
    assert log.details["changes"] == {"name": {"before": "Acme", "after": "Acme Two"}}


def test_csv_import_logs_summary_and_per_vendor_actor(officer_client, officer_user, industry):
    csv = b"name,contact_email,country,industry\nBulk Co,bulk@co.test,India,Technology\nBad,not-an-email,India,Technology\n"

    res = officer_client.post("/api/vendors/bulk-upload/",
                              {"csv_file": SimpleUploadedFile("v.csv", csv, "text/csv")}, format="multipart")

    assert res.status_code == 200, res.data
    summary = only("bulk_upload_completed")
    assert (summary.details["total"], summary.details["success"], summary.details["failed"]) == (2, 1, 1)
    created = only("vendor_created")
    assert created.details["actor_email"] == officer_user.email
    assert created.ip_address == "127.0.0.1"


# ── Documents ────────────────────────────────────────────────────────────────

def test_public_upload_with_staff_token_is_not_attributed_to_that_user(officer_client, vendor, document, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    Document.objects.filter(pk=document.pk).update(status="pending", file="")
    vendor.upload_token = "t" * 40
    vendor.upload_token_expires_at = timezone.now() + timedelta(days=1)
    vendor.save()
    AuditLog.objects.all().delete()  # drop the fixture's own entries
    pdf = SimpleUploadedFile("cert.pdf", b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF", "application/pdf")

    res = officer_client.post(f"/api/vendors/upload/{vendor.upload_token}/",
                              {"document_id": str(document.id), "file": pdf}, format="multipart")

    assert res.status_code in (200, 201), res.data
    log = only("document_uploaded")
    assert log.actor is None
    assert log.details["uploaded_by"] == "vendor"
    assert vendor.upload_token not in dump()


def test_expiry_task_run_inside_a_request_has_no_user_actor(officer_user, document):
    from audit_logs.context import client_context
    from vendors.tasks import expire_overdue_documents

    Document.objects.filter(pk=document.pk).update(status="valid", expiry_date=date(2000, 1, 1))
    request = RequestFactory().get("/")
    request.user = officer_user

    with client_context(request=request):
        expire_overdue_documents()

    log = only("document_expired")
    assert log.actor is None
    assert log.ip_address is None


# ── AI validation, review, risk ──────────────────────────────────────────────

def run_failing_validation(document, officer, secret, max_retries=0):
    """Run the task with a crashing pipeline; max_retries=0 makes this attempt the last."""
    from ai_validation.tasks import validate_document_async

    with patch("ai_validation.services.orchestrator.ValidationOrchestrator.validate_document",
               side_effect=RuntimeError(secret)), \
         patch.object(validate_document_async, "max_retries", max_retries), \
         pytest.raises(Exception):
        validate_document_async.apply(
            args=[str(document.id)], kwargs={"triggered_by": str(officer.id)})


def test_failed_validation_logs_once_as_ai_without_exception_text(admin_client, document, officer_user):
    run_failing_validation(document, officer_user, "provider said: key=AIza-secret /srv/docs/x.pdf")

    log = only("validation_failed")
    assert log.actor is None
    assert log.details["error"] == "system_error"
    assert "AIza-secret" not in dump()
    assert only("validation_triggered").actor == officer_user
    row = admin_client.get(LOGS, {"action": "validation_failed"}).data["results"][0]
    assert (row["actor_name"], row["actor_email"]) == ("AI", "AI")


def test_validation_attempt_that_will_be_retried_logs_no_failure(document, officer_user):
    run_failing_validation(document, officer_user, "boom", max_retries=3)

    assert entries("validation_failed") == []
    assert len(entries("validation_triggered")) == 1


def test_rerun_validation_logs_start_again(document, officer_user):
    run_failing_validation(document, officer_user, "boom")
    run_failing_validation(document, officer_user, "boom")

    assert sorted(log.details["rerun"] for log in entries("validation_triggered")) == [False, True]


def test_review_resolution_logs_reviewer_and_vendor(officer_client, officer_user, document):
    validation = DocumentValidation.objects.create(
        document=document, status="completed", started_at=timezone.now())
    review = ManualReviewQueue.objects.create(document_validation=validation, reason="low confidence")

    res = officer_client.post(f"/api/ai-validation/manual-reviews/{review.id}/resolve/",
                              {"decision": "rejected", "notes": "wrong file"}, format="json")

    assert res.status_code == 200, res.data
    log = only("review_resolved")
    assert log.actor == officer_user
    assert log.details["vendor_id"] == str(document.vendor_id)


def test_risk_recalculation_logs_one_entry_with_before_and_after(officer_client, officer_user, vendor):
    from ai_validation.services.risk_calculator import RiskCalculator

    profile = RiskCalculator().calculate(vendor)
    AuditLog.objects.all().delete()
    VendorRiskProfile.objects.filter(pk=profile.pk).update(risk_score=77, risk_level="high")

    res = officer_client.post(f"/api/ai-validation/risk-profiles/{profile.id}/recalculate/")

    assert res.status_code == 200, res.data
    log = only("risk_recalculated")
    assert log.actor == officer_user
    assert log.details["before"] == {"risk_score": 77.0, "risk_level": "high"}
    assert set(log.details["after"]) == {"risk_score", "risk_level"}


# ── Chat and reports ─────────────────────────────────────────────────────────

def test_chat_start_logged_once_across_repeat_verification(anon_client, vendor, officer_user):
    link = ChatToken.objects.create(vendor=vendor, created_by=officer_user, sent_to_email=vendor.contact_email)
    body = {"token": str(link.token), "otp_code": link.otp_code}

    first = anon_client.post("/api/communication/verify-otp/", body, format="json")
    second = anon_client.post("/api/communication/verify-otp/", body, format="json")

    assert (first.status_code, second.status_code) == (200, 200)
    log = only("chat_started")
    assert log.actor is None
    assert link.otp_code not in str(log.details) and str(link.token) not in str(log.details)


def test_report_download_logs_downloader(officer_client, officer_user, verified_org, vendor):
    report = Report.objects.create(
        organization=verified_org, report_type="compliance_summary", title="Q1",
        generated_by=officer_user, status="generated", vendor=vendor, data={},
    )

    with patch("reports.views.PDFExporter") as exporter:
        exporter.return_value.export.return_value = b"%PDF-1.4"
        res = officer_client.get(f"/api/reports/{report.id}/download_pdf/")

    assert res.status_code == 200
    log = only("report_downloaded")
    assert log.actor == officer_user
    assert log.details["vendor_id"] == str(vendor.id)


# ── Client IP ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("trusted, forwarded, expected", [
    ([], "203.0.113.9", "198.51.100.1"),
    (["10.0.0.0/8"], "203.0.113.9", "198.51.100.1"),
    (["198.51.100.1"], "203.0.113.9, 192.0.2.7", "192.0.2.7"),
    (["198.51.100.0/24"], "garbage", "198.51.100.1"),
])
def test_login_ip_honours_forwarded_header_only_from_trusted_proxy(
    anon_client, officer_user, settings, trusted, forwarded, expected,
):
    settings.TRUSTED_PROXIES = trusted

    anon_client.post(f"{ACCOUNTS}/auth/login/", {"email": officer_user.email, "password": "nope"},
                     REMOTE_ADDR="198.51.100.1", HTTP_X_FORWARDED_FOR=forwarded)

    assert only("login_failed").ip_address == expected


# ── Reading the trail ────────────────────────────────────────────────────────

def make_log(org, actor=None, **extra):
    return AuditLog.objects.create(
        organization=org, actor=actor, action="vendor_created", entity_type="Vendor",
        entity_id=extra.pop("entity_id", "e"), **extra,
    )


def test_actors_endpoint_lists_only_own_organization(admin_client, admin_user, officer_user, verified_org, other_org):
    outsider = User.objects.create_user(
        email="x@other.test", password="Outsider@1234", role=User.Role.OFFICER, organization=other_org)
    make_log(verified_org, officer_user)
    make_log(verified_org, officer_user)
    make_log(other_org, outsider)

    res = admin_client.get(f"{LOGS}actors/")

    assert res.status_code == 200
    assert [a["email"] for a in res.data] == [officer_user.email]


def test_actors_endpoint_viewer_forbidden(viewer_client):
    assert viewer_client.get(f"{LOGS}actors/").status_code == 403


def test_list_page_size_is_honoured(admin_client, verified_org):
    for _ in range(3):
        make_log(verified_org)

    res = admin_client.get(LOGS, {"page_size": 2})

    assert (res.data["count"], len(res.data["results"])) == (3, 2)


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r"])
def test_csv_export_neutralizes_formula_cells(admin_client, verified_org, prefix):
    value = f"{prefix}1+1"
    make_log(verified_org, entity_id=value)

    res = admin_client.get(f"{LOGS}export_csv/")

    rows = list(csv.reader(io.StringIO(res.content.decode(), newline="")))
    assert rows[1][4] == f"'{value}"


@pytest.mark.parametrize("params", [
    {"date_from": "yesterday"}, {"date_to": "2024-02-30"}, {"actor": "not-a-uuid"},
])
@pytest.mark.parametrize("path", ["", "export_csv/"])
def test_bad_filter_value_returns_400(admin_client, path, params):
    assert admin_client.get(LOGS + path, params).status_code == 400


@pytest.mark.parametrize("path", ["", "export_csv/"])
def test_vendor_filter_finds_chat_and_risk_entries(officer_client, officer_user, vendor, industry, path):
    from ai_validation.services.risk_calculator import RiskCalculator

    link = ChatToken.objects.create(vendor=vendor, created_by=officer_user, sent_to_email=vendor.contact_email)
    APIClient().post("/api/communication/verify-otp/",
                     {"token": str(link.token), "otp_code": link.otp_code}, format="json")
    RiskCalculator().calculate(vendor, actor=officer_user)

    res = officer_client.get(LOGS + path, {"vendor": str(vendor.id)})

    body = res.content.decode()
    assert "Chat Started" in body or "chat_started" in body
    assert "Risk Recalculated" in body or "risk_recalculated" in body


def test_django_admin_cannot_add_change_or_delete_entries(rf, admin_user):
    admin_user.is_staff = admin_user.is_superuser = True
    request = rf.get("/")
    request.user = admin_user

    model_admin = admin.site._registry.get(AuditLog)

    assert model_admin is not None
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request)
    assert not model_admin.has_delete_permission(request)


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_api_cannot_modify_entries(admin_client, verified_org, method):
    log = make_log(verified_org)
    url = LOGS if method == "post" else f"{LOGS}{log.id}/"

    res = getattr(admin_client, method)(url, {"action": "user_login"}, format="json")

    assert res.status_code == 405
    log.refresh_from_db()
    assert log.action == "vendor_created"


@pytest.mark.parametrize("path", ["", "export_csv/"])
def test_other_organization_entries_are_invisible(admin_client, other_org, path):
    foreign = make_log(other_org, entity_id="foreign-entry")

    listed = admin_client.get(LOGS + path)
    detail = admin_client.get(f"{LOGS}{foreign.id}/")

    assert "foreign-entry" not in listed.content.decode()
    assert detail.status_code == 404


@pytest.mark.parametrize("by_officer, expected", [(False, 0), (True, 1)])
def test_unchanged_risk_recalculation_logs_only_when_requested(vendor, officer_user, by_officer, expected):
    from ai_validation.services.risk_calculator import RiskCalculator

    RiskCalculator().calculate(vendor)
    AuditLog.objects.all().delete()

    RiskCalculator().calculate(vendor, actor=officer_user if by_officer else None)

    assert len(entries("risk_recalculated")) == expected


@pytest.mark.parametrize("start_status, expected", [("uploaded", 1), ("expired", 0)])
def test_validation_logs_expiry_only_on_transition(document, start_status, expected):
    from ai_validation.services.orchestrator import ValidationOrchestrator

    Document.objects.filter(pk=document.pk).update(status=start_status)
    document.refresh_from_db()
    validation = DocumentValidation.objects.create(
        document=document, status="processing", started_at=timezone.now())
    validation.run_file_name = document.file.name

    ValidationOrchestrator()._complete(validation, document, MagicMock(expiry_date=date(2000, 1, 1)))

    assert len(entries("document_expired")) == expected


@pytest.mark.parametrize("start_status, expected", [("flagged", 1), ("expired", 0)])
def test_review_approval_logs_expiry_only_on_transition(officer_client, document, start_status, expected):
    Document.objects.filter(pk=document.pk).update(status=start_status, expiry_date=date(2000, 1, 1))
    validation = DocumentValidation.objects.create(
        document=document, status="completed", started_at=timezone.now())
    review = ManualReviewQueue.objects.create(document_validation=validation, reason="check")

    res = officer_client.post(f"/api/ai-validation/manual-reviews/{review.id}/resolve/",
                              {"decision": "approved", "notes": "ok"}, format="json")

    assert res.status_code == 200, res.data
    assert len(entries("document_expired")) == expected


def test_start_log_failure_does_not_stop_validation(document):
    from ai_validation.tasks import validate_document_async

    outcome = MagicMock(status="completed", requires_manual_review=False, overall_confidence=90)
    with patch("ai_validation.tasks._log_started", side_effect=RuntimeError("audit down")), \
         patch("ai_validation.services.orchestrator.ValidationOrchestrator.validate_document",
               return_value=outcome) as pipeline:
        result = validate_document_async.apply(args=[str(document.id)])

    assert result.successful(), result.result
    pipeline.assert_called_once()
