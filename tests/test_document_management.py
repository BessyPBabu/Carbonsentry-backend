"""Document management: upload checks, file access, versions, resend and listing."""
import importlib
import uuid
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.apps import apps
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import Resolver404, clear_url_caches, resolve
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization
from ai_validation.models import DocumentValidation, ManualReviewQueue
from ai_validation.services import input_gate
from ai_validation.services.orchestrator import ValidationOrchestrator
from audit_logs.models import AuditLog
from vendors.models import Document, DocumentType, Industry, Vendor

PDF = b"%PDF-1.4 " + bytes(range(256)) * 8
DOCS_URL = "/api/vendors/documents/"
TOKEN = "doc-mgmt-token"
DELAY_VALIDATION = "ai_validation.tasks.validate_document_async.delay"
DELAY_EMAIL = "vendors.services.email_tasks.send_bulk_vendor_emails_task.delay"


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def vendor(verified_org):
    return Vendor.objects.create(
        organization=verified_org, name="Acme Corp",
        industry=Industry.objects.create(name="Technology"), country="India",
        contact_email="acme@acme.com", upload_token=TOKEN,
        upload_token_expires_at=timezone.now() + timedelta(hours=1),
    )


def _document(vendor, name="Emission Report", **fields):
    doc_type = DocumentType.objects.create(name=name)
    return Document.objects.create(vendor=vendor, document_type=doc_type, **fields)


@pytest.fixture
def document(vendor):
    return _document(vendor)


@pytest.fixture
def stored_document(vendor):
    doc = _document(vendor, status="uploaded")
    doc.file.save("evidence.pdf", ContentFile(PDF))
    return doc


def _upload(document_id, name="evidence.pdf", content=PDF, **extra):
    return APIClient().post(f"/api/vendors/upload/{TOKEN}/", {
        "document_id": str(document_id),
        "file": SimpleUploadedFile(name, content),
        **extra,
    }, format="multipart")


# ── Public upload ─────────────────────────────────────────────────────────────

@pytest.mark.django_db
@pytest.mark.parametrize("name, content, message", [
    ("report.docx", PDF, "Unsupported file type"),
    ("page.pdf", b"<html><script>alert(1)</script></html>", "does not match its extension"),
    ("big.pdf", PDF + b"0" * (10 * 1024 * 1024), "10MB or smaller"),
    ("empty.pdf", b"", "The file is empty"),
], ids=["extension", "renamed-html", "oversize", "empty"])
def test_upload_bad_file_is_rejected_and_nothing_saved(document, tmp_path, name, content, message):
    response = _upload(document.id, name, content)

    document.refresh_from_db()
    assert response.status_code == 400
    assert message in str(response.data["file"])
    assert (document.status, document.upload_attempts, bool(document.file)) == ("pending", 0, False)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


@pytest.mark.django_db
def test_upload_valid_file_stores_random_name_and_keeps_metadata(document):
    _upload(document.id, "Acme Q1 report.pdf")

    document.refresh_from_db()
    assert "Acme" not in document.file.name and document.file.name.endswith(".pdf")
    assert (document.file_name, document.file_size) == ("Acme Q1 report.pdf", len(PDF))


@pytest.mark.django_db
def test_upload_valid_file_writes_audit_entry(document):
    _upload(document.id)

    assert AuditLog.objects.filter(
        action="document_uploaded", entity_id=str(document.id), details__file_name="evidence.pdf",
    ).exists()


@pytest.mark.django_db
def test_upload_validation_queue_failure_still_returns_200(document):
    with patch(DELAY_VALIDATION, side_effect=ConnectionError("broker down")):
        response = _upload(document.id)

    document.refresh_from_db()
    assert (response.status_code, document.status) == (200, "uploaded")


@pytest.mark.django_db
def test_upload_malformed_document_id_returns_400(vendor):
    assert _upload("not-a-uuid").status_code == 400


