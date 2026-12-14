import logging
import time
from datetime import timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .constants import MAX_RETRY_ATTEMPTS, STALE_PROCESSING_SECONDS

logger = logging.getLogger(__name__)

_SOFT_LIMIT = 180
_HARD_LIMIT = 220

_TIMED_OUT_REASON = "timed_out;Validation took too long and did not finish"
_SYSTEM_ERROR_REASON = "A system error occurred, validation did not finish"
_STUCK_REASON = "Validation was interrupted and did not finish"


def _log_started(document, validation, rerun, triggered_by, client_ip):
    """One entry per run, by the officer who asked for it or by the system."""
    from accounts.models import User
    from audit_logs.context import SYSTEM
    from audit_logs.services import log_action

    officer = None
    if triggered_by:
        officer = User.objects.filter(
            id=triggered_by, organization=document.vendor.organization,
        ).first()
    log_action(
        action="validation_triggered",
        entity_type="DocumentValidation",
        entity_id=str(validation.id),
        organization=document.vendor.organization,
        actor=officer or SYSTEM,
        ip=client_ip,
        details={
            "document_id": str(document.id),
            "vendor_id": str(document.vendor_id),
            "status": "processing",
            "rerun": rerun,
        },
    )


def _recalculate_risk(document):
    try:
        from .services.risk_calculator import RiskCalculator
        RiskCalculator().calculate(document.vendor)
    except Exception:
        logger.exception("validate_document_async: risk calc failed document=%s", document.id)


def _mark_failed(document_id, file_name, reason, error_message, **filters) -> bool:
    """Fail a run that could not finish and send it for review; the document keeps its status.

    Raises StaleRun if the file was replaced.
    """
    from .services.run_guard import current_run

    DocumentValidation = apps.get_model("ai_validation", "DocumentValidation")
    ManualReviewQueue = apps.get_model("ai_validation", "ManualReviewQueue")

    with current_run(document_id, file_name):
        validation = DocumentValidation.objects.filter(document_id=document_id, **filters).first()
        if validation is None:
            return False
        validation.status = "failed"
        validation.error_message = error_message[:1000]
        validation.requires_manual_review = True
        validation.flagged_reason = reason
        validation.completed_at = timezone.now()
        validation.save(update_fields=[
            "status", "error_message", "requires_manual_review", "flagged_reason",
            "completed_at", "updated_at",
        ])
        if not ManualReviewQueue.objects.filter(
            document_validation=validation, status__in=("pending", "in_progress"),
        ).exists():
            ManualReviewQueue.objects.create(
                document_validation=validation, priority="high", reason=reason[:255],
            )
    return True


