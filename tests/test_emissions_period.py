import pytest
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone

from ai_validation.models import (
    DocumentValidation, ExtractedMetadata, IndustryEmissionThreshold, VendorRiskProfile,
)
from ai_validation.services.emissions import select_emission_documents
from ai_validation.services.risk_calculator import RiskCalculator
from ai_validation.services.units import to_tonnes
from reports.compliance_engine import generate_vendor_compliance_report
from vendors.models import Document, DocumentType, Industry, Vendor


@pytest.fixture
def industry(db):
    return Industry.objects.create(name="Technology")


@pytest.fixture
def threshold(industry):
    return IndustryEmissionThreshold.objects.create(
        industry=industry,
        low_threshold=Decimal("300"),
        medium_threshold=Decimal("1500"),
        high_threshold=Decimal("5000"),
        critical_threshold=Decimal("12000"),
    )


@pytest.fixture
def vendor(verified_org, industry, threshold):
    return Vendor.objects.create(
        organization=verified_org, name="Period Vendor",
        industry=industry, country="India", contact_email="period@vendor.com",
    )


def add_doc(
    vendor, type_name, value, unit="tonnes", status="valid", validation_status="completed",
    issue_date=None, expiry_date=None, doc_expiry_date=None, uploaded_at=None,
):
    doc_type, _ = DocumentType.objects.get_or_create(name=type_name)
    document = Document.objects.create(
        vendor=vendor, document_type=doc_type, status=status,
        expiry_date=doc_expiry_date, uploaded_at=uploaded_at,
    )
    validation = DocumentValidation.objects.create(
        document=document, status=validation_status,
        started_at=timezone.now(), completed_at=timezone.now(),
        overall_confidence=Decimal("80"), requires_manual_review=False,
    )
    ExtractedMetadata.objects.create(
        document_validation=validation, document=document,
        co2_value=None if value is None else Decimal(str(value)), co2_unit=unit,
        issue_date=issue_date, expiry_date=expiry_date,
    )
    return document


