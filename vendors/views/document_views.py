import logging
import uuid

from django.core.paginator import Paginator, EmptyPage
from django.db.models import Count, Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsOfficer, IsViewerReadOnly
from audit_logs.services import log_action
from vendors.models import Document
from vendors.serializers.document_serializers import (
    DocumentDetailSerializer,
    DocumentListSerializer,
)
from vendors.serializers.public_upload_serializers import UPLOADABLE_STATUSES, is_uploadable
from vendors.services.email_jobs import EmailQueueError, get_job, queue_vendor_emails

logger = logging.getLogger("vendors.document_views")


class DocumentListView(APIView):
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get(self, request):
        try:
            if not hasattr(request.user, 'organization') or not request.user.organization:
                return Response(
                    {"error": "User is not associated with any organization"},
                    status=status.HTTP_403_FORBIDDEN,
                )

            org = request.user.organization
            documents = (
                Document.objects
                .filter(vendor__organization=org)
                .select_related(
                    'vendor', 'vendor__organization',
                    'document_type', 'vendor__industry',
                )
                .prefetch_related('validation', 'validation__metadata')
            )

            errors = {}
            status_filter = request.query_params.get('status', '').strip()
            if status_filter and status_filter not in dict(Document.STATUS_CHOICES):
                errors['status'] = ['Invalid status']

            vendor_filter = request.query_params.get('vendor', '').strip()
            if vendor_filter:
                try:
                    vendor_filter = uuid.UUID(vendor_filter)
                except ValueError:
                    errors['vendor'] = ['Must be a valid UUID']

            try:
                page_size = int(request.query_params.get('page_size', 50))
            except (ValueError, TypeError):
                page_size = 0
            if not 1 <= page_size <= 200:
                errors['page_size'] = ['Must be a whole number from 1 to 200']

            try:
                page_number = int(request.query_params.get('page', 1))
            except (ValueError, TypeError):
                page_number = 0
            if page_number < 1:
                errors['page'] = ['Must be a whole number of 1 or more']

            if errors:
                return Response(errors, status=status.HTTP_400_BAD_REQUEST)

            if vendor_filter:
                documents = documents.filter(vendor_id=vendor_filter)

            search = request.query_params.get('search', '').strip()
            if search:
                documents = documents.filter(
                    Q(vendor__name__icontains=search) |
                    Q(document_type__name__icontains=search)
                )

            status_counts = {key: 0 for key, _ in Document.STATUS_CHOICES}
            status_counts.update(
                documents.values_list('status').annotate(total=Count('id')).order_by()
            )

            if status_filter:
                documents = documents.filter(status=status_filter)

            documents = documents.order_by('-uploaded_at', '-id')

            paginator = Paginator(documents, page_size)
            try:
                page_obj = paginator.get_page(page_number)
            except EmptyPage:
                page_obj = paginator.get_page(paginator.num_pages)

            serializer = DocumentListSerializer(
                page_obj.object_list, many=True, context={'request': request}
            )

            logger.info("Documents list fetched successfully")
            return Response({
                'count':        paginator.count,
                'total_pages':  paginator.num_pages,
                'current_page': page_obj.number,
                'page_size':    page_size,
                'results':      serializer.data,
                'status_counts': status_counts,
            })

        except Exception:
            logger.exception("DocumentListView: failed for user=%s", request.user.id)
            return Response(
                {"error": "Failed to fetch documents. Please try again later."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class DocumentDetailView(APIView):
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get(self, request, document_id):
        try:
            if not hasattr(request.user, 'organization') or not request.user.organization:
                return Response(
                    {"error": "User is not associated with any organization"},
                    status=status.HTTP_403_FORBIDDEN,
                )

            document = Document.objects.select_related(
                'vendor', 'vendor__industry', 'document_type'
            ).get(
                id=document_id,
                vendor__organization=request.user.organization,
            )

            return Response(
                DocumentDetailSerializer(document, context={'request': request}).data
            )

        except Document.DoesNotExist:
            return Response({"error": "Document not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logger.exception("DocumentDetailView: failed document=%s", document_id)
            return Response(
                {"error": "Failed to fetch document details"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class DocumentResendLinkView(APIView):
    """
    POST /api/vendors/documents/<uuid>/resend-link/

    Allowed statuses: pending, invalid, expired, and flagged/uploaded when a
    reviewer asked for a re-upload (validation.reupload_requested)
    The email is queued like a campaign and names only this document. The
    document keeps its status and file until the vendor uploads a replacement.

    Frontend must show the resend button for all three statuses.
    """
    permission_classes = [IsAuthenticated, IsOfficer]

    def post(self, request, document_id):
        # ── Fetch document ────────────────────────────────────────────────
        try:
            doc = Document.objects.select_related(
                'vendor', 'vendor__industry', 'document_type'
            ).get(
                id=document_id,
                vendor__organization=request.user.organization,
            )
        except Document.DoesNotExist:
            return Response(
                {'error': 'Document not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # ── Status guard ──────────────────────────────────────────────────
        if not is_uploadable(doc):
            return Response(
                {
                    'error': (
                        f'Cannot resend upload link for a document '
                        f'with status "{doc.status}". '
                        f'Only {UPLOADABLE_STATUSES} documents, or ones a reviewer asked '
                        f'to be re-uploaded, can be resent.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        vendor = doc.vendor
        organization = request.user.organization

        try:
            job_id = queue_vendor_emails(
                organization, [vendor.id], actor=request.user, document_ids=[doc.id],
            )
        except EmailQueueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        job = get_job(organization.id, job_id) or {}
        email_sent = job.get('sent', 0) > 0 if job.get('status') == 'completed' else None

        log_action(
            action='document_reupload_requested',
            entity_type='Document',
            entity_id=str(doc.id),
            organization=organization,
            actor=request.user,
            request=request,
            details={
                'document_type':   doc.document_type.name,
                'vendor_id':       str(vendor.id),
                'vendor_name':     vendor.name,
                'sent_to':         vendor.contact_email,
                'previous_status': doc.status,
                'email_sent':      email_sent,
                'job_id':          job_id,
            },
        )

        logger.info(
            "DocumentResendLinkView: queued doc=%s vendor=%s job=%s", doc.id, vendor.id, job_id,
        )

        return Response({
            'message':     f'Upload link queued for {vendor.contact_email}',
            'vendor_id':   str(vendor.id),
            'document_id': str(doc.id),
            'job_id':      job_id,
            'status':      'queued',
            'email_sent':  email_sent,
        })
