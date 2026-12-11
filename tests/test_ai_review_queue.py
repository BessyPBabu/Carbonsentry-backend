"""Regression tests for the AI review queue fixes."""
import logging
from datetime import timedelta

from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from accounts.models import Organization
from ai_validation.models import DocumentValidation, ManualReviewQueue
from audit_logs.models import AuditLog
from reports.compliance_engine import generate_vendor_compliance_report
from reports.models import Report
from reports.services import PDFExporter
from vendors.models import Document, DocumentType, EmailDispatch, Industry, Vendor
from vendors.services.email_campaign_service import EmailCampaignService

QUEUE_URL = "/api/ai-validation/manual-reviews/"


def _resolve(client, review, **body):
    return client.post(f"{QUEUE_URL}{review.id}/resolve/", body, format="json")


def _review(organization, name, review_status="pending", flagged_reason="missing_co2_value"):
    industry, _ = Industry.objects.get_or_create(name="Queue Industry")
    vendor = Vendor.objects.create(
        organization=organization, name=name, country="India",
        industry=industry, contact_email=f"{name.lower()}@vendor.test",
    )
    document = Document.objects.create(
        vendor=vendor, status="flagged",
        document_type=DocumentType.objects.get_or_create(name="Certificate")[0],
    )
    validation = DocumentValidation.objects.create(
        document=document, status="completed", requires_manual_review=True,
        flagged_reason=flagged_reason,
    )
    return ManualReviewQueue.objects.create(
        document_validation=validation, reason="check", status=review_status,
    )


@pytest.fixture
def review(verified_org):
    return _review(verified_org, "Acme")


def _snapshot(review):
    review.refresh_from_db()
    validation = DocumentValidation.objects.get(pk=review.document_validation_id)
    return (
        review.status, review.resolution_decision, review.reviewer_notes,
        review.assigned_to_id, review.resolved_at,
        Document.objects.get(pk=validation.document_id).status,
        validation.flagged_reason, AuditLog.objects.count(),
    )


# ── A comment is required to approve or reject ───────────────────────────────

@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["approved", "rejected"])
@pytest.mark.parametrize("body", [
    {}, {"notes": ""}, {"notes": "  \n\t "}, {"notes": None}, {"notes": 123},
    {"notes": ["ok"]}, {"notes": {"text": "ok"}},
], ids=["missing", "empty", "whitespace", "null", "number", "list", "object"])
def test_resolve_without_comment_returns_400_and_changes_nothing(
    officer_client, review, decision, body,
):
    before = _snapshot(review)

    response = _resolve(officer_client, review, decision=decision, **body)

    assert response.status_code == 400
    assert _snapshot(review) == before


# ── The comment is an internal note ──────────────────────────────────────────

NOTE = "Internal note: supplier letterhead looks forged"


@pytest.mark.django_db
def test_resolve_reject_keeps_flagged_reason_and_stores_note_without_validation_audit_row(
    officer_client, review,
):
    completed = AuditLog.objects.filter(action="validation_completed")
    before = completed.count()

    response = _resolve(officer_client, review, decision="rejected", notes=f"  {NOTE}  ")

    review.refresh_from_db()
    validation = DocumentValidation.objects.get(pk=review.document_validation_id)
    assert response.status_code == 200
    assert (validation.flagged_reason, review.reviewer_notes) == ("missing_co2_value", NOTE)
    assert completed.count() == before


# ── needs_changes keeps the item open ────────────────────────────────────────

@pytest.mark.django_db
def test_resolve_needs_changes_leaves_review_in_progress_and_document_unchanged(
    officer_client, review,
):
    response = _resolve(officer_client, review, decision="needs_changes", notes="Sign it")

    review.refresh_from_db()
    assert response.status_code == 200
    assert (review.status, review.resolved_at) == ("in_progress", None)
    assert Document.objects.get(pk=review.document_validation.document_id).status == "flagged"


@pytest.mark.django_db
def test_resolve_needs_changes_review_stays_in_open_queue(officer_client, review):
    _resolve(officer_client, review, decision="needs_changes", notes="Sign it")

    response = officer_client.get(QUEUE_URL, {"status": "pending,in_progress"})

    assert [item["id"] for item in response.data["results"]] == [str(review.id)]


# ── Audit trail ──────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_resolve_audit_log_records_officer_as_actor(officer_client, officer_user, review):
    _resolve(officer_client, review, decision="approved", notes="Checked")

    entry = AuditLog.objects.get(action="review_resolved", entity_id=str(review.id))
    assert entry.actor == officer_user


