"""Vendor management (module 4): scoping, input validation, CSV import, email jobs."""
import uuid
import weakref
from io import StringIO
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models.signals import post_delete, post_save
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization, User
from ai_validation.models import IndustryEmissionThreshold, VendorRiskProfile
from audit_logs.models import AuditLog
from communication.models import ChatToken
from tests.conftest import _auth_client
from vendors.models import (
    Document,
    DocumentType,
    EmailCampaign,
    Industry,
    IndustryRequiredDocument,
    Vendor,
)
from vendors.services.email_tasks import send_bulk_vendor_emails_task
from vendors.services.upload_token_services import UploadTokenService

VENDORS = "/api/vendors/"
BULK = VENDORS + "bulk-upload/"
SEND = VENDORS + "send-emails/"
HEADER = "name,industry,country,contact_email\n"
DELAY = "vendors.services.email_tasks.send_bulk_vendor_emails_task.delay"

pytestmark = pytest.mark.django_db


# ── Fixtures and factories ────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_cache_and_no_sleep():
    cache.clear()
    with patch("vendors.services.email_tasks.time.sleep"):
        yield
    cache.clear()


@pytest.fixture
def other_org():
    return Organization.objects.create(
        name="Other Corp", industry="Energy", country="India",
        primary_email="admin@other.com", is_verified=True,
    )


@pytest.fixture
def other_client(other_org):
    return _auth_client(User.objects.create_user(
        email="officer@other.com", password="Officer@1234", role=User.Role.OFFICER,
        organization=other_org, is_active=True, full_name="Other Officer",
    ))


@pytest.fixture
def industry():
    return Industry.objects.create(name="Technology")


@pytest.fixture
def make_vendor(verified_org, industry):
    def make(name="Acme Corp", **fields):
        fields.setdefault("organization", verified_org)
        fields.setdefault("industry", industry)
        fields.setdefault("contact_email", f"{uuid.uuid4().hex[:10]}@vendor.com")
        return Vendor.objects.create(name=name, country="India", **fields)
    return make


def add_document(vendor, name="Emission Report", status="pending"):
    doc_type, _ = DocumentType.objects.get_or_create(name=name)
    return Document.objects.create(vendor=vendor, document_type=doc_type, status=status)


def upload(client, content):
    if isinstance(content, str):
        content = content.encode("utf-8")
    csv_file = SimpleUploadedFile("vendors.csv", content, content_type="text/csv")
    return client.post(BULK, {"csv_file": csv_file}, format="multipart")


def vendor_payload(industry_id, email="new@vendor.com"):
    return {"name": "New Vendor", "country": "India",
            "contact_email": email, "industry": industry_id}


# ── 1. Organization scoping ───────────────────────────────────────────────────

@pytest.mark.parametrize("model, url", [
    (Industry, VENDORS + "config/industries/"),
    (DocumentType, VENDORS + "config/document-types/"),
])
def test_config_list_other_org_row_is_hidden(officer_client, verified_org, other_org, model, url):
    model.objects.create(name="Mine", organization=verified_org)
    model.objects.create(name="Theirs", organization=other_org)
    model.objects.create(name="Shared")

    res = officer_client.get(url)

    assert {row["name"] for row in res.data} == {"Mine", "Shared"}


def test_threshold_list_other_org_industry_is_hidden(officer_client, other_org):
    for name, org in (("Theirs", other_org), ("Shared", None)):
        IndustryEmissionThreshold.objects.create(
            industry=Industry.objects.create(name=name, organization=org),
            low_threshold=1, medium_threshold=2, high_threshold=3, critical_threshold=4,
        )

    res = officer_client.get("/api/ai-validation/thresholds/")

    assert [row["industry_name"] for row in res.data] == ["Shared"]


def test_vendor_create_other_org_industry_returns_400(officer_client, other_org):
    foreign = Industry.objects.create(name="Theirs", organization=other_org)

    res = officer_client.post(VENDORS, vendor_payload(str(foreign.id)), format="json")

    assert res.status_code == 400
    assert not Vendor.objects.exists()


def test_bulk_upload_new_industry_is_private_to_uploader_org(
    officer_client, other_client, verified_org
):
    upload(officer_client, HEADER + "Acme,Secret Mining,India,a@acme.com\n")

    names = [row["name"] for row in other_client.get(VENDORS + "config/industries/").data]

    assert Industry.objects.get(name="Secret Mining").organization == verified_org
    assert "Secret Mining" not in names


# ── 2. Bad input is a 400, not a 500 ──────────────────────────────────────────

