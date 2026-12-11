"""Risk analysis: scoring rules, stored explanation, recalculation triggers and the API."""
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization
from ai_validation.models import (
    DocumentValidation, ExtractedMetadata, IndustryEmissionThreshold,
    ManualReviewQueue, VendorRiskProfile,
)
from ai_validation.services.reset import reset_validation
from ai_validation.services.risk_calculator import RiskCalculator
from ai_validation.tasks import validate_document_async
from audit_logs.models import AuditLog
from vendors.models import (
    Document, DocumentType, Industry, IndustryRequiredDocument, Vendor,
)
from vendors.tasks import expire_overdue_documents

pytestmark = pytest.mark.django_db

RISK_URL = "/api/ai-validation/risk-profiles/"


def today():
    return timezone.localdate()


@pytest.fixture
def industry():
    industry = Industry.objects.create(name="Technology")
    IndustryEmissionThreshold.objects.create(
        industry=industry, low_threshold=300, medium_threshold=1500,
        high_threshold=5000, critical_threshold=12000,
    )
    return industry


@pytest.fixture
def make_vendor(verified_org, industry):
    def make(organization=None, **extra):
        return Vendor.objects.create(
            organization=organization or verified_org,
            name=extra.pop("name", f"Vendor {uuid.uuid4().hex[:8]}"),
            industry=extra.pop("industry", industry), country="India",
            contact_email=f"{uuid.uuid4().hex[:10]}@vendor.com", **extra,
        )
    return make


@pytest.fixture
def vendor(make_vendor):
    return make_vendor()


@pytest.fixture
def other_org():
    return Organization.objects.create(
        name="Other Corp", industry="Tech", country="India",
        primary_email="o@other.com", is_verified=True, email_verification_token="x",
    )


def add_doc(vendor, name="Emission Report", status="valid", expiry=None, co2=None,
            unit="tonnes", year=None, confidence=90, review=False):
    doc_type, _ = DocumentType.objects.get_or_create(name=name)
    document = Document.objects.create(
        vendor=vendor, document_type=doc_type, status=status, expiry_date=expiry,
    )
    if status not in ("pending", "uploaded"):
        validation = DocumentValidation.objects.create(
            document=document, status="completed", started_at=timezone.now(),
            completed_at=timezone.now(), overall_confidence=confidence,
            requires_manual_review=review,
        )
        if co2 is not None:
            ExtractedMetadata.objects.create(
                document_validation=validation, document=document,
                co2_value=co2, co2_unit=unit,
                raw_extracted_data={"reporting_period": str(year)} if year else {},
            )
    return document


def calculate(vendor):
    return RiskCalculator().calculate(vendor)


def rules(profile):
    return {r["rule"]: r for r in profile.risk_explanation}


def stored_rules(vendor):
    return rules(VendorRiskProfile.objects.get(vendor=vendor))


def require(industry, name):
    doc_type, _ = DocumentType.objects.get_or_create(name=name)
    IndustryRequiredDocument.objects.create(industry=industry, document_type=doc_type)


# ── Rules ────────────────────────────────────────────────────────────────────

def test_calculate_required_type_without_row_is_missing_and_blocks_compliant(vendor, industry):
    require(industry, "ISO Certificate")
    add_doc(vendor, co2=100)

    profile = calculate(vendor)

    rule = rules(profile)["missing_required_documents"]
    assert (rule["points"], vendor.compliance_status) == (25, "pending")
    assert "ISO Certificate" in rule["message"]


def test_calculate_valid_document_past_expiry_marks_vendor_expired(vendor):
    add_doc(vendor, co2=100, expiry=today() - timedelta(days=1))

    profile = calculate(vendor)

    assert rules(profile)["expired_documents"]["points"] == 25
    assert "Emission Report" in rules(profile)["expired_documents"]["message"]
    assert vendor.compliance_status == "expired"


@pytest.mark.parametrize("days,points,window", [(29, 15, 30), (89, 5, 90)])
def test_calculate_document_expiring_soon_names_window(vendor, days, points, window):
    add_doc(vendor, co2=100, expiry=today() + timedelta(days=days))

    rule = rules(calculate(vendor))["expiring_soon"]

    assert rule["points"] == points
    assert f"within {window} days: Emission Report" in rule["message"]