@pytest.mark.django_db
class TestSelectEmissionDocuments:

    def test_reuploading_same_type_replaces_it_and_total_does_not_double(self, vendor):
        document = add_doc(vendor, "Emission Report", 100, issue_date=date(2024, 6, 1))
        assert select_emission_documents(vendor).total_tonnes == Decimal("100")

        metadata = ExtractedMetadata.objects.get(document=document)
        metadata.co2_value = Decimal("150")
        metadata.issue_date = date(2025, 6, 1)
        metadata.save()

        selection = select_emission_documents(vendor)
        assert selection.total_tonnes == Decimal("150")
        assert len(selection.documents) == 1
        assert selection.documents[0].issue_date == date(2025, 6, 1)

    def test_two_distinct_types_both_count(self, vendor):
        add_doc(vendor, "Emission Report", 100)
        add_doc(vendor, "GHG Inventory", 200)

        selection = select_emission_documents(vendor)
        assert selection.total_tonnes == Decimal("300")
        assert {d.document_type for d in selection.documents} == {"Emission Report", "GHG Inventory"}

    def test_expired_document_is_excluded(self, vendor):
        today = date.today()
        add_doc(vendor, "Old Cert", 100, expiry_date=today - timedelta(days=1))
        add_doc(vendor, "Current Cert", 40, expiry_date=today + timedelta(days=30))

        assert select_emission_documents(vendor).total_tonnes == Decimal("40")

    def test_document_expiring_today_still_counts(self, vendor):
        add_doc(vendor, "Boundary Cert", 70, expiry_date=date.today())
        assert select_emission_documents(vendor).total_tonnes == Decimal("70")

    def test_document_expiry_is_used_when_metadata_has_none(self, vendor):
        add_doc(vendor, "Cert", 70, doc_expiry_date=date.today() - timedelta(days=2))
        assert select_emission_documents(vendor).total_tonnes is None

    def test_as_of_changes_what_is_expired(self, vendor):
        add_doc(vendor, "Cert", 70, expiry_date=date(2025, 12, 31))
        assert select_emission_documents(vendor, as_of=date(2025, 12, 31)).total_tonnes == Decimal("70")
        assert select_emission_documents(vendor, as_of=date(2026, 1, 1)).total_tonnes is None

    def test_kg_and_tonnes_are_mixed_correctly(self, vendor):
        add_doc(vendor, "A", 5000, unit="kg")
        add_doc(vendor, "B", 2, unit="tonnes")
        add_doc(vendor, "C", 3, unit="metric_tons")

        assert select_emission_documents(vendor).total_tonnes == Decimal("10")

    @pytest.mark.parametrize("unit", ["", "lbs"])
    def test_unknown_unit_is_skipped_and_counted(self, vendor, unit, caplog):
        add_doc(vendor, "Known", 10, unit="tonnes")
        add_doc(vendor, "Unknown", 999, unit=unit)

        with caplog.at_level("WARNING"):
            selection = select_emission_documents(vendor)

        assert selection.total_tonnes == Decimal("10")
        assert selection.skipped_unknown_unit == 1
        assert len(selection.documents) == 1
        assert "unknown CO2 unit" in caplog.text

    def test_only_unknown_unit_gives_none_total(self, vendor):
        add_doc(vendor, "Unknown", 999, unit="")
        selection = select_emission_documents(vendor)
        assert selection.total_tonnes is None
        assert selection.skipped_unknown_unit == 1

    def test_zero_value_is_a_real_zero(self, vendor):
        add_doc(vendor, "Zero", 0)
        selection = select_emission_documents(vendor)
        assert selection.total_tonnes == Decimal("0")
        assert len(selection.documents) == 1

    @pytest.mark.parametrize("status", ["pending", "uploaded", "invalid", "expired"])
    def test_non_counted_document_statuses_are_excluded(self, vendor, status):
        add_doc(vendor, "Cert", 100, status=status)
        assert select_emission_documents(vendor).total_tonnes is None

    @pytest.mark.parametrize("validation_status", ["pending", "processing", "failed", "requires_review"])
    def test_incomplete_validation_is_excluded(self, vendor, validation_status):
        add_doc(vendor, "Cert", 100, validation_status=validation_status)
        assert select_emission_documents(vendor).total_tonnes is None

    def test_document_without_co2_value_is_excluded(self, vendor):
        add_doc(vendor, "Cert", None)
        assert select_emission_documents(vendor).total_tonnes is None

    def test_flagged_document_counts_and_reports_status(self, vendor):
        add_doc(vendor, "Big Emitter", 15000, status="flagged")
        selection = select_emission_documents(vendor)
        assert selection.total_tonnes == Decimal("15000")
        assert selection.documents[0].status == "flagged"

    def test_other_vendors_documents_are_not_counted(self, vendor, verified_org, industry):
        other = Vendor.objects.create(
            organization=verified_org, name="Other", industry=industry,
            country="India", contact_email="other@vendor.com",
        )
        add_doc(other, "Cert", 500)
        add_doc(vendor, "Cert", 5)
        assert select_emission_documents(vendor).total_tonnes == Decimal("5")

    def test_date_range_picks_documents_issued_inside_it(self, vendor):
        add_doc(vendor, "FY24", 100, issue_date=date(2024, 6, 1))
        add_doc(vendor, "FY25", 40, issue_date=date(2025, 6, 1))

        selection = select_emission_documents(
            vendor, date_from=date(2025, 1, 1), date_to=date(2025, 12, 31),
        )
        assert selection.total_tonnes == Decimal("40")
        assert [d.document_type for d in selection.documents] == ["FY25"]

    def test_date_range_bounds_are_inclusive(self, vendor):
        add_doc(vendor, "Edge", 10, issue_date=date(2025, 1, 1))
        selection = select_emission_documents(
            vendor, date_from=date(2025, 1, 1), date_to=date(2025, 1, 1),
        )
        assert selection.total_tonnes == Decimal("10")

    def test_date_range_falls_back_to_uploaded_at(self, vendor):
        uploaded = datetime(2025, 3, 10, 12, 0, tzinfo=dt_timezone.utc)
        add_doc(vendor, "Uploaded Only", 25, uploaded_at=uploaded)

        selection = select_emission_documents(vendor, date_from=date(2025, 1, 1), date_to=date(2025, 6, 30))
        assert selection.total_tonnes == Decimal("25")
        assert selection.documents[0].issue_date == date(2025, 3, 10)

    def test_undated_document_counts_without_range_but_not_within_one(self, vendor):
        add_doc(vendor, "Undated", 25)
        assert select_emission_documents(vendor).total_tonnes == Decimal("25")
        assert select_emission_documents(vendor, date_from=date(2020, 1, 1)).total_tonnes is None


