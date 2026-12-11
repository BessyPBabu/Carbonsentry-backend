import logging
import uuid
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.exceptions import ValidationError
from django.http import Http404
from vendors.models import Document, Vendor
from vendors.serializers.public_upload_serializers import (
    REUPLOAD_STATUSES,
    VendorPublicUploadSerializer,
    is_uploadable,
    reviewer_reason,
    uploadable_q,
)
from ai_validation.models import DocumentValidation
from ai_validation.services.reset import reset_validation
from ai_validation.services.risk_calculator import RiskCalculator
from audit_logs.context import SYSTEM
from audit_logs.services import log_action
from ai_validation.tasks import validate_document_async

logger = logging.getLogger("vendors.public_upload")

# Checked in order against the validation's reason codes; the codes are never shown
_REJECTION_MESSAGES = (
    (("not a carbon compliance", "irrelevant_document", "document_type_mismatch"),
     "The file does not appear to be the requested compliance document."),
    (("document_expired",), "The document has expired. Please upload a current one."),
    (("failed_at:input_gate", "failed_at:preprocessing", "timed_out"),
     "The file could not be read. Please upload a clear, complete copy."),
    (("missing_co2_value",), "The emissions figure could not be found in the document."),
    (("authenticity_red_flags",),
     "The document could not be verified. Please upload the original issued copy."),
    (("low_confidence",),
     "The document could not be confirmed. Please upload a clearer, complete copy."),
)
_DEFAULT_REJECTION = "The document was not accepted. Please upload a corrected version."


def _rejection_reason(document):
    if document.status == "pending":
        return None
    if reason := reviewer_reason(document):
        return reason
    if document.status != "invalid":
        return None
    validation = getattr(document, "validation", None)
    codes = (validation.flagged_reason if validation else "").lower()
    for needles, message in _REJECTION_MESSAGES:
        if any(needle in codes for needle in needles):
            return message
    return _DEFAULT_REJECTION