@pytest.mark.django_db
def test_resolve_audit_log_records_trimmed_comment(officer_client, review):
    _resolve(officer_client, review, decision="approved", notes="  Checked original  ")

    entry = AuditLog.objects.get(action="review_resolved", entity_id=str(review.id))
    assert entry.details["comment"] == "Checked original"


@pytest.mark.django_db
def test_resolve_needs_changes_writes_one_audit_row_and_later_assign_adds_none(
    officer_client, officer_user, review,
):
    entries = AuditLog.objects.filter(action="review_resolved", entity_id=str(review.id))

    _resolve(officer_client, review, decision="needs_changes", notes="Sign it")

    entry = entries.get()
    assert (entry.actor, entry.details["decision"], entry.details["comment"],
            entry.details["document_id"]) == (
        officer_user, "needs_changes", "Sign it", str(review.document_validation.document_id))

    assert officer_client.post(f"{QUEUE_URL}{review.id}/assign/").status_code == 200
    assert entries.count() == 1


# ── Multi-value status filter ────────────────────────────────────────────────

@pytest.mark.django_db
def test_review_list_comma_separated_status_returns_open_reviews_of_own_org_only(
    officer_client, verified_org,
):
    other_org = Organization.objects.create(
        name="Other Corp", industry="Technology", country="India",
        primary_email="admin@other.test", is_verified=True,
    )
    pending = _review(verified_org, "Pending")
    in_progress = _review(verified_org, "Started", "in_progress")
    _review(verified_org, "Done", "resolved")
    _review(other_org, "Foreign")
    _review(other_org, "ForeignStarted", "in_progress")

    response = officer_client.get(QUEUE_URL, {"status": "pending,in_progress"})

    assert response.status_code == 200
    assert {item["id"] for item in response.data["results"]} == {str(pending.id), str(in_progress.id)}
    assert response.data["count"] == 2


# ── Only officers can read the comment ───────────────────────────────────────

@pytest.fixture
def rejected_review(officer_client, review):
    assert _resolve(officer_client, review, decision="rejected", notes=NOTE).status_code == 200
    review.refresh_from_db()
    return review


@pytest.mark.django_db
@pytest.mark.parametrize("client_name", ["admin_client", "viewer_client"])
@pytest.mark.parametrize("url", [
    "/api/ai-validation/validations/",
    "/api/ai-validation/validations/{validation}/",
    "/api/vendors/documents/",
    "/api/vendors/documents/{document}/",
    "/api/vendors/{vendor}/documents/",
], ids=["validation-list", "validation-detail", "document-list", "document-detail",
        "vendor-documents"])
def test_rejected_document_response_for_non_officer_omits_note(
    request, rejected_review, client_name, url,
):
    client = request.getfixturevalue(client_name)
    validation = rejected_review.document_validation
    document = validation.document

    response = client.get(url.format(
        validation=validation.id, document=document.id, vendor=document.vendor_id))

    body = response.content.decode()
    assert response.status_code == 200
    assert str(document.id) in body
    assert NOTE not in body


@pytest.mark.django_db
def test_public_upload_page_after_reject_omits_note(anon_client, review, officer_client):
    vendor = review.document_validation.document.vendor
    Vendor.objects.filter(pk=vendor.pk).update(
        upload_token="queue-upload-token",
        upload_token_expires_at=timezone.now() + timedelta(days=1),
    )
    _resolve(officer_client, review, decision="rejected", notes=NOTE)

    response = anon_client.get("/api/vendors/upload/queue-upload-token/")

    assert [d["status"] for d in response.data["pending_documents"]] == ["invalid"]
    assert NOTE not in response.content.decode()


# ── Audit log visibility of the comment ──────────────────────────────────────

AUDIT_URL = "/api/audit_logs/"


