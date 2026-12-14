import logging
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from prometheus_client import REGISTRY
from prometheus_client.core import GaugeMetricFamily

from .models import DocumentValidation, ManualReviewQueue

logger = logging.getLogger(__name__)

QUEUE_METRIC = "carbonsentry_manual_review_queue_size"
PROCESSING_METRIC = "carbonsentry_validations_processing"
STUCK_METRIC = "carbonsentry_validations_stuck"
STUCK_AFTER_MINUTES = 15


def _stuck_count():
    cutoff = timezone.now() - timedelta(minutes=STUCK_AFTER_MINUTES)
    # Rows that never recorded started_at are aged by created_at instead.
    return DocumentValidation.objects.filter(status="processing").filter(
        Q(started_at__lt=cutoff) | Q(started_at__isnull=True, created_at__lt=cutoff)
    ).count()

_registered = False


class PlatformQueueCollector:

    def describe(self):
        yield GaugeMetricFamily(QUEUE_METRIC, "Pending items in the manual review queue")
        yield GaugeMetricFamily(PROCESSING_METRIC, "Document validations currently in processing status")
        yield GaugeMetricFamily(STUCK_METRIC, "Validations in processing for longer than the stuck threshold")

    def collect(self):
        readings = (
            (QUEUE_METRIC, "Pending items in the manual review queue",
             lambda: ManualReviewQueue.objects.filter(status="pending").count()),
            (PROCESSING_METRIC, "Document validations currently in processing status",
             lambda: DocumentValidation.objects.filter(status="processing").count()),
            (STUCK_METRIC, "Validations in processing for longer than the stuck threshold",
             lambda: _stuck_count()),
        )
        for name, documentation, read in readings:
            try:
                value = read()
            except Exception:
                logger.warning("PlatformQueueCollector: skipping %s, database read failed", name, exc_info=True)
                continue
            family = GaugeMetricFamily(name, documentation)
            family.add_metric([], value)
            yield family


def register_platform_collector():
    global _registered
    if _registered:
        return
    try:
        REGISTRY.register(PlatformQueueCollector())
        _registered = True
    except ValueError:
        _registered = True
    except Exception:
        logger.exception("register_platform_collector: registration failed")
