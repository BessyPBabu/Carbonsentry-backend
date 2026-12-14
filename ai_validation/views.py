import logging
from datetime import date
from functools import partial

from django.conf import settings
from django.db import transaction
from django.db.models import Avg, Exists, F, OuterRef, Q
from django.http import Http404
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from accounts.permissions import IsAdmin, IsOfficer, IsViewerReadOnly
from .constants import MAX_VENDOR_REASON_LENGTH, REVIEWER_REASON_PREFIX
from .models import DocumentValidation, VendorRiskProfile, ManualReviewQueue, AIAuditLog, IndustryEmissionThreshold
from .serializers import (
    DocumentValidationSerializer,
    VendorRiskProfileSerializer,
    ManualReviewQueueSerializer,
    AIAuditLogSerializer,
    IndustryEmissionThresholdSerializer,
)
from .services.risk_calculator import expired_documents_q
from .tasks import validate_document_async
from audit_logs.context import SYSTEM
from audit_logs.services import _get_ip, log_action

logger = logging.getLogger(__name__)


def _queue_changes_requested_email(document_id, actor_id):
    """Best effort: the review decision stands even if the email cannot be queued."""
    from vendors.services.email_tasks import send_changes_requested_email_task

    try:
        send_changes_requested_email_task.delay(str(document_id), str(actor_id))
    except Exception as exc:
        # Only the class name: SMTP error text can carry the vendor's address
        logger.error(
            "resolve: changes-requested email failed doc=%s error=%s",
            document_id, type(exc).__name__,
        )


def _lock_open_review(review):
    """Re-read the review under lock; None once it is resolved or superseded."""
    from vendors.models import Document

    # Document first, the same order the upload and the validation worker use
    Document.objects.select_for_update().filter(
        pk=review.document_validation.document_id
    ).first()
    locked = ManualReviewQueue.objects.select_for_update().get(pk=review.pk)
    return None if locked.status == "resolved" else locked


def _already_resolved():
    return Response(
        {"error": "This review has already been resolved"}, status=status.HTTP_409_CONFLICT,
    )


class DocumentValidationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = DocumentValidationSerializer
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get_permissions(self):
        if self.action in ("trigger_validation", "audit_logs", "statistics", "recent"):
            return [IsAuthenticated(), IsOfficer()]
        return [IsAuthenticated(), IsViewerReadOnly()]

    def get_queryset(self):
        try:
            if not hasattr(self.request.user, "organization"):
                return DocumentValidation.objects.none()

            qs = DocumentValidation.objects.filter(
                document__vendor__organization=self.request.user.organization
            ).select_related(
                "document", "document__vendor",
                "document__document_type", "metadata",
            )

            vendor_id = self.request.query_params.get("vendor")
            if vendor_id:
                qs = qs.filter(document__vendor_id=vendor_id)

            status_filter = self.request.query_params.get("status")
            if status_filter:
                qs = qs.filter(status=status_filter)

            return qs.order_by("-created_at")

        except Exception:
            logger.exception("get_queryset: error for user %s", self.request.user.id)
            return DocumentValidation.objects.none()

    @action(detail=False, methods=["post"])
    def trigger_validation(self, request):
        document_id = request.data.get("document_id")
        if not document_id:
            return Response({"error": "document_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        from vendors.models import Document

        try:
            document = Document.objects.select_related("vendor").get(
                id=document_id,
                vendor__organization=request.user.organization,
            )
        except Document.DoesNotExist:
            return Response({"error": "Document not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logger.exception("trigger_validation: error fetching document %s", document_id)
            return Response({"error": "Failed to fetch document"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if not document.file:
            return Response({"error": "Document has no file uploaded"}, status=status.HTTP_400_BAD_REQUEST)

        if DocumentValidation.objects.filter(document=document, status="processing").exists():
            return Response({"error": "Validation already in progress"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            task = validate_document_async.delay(
                str(document_id),
                triggered_by=str(request.user.id),
                client_ip=_get_ip(request),
            )
        except Exception:
            logger.exception("trigger_validation: failed to queue task for document %s", document_id)
            return Response({"error": "Failed to start validation"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        logger.info("trigger_validation: queued task=%s for document=%s", task.id, document_id)
        return Response({"message": "Validation started", "task_id": task.id, "document_id": str(document_id)})

    @action(detail=True, methods=["get"])
    def audit_logs(self, request, pk=None):
        try:
            validation = self.get_object()
            logs = validation.audit_logs.order_by("-created_at")
            return Response(AIAuditLogSerializer(logs, many=True).data)
        except Http404:
            raise
        except Exception:
            logger.exception("audit_logs: error for validation %s", pk)
            return Response({"error": "Failed to fetch audit logs"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=["get"])
    def statistics(self, request):
        try:
            qs = self.get_queryset()
            return Response({
                "total_validations": qs.count(),
                "completed":         qs.filter(status="completed").count(),
                "processing":        qs.filter(status="processing").count(),
                "failed":            qs.filter(status="failed").count(),
                "requires_review":   qs.filter(requires_manual_review=True).count(),
                "avg_confidence":    qs.filter(
                    overall_confidence__isnull=False
                ).aggregate(avg=Avg("overall_confidence"))["avg"],
            })
        except Exception:
            logger.exception("statistics: error for user %s", request.user.id)
            return Response({"error": "Failed to fetch statistics"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=["get"])
    def recent(self, request):
        try:
            recent = self.get_queryset().order_by("-created_at")[:10]
            return Response(self.get_serializer(recent, many=True).data)
        except Exception:
            logger.exception("recent: error for user %s", request.user.id)
            return Response({"error": "Failed to fetch recent validations"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class RiskProfilePagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 200

    def paginate_queryset(self, queryset, request, view=None):
        average = queryset.aggregate(avg=Avg("risk_score"))["avg"]
        self.average_risk_score = None if average is None else round(float(average), 2)
        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        response.data["average_risk_score"] = self.average_risk_score
        return response


class VendorRiskProfileViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = VendorRiskProfileSerializer
    pagination_class = RiskProfilePagination
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get_permissions(self):
        if self.action in ("recalculate", "dashboard_stats", "high_risk"):
            return [IsAuthenticated(), IsOfficer()]
        return [IsAuthenticated(), IsViewerReadOnly()]

    def get_queryset(self):
        try:
            if not hasattr(self.request.user, "organization"):
                return VendorRiskProfile.objects.none()

            qs = VendorRiskProfile.objects.filter(
                organization=self.request.user.organization
            ).select_related("vendor", "vendor__industry")

            from vendors.models import Document
            qs = qs.annotate(has_expired_documents=Exists(
                Document.objects.filter(
                    expired_documents_q(timezone.localdate()), vendor_id=OuterRef("vendor_id"),
                )
            ))

            if risk_level := self.request.query_params.get("risk_level"):
                levels = [v.strip() for v in risk_level.split(",") if v.strip()]
                qs = qs.filter(risk_level__in=levels)

            if vendor_id := self.request.query_params.get("vendor"):
                qs = qs.filter(vendor_id=vendor_id)

            return qs.order_by(F("risk_score").desc(nulls_last=True), "vendor__name", "id")

        except Exception:
            logger.exception("get_queryset: error for user %s", self.request.user.id)
            return VendorRiskProfile.objects.none()

    @action(detail=False, methods=["get"])
    def dashboard_stats(self, request):
        try:
            if hasattr(request.user, "organization"):
                qs = VendorRiskProfile.objects.filter(organization=request.user.organization)
            else:
                qs = VendorRiskProfile.objects.none()
            return Response({
                "total_vendors": qs.count(),
                "low_risk":      qs.filter(risk_level="low").count(),
                "medium_risk":   qs.filter(risk_level="medium").count(),
                "high_risk":     qs.filter(risk_level="high").count(),
                "critical_risk": qs.filter(risk_level="critical").count(),
                "unknown_risk":  qs.filter(risk_level="unknown").count(),
            })
        except Exception:
            logger.exception("dashboard_stats: error for user %s", request.user.id)
            return Response({"error": "Failed to fetch stats"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=["get"])
    def high_risk(self, request):
        try:
            qs = self.get_queryset().filter(risk_level__in=["high", "critical"])
            return Response(self.get_serializer(qs, many=True).data)
        except Exception:
            logger.exception("high_risk: error for user %s", request.user.id)
            return Response({"error": "Failed to fetch high risk vendors"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=["post"])
    def recalculate(self, request, pk=None):
        try:
            profile = self.get_object()
            from ai_validation.services.risk_calculator import RiskCalculator
            updated = RiskCalculator().calculate(profile.vendor, actor=request.user)
            logger.info("recalculate: done for vendor %s new_level=%s", profile.vendor.id, updated.risk_level)
            return Response(self.get_serializer(updated).data)
        except Http404:
            raise
        except Exception:
            logger.exception("recalculate: error for profile %s", pk)
            return Response({"error": "Failed to recalculate risk"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ManualReviewQueueViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ManualReviewQueueSerializer
    permission_classes = [IsAuthenticated, IsOfficer]

    def get_permissions(self):
        return [IsAuthenticated(), IsOfficer()]

    def get_queryset(self):
        try:
            if not hasattr(self.request.user, "organization"):
                return ManualReviewQueue.objects.none()

            qs = ManualReviewQueue.objects.filter(
                document_validation__document__vendor__organization=self.request.user.organization
            ).select_related(
                "document_validation",
                "document_validation__document",
                "document_validation__document__vendor",
                "document_validation__document__document_type",
                "document_validation__metadata",
                "assigned_to",
            )

            if s := self.request.query_params.get("status"):
                statuses = [v.strip() for v in s.split(",") if v.strip()]
                qs = qs.filter(status__in=statuses)

            if p := self.request.query_params.get("priority"):
                qs = qs.filter(priority=p)

            if vendor_id := self.request.query_params.get("vendor"):
                qs = qs.filter(document_validation__document__vendor_id=vendor_id)

            ordering = self.request.query_params.get("ordering", "-created_at")
            # whitelist safe ordering fields to avoid arbitrary column injection
            SAFE_ORDERING = {
                "-created_at", "created_at",
                "-resolved_at", "resolved_at",
                "-priority", "priority",
            }
            if ordering not in SAFE_ORDERING:
                ordering = "-created_at"
            return qs.order_by(ordering)

        except Exception:
            logger.exception("get_queryset: error for user %s", self.request.user.id)
            return ManualReviewQueue.objects.none()

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        try:
            review = self.get_object()
            with transaction.atomic():
                review = _lock_open_review(review)
                if review is None:
                    return _already_resolved()
                review.assigned_to = request.user
                review.status = "in_progress"
                review.save(update_fields=["assigned_to", "status"])
            return Response(self.get_serializer(review).data)
        except Http404:
            raise
        except Exception:
            logger.exception("assign: error for review %s", pk)
            return Response({"error": "Failed to assign review"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        decision = request.data.get("decision")
        notes = request.data.get("notes", "")

        if not decision:
            return Response({"error": "decision is required"}, status=status.HTTP_400_BAD_REQUEST)

        if decision not in ("approved", "rejected", "needs_changes"):
            return Response(
                {"error": "decision must be: approved, rejected, or needs_changes"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        notes = notes.strip() if isinstance(notes, str) else ""
        if not notes and decision != "needs_changes":
            return Response(
                {"error": "A comment in notes is required to approve or reject"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        vendor_reason = request.data.get("vendor_reason")
        if vendor_reason is not None and not isinstance(vendor_reason, str):
            return Response(
                {"error": "vendor_reason must be a string"}, status=status.HTTP_400_BAD_REQUEST,
            )
        vendor_reason = (vendor_reason or "").strip()
        if len(vendor_reason) > MAX_VENDOR_REASON_LENGTH:
            return Response(
                {"error": f"vendor_reason must be {MAX_VENDOR_REASON_LENGTH} characters or fewer"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            review = self.get_object()
            with transaction.atomic():
                review = _lock_open_review(review)
                if review is None:
                    return _already_resolved()
                review.resolution_decision = decision
                review.reviewer_notes = notes
                review.assigned_to = request.user
                if decision == "needs_changes":
                    review.status = "in_progress"
                else:
                    review.status = "resolved"
                    review.resolved_at = timezone.now()
                review.save()

                doc = review.document_validation.document
                if decision == "approved":
                    was_expired = doc.status == "expired"
                    expired = doc.expiry_date and doc.expiry_date < date.today()
                    doc.status = "expired" if expired else "valid"
                    doc.save(update_fields=["status"])
                    if expired and not was_expired:
                        log_action(
                            action="document_expired",
                            entity_type="Document",
                            entity_id=str(doc.id),
                            organization=request.user.organization,
                            actor=SYSTEM,
                            details={
                                "vendor_id": str(doc.vendor_id),
                                "expiry_date": str(doc.expiry_date),
                            },
                        )
                elif decision == "rejected":
                    doc.status = "invalid"
                    doc.save(update_fields=["status"])
                elif vendor_reason and doc.status == "valid":
                    # The vendor can only re-upload a document that is not valid
                    doc.status = "flagged"
                    doc.save(update_fields=["status"])

                validation = review.document_validation
                reason = None
                if vendor_reason and decision != "approved":
                    # ';' separates reason codes
                    reason = REVIEWER_REASON_PREFIX + vendor_reason.replace(";", ",")
                elif decision != "needs_changes":
                    # Withdraw the text an earlier needs_changes showed the vendor
                    if validation.flagged_reason.startswith(REVIEWER_REASON_PREFIX):
                        reason = review.reason
                if reason is not None:
                    validation.flagged_reason = reason
                    validation.updated_at = timezone.now()
                    # update() skips post_save, which would log validation_completed again
                    DocumentValidation.objects.filter(pk=validation.pk).update(
                        flagged_reason=reason, updated_at=validation.updated_at,
                    )

                # Without a reason there is nothing the vendor can re-upload
                if decision == "needs_changes" and vendor_reason:
                    transaction.on_commit(
                        partial(_queue_changes_requested_email, doc.id, request.user.id)
                    )

            try:
                from ai_validation.services.risk_calculator import RiskCalculator
                RiskCalculator().calculate(doc.vendor)
            except Exception:
                logger.exception(
                    "resolve: risk recalculation failed for vendor=%s", doc.vendor_id
                )

            logger.info(
                "resolve: review=%s decision=%s doc=%s new_status=%s",
                pk, decision, doc.id, doc.status,
            )
            return Response(self.get_serializer(review).data)

        except Http404:
            raise
        except Exception:
            logger.exception("resolve: error for review %s", pk)
            return Response({"error": "Failed to resolve review"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class AIMonitoringView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        if not hasattr(request.user, "organization"):
            return Response({"error": "No organization found"}, status=status.HTTP_403_FORBIDDEN)

        grafana_url = None
        if request.user.is_staff or request.user.is_superuser:
            grafana_url = getattr(settings, "GRAFANA_URL", "").strip() or None

        return Response({
            "source": "database",
            "grafana_url": grafana_url,
            "metrics": self._from_db(request.user.organization),
        })

    def _from_db(self, organization):
        if organization is None:
            return {}
        try:
            qs = DocumentValidation.objects.filter(document__vendor__organization=organization)

            invalid_q = Q(is_relevant=False) | Q(document__status="invalid")
            completed = qs.filter(status="completed")
            settled = completed.exclude(invalid_q)
            review = settled.filter(requires_manual_review=True).exclude(document__status="valid")
            valid = settled.filter(
                Q(requires_manual_review=False) | Q(document__status="valid")
            ).exclude(document__status="expired")
            avg_conf = (
                qs.filter(overall_confidence__isnull=False)
                .aggregate(avg=Avg("overall_confidence"))["avg"]
            )
            if avg_conf is None:
                avg_conf = 0
            queue_size = ManualReviewQueue.objects.filter(
                status="pending",
                document_validation__document__vendor__organization=organization,
            ).count()

            return {
                "validations_valid":   valid.count(),
                "validations_invalid": completed.filter(invalid_q).count(),
                "validations_review":  review.count(),
                "validations_failed":  qs.filter(status="failed").count(),
                "p95_duration_s":      None,
                "gemini_success":      None,
                "gemini_failed":       None,
                "avg_confidence":      round(float(avg_conf), 1),
                "median_confidence":   round(float(avg_conf), 1),
                "active_validations":  qs.filter(status="processing").count(),
                "review_queue_size":   queue_size,
            }
        except Exception:
            logger.exception("AIMonitoringView._from_db: error")
            return {}


class IndustryEmissionThresholdListView(APIView):
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get(self, request):
        try:
            thresholds = (
                IndustryEmissionThreshold.objects
                .filter(
                    Q(industry__organization__isnull=True)
                    | Q(industry__organization=request.user.organization)
                )
                .select_related('industry')
                .order_by('industry__name')
            )
            return Response(IndustryEmissionThresholdSerializer(thresholds, many=True).data)
        except Exception:
            logger.exception("IndustryEmissionThresholdListView: failed to fetch thresholds")
            return Response(
                {"error": "Failed to fetch thresholds"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )