import os

from django.conf import settings
from django.db.models import Max, Q
from django.utils import timezone
from rest_framework import serializers

from ai_validation.constants import REVIEWER_REASON_PREFIX
from vendors.services.file_types import ALLOWED_EXTENSIONS, MIME_EXTENSIONS, sniff_mime

UPLOADABLE_STATUSES = ("pending", "invalid", "expired")
# Uploadable only when a reviewer has given the vendor a reason
REUPLOAD_STATUSES = ("flagged", "uploaded")


def reviewer_reason(document):
    """The reviewer's vendor-facing text, or "" when there is none."""
    validation = getattr(document, "validation", None)
    reason = validation.flagged_reason if validation else ""
    if not reason.startswith(REVIEWER_REASON_PREFIX):
        return ""
    return reason.removeprefix(REVIEWER_REASON_PREFIX)


def reupload_requested(document):
    return document.status in REUPLOAD_STATUSES and bool(reviewer_reason(document))


def is_uploadable(document):
    return document.status in UPLOADABLE_STATUSES or reupload_requested(document)


def uploadable_q():
    """is_uploadable() as a Document filter."""
    return Q(status__in=UPLOADABLE_STATUSES) | Q(
        status__in=REUPLOAD_STATUSES,
        validation__flagged_reason__startswith=REVIEWER_REASON_PREFIX,
    )


class VendorPublicUploadSerializer(serializers.Serializer):
    file = serializers.FileField(allow_empty_file=True)
    document_id = serializers.UUIDField(required=True)
    expiry_date = serializers.DateField(required=False, allow_null=True)

    def validate_file(self, file):
        ext = os.path.splitext(file.name or "")[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise serializers.ValidationError(
                "Unsupported file type. Upload a PDF, JPG, PNG, WEBP or TIFF file."
            )
        if not file.size:
            raise serializers.ValidationError("The file is empty.")
        limit = settings.MAX_DOCUMENT_UPLOAD_MB
        if file.size > limit * 1024 * 1024:
            raise serializers.ValidationError(f"The file must be {limit}MB or smaller.")
        mime = sniff_mime(file)
        if mime is None or ext not in MIME_EXTENSIONS[mime]:
            raise serializers.ValidationError("The file content does not match its extension.")
        return file

    def validate(self, attrs):
        document = self.context["document"]

        if not is_uploadable(document):
            raise serializers.ValidationError("Upload not allowed for this document.")

        expiry_date = attrs.get('expiry_date')
        if expiry_date and expiry_date < timezone.now().date():
            raise serializers.ValidationError("Expiry date must be in the future.")

        return attrs

    def save(self, document):
        """Store the upload on a row the caller has locked, and record its version."""
        upload = self.validated_data["file"]
        document.file = upload
        document.file_name = os.path.basename(upload.name)[:255]
        document.file_size = upload.size
        document.status = "uploaded"
        document.uploaded_at = timezone.now()
        document.expiry_date = self.validated_data.get("expiry_date")
        document.upload_attempts = (document.upload_attempts or 0) + 1
        document.save()

        latest = document.versions.aggregate(n=Max("version_number"))["n"] or 0
        document.versions.create(
            file=document.file.name,
            file_name=document.file_name,
            file_size=document.file_size,
            uploaded_at=document.uploaded_at,
            expiry_date=document.expiry_date,
            version_number=latest + 1,
        )
        return document