@pytest.mark.parametrize("kwargs,code,text", [
    ({"status": "invalid"}, "rejected_documents", "Emission Report"),
    ({"confidence": 40}, "low_ai_confidence", "40.0%"),
    ({"status": "flagged", "review": True}, "flagged_documents", "1 of 1"),
])
def test_calculate_document_problem_adds_named_rule(vendor, kwargs, code, text):
    add_doc(vendor, **kwargs)

    assert text in rules(calculate(vendor))[code]["message"]


def test_calculate_officer_approved_document_is_not_counted_as_flagged(vendor):
    add_doc(vendor, status="valid", review=True, co2=100)

    profile = calculate(vendor)

    assert (profile.flagged_documents, "flagged_documents" in rules(profile)) == (0, False)


def report(vendor, co2, year, unit="tonnes", name="Emission Report"):
    """Upload (or re-upload) the vendor's one document of this type and score it."""
    document = Document.objects.filter(vendor=vendor, document_type__name=name).first()
    if document is None:
        add_doc(vendor, name, co2=co2, unit=unit, year=year)
    else:
        reset_validation(document.validation)
        validation = document.validation
        validation.status = "completed"
        validation.save(update_fields=["status"])
        ExtractedMetadata.objects.create(
            document_validation=validation, document=document, co2_value=co2,
            co2_unit=unit, raw_extracted_data={"reporting_period": str(year)},
        )
    return calculate(vendor)


@pytest.mark.parametrize("before,before_unit,after,verb", [
    (100, "tonnes", 200, "rose"),
    (200, "tonnes", 50, "fell"),
    (100_000, "kg", 200, "rose"),
])
def test_calculate_year_on_year_change_past_threshold_is_explained(
    vendor, before, before_unit, after, verb,
):
    report(vendor, before, 2024, before_unit)

    rule = rules(report(vendor, after, 2025))["emission_change"]

    assert rule["points"] == 15
    assert f"Emissions {verb}" in rule["message"] and "in 2025" in rule["message"]


@pytest.mark.parametrize("previous_year,previous_type,previous_co2,previous_unit", [
    (2023, "Emission Report", 100, "tonnes"),        # gap year
    (2024, "Other Report", 100, "tonnes"),           # no common type
    (2024, "Emission Report", 200_000, "kg"),        # same amount, other unit
])
def test_calculate_incomparable_or_equal_history_adds_no_change_rule(
    vendor, previous_year, previous_type, previous_co2, previous_unit,
):
    report(vendor, previous_co2, previous_year, previous_unit, previous_type)

    profile = report(vendor, 200, 2025)

    assert str(previous_year) in profile.emission_history
    assert "emission_change" not in rules(profile)


def test_calculate_after_reupload_reset_keeps_previous_year_history(vendor):
    document = add_doc(vendor, co2=100, year=2024)
    calculate(vendor)
    reset_validation(document.validation)
    Document.objects.filter(pk=document.pk).update(status="uploaded")

    profile = calculate(vendor)

    assert list(profile.emission_history) == ["2024"]


def test_calculate_rejected_document_is_removed_from_history(vendor):
    document = add_doc(vendor, co2=100, year=2024)
    calculate(vendor)
    Document.objects.filter(pk=document.pk).update(status="invalid")

    assert calculate(vendor).emission_history == {}


def make_peers(make_vendor, organization, values):
    for value in values:
        peer = make_vendor(organization=organization)
        VendorRiskProfile.objects.create(
            vendor=peer, organization=peer.organization, total_co2_emissions=value,
        )


def test_calculate_far_from_same_org_peers_adds_outlier_rule(vendor, make_vendor, verified_org):
    make_peers(make_vendor, verified_org, [90, 100, 110])
    add_doc(vendor, co2=1000)

    rule = rules(calculate(vendor))["peer_outlier"]

    assert rule["points"] == 10
    assert "3 industry peers" in rule["message"]


@pytest.mark.parametrize("own,foreign", [([90, 110], []), ([90, 110], [100, 100, 105])])
def test_calculate_too_few_same_org_peers_adds_no_outlier_rule(
    vendor, make_vendor, verified_org, other_org, own, foreign,
):
    make_peers(make_vendor, verified_org, own)
    make_peers(make_vendor, other_org, foreign)
    add_doc(vendor, co2=1000)

    codes = rules(calculate(vendor))

    assert "emissions" in codes and "peer_outlier" not in codes