def _audit_response(client, review, endpoint):
    """The review_resolved entry of this review as served by one audit log endpoint."""
    entry = AuditLog.objects.get(action="review_resolved", entity_id=str(review.id))
    params = {"action": "review_resolved"}
    if endpoint == "list":
        response = client.get(AUDIT_URL, params)
        assert response.status_code == 200
        [row] = response.data["results"]
        return str(row["details"])
    if endpoint == "retrieve":
        response = client.get(f"{AUDIT_URL}{entry.id}/")
        assert response.status_code == 200
        return str(response.data["details"])
    response = client.get(f"{AUDIT_URL}export_csv/", params)
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", ["list", "retrieve", "export_csv"])
def test_audit_log_for_officer_includes_comment(officer_client, rejected_review, endpoint):
    served = _audit_response(officer_client, rejected_review, endpoint)

    assert NOTE in served


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", ["list", "retrieve", "export_csv"])
def test_audit_log_for_admin_omits_comment_and_keeps_other_details(
    admin_client, officer_user, rejected_review, endpoint,
):
    served = _audit_response(admin_client, rejected_review, endpoint)

    assert NOTE not in served
    assert "comment" not in served
    document = rejected_review.document_validation.document
    for value in ("rejected", str(document.id), document.vendor.name, officer_user.email):
        assert value in served
    stored = AuditLog.objects.get(action="review_resolved", entity_id=str(rejected_review.id))
    assert stored.details["comment"] == NOTE


# ── Vendor reason: validation and storage ────────────────────────────────────

REASON = "Please sign page 2"
STORED_REASON = f"Reviewer reason: {REASON}"
AI_CODES = "missing_co2_value"
TOKEN = "queue-upload-token"
UPLOAD_URL = "/api/vendors/upload/{}/"
DOCS_URL = "/api/vendors/documents/"


def _flagged_reason(review):
    return DocumentValidation.objects.get(pk=review.document_validation_id).flagged_reason


@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["approved", "rejected", "needs_changes"])
@pytest.mark.parametrize("value", [123, True, ["sign"], {"text": "sign"}, "x" * 501],
                         ids=["number", "boolean", "list", "object", "501-chars"])
def test_resolve_invalid_vendor_reason_returns_400_and_changes_nothing(
    officer_client, review, decision, value,
):
    before = _snapshot(review)

    response = _resolve(
        officer_client, review, decision=decision, notes="Checked", vendor_reason=value)

    assert response.status_code == 400
    assert "vendor_reason" in response.data["error"]
    assert _snapshot(review) == before


@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["rejected", "needs_changes"])
@pytest.mark.parametrize("value", [None, "", "  \n "], ids=["null", "empty", "whitespace"])
def test_resolve_blank_vendor_reason_keeps_flagged_reason(officer_client, review, decision, value):
    response = _resolve(
        officer_client, review, decision=decision, notes="Checked", vendor_reason=value)

    assert response.status_code == 200
    assert _flagged_reason(review) == AI_CODES


@pytest.mark.django_db
def test_resolve_vendor_reason_of_500_chars_after_trimming_is_accepted(officer_client, review):
    response = _resolve(
        officer_client, review, decision="needs_changes", vendor_reason=f"  {'x' * 500}  ")

    assert response.status_code == 200
    assert _flagged_reason(review) == "Reviewer reason: " + "x" * 500


@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["rejected", "needs_changes"])
def test_resolve_vendor_reason_replaces_flagged_reason_without_validation_audit_row(
    officer_client, review, decision,
):
    completed = AuditLog.objects.filter(action="validation_completed")
    before = completed.count()

    _resolve(officer_client, review, decision=decision, notes=NOTE,
             vendor_reason="  Unsigned; blurry  ")

    assert _flagged_reason(review) == "Reviewer reason: Unsigned, blurry"
    assert completed.count() == before


@pytest.mark.django_db
def test_resolve_approve_ignores_vendor_reason(officer_client, review):
    response = _resolve(
        officer_client, review, decision="approved", notes="Fine", vendor_reason=REASON)

    assert response.status_code == 200
    assert _flagged_reason(review) == AI_CODES


@pytest.mark.django_db
@pytest.mark.parametrize("client_name, expected", [
    ("viewer_client", 403), ("admin_client", 403), ("anon_client", 401),
])
def test_resolve_with_vendor_reason_by_non_officer_is_refused(
    request, review, client_name, expected,
):
    before = _snapshot(review)

    response = _resolve(request.getfixturevalue(client_name), review,
                        decision="needs_changes", notes="x", vendor_reason=REASON)

    assert response.status_code == expected
    assert _snapshot(review) == before


# ── Public upload surface for requested changes ──────────────────────────────

@pytest.fixture
def media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


def _issue_token(vendor, token=TOKEN, valid_for=timedelta(days=1)):
    Vendor.objects.filter(pk=vendor.pk).update(
        upload_token=token, upload_token_expires_at=timezone.now() + valid_for)