@pytest.mark.parametrize("method, url, data", [
    ("get", VENDORS + "?industry=not-a-uuid", None),
    ("post", VENDORS, vendor_payload("not-a-uuid")),
    ("post", VENDORS, vendor_payload(["a", "b"])),
    ("post", SEND, {"vendor_ids": ["not-a-uuid"]}),
    ("get", VENDORS + "documents/?page_size=abc", None),
    ("get", VENDORS + "documents/?page_size=0", None),
], ids=["list-industry", "create-industry-text", "create-industry-list",
        "send-vendor-ids", "documents-page-size-text", "documents-page-size-zero"])
def test_request_invalid_input_returns_400(officer_client, method, url, data):
    officer_client.raise_request_exception = False

    res = getattr(officer_client, method)(url, data, format="json")

    assert res.status_code == 400


def test_bulk_upload_oversized_field_returns_400(officer_client):
    officer_client.raise_request_exception = False

    res = upload(officer_client, HEADER + f"{'x' * 200_000},Tech,India,a@acme.com\n")

    assert res.status_code == 400


# ── 3. CSV formats ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content, name", [
    (b"\xef\xbb\xbf" + (HEADER + "Acme,Tech,India,a@acme.com\n").encode(), "Acme"),
    # The line break inside the quotes must survive parsing as a word separator.
    ((HEADER + '"Acme\nCorp",Tech,India,a@acme.com\n').encode(), "Acme Corp"),
], ids=["utf8-bom", "quoted-multiline"])
def test_bulk_upload_valid_csv_variant_creates_vendor(officer_client, content, name):
    res = upload(officer_client, content)

    assert res.status_code == 200
    assert res.data["success_count"] == 1
    assert Vendor.objects.get().name == name


def test_bulk_upload_header_only_returns_400(officer_client):
    res = upload(officer_client, HEADER)

    assert res.status_code == 400


# ── 4/8. Duplicates and invalid rows ──────────────────────────────────────────

@pytest.mark.parametrize("existing_email, rows, message", [
    (None, "Acme,Technology,India,a@acme.com\nBeta,Technology,India,A@acme.com\n",
     "Duplicate email in file (first used in row 2)"),
    ("a@acme.com", "Acme,Technology,India,a@acme.com\n",
     "A vendor with this email already exists"),
], ids=["in-file", "in-organization"])
def test_bulk_upload_duplicate_email_reports_clear_row_error(
    officer_client, make_vendor, existing_email, rows, message
):
    if existing_email:
        make_vendor(contact_email=existing_email)

    res = upload(officer_client, HEADER + rows)

    assert [e["error"] for e in res.data["error_summary"]] == [message]


def test_bulk_upload_invalid_row_creates_no_industry(officer_client):
    res = upload(officer_client, HEADER + "Acme,Orphan Industry,India,not-an-email\n")

    assert res.data["failure_count"] == 1
    assert not Industry.objects.filter(name="Orphan Industry").exists()


# ── 7. Query count ────────────────────────────────────────────────────────────

def test_bulk_upload_many_rows_uses_bounded_queries(officer_client, industry):
    doc_type = DocumentType.objects.create(name="Emission Report")
    IndustryRequiredDocument.objects.create(industry=industry, document_type=doc_type)
    rows = "".join(f"Vendor {i},Technology,India,v{i}@acme.com\n" for i in range(100))

    with CaptureQueriesContext(connection) as queries:
        res = upload(officer_client, HEADER + rows)

    assert res.data["success_count"] == 100
    assert Document.objects.count() == 100
    assert len(queries) <= 30


# ── 5. Queued emails and job status ───────────────────────────────────────────

def test_send_emails_valid_request_queues_without_sending(officer_client, make_vendor):
    vendor = make_vendor()
    add_document(vendor)

    with patch(DELAY) as delay:
        res = officer_client.post(SEND, {"vendor_ids": [str(vendor.id)]}, format="json")

    assert res.data["status"] == "queued"
    assert delay.call_args.args[0]["vendor_ids"] == [str(vendor.id)]
    assert mail.outbox == []


def test_email_job_status_finished_job_reports_sent_failed_skipped(officer_client, make_vendor):
    vendors = [make_vendor(contact_email=f"{n}@vendor.com") for n in ("ok", "bad", "none")]
    for vendor in vendors[:2]:
        add_document(vendor)

    def send(**kwargs):
        if kwargs["recipient"] == "bad@vendor.com":
            raise OSError("smtp down")

    with patch("vendors.services.email_service.EmailService.send", side_effect=send):
        queued = officer_client.post(
            SEND, {"vendor_ids": [str(v.id) for v in vendors]}, format="json"
        )
    res = officer_client.get(f"{SEND}{queued.data['job_id']}/")

    assert {k: res.data[k] for k in ("status", "total", "sent", "failed", "skipped")} == {
        "status": "completed", "total": 3, "sent": 1, "failed": 1, "skipped": 1,
    }


@pytest.mark.parametrize("client_name, expected", [
    ("other_client", 404), ("admin_client", 403), ("viewer_client", 403),
])
def test_email_job_status_unauthorized_caller_is_refused(
    request, officer_client, make_vendor, client_name, expected
):
    with patch(DELAY):
        queued = officer_client.post(
            SEND, {"vendor_ids": [str(make_vendor().id)]}, format="json"
        )
    url = f"{SEND}{queued.data['job_id']}/"
    assert officer_client.get(url).status_code == 200

    res = request.getfixturevalue(client_name).get(url)

    assert res.status_code == expected


def test_send_emails_queue_failure_returns_503(officer_client, make_vendor):
    with patch(DELAY, side_effect=ConnectionError("broker down")), \
         patch("vendors.services.email_service.EmailService.send"):
        res = officer_client.post(SEND, {"vendor_ids": [str(make_vendor().id)]}, format="json")

    assert res.status_code == 503


# ── 9/10. Ordering, paging, filters, risk fields ──────────────────────────────

def test_vendor_list_ordering_by_risk_level_uses_severity(officer_client, make_vendor):
    for level in ("medium", "critical", "low", "high"):
        make_vendor(name=level, risk_level=level)

    res = officer_client.get(VENDORS + "?ordering=-risk_level")

    assert [row["name"] for row in res.data["results"]] == ["critical", "high", "medium", "low"]


def test_vendor_list_page_size_limits_results(officer_client, make_vendor):
    for i in range(3):
        make_vendor(name=f"Vendor {i}")

    res = officer_client.get(VENDORS + "?page_size=2")

    assert (len(res.data["results"]), res.data["total_pages"], res.data["page_size"]) == (2, 2, 2)


def test_vendor_list_document_status_filters_vendors(officer_client, make_vendor):
    add_document(make_vendor(name="Flagged"), status="flagged")
    add_document(make_vendor(name="Pending"))

    res = officer_client.get(VENDORS + "?document_status=flagged")

    assert [row["name"] for row in res.data["results"]] == ["Flagged"]


@pytest.mark.parametrize("query", [
    "ordering=upload_token", "page_size=201", "page_size=abc", "page=0",
    "document_status=nope", "risk_level=extreme", "compliance_status=nope",
])
def test_vendor_list_invalid_parameter_returns_400(officer_client, query):
    officer_client.raise_request_exception = False

    res = officer_client.get(f"{VENDORS}?{query}")

    assert res.status_code == 400


def test_vendor_list_row_includes_risk_profile_fields(officer_client, make_vendor, verified_org):
    VendorRiskProfile.objects.create(
        vendor=make_vendor(), organization=verified_org,
        risk_score=72.5, total_co2_emissions=1200, exceeds_threshold=True,
    )

    row = officer_client.get(VENDORS).data["results"][0]

    assert (row["risk_score"], row["total_co2_emissions"], row["exceeds_threshold"]) == (
        "72.50", "1200.00", True,
    )


def test_risk_profile_list_average_covers_all_pages(officer_client, make_vendor, verified_org):
    for score in (20, 40, 90):
        VendorRiskProfile.objects.create(
            vendor=make_vendor(), organization=verified_org, risk_score=score,
        )

    res = officer_client.get("/api/ai-validation/risk-profiles/?page_size=1")

    assert len(res.data["results"]) == 1
    assert res.data["average_risk_score"] == 50.0


# ── 13. Vendor update ─────────────────────────────────────────────────────────

def test_vendor_patch_officer_updates_fields(officer_client, make_vendor):
    vendor = make_vendor()

    res = officer_client.patch(f"{VENDORS}{vendor.id}/", {"name": "Renamed"}, format="json")

    vendor.refresh_from_db()
    assert (res.status_code, vendor.name) == (200, "Renamed")


def test_vendor_patch_duplicate_email_returns_400(officer_client, make_vendor):
    make_vendor(contact_email="taken@vendor.com")
    vendor = make_vendor()

    res = officer_client.patch(
        f"{VENDORS}{vendor.id}/", {"contact_email": "taken@vendor.com"}, format="json"
    )

    assert res.status_code == 400
    assert "contact_email" in res.data


@pytest.mark.parametrize("client_name, expected", [
    ("admin_client", 403), ("viewer_client", 403), ("other_client", 404),
])
def test_vendor_patch_unauthorized_caller_is_refused(
    request, make_vendor, client_name, expected
):
    vendor = make_vendor()

    res = request.getfixturevalue(client_name).patch(
        f"{VENDORS}{vendor.id}/", {"name": "Hijacked"}, format="json"
    )

    vendor.refresh_from_db()
    assert (res.status_code, vendor.name) == (expected, "Acme Corp")


def test_vendor_patch_industry_change_adds_missing_documents(officer_client, make_vendor):
    vendor = make_vendor()
    kept = add_document(vendor, status="valid")
    target = Industry.objects.create(name="Mining")
    new_type = DocumentType.objects.create(name="Mining Permit")
    for doc_type in (kept.document_type, new_type):
        IndustryRequiredDocument.objects.create(industry=target, document_type=doc_type)

    officer_client.patch(f"{VENDORS}{vendor.id}/", {"industry": str(target.id)}, format="json")

    assert dict(vendor.documents.values_list("document_type__name", "status")) == {
        "Emission Report": "valid", "Mining Permit": "pending",
    }


# ── 15. Audit log by vendor ───────────────────────────────────────────────────

def log(org, vendor, **fields):
    fields.setdefault("entity_type", "Vendor")
    fields.setdefault("entity_id", str(vendor.id))
    return AuditLog.objects.create(organization=org, action="vendor_created", **fields)


def log_rows(response):
    data = response.data
    return data["results"] if isinstance(data, dict) else data


def test_audit_log_vendor_filter_returns_that_vendor_history(
    officer_client, make_vendor, verified_org
):
    vendor = make_vendor()
    document = add_document(vendor)
    AuditLog.objects.all().delete()
    expected = {
        str(log(verified_org, vendor).id),
        str(log(verified_org, vendor, entity_type="Document", entity_id=str(document.id)).id),
    }
    log(verified_org, make_vendor())

    res = officer_client.get(f"/api/audit_logs/?vendor={vendor.id}")

    assert {str(row["id"]) for row in log_rows(res)} == expected


def test_audit_log_vendor_filter_other_org_vendor_returns_nothing(
    officer_client, make_vendor, verified_org, other_org
):
    foreign = make_vendor(organization=other_org)
    log(verified_org, foreign)

    res = officer_client.get(f"/api/audit_logs/?vendor={foreign.id}")

    assert log_rows(res) == []


def test_audit_log_vendor_filter_invalid_uuid_returns_400(officer_client):
    res = officer_client.get("/api/audit_logs/?vendor=not-a-uuid")

    assert res.status_code == 400


def test_audit_log_vendor_filter_viewer_returns_403(viewer_client):
    res = viewer_client.get(f"/api/audit_logs/?vendor={uuid.uuid4()}")

    assert res.status_code == 403


# ── Review fixes ──────────────────────────────────────────────────────────────

def patch_vendor(client, vendor, **data):
    return client.patch(f"{VENDORS}{vendor.id}/", data, format="json")


def test_vendor_patch_email_change_revokes_old_recipient_links(
    officer_client, officer_user, make_vendor
):
    vendor = make_vendor(upload_token="old-link", upload_token_expires_at=timezone.now())
    chat = ChatToken.objects.create(
        vendor=vendor, created_by=officer_user, sent_to_email=vendor.contact_email,
    )

    patch_vendor(officer_client, vendor, contact_email="new@vendor.com")

    vendor.refresh_from_db()
    chat.refresh_from_db()
    assert (vendor.upload_token, vendor.upload_token_expires_at, chat.is_revoked) == (
        None, None, True,
    )


def test_email_job_email_changed_mid_run_uses_new_address(officer_client, make_vendor):
    vendors = [make_vendor(contact_email=f"{n}@vendor.com") for n in ("one", "two")]
    for vendor in vendors:
        add_document(vendor)
    recipients = []

    def send(**kwargs):
        if not recipients:
            Vendor.objects.exclude(contact_email=kwargs["recipient"]).update(
                contact_email="changed@vendor.com"
            )
        recipients.append(kwargs["recipient"])

    with patch("vendors.services.email_service.EmailService.send", side_effect=send):
        officer_client.post(SEND, {"vendor_ids": [str(v.id) for v in vendors]}, format="json")

    assert recipients[1] == "changed@vendor.com"


def test_email_job_redelivered_task_does_not_send_again(officer_client, make_vendor):
    vendor = make_vendor()
    add_document(vendor)
    with patch(DELAY) as delay:
        queued = officer_client.post(SEND, {"vendor_ids": [str(vendor.id)]}, format="json")
    payload = delay.call_args.args[0]

    send_bulk_vendor_emails_task.delay(payload)
    send_bulk_vendor_emails_task.delay(payload)

    job = officer_client.get(f"{SEND}{queued.data['job_id']}/").data
    assert (len(mail.outbox), job["sent"], job["skipped"]) == (1, 1, 0)


