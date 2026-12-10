import pytest
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from celery.schedules import crontab
from django.conf import settings
from django.utils import timezone

from accounts.models import Organization
from accounts.utils.email_verification import generate_verification_token, hash_token
from ai_validation.models import (
    DocumentValidation, ExtractedMetadata, IndustryEmissionThreshold, VendorRiskProfile,
)
from audit_logs.models import AuditLog
from vendors.models import Document, DocumentExpiryReminder, DocumentType, Industry, Vendor
from vendors.tasks import expire_overdue_documents, send_document_expiry_reminders


@pytest.fixture
def industry(db):
    return Industry.objects.create(name="Technology")


@pytest.fixture
def threshold(industry):
    return IndustryEmissionThreshold.objects.create(
        industry=industry,
        low_threshold=Decimal("300"), medium_threshold=Decimal("1500"),
        high_threshold=Decimal("5000"), critical_threshold=Decimal("12000"),
    )


@pytest.fixture
def vendor(verified_org, industry, threshold):
    return Vendor.objects.create(
        organization=verified_org, name="Expiry Vendor",
        industry=industry, country="India", contact_email="expiry@vendor.com",
    )


def add_doc(vendor, name, expiry, status="valid", with_validation=False):
    doc_type, _ = DocumentType.objects.get_or_create(name=name)
    document = Document.objects.create(
        vendor=vendor, document_type=doc_type, status=status, expiry_date=expiry,
    )
    if with_validation:
        validation = DocumentValidation.objects.create(
            document=document, status="completed", started_at=timezone.now(),
            completed_at=timezone.now(), overall_confidence=Decimal("80"),
        )
        ExtractedMetadata.objects.create(
            document_validation=validation, document=document,
            co2_value=Decimal("100"), co2_unit="tonnes", expiry_date=expiry,
        )
    return document


def status_of(document):
    document.refresh_from_db()
    return document.status


@pytest.mark.django_db
class TestExpireOverdueDocuments:

    def test_only_overdue_documents_change(self, vendor):
        today = date.today()
        overdue = add_doc(vendor, "Overdue", today - timedelta(days=1))
        flagged = add_doc(vendor, "Flagged Overdue", today - timedelta(days=9), status="flagged")
        due_today = add_doc(vendor, "Due Today", today)
        future = add_doc(vendor, "Future", today + timedelta(days=5))
        no_expiry = add_doc(vendor, "No Expiry", None)
        pending = add_doc(vendor, "Pending", today - timedelta(days=3), status="pending")
        invalid = add_doc(vendor, "Invalid", today - timedelta(days=3), status="invalid")

        result = expire_overdue_documents()

        assert result["expired"] == 2
        assert status_of(overdue) == "expired"
        assert status_of(flagged) == "expired"
        assert status_of(due_today) == "valid"
        assert status_of(future) == "valid"
        assert status_of(no_expiry) == "valid"
        assert status_of(pending) == "pending"
        assert status_of(invalid) == "invalid"

    def test_is_idempotent(self, vendor):
        add_doc(vendor, "Overdue", date.today() - timedelta(days=1))

        first = expire_overdue_documents()
        audit_count = AuditLog.objects.filter(action="document_expired").count()
        second = expire_overdue_documents()

        assert first["expired"] == 1
        assert second == {"expired": 0, "vendors_recalculated": 0}
        assert AuditLog.objects.filter(action="document_expired").count() == audit_count == 1

    def test_batches_cover_every_document(self, vendor):
        docs = [add_doc(vendor, f"Doc {i}", date.today() - timedelta(days=i + 1)) for i in range(5)]

        result = expire_overdue_documents(batch_size=2)

        assert result["expired"] == 5
        assert all(status_of(d) == "expired" for d in docs)

    def test_risk_is_recalculated_for_affected_vendors_only(self, vendor, verified_org, industry):
        add_doc(vendor, "Overdue", date.today() - timedelta(days=1), with_validation=True)
        other = Vendor.objects.create(
            organization=verified_org, name="Untouched", industry=industry,
            country="India", contact_email="untouched@vendor.com",
        )
        add_doc(other, "Fine", date.today() + timedelta(days=90), with_validation=True)

        result = expire_overdue_documents()

        vendor.refresh_from_db()
        assert result["vendors_recalculated"] == 1
        assert vendor.compliance_status == "expired"
        assert VendorRiskProfile.objects.filter(vendor=vendor).exists()
        assert not VendorRiskProfile.objects.filter(vendor=other).exists()

    def test_recalculation_failure_does_not_stop_the_task(self, vendor, caplog):
        add_doc(vendor, "Overdue", date.today() - timedelta(days=1))

        with patch("ai_validation.services.risk_calculator.RiskCalculator.calculate", side_effect=RuntimeError("boom")):
            with caplog.at_level("ERROR"):
                result = expire_overdue_documents()

        assert result == {"expired": 1, "vendors_recalculated": 0}
        assert "risk recalculation failed" in caplog.text

    def test_writes_organisation_scoped_audit_entries(self, vendor, verified_org, industry):
        document = add_doc(vendor, "Overdue", date.today() - timedelta(days=1))
        other_org = Organization.objects.create(
            name="Other Corp", industry="Tech", country="India",
            primary_email="other@corp.com", is_verified=True,
            email_verification_token=hash_token(generate_verification_token()),
        )
        other_vendor = Vendor.objects.create(
            organization=other_org, name="Other Vendor", industry=industry,
            country="India", contact_email="ov@vendor.com",
        )
        other_doc = add_doc(other_vendor, "Overdue Other", date.today() - timedelta(days=2))

        expire_overdue_documents()

        mine = AuditLog.objects.get(action="document_expired", organization=verified_org)
        theirs = AuditLog.objects.get(action="document_expired", organization=other_org)
        assert mine.entity_id == str(document.id)
        assert theirs.entity_id == str(other_doc.id)
        assert mine.details["document_type"] == "Overdue"