@shared_task(
    bind=True,
    max_retries=2,
    soft_time_limit=_SOFT_LIMIT,
    time_limit=_HARD_LIMIT,
)
def validate_document_async(
    self, document_id: str, file_name: str | None = None,
    triggered_by: str | None = None, client_ip: str | None = None,
):
    from .metrics import (
        active_validations,
        confidence_histogram,
        document_type_label,
        validation_counter,
        validations_started_counter,
        validation_duration,
    )

    from .services.errors import AIServiceError
    from .services.reset import reset_validation
    from .services.run_guard import StaleRun, current_run

    Document = apps.get_model("vendors", "Document")
    DocumentValidation = apps.get_model("ai_validation", "DocumentValidation")

    # ── Fetch and lock document ──────────────────────────────────────────────
    try:
        with transaction.atomic():
            try:
                document = (
                    Document.objects
                    .select_for_update()
                    .select_related("vendor", "document_type")
                    .get(id=document_id)
                )
            except Document.DoesNotExist:
                logger.error("validate_document_async: document not found document_id=%s", document_id)
                return {"success": False, "error": "document_not_found", "document_id": str(document_id)}

            if not document.file:
                logger.error("validate_document_async: no file attached document=%s", document_id)
                return {"success": False, "error": "no_file", "document_id": str(document_id)}

            # A retry carries the file it was for; a newer upload has its own run
            if file_name is not None and document.file.name != file_name:
                return {"success": False, "error": "superseded", "document_id": str(document_id)}
            run_file_name = document.file.name

            validation, created = DocumentValidation.objects.get_or_create(
                document=document,
                defaults={"status": "processing", "started_at": timezone.now()},
            )

            if not created:
                if validation.status == "processing" and self.request.retries == 0:
                    logger.warning(
                        "validate_document_async: already processing document=%s", document_id
                    )
                    return {
                        "success": False,
                        "error": "already_processing",
                        "validation_id": str(validation.id),
                    }
                # Reset for retry
                reset_validation(validation)
                validation.status = "processing"
                validation.started_at = timezone.now()
                validation.retry_count = (validation.retry_count or 0) + 1
                validation.save(update_fields=["status", "started_at", "retry_count"])

    except IntegrityError:
        logger.warning("validate_document_async: integrity error document=%s", document_id)
        return {"success": False, "error": "integrity_error", "document_id": str(document_id)}
    except Exception as exc:
        logger.error("validate_document_async: setup failed document=%s — %s", document_id, exc)
        return {"success": False, "error": str(exc), "document_id": str(document_id)}

    if self.request.retries == 0:
        try:
            _log_started(document, validation, not created, triggered_by, client_ip)
        except Exception:
            # The run is already marked processing; an audit problem must not strand it
            logger.exception("validate_document_async: start not logged document=%s", document_id)

    validation.run_file_name = run_file_name
    superseded = {"success": False, "error": "superseded", "document_id": str(document_id)}

    # ── Run validation pipeline ──────────────────────────────────────────────
    doc_type = document_type_label(document)
    active_validations.inc()
    try:
        validations_started_counter.labels(document_type=doc_type).inc()
    except Exception:
        pass
    t0 = time.monotonic()

    try:
        from .services.orchestrator import ValidationOrchestrator
        validation = ValidationOrchestrator().validate_document(document, validation)

    except StaleRun:
        logger.info("validate_document_async: file replaced during run document=%s", document_id)
        active_validations.dec()
        return superseded

    except SoftTimeLimitExceeded:
        elapsed = round(time.monotonic() - t0, 2)
        logger.error(
            "validate_document_async: soft time limit exceeded document=%s elapsed=%.2fs",
            document_id, elapsed,
        )
        try:
            _mark_failed(
                document_id, run_file_name, _TIMED_OUT_REASON,
                f"soft_time_limit_exceeded_after_{elapsed}s", status="processing",
            )
            _recalculate_risk(document)
        except StaleRun:
            pass
        except Exception:
            logger.exception("validate_document_async: could not mark timeout document=%s", document_id)
        try:
            active_validations.dec()
        except Exception:
            pass
        try:
            validation_counter.labels(status="failed", document_type=doc_type).inc()
            validation_duration.observe(elapsed)
        except Exception:
            pass
        return {"success": False, "error": "timeout", "document_id": str(document_id)}

    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 2)
        ai_outage = isinstance(exc, AIServiceError)
        logger.error(
            "validate_document_async: %s document=%s elapsed=%.2fs — %s",
            "AI service failure" if ai_outage else "unhandled error",
            document_id, elapsed, exc, exc_info=not ai_outage,
        )
        # Sync mode (no Redis) never runs a retry, so its first attempt is the last
        final = self.request.retries >= self.max_retries or (
            self.request.is_eager and not getattr(settings, "CELERY_BROKER_URL", None)
        )
        stale = False
        try:
            if final:
                _mark_failed(
                    document_id, run_file_name,
                    exc.reason if ai_outage else _SYSTEM_ERROR_REASON, str(exc),
                )
                _recalculate_risk(document)
            else:
                # Stays "processing" so it reads as in progress until the retry
                with current_run(document_id, run_file_name):
                    DocumentValidation.objects.filter(
                        document_id=document_id, status="processing",
                    ).update(error_message=str(exc)[:1000], updated_at=timezone.now())
        except StaleRun:
            stale = True
        except Exception:
            logger.exception("validate_document_async: could not record failure document=%s", document_id)
        try:
            active_validations.dec()
        except Exception:
            pass
        try:
            validation_counter.labels(status="failed", document_type=doc_type).inc()
            validation_duration.observe(elapsed)
        except Exception:
            pass
        if stale:
            return superseded
        if final and ai_outage:
            return {"success": False, "error": "ai_service_unavailable", "document_id": str(document_id)}
        raise self.retry(
            exc=exc, countdown=30 * (self.request.retries + 1),
            kwargs={"file_name": run_file_name},
        )

    # ── Record metrics ───────────────────────────────────────────────────────
    elapsed = round(time.monotonic() - t0, 2)
    try:
        active_validations.dec()
    except Exception:
        pass

    try:
        validation_duration.observe(elapsed)

        if validation.status == "failed":
            validation_counter.labels(status="failed", document_type=doc_type).inc()
            logger.error(
                "validate_document_async: failed document=%s step=%s elapsed=%.2fs",
                document_id, validation.current_step, elapsed,
            )
        elif validation.requires_manual_review:
            validation_counter.labels(status="manual_review", document_type=doc_type).inc()
            logger.info(
                "validate_document_async: flagged document=%s confidence=%.1f elapsed=%.2fs",
                document_id, float(validation.overall_confidence or 0), elapsed,
            )
        else:
            validation_counter.labels(status="valid", document_type=doc_type).inc()
            logger.info(
                "validate_document_async: completed document=%s confidence=%.1f elapsed=%.2fs",
                document_id, float(validation.overall_confidence or 0), elapsed,
            )

        if validation.overall_confidence is not None:
            confidence_histogram.observe(float(validation.overall_confidence))

    except Exception:
        pass
    # ── Return result ─────────────────────────────────────────────────────────
    return {
        "success": validation.status != "failed",
        "document_id": str(document_id),
        "validation_id": str(validation.id),
        "status": validation.status,
        "confidence": float(validation.overall_confidence or 0),
        "requires_review": validation.requires_manual_review,
        "elapsed_s": elapsed,
    }


