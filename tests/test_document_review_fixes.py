"""Regression tests for the document management review findings."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from ai_validation.models import DocumentValidation, ManualReviewQueue
from ai_validation.services.reset import reset_validation
from ai_validation.tasks import validate_document_async
from vendors.models import Document, DocumentType, Industry, Vendor


@pytest.fixture
def vendor(verified_org):
    return Vendor.objects.create(
        organization=verified_org, name="Acme", country="India",
        industry=Industry.objects.create(name="Review Fix Industry"),
        contact_email="v@acme.test", upload_token="old-token",
        upload_token_expires_at=timezone.now() + timedelta(days=1),
    )


@pytest.fixture
def document(vendor):
    return Document.objects.create(
        vendor=vendor, document_type=DocumentType.objects.create(name="Certificate"),
        status="uploaded", file="vendor_documents/old.pdf",
    )


def _upload(client, document):
    Document.objects.filter(pk=document.pk).update(status="pending")
    return client.post(
        "/api/vendors/upload/old-token/",
        {"document_id": str(document.id),
         "file": SimpleUploadedFile("new.pdf", b"%PDF-1.4 new")},
        format="multipart",
    )


@pytest.mark.django_db
def test_run_for_replaced_file_writes_nothing(document):
    def replace_file_mid_run(path):
        Document.objects.filter(pk=document.pk).update(file="vendor_documents/new.pdf")
        reset_validation(DocumentValidation.objects.get(document=document))
        return False, "file_too_small"

    with patch("ai_validation.services.orchestrator.gate_run", side_effect=replace_file_mid_run):
        result = validate_document_async.apply(args=[str(document.id)]).get()

    document.refresh_from_db()
    validation = DocumentValidation.objects.get(document=document)
    assert result["error"] == "superseded"
    assert (document.status, document.file.name) == ("uploaded", "vendor_documents/new.pdf")
    assert (validation.status, validation.flagged_reason) == ("pending", "")
    assert not ManualReviewQueue.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["resolve", "assign"])
def test_resolved_review_cannot_be_acted_on(officer_client, document, action):
    validation = DocumentValidation.objects.create(document=document, status="completed")
    review = ManualReviewQueue.objects.create(
        document_validation=validation, reason="old file", status="resolved",
        resolution_decision="superseded",
    )

    res = officer_client.post(
        f"/api/ai-validation/manual-reviews/{review.id}/{action}/",
        {"decision": "approved", "notes": "Checked"}, format="json",
    )

    assert res.status_code == 409
    document.refresh_from_db()
    assert document.status == "uploaded"


@pytest.mark.django_db
def test_upload_recalculates_vendor_risk(anon_client, document, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    with patch("ai_validation.services.risk_calculator.RiskCalculator.calculate") as calculate:
        assert _upload(anon_client, document).status_code == 200

    calculate.assert_called_once()


@pytest.mark.django_db
def test_upload_keeps_a_link_issued_during_the_request(
    anon_client, vendor, document, settings, tmp_path,
):
    settings.MEDIA_ROOT = str(tmp_path)

    def issue_new_link(*args):
        Vendor.objects.filter(pk=vendor.pk).update(upload_token="new-token")

    with patch("ai_validation.tasks.validate_document_async.delay", side_effect=issue_new_link):
        assert _upload(anon_client, document).status_code == 200

    vendor.refresh_from_db()
    assert vendor.upload_token == "new-token"


@pytest.mark.django_db
def test_placeholder_document_is_not_audited_as_uploaded(verified_org):
    from audit_logs.models import AuditLog
    from vendors.models import Document, DocumentType, Industry, Vendor

    vendor = Vendor.objects.create(
        organization=verified_org, name="Placeholder Co", country="India",
        industry=Industry.objects.create(name="Placeholder Industry"),
        contact_email="placeholder@example.com",
    )
    document = Document.objects.create(
        vendor=vendor, document_type=DocumentType.objects.create(name="Placeholder Type"),
    )

    assert not AuditLog.objects.filter(
        action="document_uploaded", entity_id=str(document.id),
    ).exists()
