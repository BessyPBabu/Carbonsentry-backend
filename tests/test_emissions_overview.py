import pytest
from datetime import date, timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization
from accounts.utils.email_verification import generate_verification_token, hash_token
from ai_validation.models import DocumentValidation, ExtractedMetadata
from vendors.models import Document, DocumentType, Industry, Vendor

URL = "/api/ai-validation/emissions-overview/"


@pytest.fixture
def tech(db):
    return Industry.objects.create(name="Technology")


@pytest.fixture
def steel(db):
    return Industry.objects.create(name="Steel")


def make_vendor(org, industry, name, risk_level="unknown"):
    return Vendor.objects.create(
        organization=org, name=name, industry=industry, country="India",
        contact_email=f"{name.replace(' ', '').lower()}@vendor.com", risk_level=risk_level,
    )


def add_doc(vendor, type_name, value, unit="tonnes", status="valid", expiry_date=None):
    doc_type, _ = DocumentType.objects.get_or_create(name=type_name)
    document = Document.objects.create(
        vendor=vendor, document_type=doc_type, status=status, expiry_date=expiry_date,
    )
    validation = DocumentValidation.objects.create(
        document=document, status="completed", started_at=timezone.now(),
        completed_at=timezone.now(), overall_confidence=Decimal("80"),
    )
    ExtractedMetadata.objects.create(
        document_validation=validation, document=document,
        co2_value=Decimal(str(value)), co2_unit=unit, expiry_date=expiry_date,
    )
    return document


@pytest.fixture
def other_org(db):
    return Organization.objects.create(
        name="Other Corp", industry="Tech", country="India",
        primary_email="other@corp.com", is_verified=True,
        email_verification_token=hash_token(generate_verification_token()),
    )


@pytest.mark.django_db
class TestEmissionsOverview:

    def test_empty_org_returns_zeros(self, officer_client):
        res = officer_client.get(URL)

        assert res.status_code == 200
        assert res.data["total_co2_tonnes"] == 0
        assert res.data["by_industry"] == []
        assert res.data["top_vendors"] == []
        assert res.data["verification_coverage_pct"] == 0
        assert res.data["risk_levels"] == {"low": 0, "medium": 0, "high": 0, "critical": 0, "unknown": 0}
        assert res.data["documents_expiring_30d"] == 0
        assert res.data["skipped_unknown_unit"] == 0

    def test_aggregates_totals_industries_and_top_vendors(self, officer_client, verified_org, tech, steel):
        a = make_vendor(verified_org, tech, "Alpha", "low")
        b = make_vendor(verified_org, steel, "Beta", "high")
        c = make_vendor(verified_org, steel, "Gamma", "critical")
        make_vendor(verified_org, tech, "Delta")
        add_doc(a, "Report", 100)
        add_doc(b, "Report", 5000, unit="kg")
        add_doc(b, "Inventory", 20)
        add_doc(c, "Report", 700)

        res = officer_client.get(URL)

        assert res.status_code == 200
        assert res.data["total_co2_tonnes"] == 825.0
        assert res.data["by_industry"] == [
            {"industry": "Steel", "total_co2_tonnes": 725.0, "vendor_count": 2},
            {"industry": "Technology", "total_co2_tonnes": 100.0, "vendor_count": 1},
        ]
        assert [(v["vendor_name"], v["total_co2_tonnes"]) for v in res.data["top_vendors"]] == [
            ("Gamma", 700.0), ("Alpha", 100.0), ("Beta", 25.0),
        ]
        assert res.data["total_vendors"] == 4
        assert res.data["risk_levels"] == {"low": 1, "medium": 0, "high": 1, "critical": 1, "unknown": 1}

    def test_top_vendors_limited_to_five(self, officer_client, verified_org, tech):
        for i in range(7):
            add_doc(make_vendor(verified_org, tech, f"Vendor{i}"), "Report", 10 + i)

        res = officer_client.get(URL)

        assert len(res.data["top_vendors"]) == 5
        assert res.data["top_vendors"][0]["total_co2_tonnes"] == 16.0

    def test_uses_shared_rules_for_expired_and_unknown_unit(self, officer_client, verified_org, tech):
        vendor = make_vendor(verified_org, tech, "Rules")
        add_doc(vendor, "Counted", 40)
        add_doc(vendor, "Expired", 900, expiry_date=date.today() - timedelta(days=1))
        add_doc(vendor, "Unknown", 500, unit="")
        add_doc(vendor, "Pending", 800, status="pending")

        res = officer_client.get(URL)

        assert res.data["total_co2_tonnes"] == 40.0
        assert res.data["skipped_unknown_unit"] == 1

    def test_verification_coverage_counts_vendors_with_a_valid_document(self, officer_client, verified_org, tech):
        covered = make_vendor(verified_org, tech, "Covered")
        make_vendor(verified_org, tech, "Bare")
        flagged_only = make_vendor(verified_org, tech, "FlaggedOnly")
        add_doc(covered, "Report", 1)
        add_doc(covered, "Second", 1)
        add_doc(flagged_only, "Report", 1, status="flagged")

        res = officer_client.get(URL)

        assert res.data["verification_coverage_pct"] == 33.3

    def test_documents_expiring_within_30_days(self, officer_client, verified_org, tech):
        vendor = make_vendor(verified_org, tech, "Expiring")
        today = date.today()
        add_doc(vendor, "In 10", 1, expiry_date=today + timedelta(days=10))
        add_doc(vendor, "In 30", 1, expiry_date=today + timedelta(days=30))
        add_doc(vendor, "In 31", 1, expiry_date=today + timedelta(days=31))
        add_doc(vendor, "Past", 1, expiry_date=today - timedelta(days=1))
        add_doc(vendor, "Expired status", 1, status="expired", expiry_date=today + timedelta(days=5))

        assert officer_client.get(URL).data["documents_expiring_30d"] == 2

    def test_other_organisation_data_is_not_included(self, officer_client, verified_org, other_org, tech):
        mine = make_vendor(verified_org, tech, "Mine", "low")
        theirs = make_vendor(other_org, tech, "Theirs", "critical")
        add_doc(mine, "Report", 10)
        add_doc(theirs, "Report", 99999, expiry_date=date.today() + timedelta(days=5))

        res = officer_client.get(URL)

        assert res.data["total_co2_tonnes"] == 10.0
        assert [v["vendor_name"] for v in res.data["top_vendors"]] == ["Mine"]
        assert res.data["total_vendors"] == 1
        assert res.data["risk_levels"]["critical"] == 0
        assert res.data["documents_expiring_30d"] == 0

    def test_query_count_does_not_grow_with_vendors(self, officer_client, verified_org, tech):
        add_doc(make_vendor(verified_org, tech, "One"), "Report", 5)
        with CaptureQueriesContext(connection) as small:
            officer_client.get(URL)

        for i in range(8):
            vendor = make_vendor(verified_org, tech, f"More{i}")
            add_doc(vendor, "Report", 5)
            add_doc(vendor, "Second", 5)
        with CaptureQueriesContext(connection) as large:
            officer_client.get(URL)

        assert len(large) == len(small)

    def test_admin_allowed(self, admin_client):
        assert admin_client.get(URL).status_code == 200

    def test_viewer_forbidden(self, viewer_client):
        assert viewer_client.get(URL).status_code == 403

    def test_anonymous_blocked(self, anon_client):
        assert anon_client.get(URL).status_code == 401