@shared_task
def recover_stuck_validations():
    """Requeue or fail validations left in "processing" by a worker that died."""
    from .services.run_guard import StaleRun, current_run

    DocumentValidation = apps.get_model("ai_validation", "DocumentValidation")
    cutoff = timezone.now() - timedelta(seconds=STALE_PROCESSING_SECONDS)
    stale = {"status": "processing", "updated_at__lt": cutoff}
    requeued = failed = 0

    stuck = DocumentValidation.objects.filter(**stale).select_related("document__vendor")
    for validation in stuck:
        document = validation.document
        file_name = document.file.name or ""
        filters = stale
        try:
            if file_name and validation.retry_count < MAX_RETRY_ATTEMPTS:
                with current_run(document.id, file_name):
                    # Left "processing" the task would refuse it as already running
                    claimed = DocumentValidation.objects.filter(pk=validation.pk, **stale).update(
                        status="pending", updated_at=timezone.now(),
                    )
                if not claimed:
                    continue
                try:
                    validate_document_async.delay(str(document.id), file_name=file_name)
                    requeued += 1
                    continue
                except Exception:
                    logger.exception(
                        "recover_stuck_validations: could not queue document=%s", document.id
                    )
                    filters = {"status": "pending"}

            if _mark_failed(
                document.id, file_name, _STUCK_REASON, "stuck_in_processing", **filters
            ):
                _recalculate_risk(document)
                failed += 1
        except StaleRun:
            logger.info("recover_stuck_validations: file replaced document=%s", document.id)
        except Exception:
            logger.exception("recover_stuck_validations: failed for document=%s", document.id)

    return {"requeued": requeued, "failed": failed}