def _document_of(review):
    return Document.objects.get(validation__pk=review.document_validation_id)


def _add_document(vendor, name, status="pending", flagged_reason=None):
    document = Document.objects.create(
        vendor=vendor, status=status, document_type=DocumentType.objects.create(name=name))
    if flagged_reason is not None:
        DocumentValidation.objects.create(
            document=document, status="completed", flagged_reason=flagged_reason)
    return document


def _listed(client, token=TOKEN):
    response = client.get(UPLOAD_URL.format(token))
    assert response.status_code == 200
    return {d["id"]: d for d in response.data["pending_documents"]}


def _post_file(client, document, token=TOKEN):
    return client.post(UPLOAD_URL.format(token), {
        "document_id": str(document.id),
        "file": SimpleUploadedFile("signed.pdf", b"%PDF-1.4 signed"),
    }, format="multipart")


def _untouched(document, status):
    document.refresh_from_db()
    return (document.status, bool(document.file), document.versions.count()) == (status, False, 0)


@pytest.fixture
def token_review(review):
    _issue_token(_document_of(review).vendor)
    return review


@pytest.fixture
def requested(officer_client, token_review):
    """A review whose vendor has been asked to upload again."""
    assert _resolve(officer_client, token_review, decision="needs_changes",
                    notes=NOTE, vendor_reason=REASON).status_code == 200
    return token_review


@pytest.mark.django_db
@pytest.mark.parametrize("body", [{}, {"vendor_reason": "   "}], ids=["missing", "blank"])
def test_public_upload_needs_changes_without_reason_is_not_listed_and_post_refused(
    officer_client, anon_client, token_review, media, body,
):
    _resolve(officer_client, token_review, decision="needs_changes", notes=NOTE, **body)
    document = _document_of(token_review)

    listed = _listed(anon_client)
    response = _post_file(anon_client, document)

    assert listed == {}
    assert response.status_code == 404
    assert _untouched(document, "flagged")


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["flagged", "uploaded"])
def test_public_page_requested_document_is_listed_as_needs_changes_with_reason(
    officer_client, anon_client, token_review, status,
):
    document = _document_of(token_review)
    Document.objects.filter(pk=document.pk).update(status=status)
    _resolve(officer_client, token_review, decision="needs_changes",
             notes=NOTE, vendor_reason=REASON)

    response = anon_client.get(UPLOAD_URL.format(TOKEN))

    [listed] = response.data["pending_documents"]
    assert (listed["id"], listed["status"], listed["rejection_reason"]) == (
        str(document.id), "needs_changes", REASON)
    assert NOTE not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["flagged", "uploaded"])
def test_public_upload_requested_document_succeeds_clears_reason_and_supersedes_review(
    officer_client, anon_client, token_review, media, status,
):
    document = _document_of(token_review)
    Document.objects.filter(pk=document.pk).update(status=status)
    _resolve(officer_client, token_review, decision="needs_changes",
             notes=NOTE, vendor_reason=REASON)

    response = _post_file(anon_client, document)

    document.refresh_from_db()
    token_review.refresh_from_db()
    assert (response.status_code, document.status, document.versions.count()) == (200, "uploaded", 1)
    assert _flagged_reason(token_review) == ""
    assert (token_review.status, token_review.resolution_decision) == ("resolved", "superseded")


@pytest.mark.django_db
def test_public_upload_second_post_for_requested_document_is_refused(
    anon_client, requested, media,
):
    document = _document_of(requested)
    _add_document(document.vendor, "Still Missing")  # keeps the link alive

    first = _post_file(anon_client, document)
    second = _post_file(anon_client, document)

    assert (first.status_code, second.status_code) == (200, 404)
    assert str(document.id) not in _listed(anon_client)
    assert document.versions.count() == 1


@pytest.mark.django_db
def test_public_upload_last_requested_document_invalidates_link(anon_client, requested, media):
    document = _document_of(requested)

    first = _post_file(anon_client, document)
    second = _post_file(anon_client, document)

    assert (first.status_code, first.data["all_complete"], second.status_code) == (200, True, 404)
    assert Vendor.objects.get(pk=document.vendor_id).upload_token is None


@pytest.mark.django_db
def test_public_upload_other_document_keeps_link_while_changes_are_outstanding(
    anon_client, requested, media,
):
    vendor = _document_of(requested).vendor
    other = _add_document(vendor, "Still Missing")

    response = _post_file(anon_client, other)

    assert (response.status_code, response.data["all_complete"]) == (200, False)
    assert list(_listed(anon_client)) == [str(_document_of(requested).id)]


@pytest.mark.django_db
@pytest.mark.parametrize("status, flagged_reason", [
    ("flagged", "low_confidence:30.0"),
    ("flagged", "Document is not a carbon compliance document"),
    ("flagged", "missing_co2_value;Reviewer reason: send again"),
    ("flagged", ""),
    ("flagged", None),
    ("uploaded", "failed_at:input_gate;The file could not be read"),
    ("valid", ""),
    ("valid", STORED_REASON),
], ids=["ai-codes", "ai-sentence", "prefix-not-first", "flagged-no-reason", "no-validation",
        "uploaded-ai-failure", "valid", "valid-with-old-reason"])
def test_public_upload_document_without_reviewer_request_is_refused(
    anon_client, verified_org, media, status, flagged_reason,
):
    vendor = _document_of(_review(verified_org, "Acme", "resolved")).vendor
    _issue_token(vendor)
    document = _add_document(vendor, "Under Test", status, flagged_reason)

    listed = _listed(anon_client)
    response = _post_file(anon_client, document)

    assert str(document.id) not in listed
    assert response.status_code == 404
    assert _untouched(document, status)


@pytest.mark.django_db
@pytest.mark.parametrize("same_org", [True, False], ids=["same-org", "other-org"])
def test_public_upload_requested_document_with_another_vendors_link_is_refused(
    anon_client, requested, verified_org, media, same_org,
):
    document = _document_of(requested)
    assert str(document.id) in _listed(anon_client)
    organization = verified_org if same_org else Organization.objects.create(
        name="Other Corp", industry="Technology", country="India",
        primary_email="admin@other.test", is_verified=True,
    )
    stranger = _document_of(_review(organization, "Stranger", "resolved")).vendor
    _issue_token(stranger, "stranger-token")

    listed = _listed(anon_client, "stranger-token")
    response = _post_file(anon_client, document, "stranger-token")

    assert listed == {}
    assert response.status_code == 404
    assert _untouched(document, "flagged")


@pytest.mark.django_db
@pytest.mark.parametrize("token, valid_for, expected", [
    ("wrong-token", timedelta(days=1), 404),
    (TOKEN, timedelta(seconds=-1), 400),
], ids=["wrong-token", "expired-token"])
def test_public_upload_requested_document_with_bad_link_is_refused(
    anon_client, requested, media, token, valid_for, expected,
):
    document = _document_of(requested)
    assert str(document.id) in _listed(anon_client)
    _issue_token(document.vendor, valid_for=valid_for)

    codes = (anon_client.get(UPLOAD_URL.format(token)).status_code,
             _post_file(anon_client, document, token).status_code)

    assert codes == (expected, expected)
    assert _untouched(document, "flagged")


@pytest.mark.django_db
def test_resolve_approve_after_needs_changes_restores_reason_and_closes_upload(
    officer_client, anon_client, requested, media,
):
    document = _document_of(requested)
    _add_document(document.vendor, "Still Missing")
    assert _flagged_reason(requested) == STORED_REASON

    response = _resolve(officer_client, requested, decision="approved", notes="Fine after call")

    assert response.status_code == 200
    assert _flagged_reason(requested) == requested.reason
    assert str(document.id) not in _listed(anon_client)
    assert _post_file(anon_client, document).status_code == 404


@pytest.mark.django_db
def test_public_page_rejected_document_shows_vendor_reason(
    officer_client, anon_client, token_review,
):
    _resolve(officer_client, token_review, decision="rejected", notes=NOTE, vendor_reason=REASON)

    [listed] = _listed(anon_client).values()

    assert (listed["status"], listed["rejection_reason"]) == ("invalid", REASON)


# ── Officer lists, resend and campaign eligibility ───────────────────────────

def _list_url(kind, vendor):
    return DOCS_URL if kind == "documents" else f"/api/vendors/{vendor.id}/documents/"


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["documents", "vendor-documents"])
def test_document_list_marks_only_requested_document_as_reupload_requested(
    officer_client, requested, kind,
):
    document = _document_of(requested)
    ai_only = _add_document(document.vendor, "AI Only", "flagged", AI_CODES)
    done = _add_document(document.vendor, "Done", "valid", STORED_REASON)

    response = officer_client.get(_list_url(kind, document.vendor))

    rows = response.data["results"] if kind == "documents" else response.data
    flags = {row["id"]: row["validation"]["reupload_requested"] for row in rows}
    assert flags == {str(document.id): True, str(ai_only.id): False, str(done.id): False}


