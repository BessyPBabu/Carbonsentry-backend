"""Regression tests for the AI validation pipeline fixes.

Gemini is always faked at LangChainClient.call_structured (or _build_llm).
Dates are fixed values far in the past or future, so results do not depend on today.
Fixture PDFs in tests/fixtures/ run through the real poppler preprocessor.
"""
import base64
import io
import subprocess
import threading
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.conf import settings as django_settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image
from pdf2image.exceptions import PDFInfoNotInstalledError

from ai_validation.models import (
    DocumentValidation, ExtractedMetadata, ManualReviewQueue,
)
from ai_validation.services.authenticity_analyzer import AuthenticityAnalyzer
from ai_validation.services.langchain_client import LangChainClient
from ai_validation.services.relevance_classifier import RelevanceClassifier
from ai_validation.services.risk_calculator import RiskCalculator
from ai_validation.services.schemas import AuthenticityOutput, MetadataOutput, RelevanceOutput
from ai_validation.services.units import normalize_co2_unit, to_tonnes
from ai_validation.services.validators import DataValidator
from ai_validation.tasks import validate_document_async
from reports.services import PDFExporter
from vendors.models import Document, DocumentType, Industry, IndustryRequiredDocument, Vendor
from vendors.serializers.document_serializers import DocumentListSerializer
from vendors.views.upload_views import _rejection_reason

FIXTURES = Path(__file__).parent / "fixtures"
ORCHESTRATOR = "ai_validation.services.orchestrator"
STEPS = ["relevance", "authenticity", "extraction"]
AI_REASON = "AI service unavailable"

