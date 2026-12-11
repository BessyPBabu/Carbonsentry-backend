import logging

from django.http import HttpResponse
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from accounts.permissions import IsOfficer
from vendors.serializers.bulk_upload_serializers import VendorBulkUploadSerializer
from vendors.services.csv_parser import parse_csv, CsvParsingError
from vendors.models import VendorBulkUpload
from vendors.services.bulk_import import import_vendors
from vendors.services.email_jobs import EmailQueueError, queue_vendor_emails
from audit_logs.services import log_action

logger = logging.getLogger("vendors.bulk_upload_view")


class VendorBulkUploadView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def post(self, request):
        serializer = VendorBulkUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        csv_file    = serializer.validated_data["csv_file"]
        send_emails = serializer.validated_data.get("send_emails", False)
        user        = request.user
        org         = user.organization

        try:
            rows = list(parse_csv(csv_file))
        except CsvParsingError as exc:
            logger.warning("bulk_upload.csv_parse_failed | error=%s", exc)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        bulk_upload = VendorBulkUpload.objects.create(
            organization=org,
            uploaded_by=user,
            total_rows=0,
            success_count=0,
            failure_count=0,
        )

        logger.info(
            "bulk_upload.started | id=%s user=%s org=%s send_emails=%s",
            bulk_upload.id, user.id, org.id, send_emails,
        )

        vendors, error_summary = import_vendors(org, user, rows)

        total_rows    = len(rows)
        success_count = len(vendors)
        failure_count = len(error_summary)
        created_ids   = [str(vendor.id) for vendor in vendors]

        bulk_upload.total_rows    = total_rows
        bulk_upload.success_count = success_count
        bulk_upload.failure_count = failure_count
        bulk_upload.error_summary = error_summary
        bulk_upload.save()

        email_job_id = None
        if send_emails and created_ids:
            try:
                email_job_id = queue_vendor_emails(org, created_ids, actor=user)
            except EmailQueueError:
                # The vendors exist; report that no emails were queued.
                logger.warning("bulk_upload.emails_not_queued | id=%s", bulk_upload.id)
        emails_queued = email_job_id is not None

        log_action(
            action='bulk_upload_completed',
            entity_type='VendorBulkUpload',
            entity_id=str(bulk_upload.id),
            organization=org,
            actor=user,
            details={
                'total': total_rows,
                'success': success_count,
                'failed': failure_count,
                'emails_queued': emails_queued,
            },
        )

        logger.info(
            "bulk_upload.completed | id=%s total=%s success=%s failure=%s",
            bulk_upload.id, total_rows, success_count, failure_count,
        )

        return Response({
            "bulk_upload_id":  str(bulk_upload.id),
            "total_rows":      total_rows,
            "success_count":   success_count,
            "failure_count":   failure_count,
            "error_summary":   error_summary,
            "vendor_ids":      created_ids,
            "emails_queued":   emails_queued,
            "email_job_id":    email_job_id,
        })