@pytest.fixture
def no_email_gap():
    with patch("vendors.services.email_tasks.time.sleep"), \
         patch("vendors.services.email_campaign_service.time.sleep"):
        yield


@pytest.mark.django_db
def test_resend_requested_document_emails_vendor_that_document_only(
    officer_client, requested, mailoutbox, no_email_gap,
):
    document = _document_of(requested)
    _add_document(document.vendor, "Still Missing")

    response = officer_client.post(f"{DOCS_URL}{document.id}/resend-link/")

    [mail] = mailoutbox
    assert response.status_code == 200
    assert mail.to == [document.vendor.contact_email]
    assert "- Certificate" in mail.body and "Still Missing" not in mail.body
    assert NOTE not in mail.body


@pytest.mark.django_db
@pytest.mark.parametrize("status, flagged_reason", [
    ("flagged", AI_CODES), ("uploaded", ""), ("valid", STORED_REASON),
])
def test_resend_document_without_reviewer_request_returns_400_and_sends_nothing(
    officer_client, verified_org, mailoutbox, no_email_gap, status, flagged_reason,
):
    vendor = _document_of(_review(verified_org, "Acme", "resolved")).vendor
    document = _add_document(vendor, "Under Test", status, flagged_reason)

    response = officer_client.post(f"{DOCS_URL}{document.id}/resend-link/")

    assert response.status_code == 400
    assert mailoutbox == []


@pytest.fixture
def foreign_requested(verified_org):
    """A requested document that belongs to another organization."""
    other = Organization.objects.create(
        name="Foreign Corp", industry="Technology", country="India",
        primary_email="admin@foreign.test", is_verified=True,
    )
    review = _review(other, "Foreign", "in_progress", flagged_reason=STORED_REASON)
    return _document_of(review)


@pytest.mark.django_db
def test_resend_requested_document_of_other_org_returns_404_and_sends_nothing(
    officer_client, foreign_requested, mailoutbox, no_email_gap,
):
    response = officer_client.post(f"{DOCS_URL}{foreign_requested.id}/resend-link/")

    assert response.status_code == 404
    assert mailoutbox == []


@pytest.mark.django_db
@pytest.mark.parametrize("client_name", ["viewer_client", "admin_client"])
def test_resend_requested_document_by_non_officer_is_forbidden(
    request, requested, mailoutbox, client_name,
):
    document = _document_of(requested)

    response = request.getfixturevalue(client_name).post(f"{DOCS_URL}{document.id}/resend-link/")

    assert response.status_code == 403
    assert mailoutbox == []


@pytest.mark.django_db
def test_send_emails_includes_requested_and_skips_ai_flagged_vendor(
    officer_client, requested, verified_org, mailoutbox, no_email_gap,
):
    asked = _document_of(requested).vendor
    ai_only = _document_of(_review(verified_org, "AiOnly")).vendor

    response = officer_client.post(
        "/api/vendors/send-emails/", {"vendor_ids": [str(asked.id), str(ai_only.id)]},
        format="json",
    )

    assert response.status_code == 200
    assert [m.to for m in mailoutbox] == [[asked.contact_email]]


@pytest.mark.django_db
def test_send_emails_never_emails_requested_vendor_of_other_org(
    officer_client, requested, foreign_requested, mailoutbox, no_email_gap,
):
    own = _document_of(requested).vendor

    officer_client.post(
        "/api/vendors/send-emails/",
        {"vendor_ids": [str(own.id), str(foreign_requested.vendor_id)]}, format="json",
    )

    assert [m.to for m in mailoutbox] == [[own.contact_email]]


@pytest.mark.django_db
def test_sync_campaign_includes_requested_and_skips_ai_flagged_vendor(
    requested, verified_org, mailoutbox, no_email_gap,
):
    asked = _document_of(requested).vendor
    ai_only = _document_of(_review(verified_org, "AiOnly")).vendor

    EmailCampaignService.run(verified_org, [asked, ai_only])

    assert [m.to for m in mailoutbox] == [[asked.contact_email]]
    assert list(EmailDispatch.objects.values_list("vendor_id", flat=True)) == [asked.id]