@pytest.mark.django_db
def test_upload_token_survives_while_a_rejected_document_remains(vendor, document):
    _document(vendor, "ISO Certificate", status="invalid")

    response = _upload(document.id)

    vendor.refresh_from_db()
    assert (response.data["all_complete"], vendor.upload_token) == (False, TOKEN)


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["invalid", "expired"])
def test_reupload_rejected_document_adds_version_and_clears_old_results(document, status):
    _upload(document.id)
    document.refresh_from_db()
    first_file = document.file.path
    Document.objects.filter(pk=document.pk).update(status=status, expiry_date=date(2020, 1, 1))
    validation = DocumentValidation.objects.create(
        document=document, status="completed", flagged_reason="document_expired",
        overall_confidence=20,
    )
    Vendor.objects.filter(pk=document.vendor_id).update(
        upload_token=TOKEN, upload_token_expires_at=timezone.now() + timedelta(hours=1))

    response = _upload(document.id)

    document.refresh_from_db()
    validation.refresh_from_db()
    assert response.status_code == 200
    assert list(document.versions.values_list("version_number", flat=True)) == [1, 2]
    assert open(first_file, "rb").read() == PDF and document.file.path != first_file
    assert (document.status, document.expiry_date) == ("uploaded", None)
    assert (validation.status, validation.flagged_reason, validation.overall_confidence) == (
        "pending", "", None)


@pytest.mark.django_db
def test_review_queue_flag_after_resolved_review_creates_new_pending_review(stored_document):
    validation = DocumentValidation.objects.create(document=stored_document)
    ManualReviewQueue.objects.create(
        document_validation=validation, reason="first run", status="resolved")

    ValidationOrchestrator._queue(
        object.__new__(ValidationOrchestrator), validation, "high", "second run")

    assert validation.manual_reviews.filter(status="pending", reason="second run").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("status, codes, reason", [
    ("invalid", "failed_at:input_gate", "could not be read"),
    ("invalid", "missing_co2_value", "emissions figure"),
    ("expired", "", None),
])
def test_upload_form_lists_rejected_document_with_friendly_reason(vendor, status, codes, reason):
    doc = _document(vendor, status=status, expiry_date=date(2020, 1, 1))
    DocumentValidation.objects.create(document=doc, flagged_reason=codes)

    response = APIClient().get(f"/api/vendors/upload/{TOKEN}/")

    [listed] = response.data["pending_documents"]
    assert (listed["status"], listed["expiry_date"]) == (status, "2020-01-01")
    assert listed["rejection_reason"] is None if reason is None else reason in listed["rejection_reason"]
    assert not codes or codes not in str(response.data)


# ── File access ───────────────────────────────────────────────────────────────

@pytest.mark.django_db
@pytest.mark.parametrize("expires_in", [timedelta(hours=1), None], ids=["valid", "no-expiry"])
def test_file_and_download_anonymous_with_vendor_token_are_refused(stored_document, expires_in):
    Vendor.objects.filter(pk=stored_document.vendor_id).update(
        upload_token_expires_at=timezone.now() + expires_in if expires_in else None)

    codes = [
        APIClient().get(f"{DOCS_URL}{stored_document.id}/{kind}/?token={TOKEN}").status_code
        for kind in ("file", "download")
    ]

    assert codes == [401, 401]


@pytest.mark.django_db
@pytest.mark.parametrize("client_name", ["admin_client", "officer_client", "viewer_client"])
def test_file_view_org_member_gets_nosniff_attachment(request, stored_document, client_name):
    response = request.getfixturevalue(client_name).get(f"{DOCS_URL}{stored_document.id}/file/")

    assert response.status_code == 200
    assert response["Content-Disposition"].startswith("attachment")
    assert response["X-Content-Type-Options"] == "nosniff"


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["file", "download"])
def test_file_and_download_other_organization_document_returns_404(officer_client, kind):
    other = Organization.objects.create(name="Other Corp", primary_email="o@other.com")
    foreign = Vendor.objects.create(
        organization=other, name="Foreign", country="India", contact_email="f@f.com",
        industry=Industry.objects.create(name="Mining"))
    doc = _document(foreign, status="uploaded")
    doc.file.save("evidence.pdf", ContentFile(PDF))

    assert officer_client.get(f"{DOCS_URL}{doc.id}/{kind}/").status_code == 404