pytestmark = pytest.mark.django_db


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_files_and_cache(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    cache.clear()
    # The classifiers run in worker threads; keep those threads off the test database
    with patch.object(RelevanceClassifier, "_log"), patch.object(AuthenticityAnalyzer, "_log"):
        yield
    cache.clear()


class FakeGemini:
    def __init__(self):
        self.relevance = {"is_relevant": True, "document_type": "Emission Report", "confidence": 95}
        self.authenticity = {"score": 90, "indicators": ["a", "b", "c"], "red_flags": []}
        self.extraction = {
            "co2_value": 500, "co2_unit": "tonnes", "co2_confidence": 95,
            "issue_date": "2025-01-15", "issue_date_confidence": 95,
            "expiry_date": "2055-01-15", "expiry_date_confidence": 95,
            "issuing_authority": "Bureau Veritas", "issuing_authority_confidence": 95,
            "vendor_name": "Acme Corp", "reporting_period": "FY 2025",
        }
        self.failing_step = None
        self.prompts = {}
        self.images = {}

    def call(self, prompt, image_base64, schema, step="unknown", timeout_seconds=30):
        self.prompts[step] = prompt
        self.images[step] = image_base64
        if step == self.failing_step:
            return False, None, "503 unavailable"
        return True, schema(**getattr(self, step)), None


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(LangChainClient, "call_structured", lambda self, *a, **kw: fake.call(*a, **kw))
    return fake


@pytest.fixture
def industry(db):
    return Industry.objects.create(name="Technology")


@pytest.fixture
def vendor(verified_org, industry):
    return Vendor.objects.create(
        organization=verified_org, name="Acme Corp", industry=industry,
        country="India", contact_email="acme@acme.com",
    )


@pytest.fixture
def doc_type(db):
    return DocumentType.objects.create(name="Emission Report")


def _attach(document, content, name):
    document.file.save(name, ContentFile(content), save=True)
    return document


@pytest.fixture
def document(vendor, doc_type):
    doc = Document.objects.create(vendor=vendor, document_type=doc_type, status="uploaded")
    return _attach(doc, (FIXTURES / "text.pdf").read_bytes(), "text.pdf")


def _run(document, retries=0):
    return validate_document_async.apply(args=[str(document.id)], retries=retries).get()


def _state(document):
    document.refresh_from_db()
    return DocumentValidation.objects.get(document=document)


def _codes(document):
    return _state(document).flagged_reason.split(";")


def _assert_unfinished_and_queued(document, reason):
    validation = _state(document)
    assert (validation.status, document.status) == ("failed", "uploaded")
    assert reason in validation.flagged_reason
    assert validation.requires_manual_review is True
    [review] = validation.manual_reviews.all()
    assert (review.status, review.priority) == ("pending", "high")


# ── 1. AI failures are not judgements ─────────────────────────────────────────

@pytest.mark.parametrize("step", STEPS)
def test_task_ai_step_fails_on_first_attempt_retries_and_stays_processing(gemini, document, step):
    gemini.failing_step = step

    with pytest.raises(Retry):
        _run(document)

    validation = _state(document)
    assert (validation.status, document.status) == ("processing", "uploaded")
    assert not validation.manual_reviews.exists()


@pytest.mark.parametrize("step", STEPS)
def test_task_ai_step_fails_on_final_attempt_queues_review_without_approving(gemini, document, step):
    gemini.failing_step = step

    result = _run(document, retries=2)

    assert result["success"] is False
    _assert_unfinished_and_queued(document, AI_REASON)


def test_task_parallel_classify_timeout_on_final_attempt_queues_review(gemini, document, monkeypatch):
    release = threading.Event()

    def hang(self, *args, **kwargs):
        release.wait(5)
        return False, None, "too late"

    monkeypatch.setattr(RelevanceClassifier, "classify", hang)
    monkeypatch.setattr(f"{ORCHESTRATOR}._PARALLEL_TIMEOUT", 0.2)

    try:
        _run(document, retries=2)
    finally:
        release.set()

    _assert_unfinished_and_queued(document, AI_REASON)


def test_call_structured_model_returns_none_reports_failure():
    llm = MagicMock()
    llm.with_structured_output.return_value.invoke.return_value = None

    with patch("ai_validation.services.langchain_client._build_llm", return_value=llm):
        ok, output, err = LangChainClient().call_structured("p", "aW1n", RelevanceOutput)

    assert (ok, output, err) == (False, None, "empty_structured_output")


def test_task_poppler_missing_on_final_attempt_does_not_mark_document_invalid(gemini, document):
    with patch(
        "ai_validation.services.document_preprocessor.convert_from_path",
        side_effect=PDFInfoNotInstalledError("Is poppler installed and in PATH?"),
    ):
        _run(document, retries=2)

    _assert_unfinished_and_queued(document, "Document processing service unavailable")


# ── 2. Tolerant model output schemas ──────────────────────────────────────────

def test_authenticity_output_score_below_minimum_is_clamped():
    assert AuthenticityOutput(score=10).score == 50.0


def test_relevance_output_null_fields_are_coerced():
    output = RelevanceOutput(is_relevant=True, document_type=None, confidence=None, indicators=None)

    assert (output.document_type, output.confidence, output.indicators) == ("", 0.0, [])


def test_authenticity_output_null_lists_become_empty():
    output = AuthenticityOutput(score=80, indicators=None, red_flags=None)

    assert (output.indicators, output.red_flags) == ([], [])


def test_metadata_output_null_fields_are_coerced():
    output = MetadataOutput(co2_unit=None, co2_confidence=None, issuing_authority=None)

    assert (output.co2_unit, output.co2_confidence, output.issuing_authority) == ("", 0.0, "")


def test_metadata_output_thousands_separator_parses():
    assert MetadataOutput(co2_value="1,250").co2_value == 1250.0


@pytest.mark.parametrize("bad", ["about five", -5])
def test_pipeline_bad_co2_value_flags_it_and_keeps_other_fields(gemini, document, bad):
    gemini.extraction["co2_value"] = bad

    _run(document, retries=2)

    metadata = ExtractedMetadata.objects.get(document=document)
    assert (metadata.co2_value, metadata.issuing_authority) == (None, "Bureau Veritas")
    assert "invalid_co2_value" in _codes(document)


# ── 3. Stuck validation recovery ──────────────────────────────────────────────

def _stuck(document, age_seconds=3600, retry_count=0):
    validation = DocumentValidation.objects.create(
        document=document, status="processing", retry_count=retry_count)
    DocumentValidation.objects.filter(pk=validation.pk).update(
        updated_at=timezone.now() - timedelta(seconds=age_seconds))
    return validation


def _recover(delay=None):
    from ai_validation.tasks import recover_stuck_validations

    with patch.object(validate_document_async, "delay", delay or MagicMock()):
        return recover_stuck_validations()


def test_recover_stale_validation_is_requeued(document):
    _stuck(document)
    delay = MagicMock()

    result = _recover(delay)

    delay.assert_called_once_with(str(document.id), file_name=document.file.name)
    assert result == {"requeued": 1, "failed": 0}
    assert _state(document).status == "pending"


def test_recover_retries_exhausted_fails_and_queues_review(document):
    _stuck(document, retry_count=2)
    delay = MagicMock()

    _recover(delay)

    delay.assert_not_called()
    _assert_unfinished_and_queued(document, "Validation was interrupted")


def test_recover_fresh_validation_is_left_alone(document):
    _stuck(document, age_seconds=30)
    delay = MagicMock()

    result = _recover(delay)

    delay.assert_not_called()
    assert (result, _state(document).status) == ({"requeued": 0, "failed": 0}, "processing")


def test_recover_queueing_error_does_not_leave_processing(document):
    _stuck(document)

    _recover(MagicMock(side_effect=ConnectionError("broker down")))

    _assert_unfinished_and_queued(document, "Validation was interrupted")


def test_recover_file_replaced_meanwhile_is_not_overwritten(document):
    from ai_validation.services import run_guard

    _stuck(document, retry_count=2)
    real = run_guard.current_run

    def replace_then_guard(document_id, file_name):
        Document.objects.filter(pk=document_id).update(file="vendor_documents/new.pdf")
        return real(document_id, file_name)

    with patch.object(run_guard, "current_run", replace_then_guard):
        _recover()

    assert _state(document).status == "processing"
    assert not ManualReviewQueue.objects.exists()


def test_beat_schedule_includes_stuck_validation_recovery():
    tasks = [entry["task"] for entry in django_settings.CELERY_BEAT_SCHEDULE.values()]

    assert "ai_validation.tasks.recover_stuck_validations" in tasks


# ── 4. Document type matching ─────────────────────────────────────────────────

@pytest.mark.parametrize("detected, expected", [
    ("carbon_offset-certificate", "Carbon Offset Certificate"),
    ("Annual GHG Inventory Report 2025", "GHG Inventory Report"),
    ("Certificate", ""),
    ("Invoice", ""),
    ("", ""),
])
def test_normalise_type_model_answer_maps_to_named_type_or_blank(detected, expected):
    assert RelevanceClassifier()._normalise_type(detected) == expected


def test_pipeline_other_document_type_is_flagged_as_mismatch(gemini, document):
    gemini.relevance["document_type"] = "Sustainability Certificate"

    _run(document)

    assert "document_type_mismatch" in _codes(document)
    assert document.status == "flagged"


def test_pipeline_custom_requested_type_skips_mismatch_check(gemini, document, verified_org):
    custom = DocumentType.objects.create(name="Site Water Audit", organization=verified_org)
    Document.objects.filter(pk=document.pk).update(document_type=custom)

    _run(document)

    assert "document_type_mismatch" not in _codes(document)


def test_upload_page_type_mismatch_says_wrong_document():
    document = MagicMock(status="invalid")
    document.validation.flagged_reason = "document_type_mismatch"

    assert "requested compliance document" in _rejection_reason(document)


# ── 5. Expired documents ──────────────────────────────────────────────────────

def test_pipeline_expired_document_gets_expired_status_and_no_review(gemini, document):
    gemini.extraction.update(issue_date="2000-02-01", expiry_date="2001-01-01")

    _run(document)

    assert (_state(document).flagged_reason, document.status) == ("document_expired", "expired")
    assert not ManualReviewQueue.objects.exists()


def test_resolve_approving_past_expiry_review_gives_expired(officer_client, document):
    Document.objects.filter(pk=document.pk).update(status="flagged", expiry_date=date(2001, 1, 1))
    validation = DocumentValidation.objects.create(document=document, status="completed")
    review = ManualReviewQueue.objects.create(document_validation=validation, reason="check")

    response = officer_client.post(
        f"/api/ai-validation/manual-reviews/{review.id}/resolve/",
        {"decision": "approved", "notes": "Checked"}, format="json",
    )

    document.refresh_from_db()
    assert (response.status_code, document.status) == (200, "expired")


# ── 6. Required fields and vendor name ────────────────────────────────────────

@pytest.mark.parametrize("field, code", [
    ("vendor_name", "missing_vendor_name"),
    ("issuing_authority", "missing_issuing_authority"),
    ("issue_date", "missing_issue_date"),
    ("reporting_period", "missing_reporting_period"),
])
def test_pipeline_missing_required_field_is_flagged(gemini, document, field, code):
    gemini.extraction[field] = None

    _run(document)

    assert code in _codes(document)
    assert document.status == "flagged"


def test_pipeline_other_vendor_name_is_flagged(gemini, document):
    gemini.extraction["vendor_name"] = "Globex Industries"

    _run(document)

    assert "vendor_name_mismatch" in _codes(document)


def test_pipeline_vendor_name_with_legal_suffix_is_accepted(gemini, document):
    gemini.extraction["vendor_name"] = "ACME Corporation Pvt. Ltd."

    _run(document)

    assert (_state(document).flagged_reason, document.status) == ("", "valid")


# ── 7. Dates ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("overrides, code", [
    ({"issue_date": "2055-01-01"}, "future_issue_date"),
    ({"issue_date": "sometime last year"}, "invalid_issue_date"),
    ({"expiry_date": "soon"}, "invalid_expiry_date"),
    ({"issue_date": "2025-06-01", "expiry_date": "2025-01-01"}, "expiry_before_issue_date"),
])
def test_pipeline_bad_date_is_flagged(gemini, document, overrides, code):
    gemini.extraction.update(overrides)

    _run(document)

    # An expiry before today wins the status, so read the raw issues
    assert code in ExtractedMetadata.objects.get(document=document).raw_extracted_data["issues"]


