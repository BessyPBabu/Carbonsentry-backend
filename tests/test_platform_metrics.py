import pytest
from decimal import Decimal
from unittest.mock import patch

from django.db import DatabaseError
from django.utils import timezone
from prometheus_client import REGISTRY

from accounts.models import Organization
from accounts.utils.email_verification import generate_verification_token, hash_token
from ai_validation import platform_metrics
from ai_validation.models import DocumentValidation, ManualReviewQueue
from ai_validation.platform_metrics import (
    PROCESSING_METRIC, QUEUE_METRIC, STUCK_METRIC, PlatformQueueCollector, register_platform_collector,
)
from vendors.models import Document, DocumentType, Industry, Vendor


def make_org(name, email):
    return Organization.objects.create(
        name=name, industry="Tech", country="India", primary_email=email, is_verified=True,
        email_verification_token=hash_token(generate_verification_token()),
    )


def make_validation(org, name, status="completed", review_status=None):
    industry, _ = Industry.objects.get_or_create(name="Technology")
    vendor = Vendor.objects.create(
        organization=org, name=name, industry=industry, country="India",
        contact_email=f"{name.lower()}@vendor.com",
    )
    document = Document.objects.create(
        vendor=vendor, document_type=DocumentType.objects.create(name=f"Type {name}"), status="uploaded",
    )
    validation = DocumentValidation.objects.create(
        document=document, status=status, started_at=timezone.now(), overall_confidence=Decimal("50"),
    )
    if review_status is not None:
        ManualReviewQueue.objects.create(
            document_validation=validation, priority="high", reason="r", status=review_status,
        )
    return validation


def readings():
    return {family.name: family.samples[0].value for family in PlatformQueueCollector().collect()}


@pytest.mark.django_db
class TestPlatformQueueCollector:

    def test_empty_database_reports_zeros(self):
        assert readings() == {QUEUE_METRIC: 0, PROCESSING_METRIC: 0, STUCK_METRIC: 0}

    def test_counts_are_platform_wide(self):
        org_a, org_b = make_org("A", "a@corp.com"), make_org("B", "b@corp.com")
        make_validation(org_a, "One", review_status="pending")
        make_validation(org_a, "Two", review_status="resolved")
        make_validation(org_b, "Three", review_status="pending")
        make_validation(org_a, "Four", status="processing")
        make_validation(org_b, "Five", status="processing")
        make_validation(org_b, "Six", status="failed")

        assert readings() == {QUEUE_METRIC: 2, PROCESSING_METRIC: 2, STUCK_METRIC: 0}

    def test_failed_review_read_skips_only_that_sample(self, caplog):
        make_validation(make_org("A", "a@corp.com"), "One", status="processing")

        with patch.object(platform_metrics, "ManualReviewQueue") as queue:
            queue.objects.filter.side_effect = DatabaseError("db down")
            with caplog.at_level("WARNING"):
                result = readings()

        assert result == {PROCESSING_METRIC: 1, STUCK_METRIC: 0}
        assert QUEUE_METRIC in caplog.text

    def test_all_reads_failing_yields_no_samples_and_does_not_raise(self):
        with patch.object(platform_metrics, "ManualReviewQueue") as queue, \
                patch.object(platform_metrics, "DocumentValidation") as validations:
            queue.objects.filter.side_effect = DatabaseError("down")
            validations.objects.filter.side_effect = DatabaseError("down")
            assert list(PlatformQueueCollector().collect()) == []

    def test_describe_does_not_touch_the_database(self, django_assert_num_queries):
        with django_assert_num_queries(0):
            names = [family.name for family in PlatformQueueCollector().describe()]
        assert set(names) == {QUEUE_METRIC, PROCESSING_METRIC, STUCK_METRIC}


@pytest.mark.django_db
class TestMetricsEndpoint:

    def test_collector_is_registered_in_the_default_registry(self):
        register_platform_collector()
        register_platform_collector()
        assert QUEUE_METRIC in REGISTRY._names_to_collectors
        assert PROCESSING_METRIC in REGISTRY._names_to_collectors

    def test_metrics_endpoint_exposes_current_values(self, client):
        make_validation(make_org("A", "a@corp.com"), "One", review_status="pending")

        body = client.get("/metrics").content.decode()

        assert f"{QUEUE_METRIC} 1.0" in body
        assert f"{PROCESSING_METRIC} 0.0" in body

    def test_metrics_endpoint_survives_a_database_error(self, client):
        with patch.object(platform_metrics, "ManualReviewQueue") as queue:
            queue.objects.filter.side_effect = DatabaseError("db down")
            response = client.get("/metrics")

        body = response.content.decode()
        assert response.status_code == 200
        assert QUEUE_METRIC not in body
        assert f"{PROCESSING_METRIC} " in body

    def test_orchestrator_no_longer_sets_a_queue_gauge(self):
        from ai_validation import metrics

        assert not hasattr(metrics, "manual_review_queue_size")
