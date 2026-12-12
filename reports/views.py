import logging
import uuid

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from accounts.permissions import IsAdmin, IsOfficer, IsViewerReadOnly
from .models import Report
from .serializers import (
    ApproveReportSerializer,
    GenerateReportSerializer,
    ReportSerializer,
    ReturnReportSerializer,
)
from .services import PDFExporter, ReportGenerator
from audit_logs.services import log_action

logger = logging.getLogger(__name__)


class ReportViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    # No CreateModelMixin: reports are only created through "generate".
    serializer_class   = ReportSerializer
    permission_classes = [IsAuthenticated, IsViewerReadOnly]
    http_method_names  = ["get", "post", "patch", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("approve", "return_report"):
            return [IsAuthenticated(), IsAdmin()]
        if self.action in ("update", "partial_update", "destroy", "generate", "submit"):
            return [IsAuthenticated(), IsOfficer()]
        return [IsAuthenticated(), IsViewerReadOnly()]

    def get_queryset(self):
        user = self.request.user
        qs   = Report.objects.filter(
            organization=user.organization
        ).select_related("generated_by", "approved_by", "vendor")

        # Viewers only see approved reports
        if user.role == "viewer":
            qs = qs.filter(status="approved")

        report_type   = self.request.query_params.get("report_type")
        status_filter = self.request.query_params.get("status")
        vendor_id     = self.request.query_params.get("vendor")
        ordering      = self.request.query_params.get("ordering", "-generated_at")

        if report_type:
            qs = qs.filter(report_type=report_type)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if vendor_id:
            try:
                vendor_id = uuid.UUID(vendor_id)
            except ValueError:
                raise ValidationError({"vendor": "Must be a valid UUID."})
            qs = qs.filter(vendor__id=vendor_id)

        # Safe ordering — only allow known fields
        allowed_ordering = {
            "-generated_at", "generated_at",
            "-approved_at",  "approved_at",
            "title", "-title",
        }
        if ordering in allowed_ordering:
            qs = qs.order_by(ordering)

        return qs

    def _lock_report(self):
        """
        The report, row-locked until the surrounding transaction ends, so its
        status cannot change between the check and the write.
        """
        report = self.get_object()
        # Locked without the joins: FOR UPDATE rejects nullable outer joins
        return get_object_or_404(
            Report.objects.select_for_update(),
            pk=report.pk,
            organization=self.request.user.organization,
        )

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            current = self._lock_report().status
            if current in ("submitted", "approved"):
                return Response(
                    {"error": f"{current.title()} reports cannot be edited."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # Reads the row again under the lock, so no stale status is saved
            return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        with transaction.atomic():
            report = self._lock_report()
            if report.status in ("submitted", "approved"):
                return Response(
                    {"error": f"{report.get_status_display()} reports cannot be deleted."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            logger.info("report.deleted | report=%s user=%s", report.id, request.user.id)
            return super().destroy(request, *args, **kwargs)

    # ── Generate ──────────────────────────────────────────────────────────────

    @action(detail=False, methods=["post"], url_path="generate")
    def generate(self, request):
        serializer = GenerateReportSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data        = serializer.validated_data
        report_type = data["report_type"]
        vendor      = None

        if data.get("vendor_id"):
            from vendors.models import Vendor
            try:
                vendor = Vendor.objects.get(
                    id=data["vendor_id"],
                    organization=request.user.organization,
                )
            except Vendor.DoesNotExist:
                return Response(
                    {"error": "Vendor not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

        report = Report.objects.create(
            organization=request.user.organization,
            report_type=report_type,
            title=data["title"],
            vendor=vendor,
            date_from=data.get("date_from"),
            date_to=data.get("date_to"),
            generated_by=request.user,
            status="draft",
        )

        logger.info(
            "report.created | report=%s type=%s user=%s",
            report.id, report_type, request.user.id,
        )

        try:
            generator   = ReportGenerator()
            report_data = generator.generate(
                report_type=report_type,
                organization=request.user.organization,
                vendor=vendor,
                date_from=data.get("date_from"),
                date_to=data.get("date_to"),
            )
            report.data   = report_data
            report.status = "generated"
            report.save(update_fields=["data", "status"])

            logger.info("report.generated | report=%s type=%s", report.id, report_type)

            log_action(
                action='report_generated',
                entity_type='Report',
                entity_id=str(report.id),
                organization=request.user.organization,
                actor=request.user,
                request=request,
                details={
                    'report_type': report_type,
                    'title':       data["title"],
                    'vendor':      vendor.name if vendor else None,
                    **({'vendor_id': str(vendor.id)} if vendor else {}),
                },
            )

        except Exception as exc:
            report.status = "draft"
            report.save(update_fields=["status"])
            logger.exception("report.generation_failed | report=%s error=%s", report.id, str(exc))
            return Response(
                {"error": "Report generation failed. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(ReportSerializer(report).data, status=status.HTTP_201_CREATED)

    # ── Review workflow ───────────────────────────────────────────────────────

    def _log_report(self, action_name, report, **extra):
        log_action(
            action=action_name,
            entity_type='Report',
            entity_id=str(report.id),
            organization=self.request.user.organization,
            actor=self.request.user,
            request=self.request,
            details={
                'report_type': report.report_type,
                'title':       report.title,
                **extra,
                **({'vendor_id': str(report.vendor_id)} if report.vendor_id else {}),
            },
        )

    @action(detail=True, methods=["post"], url_path="submit")
    def submit(self, request, pk=None):
        with transaction.atomic():
            report = self._lock_report()
            if report.status not in ("generated", "returned"):
                return Response(
                    {"error": "Only draft or returned reports can be submitted."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            report.status         = "submitted"
            report.approval_notes = ""
            report.save(update_fields=["status", "approval_notes"])
            self._log_report('report_submitted', report)

        logger.info("report.submitted | report=%s user=%s", report.id, request.user.id)
        return Response(ReportSerializer(report).data)

    @action(detail=True, methods=["patch"], url_path="approve")
    def approve(self, request, pk=None):
        with transaction.atomic():
            report = self._lock_report()

            if report.status == "approved":
                return Response({"error": "Report is already approved."}, status=status.HTTP_400_BAD_REQUEST)

            if report.status != "submitted":
                return Response(
                    {"error": "Only submitted reports can be approved."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            serializer = ApproveReportSerializer(data=request.data)
            if not serializer.is_valid():
                return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

            report.status         = "approved"
            report.approved_by    = request.user
            report.approved_at    = timezone.now()
            report.approval_notes = serializer.validated_data.get("approval_notes", "")
            report.save(update_fields=["status", "approved_by", "approved_at", "approval_notes"])
            self._log_report('report_approved', report, notes=report.approval_notes)

        logger.info("report.approved | report=%s approver=%s", report.id, request.user.id)
        return Response(ReportSerializer(report).data)

    @action(detail=True, methods=["patch"], url_path="return", url_name="return")
    def return_report(self, request, pk=None):
        with transaction.atomic():
            report = self._lock_report()

            if report.status != "submitted":
                return Response(
                    {"error": "Only submitted reports can be returned."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            serializer = ReturnReportSerializer(data=request.data)
            if not serializer.is_valid():
                return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

            report.status         = "returned"
            report.approval_notes = serializer.validated_data["approval_notes"]
            report.save(update_fields=["status", "approval_notes"])
            self._log_report('report_returned', report, notes=report.approval_notes)

        logger.info("report.returned | report=%s user=%s", report.id, request.user.id)
        return Response(ReportSerializer(report).data)

    # ── PDF Download ──────────────────────────────────────────────────────────

    @action(detail=True, methods=["get"], url_path="download_pdf")
    def download_pdf(self, request, pk=None):
        report = self.get_object()

        if request.user.role == "viewer" and report.status != "approved":
            return Response(
                {"error": "Viewers can only download approved reports."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if report.status == "draft":
            return Response(
                {"error": "Cannot download a draft report — generate it first."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        logger.info("report.pdf_download | report=%s user=%s", report.id, request.user.id)

        try:
            exporter  = PDFExporter()
            pdf_bytes = exporter.export(report)
        except RuntimeError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except Exception as exc:
            logger.exception("report.pdf_failed | report=%s error=%s", report.id, str(exc))
            return Response({"error": "PDF generation failed."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        safe_title = "".join(
            c if c.isalnum() or c in (" ", "-", "_") else "_"
            for c in report.title
        )[:50]
        filename = f"report_{safe_title}.pdf"

        log_action(
            action="report_downloaded",
            entity_type="Report",
            entity_id=str(report.id),
            organization=request.user.organization,
            actor=request.user,
            request=request,
            details={
                "report_type": report.report_type,
                "title": report.title,
                **({"vendor_id": str(report.vendor_id)} if report.vendor_id else {}),
            },
        )

        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response