@pytest.fixture
def mock_delay():
    with patch("vendors.services.email_tasks.send_vendor_email_task.delay") as delay:
        yield delay


@pytest.mark.django_db
class TestExpiryReminders:

    def test_emails_vendor_once_for_documents_inside_the_window(self, vendor, mock_delay):
        soon = add_doc(vendor, "Soon", date.today() + timedelta(days=10))
        add_doc(vendor, "Later", date.today() + timedelta(days=90))
        add_doc(vendor, "Gone", date.today() - timedelta(days=1))

        result = send_document_expiry_reminders()

        assert result == {"vendors_emailed": 1, "skipped_no_email": 0}
        mock_delay.assert_called_once()
        vendor_id, subject, body, recipient = mock_delay.call_args.args
        assert (vendor_id, recipient) == (str(vendor.id), "expiry@vendor.com")
        assert "Soon" in body
        assert "Later" not in body
        assert DocumentExpiryReminder.objects.get().document == soon
        assert AuditLog.objects.filter(action="expiry_reminder_sent", entity_id=str(vendor.id)).count() == 1

    def test_same_document_and_window_is_never_emailed_twice(self, vendor, mock_delay):
        add_doc(vendor, "Soon", date.today() + timedelta(days=10))

        send_document_expiry_reminders()
        second = send_document_expiry_reminders()

        assert second == {"vendors_emailed": 0, "skipped_no_email": 0}
        assert mock_delay.call_count == 1
        assert DocumentExpiryReminder.objects.count() == 1

    def test_new_document_in_window_is_reminded_without_repeating_old_one(self, vendor, mock_delay):
        add_doc(vendor, "First", date.today() + timedelta(days=10))
        send_document_expiry_reminders()
        add_doc(vendor, "Second", date.today() + timedelta(days=12))

        send_document_expiry_reminders()

        assert mock_delay.call_count == 2
        body = mock_delay.call_args.args[2]
        assert "Second" in body
        assert "First" not in body

    def test_renewed_expiry_date_gets_a_fresh_reminder(self, vendor, mock_delay):
        document = add_doc(vendor, "Renewed", date.today() + timedelta(days=10))
        send_document_expiry_reminders()

        document.expiry_date = date.today() + timedelta(days=20)
        document.save(update_fields=["expiry_date"])
        send_document_expiry_reminders()

        assert mock_delay.call_count == 2
        assert DocumentExpiryReminder.objects.count() == 2

    def test_vendor_without_email_is_skipped_and_logged(self, vendor, mock_delay, caplog):
        Vendor.objects.filter(pk=vendor.pk).update(contact_email="")
        add_doc(vendor, "Soon", date.today() + timedelta(days=10))

        with caplog.at_level("WARNING"):
            result = send_document_expiry_reminders()

        assert result == {"vendors_emailed": 0, "skipped_no_email": 1}
        mock_delay.assert_not_called()
        assert DocumentExpiryReminder.objects.count() == 0
        assert str(vendor.id) in caplog.text

    def test_window_comes_from_setting(self, vendor, settings, mock_delay):
        settings.DOCUMENT_EXPIRY_REMINDER_DAYS = 5
        add_doc(vendor, "Ten Days", date.today() + timedelta(days=10))

        assert send_document_expiry_reminders()["vendors_emailed"] == 0

        settings.DOCUMENT_EXPIRY_REMINDER_DAYS = 15
        assert send_document_expiry_reminders()["vendors_emailed"] == 1

    def test_send_failure_does_not_record_a_reminder(self, vendor):
        add_doc(vendor, "Soon", date.today() + timedelta(days=10))

        with patch("vendors.services.email_tasks.send_vendor_email_task.delay", side_effect=RuntimeError("smtp down")):
            result = send_document_expiry_reminders()

        assert result == {"vendors_emailed": 0, "skipped_no_email": 0}
        assert DocumentExpiryReminder.objects.count() == 0

    def test_expired_documents_are_not_reminded(self, vendor, mock_delay):
        add_doc(vendor, "Soon", date.today() + timedelta(days=10), status="expired")
        assert send_document_expiry_reminders()["vendors_emailed"] == 0


class TestBeatSchedule:

    def test_expiry_runs_daily_at_0030_utc(self):
        entry = settings.CELERY_BEAT_SCHEDULE["expire-overdue-documents"]
        assert entry["task"] == "vendors.tasks.expire_overdue_documents"
        assert entry["schedule"] == crontab(hour=0, minute=30)

    def test_reminders_run_daily_at_0330_utc(self):
        entry = settings.CELERY_BEAT_SCHEDULE["send-document-expiry-reminders"]
        assert entry["task"] == "vendors.tasks.send_document_expiry_reminders"
        assert entry["schedule"] == crontab(hour=3, minute=30)

    def test_scheduled_tasks_are_registered(self):
        from carbonsentry.celery import app

        app.loader.import_default_modules()
        for entry in settings.CELERY_BEAT_SCHEDULE.values():
            assert entry["task"] in app.tasks

    def test_default_reminder_window(self):
        assert settings.DOCUMENT_EXPIRY_REMINDER_DAYS == 30