@pytest.mark.parametrize("text", [
    "15.03.2025", "15 March 2025", "15 Mar 2025", "March 15, 2025",
    "Mar 15, 2025", "2025-03-15T10:30:00",
])
def test_validate_date_extra_format_parses(text):
    assert DataValidator.validate_date(text) == (True, date(2025, 3, 15))


# ── 8. Units ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("tCO2-eq", "tonnes"),
    ("tonnes of CO2", "tonnes"),
    ("kg CO2 equivalent", "kg"),
    ("ktCO2e", "kilotonnes"),
])
def test_normalize_co2_unit_variant_is_recognised(text, expected):
    assert normalize_co2_unit(text) == expected


def test_to_tonnes_kilotonnes_multiplies_by_thousand():
    assert to_tonnes(2, "kilotonnes") == Decimal("2000")


def test_pipeline_kilotonne_value_is_stored_as_tonnes(gemini, document):
    gemini.extraction.update(co2_value=2, co2_unit="ktCO2e")

    _run(document)

    metadata = ExtractedMetadata.objects.get(document=document)
    assert (metadata.co2_value, metadata.co2_unit) == (Decimal("2000"), "tonnes")


def test_pipeline_unknown_unit_is_flagged(gemini, document):
    gemini.extraction["co2_unit"] = "widgets"

    _run(document)

    assert "unknown_co2_unit" in _codes(document)


