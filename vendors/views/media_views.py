import logging

from django.http import FileResponse, Http404
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.permissions import IsViewerReadOnly
from vendors.models import Document
from vendors.services.file_types import MIME_EXTENSIONS, sniff_mime

logger = logging.getLogger("vendors.media_views")


class DocumentFileView(APIView):
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get(self, request, document_id):
        organization = getattr(request.user, "organization", None)
        document = (
            Document.objects.select_related("vendor", "document_type")
            .filter(id=document_id, vendor__organization=organization)
            .first()
        )
        if organization is None or document is None or not document.file:
            raise Http404("Document not found")

        try:
            handle = document.file.open("rb")
        except FileNotFoundError:
            logger.error("File missing on server: document=%s", document_id)
            raise Http404("File not found on server")

        mime = sniff_mime(handle)
        extension = MIME_EXTENSIONS[mime][0] if mime else ".bin"
        name = f"{document.document_type.name}_{document.vendor.name}"
        name = "".join(c for c in name if c.isalnum() or c in (" ", ".", "_", "-"))

        response = FileResponse(
            handle,
            content_type=mime or "application/octet-stream",
            as_attachment=True,
            filename=f"{name}{extension}",
        )
        response["X-Content-Type-Options"] = "nosniff"
        logger.info("File served: %s", document_id)
        return response


class DocumentDownloadView(DocumentFileView):
    pass
