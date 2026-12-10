import pytest
from decimal import Decimal
from unittest.mock import patch

from django.apps import apps
from django.utils import timezone

from ai_validation.models import AIAuditLog, DocumentValidation, default_model_used
from ai_validation.services.langchain_client import _PRIMARY_MODEL
from reports.services import ReportGenerator
from vendors.models import Document, DocumentType, Industry, Vendor


@pytest.mark.parametrize("name", ["AIReview", "HumanReview", "VendorRiskScore"])
def test_legacy_vendor_models_are_removed(name):
    with pytest.raises(LookupError):
        apps.get_model("vendors", name)


def test_default_model_follows_the_langchain_client():
    assert default_model_used() == _PRIMARY_MODEL
    assert default_model_used() != "gemini-1.5-flash"


@pytest.mark.django_db
def test_audit_log_defaults_to_the_client_model(verified_org):
    industry = Industry.objects.create(name="Technology")
    vendor = Vendor.objects.create(
        organization=verified_org, name="V", industry=industry,
        country="India", contact_email="v@vendor.com",
    )
    document = Document.objects.create(
        vendor=vendor, document_type=DocumentType.objects.create(name="Report"), status="valid",
    )
    validation = DocumentValidation.objects.create(
        document=document, status="completed", started_at=timezone.now(),
        overall_confidence=Decimal("80"),
    )

    log = AIAuditLog.objects.create(
        document_validation=validation, validation_step="relevance",
        prompt_sent="p", raw_response="r",
    )

    assert log.model_used == _PRIMARY_MODEL


@pytest.mark.django_db
def test_report_generation_failure_is_still_logged_and_raised(verified_org, caplog):
    with patch.object(ReportGenerator, "_generate_vendor_risk", side_effect=RuntimeError("boom")):
        with caplog.at_level("ERROR"):
            with pytest.raises(RuntimeError):
                ReportGenerator().generate("vendor_risk", verified_org)
    assert "report.generate_failed" in caplog.text