def test_vendor_patch_audit_entry_names_actor_and_fields(
    officer_client, officer_user, make_vendor
):
    vendor = make_vendor()
    AuditLog.objects.all().delete()

    patch_vendor(officer_client, vendor, name="Renamed Vendor")

    entry = AuditLog.objects.get(action="vendor_updated")
    assert (entry.actor, entry.details["changed_fields"]) == (officer_user, ["name"])


def test_upload_token_generation_writes_no_vendor_audit_entry(make_vendor):
    vendor = make_vendor()
    AuditLog.objects.all().delete()

    UploadTokenService.generate_for_vendor(vendor)

    assert not AuditLog.objects.exists()


def test_vendor_patch_industry_change_drops_only_untouched_placeholders(
    officer_client, make_vendor
):
    vendor = make_vendor()
    add_document(vendor, name="Untouched")
    add_document(vendor, name="Valid", status="valid")
    attempted = add_document(vendor, name="Attempted")
    with_file = add_document(vendor, name="With File")
    Document.objects.filter(id=attempted.id).update(upload_attempts=1)
    Document.objects.filter(id=with_file.id).update(file="evidence.pdf")
    target = Industry.objects.create(name="Mining")

    patch_vendor(officer_client, vendor, industry=str(target.id))

    assert set(vendor.documents.values_list("document_type__name", flat=True)) == {
        "Valid", "Attempted", "With File",
    }


def test_send_emails_eager_failure_after_a_send_reports_partial_job(
    officer_client, make_vendor
):
    vendors = [make_vendor(), make_vendor(industry=Industry.objects.create(name="Mining"))]
    for vendor in vendors:
        add_document(vendor)
    create, campaigns = EmailCampaign.objects.create, []

    def create_once(**kwargs):
        if campaigns:
            raise RuntimeError("database went away")
        campaigns.append(create(**kwargs))
        return campaigns[0]

    with patch.object(EmailCampaign.objects, "create", side_effect=create_once):
        res = officer_client.post(
            SEND, {"vendor_ids": [str(v.id) for v in vendors]}, format="json"
        )

    assert res.status_code == 200
    job = officer_client.get(f"{SEND}{res.data['job_id']}/").data
    assert (job["status"], job["sent"], job["failed"]) == ("completed", 1, 1)


def run_assign_owners(*args):
    out = StringIO()
    call_command("assign_industry_owners", *args, stdout=out)
    return out.getvalue()


def test_assign_industry_owners_dry_run_changes_nothing(make_vendor):
    legacy = Industry.objects.create(name="Legacy")
    make_vendor(industry=legacy)

    output = run_assign_owners()

    legacy.refresh_from_db()
    assert "assign: 'Legacy'" in output
    assert legacy.organization is None


def test_assign_industry_owners_apply_assigns_only_single_org_non_seed(
    make_vendor, verified_org, other_org, industry
):
    legacy, shared, mapped = (
        Industry.objects.create(name=name) for name in ("Legacy", "Shared", "Mapped")
    )
    IndustryRequiredDocument.objects.create(
        industry=mapped, document_type=DocumentType.objects.create(name="Permit"),
    )
    for item in (legacy, shared, mapped, industry):
        make_vendor(industry=item)
    make_vendor(industry=shared, organization=other_org)

    output = run_assign_owners("--apply")

    assert dict(Industry.objects.values_list("name", "organization")) == {
        "Legacy": verified_org.id, "Shared": None, "Mapped": None, "Technology": None,
    }
    assert "shared, unchanged: 'Shared'" in output


def test_assign_industry_owners_apply_merges_into_same_named_org_row(
    make_vendor, verified_org
):
    own = Industry.objects.create(name="legacy", organization=verified_org)
    legacy = Industry.objects.create(name="Legacy")
    vendor = make_vendor(industry=legacy)

    run_assign_owners("--apply")

    vendor.refresh_from_db()
    assert vendor.industry == own
    assert not Industry.objects.filter(id=legacy.id).exists()


def test_audit_signal_handlers_survive_without_debug():
    # Weakly connected local handlers are garbage-collected when DEBUG is off
    strong = {
        entry[1].__name__
        for signal in (post_save, post_delete)
        for entry in signal.receivers
        if not isinstance(entry[1], weakref.ReferenceType)
    }

    assert {
        "on_vendor_save", "on_vendor_delete", "on_document_save",
        "on_validation_save", "on_review_save",
    } <= strong