class TestToTonnes:

    @pytest.mark.parametrize("value, unit, expected", [
        (Decimal("2500"), "kg", Decimal("2.5")),
        (Decimal("7"), "tonnes", Decimal("7")),
        (Decimal("7"), "metric_tons", Decimal("7")),
        (Decimal("0"), "kg", Decimal("0")),
        (Decimal("7"), "", None),
        (Decimal("7"), "lbs", None),
        (None, "tonnes", None),
    ])
    def test_to_tonnes(self, value, unit, expected):
        assert to_tonnes(value, unit) == expected


@pytest.mark.django_db
class TestRiskCalculatorUsesSelection:

    def test_no_documents_is_unknown_and_total_none(self, vendor):
        profile = RiskCalculator().calculate(vendor)
        assert profile.risk_level == "unknown"
        assert profile.risk_score is None
        assert profile.total_co2_emissions is None
        assert profile.exceeds_threshold is False

    def test_validated_document_without_qualifying_emissions_follows_existing_rules(self, vendor):
        add_doc(vendor, "Cert", None)
        profile = RiskCalculator().calculate(vendor)
        assert profile.total_co2_emissions is None
        assert profile.risk_level == "medium"
        assert profile.exceeds_threshold is False

    def test_expired_emissions_no_longer_inflate_total(self, vendor):
        add_doc(vendor, "Old", 20000, expiry_date=date.today() - timedelta(days=5))
        add_doc(vendor, "New", 100)
        profile = RiskCalculator().calculate(vendor)
        assert profile.total_co2_emissions == Decimal("100")
        assert profile.exceeds_threshold is False

    def test_flagged_over_threshold_document_still_counts(self, vendor):
        add_doc(vendor, "Big", 15000, status="flagged")
        profile = RiskCalculator().calculate(vendor)
        assert profile.total_co2_emissions == Decimal("15000")
        assert profile.exceeds_threshold is True
        assert profile.risk_level == "critical"

    def test_reconcile_still_applies_on_top(self, vendor):
        add_doc(vendor, "Big", 15000)
        profile = RiskCalculator().calculate(vendor)
        vendor.refresh_from_db()
        assert profile.risk_level == "critical"
        assert profile.risk_score >= Decimal("80")
        assert vendor.risk_level == profile.risk_level

    def test_unknown_unit_is_excluded_from_total(self, vendor):
        add_doc(vendor, "Known", 100)
        add_doc(vendor, "Unknown", 50000, unit="")
        profile = RiskCalculator().calculate(vendor)
        assert profile.total_co2_emissions == Decimal("100")