# ── Reports ──────────────────────────────────────────────────────────────────

def _report_data(review, organization):
    vendor = _document_of(review).vendor
    return generate_vendor_compliance_report(vendor, organization)


@pytest.mark.django_db
def test_compliance_report_shows_vendor_reason_and_not_internal_note(requested, verified_org):
    data = _report_data(requested, verified_org)

    [detail] = data["emission_verification"]["document_details"]
    assert detail["flagged_reasons"] == [STORED_REASON]
    assert NOTE not in str(data)


def _pdf_texts(data, organization, user, vendor):
    report = Report.objects.create(
        organization=organization, report_type="vendor_compliance_report", title="Pdf",
        vendor=vendor, generated_by=user, status="generated", data=data,
    )
    assert PDFExporter().export(report).startswith(b"%PDF")
    return [e.text for e in PDFExporter()._build_body(report) if hasattr(e, "text")]


@pytest.mark.django_db
def test_compliance_pdf_lists_vendor_reason_with_markup_escaped(
    officer_client, officer_user, verified_org, review,
):
    _resolve(officer_client, review, decision="rejected", notes=NOTE,
             vendor_reason="Value <b> & unit missing")
    vendor = _document_of(review).vendor

    texts = _pdf_texts(_report_data(review, verified_org), verified_org, officer_user, vendor)

    assert [t for t in texts if "Reviewer reason" in t] == [
        "• Certificate: Reviewer reason: Value &lt;b&gt; &amp; unit missing"]
    assert not any(NOTE in t for t in texts)


@pytest.mark.django_db
def test_compliance_pdf_does_not_list_ai_reason_codes(officer_user, verified_org, review):
    vendor = _document_of(review).vendor

    texts = _pdf_texts(_report_data(review, verified_org), verified_org, officer_user, vendor)

    assert not any(AI_CODES in t for t in texts)


# ── Review follow-ups ────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_resolve_reject_without_reason_withdraws_earlier_requested_changes_text(
    officer_client, anon_client, requested,
):
    response = _resolve(officer_client, requested, decision="rejected", notes="Not acceptable")

    assert response.status_code == 200
    assert _flagged_reason(requested) == requested.reason
    [listed] = _listed(anon_client).values()
    assert listed["rejection_reason"] != REASON


@pytest.mark.django_db
def test_resolve_needs_changes_with_reason_reopens_valid_document(
    officer_client, anon_client, token_review,
):
    document = _document_of(token_review)
    Document.objects.filter(pk=document.pk).update(status="valid")

    _resolve(officer_client, token_review, decision="needs_changes", vendor_reason=REASON)

    document.refresh_from_db()
    assert document.status == "flagged"
    assert list(_listed(anon_client)) == [str(document.id)]


@pytest.mark.django_db
def test_compliance_pdf_does_not_list_reviewer_prefix_inside_ai_reasons(
    officer_user, verified_org,
):
    review = _review(verified_org, "Acme",
                     flagged_reason="authenticity_red_flags:odd seal;Reviewer reason: forged")
    vendor = _document_of(review).vendor

    texts = _pdf_texts(_report_data(review, verified_org), verified_org, officer_user, vendor)

    assert not any("Reviewer reason" in t for t in texts)


# ── needs_changes emails the vendor the reason ───────────────────────────────

SEND = "vendors.services.email_service.send_mail"
DELAY_CHANGES = "vendors.services.email_tasks.send_changes_requested_email_task.delay"


def _request_changes(client, review, capture, **body):
    body.setdefault("decision", "needs_changes")
    body.setdefault("notes", NOTE)
    body.setdefault("vendor_reason", "Please upload a signed copy")
    with capture(execute=True):
        return _resolve(client, review, **body)


@pytest.mark.django_db
def test_needs_changes_emails_vendor_reason_and_link_without_internal_note(
    officer_client, review, mailoutbox, django_capture_on_commit_callbacks,
):
    response = _request_changes(officer_client, review, django_capture_on_commit_callbacks)

    [mail] = mailoutbox
    vendor = Vendor.objects.get(pk=review.document_validation.document.vendor_id)
    assert response.status_code == 200
    assert mail.to == [vendor.contact_email]
    assert "Certificate" in mail.body and "Please upload a signed copy" in mail.body
    assert f"/upload/{vendor.upload_token}" in mail.body
    assert NOTE not in mail.body + mail.subject
    assert AuditLog.objects.filter(action="email_sent", entity_id=str(vendor.id)).count() == 1