def test_media_url_is_not_routed_even_in_debug(settings):
    import carbonsentry.urls
    settings.DEBUG = True
    try:
        importlib.reload(carbonsentry.urls)
        clear_url_caches()
        with pytest.raises(Resolver404):
            resolve("/media/vendor_documents/a.pdf")
    finally:
        settings.DEBUG = False
        importlib.reload(carbonsentry.urls)
        clear_url_caches()


@pytest.mark.django_db
@pytest.mark.parametrize("suffix", ["", "{id}/"], ids=["list", "detail"])
def test_document_api_file_field_is_null(officer_client, stored_document, suffix):
    data = officer_client.get(DOCS_URL + suffix.format(id=stored_document.id)).data

    row = data["results"][0] if "results" in data else data
    assert row["file"] is None


# ── List ──────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_list_non_numeric_page_returns_400(officer_client):
    assert officer_client.get(DOCS_URL, {"page": "abc"}).status_code == 400


@pytest.mark.django_db
def test_list_status_counts_cover_all_pages_and_ignore_status_filter(officer_client, vendor):
    for index, status in enumerate(["pending", "pending", "valid", "flagged"]):
        _document(vendor, f"Type {index}", status=status)

    data = officer_client.get(DOCS_URL, {"page_size": 1, "status": "valid"}).data

    counts = data["status_counts"]
    assert (counts["pending"], counts["valid"], counts["flagged"], data["count"]) == (2, 1, 1, 1)


# ── Resend link ───────────────────────────────────────────────────────────────

def _resend(client, document):
    return client.post(f"{DOCS_URL}{document.id}/resend-link/")


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["invalid", "expired"])
def test_resend_queues_email_without_sending_or_changing_status(officer_client, vendor, mailoutbox, status):
    doc = _document(vendor, status=status)

    with patch(DELAY_EMAIL) as delay:
        response = _resend(officer_client, doc)

    doc.refresh_from_db()
    assert (response.status_code, response.data["status"], doc.status) == (200, "queued", status)
    assert delay.call_args.args[0]["document_ids"] == [str(doc.id)]
    assert not mailoutbox


@pytest.mark.django_db
def test_resend_job_emails_only_that_document_and_replaces_old_link(
        officer_client, vendor, document, mailoutbox):
    from vendors.services.email_tasks import send_bulk_vendor_emails_task
    _document(vendor, "ISO Certificate")
    with patch(DELAY_EMAIL) as delay:
        _resend(officer_client, document)
    assert delay.called

    with patch("vendors.services.email_tasks.time.sleep"):
        send_bulk_vendor_emails_task.apply(args=[delay.call_args.args[0]])

    [message] = mailoutbox
    assert "Emission Report" in message.body and "ISO Certificate" not in message.body
    assert APIClient().get(f"/api/vendors/upload/{TOKEN}/").status_code == 404


@pytest.mark.django_db
def test_resend_queue_unavailable_returns_503(officer_client, document):
    with patch(DELAY_EMAIL, side_effect=ConnectionError("broker down")):
        response = _resend(officer_client, document)

    assert response.status_code == 503


@pytest.mark.django_db
@pytest.mark.parametrize("client_name", ["admin_client", "viewer_client"])
def test_resend_non_officer_is_forbidden(request, document, client_name):
    assert _resend(request.getfixturevalue(client_name), document).status_code == 403


# ── Input gate and migration ──────────────────────────────────────────────────

def test_input_gate_file_over_configured_limit_is_too_large(tmp_path):
    path = tmp_path / "big.pdf"
    path.write_bytes(PDF + b"0" * (10 * 1024 * 1024))

    assert input_gate.run(str(path)) == (False, "file_too_large")


@pytest.mark.django_db
def test_backfill_migration_creates_version_one_for_existing_files(stored_document):
    migration = importlib.import_module("vendors.migrations.0011_backfill_document_versions")

    migration.backfill(apps, None)

    [version] = stored_document.versions.all()
    assert (version.version_number, version.file_size) == (1, len(PDF))
