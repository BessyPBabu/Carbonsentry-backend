import csv
import logging
import uuid

from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.permissions import IsAdminOrOfficer
from ai_validation.models import DocumentValidation, ManualReviewQueue
from communication.models import ChatToken, Message
from vendors.models import Document, Vendor
from .models import AuditLog
from .serializers import AuditLogSerializer, visible_details

logger = logging.getLogger(__name__)


class AuditLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AuditLogSerializer
    permission_classes = [IsAuthenticated, IsAdminOrOfficer]

    def get_queryset(self):
        try:
            if not hasattr(self.request.user, "organization"):
                logger.warning(
                    "get_queryset: user %s has no organization", self.request.user.id
                )
                return AuditLog.objects.none()

            qs = AuditLog.objects.filter(
                organization=self.request.user.organization
            ).select_related("actor")

            action_filter = self.request.query_params.get("action")
            if action_filter:
                qs = qs.filter(action=action_filter)

            actor_id = self.request.query_params.get("actor")
            if actor_id:
                qs = qs.filter(actor_id=actor_id)

            entity_type = self.request.query_params.get("entity_type")
            if entity_type:
                qs = qs.filter(entity_type=entity_type)

            date_from = self.request.query_params.get("date_from")
            if date_from:
                qs = qs.filter(created_at__date__gte=date_from)

            date_to = self.request.query_params.get("date_to")
            if date_to:
                qs = qs.filter(created_at__date__lte=date_to)

            vendor_id = self.request.query_params.get("vendor")
            if vendor_id:
                qs = self._for_vendor(qs, vendor_id)

            return qs.order_by("-created_at")

        except ValidationError:
            raise
        except Exception:
            logger.exception(
                "get_queryset: error for user %s", self.request.user.id
            )
            return AuditLog.objects.none()

    def _for_vendor(self, qs, raw_id):
        """History of one vendor of the user's organization."""
        try:
            vendor_id = uuid.UUID(raw_id)
        except ValueError:
            raise ValidationError({"vendor": ["Must be a valid UUID"]})

        vendor = Vendor.objects.filter(
            id=vendor_id, organization=self.request.user.organization
        ).first()
        # A deleted or foreign vendor has no visible history.
        if vendor is None:
            return qs.none()

        related = [vendor.id]
        for records in (
            Document.objects.filter(vendor=vendor),
            DocumentValidation.objects.filter(document__vendor=vendor),
            ManualReviewQueue.objects.filter(document_validation__document__vendor=vendor),
            Message.objects.filter(vendor=vendor),
            ChatToken.objects.filter(vendor=vendor),
        ):
            related.extend(records.values_list("id", flat=True))

        return qs.filter(
            Q(entity_id__in=[str(i) for i in related])
            | Q(details__vendor_id=str(vendor.id))
        )

    @action(detail=False, methods=["get"])
    def export_csv(self, request):
        try:
            qs = self.get_queryset()

            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = (
                f'attachment; filename="audit_log_{timezone.now():%Y%m%d_%H%M%S}.csv"'
            )

            writer = csv.writer(response)
            writer.writerow([
                "Timestamp", "Actor", "Action", "Entity Type",
                "Entity ID", "Details", "IP Address",
            ])

            for log in qs:
                writer.writerow([
                    log.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                    log.actor.email if log.actor else "system",
                    log.get_action_display(),
                    log.entity_type,
                    log.entity_id,
                    str(visible_details(log, request)),
                    log.ip_address or "",
                ])

            logger.info(
                "export_csv: exported %d rows | org=%s",
                qs.count(), request.user.organization.id,
            )
            return response

        except ValidationError:
            raise
        except Exception:
            logger.exception(
                "export_csv: failed for user %s", request.user.id
            )
            return Response(
                {"error": "Export failed"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=["get"])
    def action_choices(self, request):
        return Response([
            {"value": value, "label": label}
            for value, label in AuditLog.ACTION_CHOICES
        ])