def test_document_list_serializer_blank_unit_stays_blank(document):
    validation = DocumentValidation.objects.create(document=document, status="completed")
    ExtractedMetadata.objects.create(
        document_validation=validation, document=document, co2_value=10, co2_unit="")

    data = DocumentListSerializer(Document.objects.get(pk=document.pk)).data

    assert data["validation"]["metadata"]["co2_unit"] == ""


@pytest.mark.parametrize("unit, cell", [("kg", "900.50 kg"), ("", "900.50 unit unknown")])
def test_report_pdf_document_table_shows_unit(unit, cell):
    data = {"emission_verification": {"document_details": [
        {"document_type": "Emission Report", "co2_extracted": 900.5, "co2_unit": unit},
    ]}}

    with patch.object(PDFExporter, "_data_table", return_value=[]) as table:
        PDFExporter()._build_vendor_compliance_body(data)

    headers, rows = table.call_args.args
    assert (headers[3], rows[0][3]) == ("CO2", cell)


# ── 9. Pending mandatory documents ────────────────────────────────────────────

@pytest.mark.parametrize("mandatory, expected", [(True, "pending"), (False, "compliant")])
def test_risk_compliance_with_pending_document_depends_on_mandatory(vendor, doc_type, mandatory, expected):
    other = DocumentType.objects.create(name="GHG Inventory Report")
    IndustryRequiredDocument.objects.create(
        industry=vendor.industry, document_type=other, mandatory=mandatory)
    Document.objects.create(vendor=vendor, document_type=doc_type, status="valid")
    Document.objects.create(vendor=vendor, document_type=other, status="pending")

    RiskCalculator().calculate(vendor)

    vendor.refresh_from_db()
    assert vendor.compliance_status == expected


# ── 10 + 11. Real preprocessor on fixture files ───────────────────────────────

def _use_fixture(document, name):
    return _attach(document, (FIXTURES / name).read_bytes(), name)


def _sent_image(gemini):
    return Image.open(io.BytesIO(base64.b64decode(gemini.images["extraction"])))