class VendorPublicUploadView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        try:
            vendor = get_object_or_404(
                Vendor,
                upload_token=token,
            )

            if not vendor.upload_token_expires_at or vendor.upload_token_expires_at < timezone.now():
                logger.warning(
                    "Upload link access rejected - token expired",
                    extra={
                        "token": token[:8] + "...",
                        "vendor_id": str(vendor.id)
                    }
                )
                return Response(
                    {"detail": "This upload link has expired. Please contact support for a new link."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            pending_docs = Document.objects.filter(
                uploadable_q(),
                vendor=vendor,
            ).select_related('document_type', 'validation')

            logger.info(
                "Upload form accessed",
                extra={
                    "vendor_id": str(vendor.id),
                    "pending_count": pending_docs.count()
                }
            )

            return Response({
                "vendor_name": vendor.name,
                "organization_name": vendor.organization.name,
                "max_upload_mb": settings.MAX_DOCUMENT_UPLOAD_MB,
                "pending_documents": [
                    {
                        "id": str(doc.id),
                        "document_type": doc.document_type.name,
                        "document_type_id": str(doc.document_type.id),
                        "status": "needs_changes" if doc.status in REUPLOAD_STATUSES else doc.status,
                        "rejection_reason": _rejection_reason(doc),
                        "expiry_date": doc.expiry_date.isoformat() if doc.expiry_date else None,
                    }
                    for doc in pending_docs
                ]
            }, status=status.HTTP_200_OK)
        
        except Http404:
            logger.warning(
                "Upload link access rejected - invalid token",
                extra={"token": token[:8] + "..."}
            )
            return Response(
                {"detail": "Invalid upload link. Please check your email for the correct link."},
                status=status.HTTP_404_NOT_FOUND,
            )
        
        except Exception as e:
            logger.exception(
                "Failed to load upload form",
                extra={"token": token[:8] + "..."}
            )
            return Response(
                {"detail": "Failed to load upload form. Please try again later."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def post(self, request, token):
        try:
            vendor = get_object_or_404(
                Vendor,
                upload_token=token,
            )
            if not vendor.upload_token_expires_at or vendor.upload_token_expires_at < timezone.now():
                logger.warning(
                    "Upload rejected - token expired",
                    extra={
                        "token": token[:8] + "...",
                        "vendor_id": str(vendor.id)
                    }
                )
                return Response(
                    {"detail": "This upload link has expired. Please contact support for a new link."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            document_id = request.data.get('document_id')
            if not document_id:
                logger.warning(
                    "Upload rejected - missing document_id",
                    extra={"vendor_id": str(vendor.id)}
                )
                return Response(
                    {"detail": "Document ID is required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                document_id = uuid.UUID(str(document_id))
            except ValueError:
                return Response(
                    {"document_id": ["Must be a valid UUID."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            not_found = Response(
                {"detail": "Document not found or already uploaded"},
                status=status.HTTP_404_NOT_FOUND,
            )
            document = Document.objects.filter(
                uploadable_q(), id=document_id, vendor=vendor,
            ).first()
            if document is None:
                logger.warning(
                    "Upload rejected - document not found or already uploaded",
                    extra={"vendor_id": str(vendor.id), "document_id": str(document_id)},
                )
                return not_found

            serializer = VendorPublicUploadSerializer(
                data=request.data,
                context={"document": document, "vendor": vendor},
            )
            serializer.is_valid(raise_exception=True)

            with transaction.atomic():
                # Re-checked under lock: a concurrent request may have taken this document
                document = (
                    Document.objects.select_for_update(of=("self",))
                    .select_related("document_type")
                    .filter(id=document_id, vendor=vendor)
                    .first()
                )
                # Checked after the lock: filtering on the joined reason could read it stale
                if document is None or not is_uploadable(document):
                    return not_found
                serializer.save(document)
                validation = DocumentValidation.objects.filter(document=document).first()
                if validation:
                    reset_validation(validation)
                version = document.versions.count()

            # The replaced document may have left the vendor expired or non-compliant
            try:
                RiskCalculator().calculate(vendor)
            except Exception:
                logger.exception(
                    "Risk recalculation failed after upload", extra={"vendor_id": str(vendor.id)}
                )

            log_action(
                action="document_uploaded",
                entity_type="Document",
                entity_id=str(document.id),
                organization=vendor.organization,
                # Uploaded through the vendor's link, never by a signed-in user
                actor=SYSTEM,
                request=request,
                details={
                    "vendor_id": str(vendor.id),
                    "uploaded_by": "vendor",
                    "file_name": document.file_name,
                    "version": version,
                },
            )

            try:
                validate_document_async.delay(str(document.id))
            except Exception:
                # The file is stored; an officer can trigger validation again
                logger.exception(
                    "Validation could not be queued", extra={"document_id": str(document.id)}
                )

            logger.info(
                "Document uploaded",
                extra={
                    "document_id": str(document.id),
                    "vendor_id": str(vendor.id),
                    "document_type": document.document_type.name
                }
            )
            remaining_pending = Document.objects.filter(
                uploadable_q(),
                vendor=vendor,
            ).exists()

            if not remaining_pending:
                # Only this link: a resend may have issued a newer one meanwhile
                Vendor.objects.filter(pk=vendor.pk, upload_token=token).update(
                    upload_token=None, upload_token_expires_at=None,
                )

                logger.info(
                    "All documents uploaded - token invalidated",
                    extra={"vendor_id": str(vendor.id)}
                )

            return Response(
                {
                    "detail": "Document uploaded successfully",
                    "all_complete": not remaining_pending
                },
                status=status.HTTP_200_OK,
            )

        except Http404:
            logger.warning(
                "Upload rejected - invalid token",
                extra={"token": token[:8] + "..."}
            )
            return Response(
                {"detail": "Invalid upload link. Please check your email for the correct link."},
                status=status.HTTP_404_NOT_FOUND,
            )

        except ValidationError:
            raise  # a 400 with the field errors, not a 500

        except Exception as e:
            logger.exception(
                "Public upload failed",
                extra={
                    "token": token[:8] + "...",
                    "error": str(e)
                }
            )
            return Response(
                {"detail": "Upload failed. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )