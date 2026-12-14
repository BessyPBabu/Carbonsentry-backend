"""Report review workflow, report filters and threshold consistency."""
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal

import pytest

from accounts.models import Organization, User
from ai_validation.models import DocumentValidation, VendorRiskProfile
from ai_validation.services.risk_calculator import RiskCalculator
from audit_logs.models import AuditLog
from reports.models import Report
from reports.services import PDFExporter, ReportGenerator
from tests.conftest import _auth_client
from tests.test_emissions_period import add_doc, industry, threshold, vendor  # noqa: F401
from vendors.models import Document, Vendor

pytestmark = pytest.mark.django_db

PERIOD = {"date_from": date(2024, 6, 1), "date_to": date(2024, 6, 30)}


def url(report, step=""):
    return f"/api/reports/{report.id}/{step + '/' if step else ''}"


@pytest.fixture
def make_report(verified_org, officer_user):
    def make(status="generated"):
        return Report.objects.create(
            organization=verified_org, report_type="compliance_summary",
            title="Q1", generated_by=officer_user, status=status,
        )
    return make


# ── Workflow ─────────────────────────────────────────────────────────────────

def test_workflow_submit_return_resubmit_approve_moves_through_states(
    officer_client, admin_client, make_report,
):
    report = make_report()

    steps = [
        officer_client.post(url(report, "submit")),
        admin_client.patch(url(report, "return"), {"approval_notes": "Fix"}, format="json"),
        officer_client.post(url(report, "submit")),
        admin_client.patch(url(report, "approve"), {}, format="json"),
    ]

    assert [(r.status_code, r.data.get("status")) for r in steps] == [
        (200, "submitted"), (200, "returned"), (200, "submitted"), (200, "approved"),
    ]


@pytest.mark.parametrize("step,state", [
    ("submit", "draft"), ("submit", "submitted"), ("submit", "approved"),
    ("approve", "generated"), ("approve", "returned"),
    ("return", "generated"), ("return", "approved"),
])
def test_transition_from_wrong_state_returns_400_and_keeps_status(
    officer_client, admin_client, make_report, step, state,
):
    report = make_report(state)
    body = {"approval_notes": "x"}

    if step == "submit":
        res = officer_client.post(url(report, step))
    else:
        res = admin_client.patch(url(report, step), body, format="json")

    report.refresh_from_db()
    assert (res.status_code, report.status) == (400, state)


@pytest.mark.parametrize("role,step,state", [
    ("admin", "submit", "generated"), ("viewer", "submit", "generated"),
    ("officer", "return", "submitted"), ("viewer", "return", "submitted"),
])
def test_transition_by_wrong_role_returns_403(request, make_report, role, step, state):
    report = make_report(state)
    client = request.getfixturevalue(f"{role}_client")
    send = client.post if step == "submit" else client.patch

    res = send(url(report, step), {"approval_notes": "x"}, format="json")

    report.refresh_from_db()
    assert (res.status_code, report.status) == (403, state)


@pytest.mark.parametrize("body", [{}, {"approval_notes": "   "}])
def test_return_without_comment_returns_400(admin_client, make_report, body):
    report = make_report("submitted")

    res = admin_client.patch(url(report, "return"), body, format="json")

    assert res.status_code == 400
    assert "approval_notes" in res.data


@pytest.mark.parametrize("method,state", [
    ("patch", "submitted"), ("patch", "approved"),
    ("delete", "submitted"), ("delete", "approved"),
])
def test_locked_report_rejects_change_with_403(officer_client, make_report, method, state):
    report = make_report(state)

    res = getattr(officer_client, method)(url(report), {"title": "New"}, format="json")

    assert res.status_code == 403
    assert Report.objects.get(pk=report.pk).title == "Q1"


def test_submit_and_return_write_audit_entries_with_actor_and_comment(
    officer_client, admin_client, officer_user, admin_user, make_report,
):
    report = make_report()

    officer_client.post(url(report, "submit"))
    admin_client.patch(url(report, "return"), {"approval_notes": "Fix"}, format="json")

    logs = AuditLog.objects.filter(entity_id=str(report.id))
    assert logs.get(action="report_submitted").actor == officer_user
    returned = logs.get(action="report_returned")
    assert (returned.actor, returned.details["notes"]) == (admin_user, "Fix")


@pytest.mark.parametrize("role,step", [("officer", "submit"), ("admin", "return")])
def test_transition_on_other_organisations_report_returns_404(make_report, role, step):
    report = make_report("generated" if step == "submit" else "submitted")
    other = Organization.objects.create(
        name="Other", industry="Tech", country="India",
        primary_email="o@other.com", is_verified=True,
    )
    outsider = User.objects.create_user(
        email="out@other.com", password="Out@12345", role=role,
        organization=other, is_active=True,
    )
    client = _auth_client(outsider)
    send = client.post if step == "submit" else client.patch

    res = send(url(report, step), {"approval_notes": "x"}, format="json")

    assert res.status_code == 404
    assert Report.objects.get(pk=report.pk).status == report.status


# ── Validation ───────────────────────────────────────────────────────────────

def test_generate_with_date_from_after_date_to_returns_400(officer_client):
    res = officer_client.post("/api/reports/generate/", {
        "report_type": "compliance_summary", "title": "T",
        "date_from": "2024-06-30", "date_to": "2024-06-01",
    }, format="json")

    assert res.status_code == 400
    assert "date_to" in res.data


def test_list_with_malformed_vendor_param_returns_400(officer_client):
    res = officer_client.get("/api/reports/", {"vendor": "abc"})

    assert res.status_code == 400


# ── Filters ──────────────────────────────────────────────────────────────────

def _upload(owner, type_name, value, month, confidence):
    document = add_doc(owner, type_name, value, issue_date=datetime(2024, month, 15).date())
    when = datetime(2024, month, 15, 12, tzinfo=dt_timezone.utc)
    Document.objects.filter(pk=document.pk).update(uploaded_at=when)
    DocumentValidation.objects.filter(document=document).update(
        created_at=when, overall_confidence=Decimal(confidence),
    )


@pytest.fixture
def history(verified_org, industry, vendor):
    """vendor: 6000 t in January and 100 t in June; other: 50 t in January."""
    other = Vendor.objects.create(
        organization=verified_org, name="Other Vendor", industry=industry,
        country="India", contact_email="other@vendor.com",
    )
    _upload(vendor, "Old Report", 6000, 1, "40")
    _upload(vendor, "New Report", 100, 6, "80")
    _upload(other, "Old Report", 50, 1, "40")
    for owner, total, level in ((vendor, 6100, "high"), (other, 50, "low")):
        VendorRiskProfile.objects.update_or_create(vendor=owner, defaults={
            "organization": verified_org, "total_co2_emissions": Decimal(total),
            "risk_level": level, "exceeds_threshold": total > 5000,
        })
    return vendor


def _generate(report_type, organization, **kwargs):
    return ReportGenerator().generate(report_type, organization, **kwargs)


def test_compliance_summary_with_filters_limits_vendors_and_high_risk(verified_org, history):
    by_vendor = _generate("compliance_summary", verified_org, vendor=history)
    by_date = _generate("compliance_summary", verified_org, **PERIOD)

    for data in (by_vendor, by_date):
        assert [v["name"] for v in data["vendors"]] == ["Period Vendor"]
        assert (data["summary"]["total_vendors"], data["summary"]["high_risk"]) == (1, 1)


def test_emissions_overview_with_vendor_filter_totals_only_that_vendor(verified_org, history):
    data = _generate("emissions_overview", verified_org, vendor=history)

    assert data["summary"]["total_emissions"] == 6100


def test_emissions_overview_with_date_filter_totals_only_the_period(verified_org, history):
    data = _generate("emissions_overview", verified_org, **PERIOD)

    assert data["summary"]["total_emissions"] == 100
    assert [(r["vendor_name"], r["exceeds_threshold"]) for r in data["vendor_emissions"]] == [
        ("Period Vendor", False),
    ]


def test_document_audit_with_vendor_and_date_filters_counts_only_matches(verified_org, history):
    by_vendor = _generate("document_audit", verified_org, vendor=history)
    by_date = _generate("document_audit", verified_org, **PERIOD)

    assert [v["vendor_name"] for v in by_vendor["vendor_summaries"]] == ["Period Vendor"]
    assert [v["vendor_name"] for v in by_date["vendor_summaries"]] == ["Period Vendor"]


def test_vendor_risk_with_date_filter_uses_period_emissions_and_confidence(verified_org, history):
    data = _generate("vendor_risk", verified_org, vendor=history, **PERIOD)

    assert data["documents"]["total"] == 1
    assert data["emissions"] == {
        "total_co2": 100, "unit": "tonnes CO2e", "exceeds_threshold": False,
    }
    names = [f["name"] for f in data["risk_summary"]["factors"]]
    assert "Low AI confidence scores" not in names
    assert "Emissions exceed industry threshold" not in names