def test_pipeline_text_pdf_text_reaches_extraction_prompt(gemini, document):
    _run(document)

    assert "<document_text>" in gemini.prompts["extraction"]
    assert "CS-FIXTURE-001" in gemini.prompts["extraction"]
    document.refresh_from_db()
    assert document.status == "valid"


def test_pipeline_scanned_pdf_is_read_from_the_page_image_only(gemini, document):
    _use_fixture(document, "scanned.pdf")

    _run(document)

    assert "<document_text>\n" not in gemini.prompts["extraction"]
    low, high = _sent_image(gemini).convert("L").getextrema()
    assert high - low > 100
    assert _state(document).status == "completed"


def test_pipeline_pdftotext_failure_is_not_fatal(gemini, document, monkeypatch):
    real_run = subprocess.run

    def fail_pdftotext(cmd, *args, **kwargs):
        if cmd[0] == "pdftotext":
            raise FileNotFoundError("pdftotext")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_pdftotext)

    _run(document)

    assert "<document_text>\n" not in gemini.prompts["extraction"]
    assert _state(document).status == "completed"


def _assert_invalid(gemini, document, reason):
    validation = _state(document)
    assert (validation.status, document.status) == ("failed", "invalid")
    assert reason in validation.flagged_reason
    assert validation.manual_reviews.get().reason == reason
    assert not gemini.prompts


@pytest.mark.parametrize("name, reason", [
    ("empty.pdf", "The document page is blank, so it could not be read"),
    ("encrypted.pdf", "The PDF is password protected"),
])
def test_pipeline_unreadable_fixture_is_invalid_with_readable_reason(gemini, document, name, reason):
    _use_fixture(document, name)

    _run(document)

    _assert_invalid(gemini, document, reason)


def test_pipeline_corrupt_pdf_is_invalid_with_readable_reason(gemini, document):
    # Right magic bytes and enough entropy to pass the input gate, but no PDF structure
    _attach(document, b"%PDF-1.7\n" + bytes(range(256)) * 8, "corrupt.pdf")

    _run(document)

    _assert_invalid(gemini, document, "The file is corrupt or could not be opened")


def test_pipeline_zero_byte_pdf_is_invalid_with_readable_reason(gemini, document):
    _attach(document, b"", "zero.pdf")

    _run(document)

    _assert_invalid(gemini, document, "The file is empty or too small to be a readable document")


# ── 12. System faults reach a reviewer ────────────────────────────────────────

def test_task_unhandled_error_on_final_attempt_queues_review(document):
    with patch(f"{ORCHESTRATOR}.gate_run", side_effect=ValueError("boom")):
        with pytest.raises((Retry, ValueError)):
            _run(document, retries=2)

    _assert_unfinished_and_queued(document, "A system error occurred")


def test_task_soft_time_limit_queues_review(document):
    with patch(f"{ORCHESTRATOR}.gate_run", side_effect=SoftTimeLimitExceeded()):
        _run(document)

    _assert_unfinished_and_queued(document, "Validation took too long")


# ── Re-runs ───────────────────────────────────────────────────────────────────

def test_task_rerun_clears_metadata_from_the_previous_run(gemini, document):
    validation = DocumentValidation.objects.create(document=document, status="completed")
    ExtractedMetadata.objects.create(
        document_validation=validation, document=document, co2_value=999)
    gemini.failing_step = "extraction"

    _run(document, retries=2)

    assert not ExtractedMetadata.objects.filter(document=document).exists()


@pytest.mark.parametrize("detected", ["GHG Inventory Report", "Emission Report"])
def test_pipeline_equivalent_emission_type_is_not_a_mismatch(gemini, document, detected):
    gemini.relevance["document_type"] = detected

    _run(document)

    assert "document_type_mismatch" not in _codes(document)


def test_pipeline_offset_certificate_for_credit_request_is_not_a_mismatch(gemini, document, verified_org):
    credit = DocumentType.objects.create(name="Carbon Credit Certificate")
    Document.objects.filter(pk=document.pk).update(document_type=credit)
    gemini.relevance["document_type"] = "Carbon Offset Certificate"

    _run(document)

    assert "document_type_mismatch" not in _codes(document)


def test_monitoring_does_not_count_expired_document_as_valid(admin_client, document):
    Document.objects.filter(pk=document.pk).update(status="expired")
    DocumentValidation.objects.create(document=document, status="completed", is_relevant=True)

    response = admin_client.get("/api/ai-validation/monitoring/")

    assert response.data["metrics"]["validations_valid"] == 0