@pytest.mark.django_db
class TestComplianceEngineUsesSelection:

    def test_risk_calculator_and_report_give_the_same_total(self, vendor, verified_org):
        add_doc(vendor, "A", 5000, unit="kg")
        add_doc(vendor, "B", 12, unit="tonnes")
        add_doc(vendor, "Old", 900, expiry_date=date.today() - timedelta(days=1))
        add_doc(vendor, "Unknown", 77, unit="")

        profile = RiskCalculator().calculate(vendor)
        scope = generate_vendor_compliance_report(vendor, verified_org)["scope_emissions"]

        assert profile.total_co2_emissions == Decimal("17")
        assert scope["total_co2_tonnes"] == 17.0
        assert scope["extracted_from_docs"] == 17.0
        assert scope["skipped_unknown_unit"] == 1

    def test_report_lists_counted_documents_with_status_and_issue_date(self, vendor, verified_org):
        document = add_doc(vendor, "Big", 15000, status="flagged", issue_date=date(2025, 2, 3))
        RiskCalculator().calculate(vendor)

        scope = generate_vendor_compliance_report(vendor, verified_org)["scope_emissions"]
        assert scope["counted_documents"] == [{
            "document_id": str(document.id),
            "document_type": "Big",
            "status": "flagged",
            "issue_date": "2025-02-03",
            "co2_tonnes": 15000.0,
        }]
        assert scope["period"]["as_of"] == str(date.today())
        assert scope["period"]["date_from"] is None
        assert scope["exceeds_threshold"] is True

    def test_existing_scope_keys_are_unchanged(self, vendor, verified_org):
        add_doc(vendor, "A", 10)
        RiskCalculator().calculate(vendor)
        scope = generate_vendor_compliance_report(vendor, verified_org)["scope_emissions"]
        assert {
            "total_co2_tonnes", "extracted_from_docs", "unit", "emission_band", "risk_score",
            "risk_level", "exceeds_threshold", "industry_thresholds",
        } <= set(scope)

    def test_no_range_keeps_stored_profile_precedence(self, vendor, verified_org):
        add_doc(vendor, "A", 5)
        VendorRiskProfile.objects.create(
            vendor=vendor, organization=verified_org, risk_level="low",
            risk_score=Decimal("10"), total_co2_emissions=Decimal("999"),
        )
        scope = generate_vendor_compliance_report(vendor, verified_org)["scope_emissions"]
        assert scope["total_co2_tonnes"] == 999.0
        assert scope["extracted_from_docs"] == 5.0

    def test_date_range_uses_the_shared_total(self, vendor, verified_org):
        add_doc(vendor, "FY24", 100, issue_date=date(2024, 6, 1))
        add_doc(vendor, "FY25", 40, issue_date=date(2025, 6, 1))
        RiskCalculator().calculate(vendor)

        scope = generate_vendor_compliance_report(
            vendor, verified_org, date_from=date(2025, 1, 1), date_to=date(2025, 12, 31),
        )["scope_emissions"]

        assert scope["total_co2_tonnes"] == 40.0
        assert scope["extracted_from_docs"] == 40.0
        assert [d["document_type"] for d in scope["counted_documents"]] == ["FY25"]
        assert scope["period"]["date_from"] == "2025-01-01"
        assert scope["period"]["date_to"] == "2025-12-31"

    def test_date_range_recomputes_exceeds_threshold(self, vendor, verified_org):
        add_doc(vendor, "FY24", 9000, issue_date=date(2024, 6, 1))
        add_doc(vendor, "FY25", 40, issue_date=date(2025, 6, 1))
        RiskCalculator().calculate(vendor)

        full = generate_vendor_compliance_report(vendor, verified_org)["scope_emissions"]
        scoped = generate_vendor_compliance_report(
            vendor, verified_org, date_from=date(2025, 1, 1), date_to=date(2025, 12, 31),
        )["scope_emissions"]

        assert full["exceeds_threshold"] is True
        assert scoped["exceeds_threshold"] is False

    def test_range_with_no_documents_gives_zero_total(self, vendor, verified_org):
        add_doc(vendor, "FY24", 100, issue_date=date(2024, 6, 1))
        RiskCalculator().calculate(vendor)

        scope = generate_vendor_compliance_report(
            vendor, verified_org, date_from=date(2030, 1, 1),
        )["scope_emissions"]
        assert scope["total_co2_tonnes"] == 0.0
        assert scope["counted_documents"] == []

    def test_report_generator_passes_range_through(self, vendor, verified_org):
        from reports.services import ReportGenerator

        add_doc(vendor, "FY24", 100, issue_date=date(2024, 6, 1))
        add_doc(vendor, "FY25", 40, issue_date=date(2025, 6, 1))
        RiskCalculator().calculate(vendor)

        data = ReportGenerator().generate(
            report_type="vendor_compliance_report", organization=verified_org, vendor=vendor,
            date_from=date(2025, 1, 1), date_to=date(2025, 12, 31),
        )
        assert data["scope_emissions"]["total_co2_tonnes"] == 40.0