def test_calculate_vendor_without_validation_explains_not_assessed(vendor):
    profile = calculate(vendor)

    assert profile.risk_score is None
    assert "Not yet assessed" in rules(profile)["not_assessed"]["message"]


def test_calculate_twice_gives_identical_score_explanation_and_history(vendor):
    report(vendor, 100, 2024)
    report(vendor, 300, 2025)
    add_doc(vendor, "Audit", co2=900, year=2025, status="flagged", review=True,
            expiry=today() + timedelta(days=10))

    def snapshot():
        calculate(vendor)
        p = VendorRiskProfile.objects.get(vendor=vendor)
        return p.risk_score, p.risk_explanation, p.emission_history

    first = snapshot()

    assert first[1] and first[2]
    assert snapshot() == first


# ── Recalculation triggers ───────────────────────────────────────────────────

def test_public_upload_replacing_rejected_document_recalculates(vendor, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    document = add_doc(vendor, status="invalid")
    calculate(vendor)
    Vendor.objects.filter(pk=vendor.pk).update(
        upload_token="risk-token", upload_token_expires_at=timezone.now() + timedelta(days=1),
    )

    response = APIClient().post("/api/vendors/upload/risk-token/", {
        "document_id": str(document.id),
        "file": SimpleUploadedFile("new.pdf", b"%PDF-1.4 new"),
    }, format="multipart")

    assert response.status_code == 200, response.data
    assert set(stored_rules(vendor)) == {"not_assessed"}


@pytest.mark.parametrize("gate,code", [
    ((False, "empty_file"), "rejected_documents"),   # failure path
    ((True, None), "flagged_documents"),             # completion path
])
def test_validation_task_stores_explanation(vendor, settings, tmp_path, gate, code):
    settings.MEDIA_ROOT = str(tmp_path)
    document = add_doc(vendor, status="uploaded")
    document.file.save("a.pdf", SimpleUploadedFile("a.pdf", b"%PDF-1.4 a"))
    base = "ai_validation.services.orchestrator."

    with patch(base + "gate_run", return_value=gate), \
         patch(base + "DocumentPreprocessor.process", return_value=(True, "aW1n", None)), \
         patch(base + "ValidationOrchestrator._parallel_classify",
               return_value=({"is_relevant": False, "confidence": 90}, {"score": 80})):
        validate_document_async.apply(args=[str(document.id)]).get()

    assert code in stored_rules(vendor)


@pytest.mark.parametrize("decision,present,absent", [
    ("approved", "emissions", "flagged_documents"),
    ("rejected", "rejected_documents", "flagged_documents"),
])
def test_review_resolution_updates_explanation(officer_client, vendor, decision, present, absent):
    document = add_doc(vendor, status="flagged", review=True, co2=100)
    calculate(vendor)
    review = ManualReviewQueue.objects.create(
        document_validation=document.validation, reason="check",
    )

    response = officer_client.post(
        f"/api/ai-validation/manual-reviews/{review.id}/resolve/",
        {"decision": decision, "notes": "Checked"}, format="json",
    )

    assert response.status_code == 200
    codes = stored_rules(vendor)
    assert present in codes and absent not in codes


def test_expiry_task_overdue_document_stores_expired_explanation(vendor):
    add_doc(vendor, expiry=today() - timedelta(days=1))

    expire_overdue_documents()

    assert "expired_documents" in stored_rules(vendor)


@pytest.mark.parametrize("days", [29, 89])
def test_expiry_task_document_entering_warning_window_recalculates(vendor, days):
    add_doc(vendor, expiry=today() + timedelta(days=days))

    result = expire_overdue_documents()

    assert result == {"expired": 0, "vendors_recalculated": 1}
    assert "expiring_soon" in stored_rules(vendor)


def test_vendor_patch_industry_recalculates_and_audits_once(officer_client, officer_user, vendor):
    add_doc(vendor, co2=1000)
    calculate(vendor)
    strict = Industry.objects.create(name="Strict")
    IndustryEmissionThreshold.objects.create(
        industry=strict, low_threshold=1, medium_threshold=2,
        high_threshold=3, critical_threshold=4,
    )
    AuditLog.objects.all().delete()

    response = officer_client.patch(
        f"/api/vendors/{vendor.id}/", {"industry": str(strict.id)}, format="json",
    )

    assert response.status_code == 200
    assert (response.data["risk_level"], response.data["compliance_status"]) == (
        "critical", "non_compliant")
    entry = AuditLog.objects.get(action="vendor_updated")
    assert entry.actor == officer_user


# ── API ──────────────────────────────────────────────────────────────────────

def make_profile(vendor, level, score):
    return VendorRiskProfile.objects.create(
        vendor=vendor, organization=vendor.organization, risk_level=level, risk_score=score,
    )


def test_risk_profiles_comma_separated_levels_filters_paginates_and_scopes_org(
    officer_client, make_vendor, other_org,
):
    for name, level, score in [("A", "critical", 90), ("B", "high", 70),
                               ("C", "high", 65), ("D", "low", 5)]:
        make_profile(make_vendor(name=name), level, score)
    make_profile(make_vendor(organization=other_org, name="Foreign"), "critical", 99)
    params = {"risk_level": "high,critical", "page_size": 2}

    first = officer_client.get(RISK_URL, params).data
    second = officer_client.get(RISK_URL, {**params, "page": 2}).data

    assert first["count"] == 3
    assert [r["vendor_name"] for r in first["results"] + second["results"]] == ["A", "B", "C"]


@pytest.mark.parametrize("expiry_offset,expected", [(-1, True), (1, False)])
def test_risk_profiles_has_expired_documents_follows_expiry_date(
    officer_client, vendor, expiry_offset, expected,
):
    add_doc(vendor, expiry=today() + timedelta(days=expiry_offset))
    make_profile(vendor, "high", 70)

    row = officer_client.get(RISK_URL).data["results"][0]

    assert row["has_expired_documents"] is expected


@pytest.mark.parametrize("client_name,recalculate_status", [
    ("officer_client", 200), ("viewer_client", 403), ("admin_client", 403),
])
def test_risk_profiles_role_reads_explanation_and_recalculate_permission_holds(
    request, vendor, client_name, recalculate_status,
):
    add_doc(vendor, status="invalid")
    profile = calculate(vendor)
    client = request.getfixturevalue(client_name)

    row = client.get(RISK_URL).data["results"][0]
    response = client.post(f"{RISK_URL}{profile.id}/recalculate/")

    assert row["risk_explanation"] == profile.risk_explanation != []
    assert response.status_code == recalculate_status


# ── Review-finding regressions ───────────────────────────────────────────────

@pytest.mark.parametrize("co2,floor_points", [(20000, 30), (100, None)])
def test_calculate_level_floor_entry_appears_only_when_score_is_raised(
    vendor, co2, floor_points,
):
    add_doc(vendor, co2=co2)

    profile = calculate(vendor)

    assert rules(profile).get("level_floor", {}).get("points") == floor_points
    assert sum(r["points"] for r in profile.risk_explanation) == float(profile.risk_score)


def test_calculate_identical_peers_still_flag_outlier(vendor, make_vendor, verified_org):
    make_peers(make_vendor, verified_org, [100, 100, 100])
    add_doc(vendor, co2=1000)

    assert "peer_outlier" in rules(calculate(vendor))


def revalidate(document, year, file_name, status="valid"):
    """Run the document's validation again, reading `year` from `file_name`."""
    reset_validation(document.validation)
    DocumentValidation.objects.filter(document=document).update(status="completed")
    Document.objects.filter(pk=document.pk).update(file=file_name, status=status)
    ExtractedMetadata.objects.create(
        document_validation=document.validation, document=document, co2_value=100,
        co2_unit="tonnes", raw_extracted_data={"reporting_period": str(year)},
    )


@pytest.mark.parametrize("new_year,file_name,status,expected", [
    (2025, "old.pdf", "valid", {"2025": "old.pdf"}),    # same file read as another year
    (2024, "new.pdf", "invalid", {"2024": "old.pdf"}),  # rejected replacement
])
def test_calculate_revalidated_document_history_follows_source_file(
    vendor, new_year, file_name, status, expected,
):
    document = add_doc(vendor, co2=100, year=2024)
    Document.objects.filter(pk=document.pk).update(file="old.pdf")
    calculate(vendor)
    revalidate(document, new_year, file_name, status)

    history = calculate(vendor).emission_history

    type_id = str(document.document_type_id)
    assert {year: types[type_id]["file"] for year, types in history.items()} == expected
