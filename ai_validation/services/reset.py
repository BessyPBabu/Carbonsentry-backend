from django.utils import timezone

from ..models import ExtractedMetadata, ManualReviewQueue


def reset_validation(validation):
    """Clear a previous run's results. AI audit logs are kept."""
    validation.status = "pending"
    validation.current_step = "not_started"
    validation.started_at = None
    validation.completed_at = None
    validation.total_processing_time_seconds = None
    validation.readability_passed = None
    validation.readability_score = None
    validation.readability_issues = []
    validation.is_relevant = None
    validation.detected_document_type = ""
    validation.relevance_confidence = None
    validation.authenticity_score = None
    validation.authenticity_indicators = []
    validation.authenticity_red_flags = []
    validation.overall_confidence = None
    validation.error_message = ""
    validation.requires_manual_review = False
    validation.flagged_reason = ""
    validation.save()
    ExtractedMetadata.objects.filter(document_validation=validation).delete()
    # Open reviews concern the previous run; update() avoids a "resolved by reviewer" audit entry
    ManualReviewQueue.objects.filter(
        document_validation=validation, status__in=("pending", "in_progress"),
    ).update(status="resolved", resolution_decision="superseded", resolved_at=timezone.now())