@pytest.mark.django_db
def test_needs_changes_queues_ids_only(
    officer_client, officer_user, review, django_capture_on_commit_callbacks,
):
    with patch(DELAY_CHANGES) as delay:
        _request_changes(officer_client, review, django_capture_on_commit_callbacks)

    delay.assert_called_once_with(
        str(review.document_validation.document_id), str(officer_user.id),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("body", [
    {"decision": "approved"}, {"decision": "rejected"},
    {"vendor_reason": ""}, {"vendor_reason": "   "},
], ids=["approved", "rejected", "no-reason", "blank-reason"])
def test_resolve_other_outcomes_send_no_email(
    officer_client, review, mailoutbox, django_capture_on_commit_callbacks, body,
):
    response = _request_changes(
        officer_client, review, django_capture_on_commit_callbacks, **body,
    )

    assert response.status_code == 200
    assert mailoutbox == []


@pytest.mark.django_db
@pytest.mark.parametrize("client_name", ["admin_client", "viewer_client"])
def test_resolve_by_non_officer_sends_no_email(
    request, client_name, review, mailoutbox, django_capture_on_commit_callbacks,
):
    response = _request_changes(
        request.getfixturevalue(client_name), review, django_capture_on_commit_callbacks,
    )

    assert response.status_code == 403
    assert mailoutbox == []


@pytest.mark.django_db
@pytest.mark.parametrize("target", [SEND, DELAY_CHANGES], ids=["smtp", "broker"])
def test_needs_changes_email_failure_does_not_fail_resolve(
    officer_client, review, django_capture_on_commit_callbacks, target,
):
    with patch(target, side_effect=Exception("down")):
        response = _request_changes(officer_client, review, django_capture_on_commit_callbacks)

    review.refresh_from_db()
    assert (response.status_code, review.status) == (200, "in_progress")
    assert not AuditLog.objects.filter(action="email_sent").exists()


@pytest.mark.django_db
def test_changes_requested_email_skipped_once_reuploaded(
    officer_client, officer_user, review, mailoutbox, django_capture_on_commit_callbacks,
):
    from vendors.services.email_tasks import send_changes_requested_email_task

    with patch(DELAY_CHANGES):
        _request_changes(officer_client, review, django_capture_on_commit_callbacks)
    Document.objects.filter(pk=review.document_validation.document_id).update(status="uploaded")
    DocumentValidation.objects.filter(pk=review.document_validation_id).update(flagged_reason="")

    send_changes_requested_email_task(
        str(review.document_validation.document_id), str(officer_user.id),
    )

    assert mailoutbox == []


@pytest.mark.django_db
def test_email_send_failure_log_has_only_the_error_class(caplog):
    from vendors.services.email_service import EmailService

    address = "private@vendor.test"
    logger = logging.getLogger("vendors.email")
    logger.addHandler(caplog.handler)
    try:
        with patch(SEND, side_effect=ValueError(f"rejected {address}")), \
             pytest.raises(ValueError):
            EmailService.send(subject="s", body="b", recipient=address)
    finally:
        logger.removeHandler(caplog.handler)

    record = next(r for r in caplog.records if r.name == "vendors.email")
    assert record.getMessage() == "Email send failed: ValueError"
    assert record.exc_info is None
    assert address not in str(record.__dict__)


@pytest.mark.django_db
@pytest.mark.parametrize("hours_left, reused", [(1, True), (-1, False)],
                         ids=["unexpired", "expired"])
def test_changes_requested_email_reuses_only_an_unexpired_upload_token(
    officer_client, review, mailoutbox, django_capture_on_commit_callbacks,
    hours_left, reused,
):
    vendor_id = review.document_validation.document.vendor_id
    Vendor.objects.filter(pk=vendor_id).update(
        upload_token="earlier-link-token",
        upload_token_expires_at=timezone.now() + timedelta(hours=hours_left),
    )

    _request_changes(officer_client, review, django_capture_on_commit_callbacks)

    vendor = Vendor.objects.get(pk=vendor_id)
    [mail] = mailoutbox
    assert (vendor.upload_token == "earlier-link-token") is reused
    assert f"/upload/{vendor.upload_token}" in mail.body
    assert vendor.upload_token_expires_at > timezone.now() + timedelta(hours=71)