def test_vendor_compliance_report_with_date_filter_counts_only_the_period(verified_org, history):
    data = _generate("vendor_compliance_report", verified_org, vendor=history, **PERIOD)

    verification = data["emission_verification"]
    assert verification["total_documents"] == 1
    assert verification["average_ai_confidence"] == 80
    assert [d["document_type"] for d in verification["document_details"]] == ["New Report"]


@pytest.mark.parametrize("report_type", ["vendor_risk", "vendor_compliance_report"])
def test_period_filter_dates_documents_by_issue_date_over_upload_date(
    verified_org, vendor, report_type,
):
    cases = (
        ("Issued In", date(2024, 6, 15), 7),   # uploaded after the period
        ("Issued Out", date(2024, 5, 15), 6),  # uploaded inside the period
        ("Also Out", date(2024, 5, 20), 6),    # makes upload-date counting differ
        ("Undated", None, 6),                  # upload date decides
    )
    for type_name, issued, month in cases:
        document = add_doc(vendor, type_name, 10, issue_date=issued)
        Document.objects.filter(pk=document.pk).update(
            uploaded_at=datetime(2024, month, 20, 12, tzinfo=dt_timezone.utc),
        )

    data = _generate(report_type, verified_org, vendor=vendor, **PERIOD)

    if report_type == "vendor_risk":
        assert data["documents"]["total"] == 2
    else:
        names = {d["document_type"] for d in data["emission_verification"]["document_details"]}
        assert names == {"Issued In", "Undated"}


@pytest.mark.parametrize("report_type", ["emissions_overview", "vendor_compliance_report"])
def test_past_period_counts_documents_that_expired_after_date_to(
    verified_org, vendor, report_type,
):
    add_doc(
        vendor, "Since Expired", 70, status="expired",
        issue_date=date(2024, 6, 1), doc_expiry_date=date(2024, 12, 31),
    )

    data = _generate(report_type, verified_org, vendor=vendor, **PERIOD)

    if report_type == "emissions_overview":
        assert data["summary"]["total_emissions"] == 70
    else:
        assert data["scope_emissions"]["total_co2_tonnes"] == 70


def test_vendor_risk_without_validations_has_no_low_confidence_factor(verified_org, vendor):
    VendorRiskProfile.objects.update_or_create(
        vendor=vendor, defaults={"organization": verified_org},
    )

    data = _generate("vendor_risk", verified_org, vendor=vendor)

    factors = [f["name"] for f in data["risk_summary"]["factors"]]
    assert "Low AI confidence scores" not in factors


def test_pdf_cover_with_period_prints_both_dates(make_report):
    report = make_report()
    report.date_from, report.date_to = PERIOD["date_from"], PERIOD["date_to"]

    cover = PDFExporter()._build_cover(report)

    assert "Period: 01 Jun 2024 to 30 Jun 2024" in [getattr(e, "text", "") for e in cover]


def test_document_audit_dates_documents_not_validation_runs(verified_org, vendor):
    document = add_doc(vendor, "Emission Report", 10, issue_date=date(2024, 6, 1))
    DocumentValidation.objects.filter(document=document).update(
        created_at=datetime(2025, 1, 5, tzinfo=dt_timezone.utc),
    )

    data = _generate("document_audit", verified_org, **PERIOD)

    assert data["validation_summary"]["total_validations"] == 1


def test_pdf_cover_without_end_date_ends_period_at_generation_date(make_report):
    report = make_report()
    report.date_from = PERIOD["date_from"]
    report.generated_at = datetime(2024, 7, 2, tzinfo=dt_timezone.utc)

    cover = PDFExporter()._build_cover(report)

    assert "Period: 01 Jun 2024 to 02 Jul 2024" in [getattr(e, "text", "") for e in cover]


# ── Thresholds ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("co2", [300, 1500, 5000])
def test_report_band_at_exact_threshold_matches_risk_calculator(
    verified_org, vendor, threshold, co2,
):
    add_doc(vendor, "Emission Report", co2, issue_date=datetime(2024, 6, 1).date())
    expected = RiskCalculator()._risk_level(Decimal(co2), threshold, 1, 1, True)

    data = _generate("vendor_compliance_report", verified_org, vendor=vendor)

    assert data["scope_emissions"]["emission_band"] == expected
