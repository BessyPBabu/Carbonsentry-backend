import logging
import uuid
from django.db import IntegrityError, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.core.paginator import Paginator
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from accounts.permissions import IsOfficer, IsViewerReadOnly
from ai_validation.services.risk_calculator import RiskCalculator
from communication.models import ChatToken
from vendors.models import Vendor, Document, Industry
from vendors.services.email_jobs import EmailQueueError, get_job, queue_vendor_emails
from vendors.services.vendor_creator import required_documents_for
from vendors.serializers.vendor_serializers import VendorListSerializer, VendorDetailSerializer
from vendors.serializers.document_serializers import DocumentListSerializer
from vendors.utils.validators import (
    validate_vendor_name,
    validate_vendor_email,
    validate_vendor_country,
)

logger = logging.getLogger("vendors.vendor_views")



def get_organization(request):
    if hasattr(request.user, "organization") and request.user.organization:
        return request.user.organization
    return None


def no_org_response():
    return Response(
        {"error": "User is not associated with any organization"},
        status=status.HTTP_403_FORBIDDEN,
    )


MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50
MAX_EMAIL_VENDORS = 5000
SEVERITY = ("unknown", "low", "medium", "high", "critical")
ORDERING_FIELDS = ("name", "country", "compliance_status", "risk_level", "last_updated")
_FIELD_VALIDATORS = {
    "name": validate_vendor_name,
    "country": validate_vendor_country,
    "contact_email": validate_vendor_email,
}
DUPLICATE_EMAIL = {"contact_email": ["A vendor with this email already exists"]}


def parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def parse_list_params(params):
    """Validated filters for the vendor list; returns (values, errors)."""
    values, errors = {}, {}

    choices = {
        "compliance_status": dict(Vendor.COMPLIANCE_STATUS_CHOICES),
        "risk_level": dict(Vendor.RISK_LEVEL_CHOICES),
        "document_status": dict(Document.STATUS_CHOICES),
    }
    for name, allowed in choices.items():
        value = params.get(name, "").strip()
        if value and value not in allowed:
            errors[name] = [f"Must be one of: {', '.join(allowed)}"]
        values[name] = value

    industry = params.get("industry", "").strip()
    values["industry"] = parse_uuid(industry) if industry else None
    if industry and values["industry"] is None:
        errors["industry"] = ["Must be a valid UUID"]

    ordering = params.get("ordering", "").strip() or "-last_updated"
    if ordering.removeprefix("-") not in ORDERING_FIELDS:
        errors["ordering"] = [f"Must be one of: {', '.join(ORDERING_FIELDS)}"]
    values["ordering"] = ordering

    for name, default, maximum in (
        ("page", 1, None), ("page_size", DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE),
    ):
        try:
            number = int(params.get(name, default))
        except (ValueError, TypeError):
            number = 0
        if number < 1 or (maximum and number > maximum):
            errors[name] = [
                f"Must be a whole number from 1 to {maximum}" if maximum
                else "Must be a positive whole number"
            ]
        values[name] = number

    return values, errors


def order_vendors(queryset, ordering):
    field = ordering.removeprefix("-")
    if field == "risk_level":
        queryset = queryset.annotate(severity=Case(
            *[When(risk_level=level, then=Value(rank)) for rank, level in enumerate(SEVERITY)],
            default=Value(0),
            output_field=IntegerField(),
        ))
        field = "severity"
    prefix = "-" if ordering.startswith("-") else ""
    return queryset.order_by(prefix + field, "id")


def clean_vendor_data(data, org, fields):
    """Validate the given vendor fields; returns (cleaned, errors)."""
    cleaned, errors = {}, {}

    for field in fields:
        if field == "industry":
            continue
        try:
            cleaned[field] = _FIELD_VALIDATORS[field](data.get(field, ""))
        except DRFValidationError as exc:
            errors[field] = list(exc.detail)

    if "industry" in fields:
        raw = data.get("industry")
        if not raw:
            errors["industry"] = ["Industry is required"]
        else:
            industry_id = parse_uuid(raw)
            industry = industry_id and Industry.objects.visible_to(org).filter(id=industry_id).first()
            if industry:
                cleaned["industry"] = industry
            else:
                errors["industry"] = ["Invalid industry selected"]

    return cleaned, errors


def add_required_documents(org, vendor):
    """Create the pending documents the vendor's industry requires and it lacks."""
    existing = set(
        Document.objects.filter(vendor=vendor).values_list("document_type_id", flat=True)
    )
    documents = [
        Document(vendor=vendor, document_type_id=type_id, status="pending")
        for type_id in required_documents_for(org, [vendor.industry_id])
        .values_list("document_type_id", flat=True)
        if type_id not in existing
    ]
    Document.objects.bulk_create(documents)
    return len(documents)


def remove_unneeded_documents(org, vendor):
    """Drop untouched placeholders the vendor's current industry does not require."""
    required = required_documents_for(org, [vendor.industry_id]).values("document_type_id")
    Document.objects.filter(
        Q(file="") | Q(file__isnull=True),
        vendor=vendor, status="pending", upload_attempts=0,
    ).exclude(document_type_id__in=required).delete()


def invalid_body_response():
    return Response({"error": "Invalid request body"}, status=status.HTTP_400_BAD_REQUEST)


class VendorListCreateView(APIView):

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated(), IsOfficer()]
        return [IsAuthenticated(), IsViewerReadOnly()]

    def get(self, request):
        org = get_organization(request)
        if not org:
            return no_org_response()

        params, errors = parse_list_params(request.query_params)
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        vendors = (
            Vendor.objects
            .filter(organization=org)
            .select_related("industry", "risk_profile")
        )

        search = request.query_params.get("search", "").strip()
        if search:
            vendors = vendors.filter(
                Q(name__icontains=search) | Q(contact_email__icontains=search)
            )

        if params["industry"]:
            vendors = vendors.filter(industry_id=params["industry"])
        if params["compliance_status"]:
            vendors = vendors.filter(compliance_status=params["compliance_status"])
        if params["risk_level"]:
            vendors = vendors.filter(risk_level=params["risk_level"])
        if params["document_status"]:
            vendors = vendors.filter(id__in=Document.objects.filter(
                vendor__organization=org, status=params["document_status"],
            ).values("vendor_id"))

        paginator = Paginator(order_vendors(vendors, params["ordering"]), params["page_size"])
        page_obj = paginator.get_page(params["page"])

        logger.info(
            "vendors.list | org=%s count=%s page=%s",
            org.id, paginator.count, page_obj.number,
        )

        return Response({
            "count": paginator.count,
            "total_pages": paginator.num_pages,
            "current_page": page_obj.number,
            "page_size": params["page_size"],
            "results": VendorListSerializer(page_obj.object_list, many=True).data,
        })

    def post(self, request):
        org = get_organization(request)
        if not org:
            return no_org_response()

        if not hasattr(request.data, "get"):
            return invalid_body_response()

        cleaned, errors = clean_vendor_data(
            request.data, org, ("name", "country", "contact_email", "industry"),
        )
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        if Vendor.objects.filter(organization=org, contact_email=cleaned["contact_email"]).exists():
            return Response(DUPLICATE_EMAIL, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                vendor = Vendor.objects.create(organization=org, **cleaned)
                document_count = add_required_documents(org, vendor)
        except IntegrityError:
            return Response(DUPLICATE_EMAIL, status=status.HTTP_400_BAD_REQUEST)

        logger.info(
            "vendors.created | vendor=%s org=%s docs=%s",
            vendor.id, org.id, document_count,
        )
        return Response(VendorDetailSerializer(vendor).data, status=status.HTTP_201_CREATED)


class VendorDetailView(APIView):

    def get_permissions(self):
        if self.request.method == "PATCH":
            return [IsAuthenticated(), IsOfficer()]
        return [IsAuthenticated(), IsViewerReadOnly()]

    def get(self, request, vendor_id):
        org = get_organization(request)
        if not org:
            return no_org_response()

        try:
            vendor = Vendor.objects.select_related("industry").get(
                id=vendor_id, organization=org
            )
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        logger.info("vendors.detail | vendor=%s user=%s", vendor_id, request.user.id)
        return Response(VendorDetailSerializer(vendor).data)

    def patch(self, request, vendor_id):
        org = get_organization(request)
        if not org:
            return no_org_response()

        vendor = Vendor.objects.select_related("industry").filter(
            id=vendor_id, organization=org
        ).first()
        if vendor is None:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        if not hasattr(request.data, "get"):
            return invalid_body_response()

        fields = [f for f in ("name", "country", "contact_email", "industry") if f in request.data]
        cleaned, errors = clean_vendor_data(request.data, org, fields)
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        email = cleaned.get("contact_email")
        if email and Vendor.objects.filter(
            organization=org, contact_email=email
        ).exclude(id=vendor.id).exists():
            return Response(DUPLICATE_EMAIL, status=status.HTTP_400_BAD_REQUEST)

        changed = [f for f, value in cleaned.items() if getattr(vendor, f) != value]
        if changed:
            changes = {}
            for field in changed:
                before, after = getattr(vendor, field), cleaned[field]
                if field == "industry":
                    changes[field] = {"before": before.name, "after": after.name}
                else:
                    changes[field] = {"before": before, "after": after}
                setattr(vendor, field, after)
            update_fields = [*changed, "last_updated"]
            # Read by the vendor_updated audit signal
            vendor._audit_actor = request.user
            vendor._audit_changed_fields = changed
            vendor._audit_changes = changes
            if "contact_email" in changed:
                # Links already sent to the old address must stop working
                vendor.upload_token = None
                vendor.upload_token_expires_at = None
                update_fields += ["upload_token", "upload_token_expires_at"]
            try:
                with transaction.atomic():
                    vendor.save(update_fields=update_fields)
                    if "contact_email" in changed:
                        ChatToken.objects.filter(
                            vendor=vendor, is_revoked=False,
                        ).update(is_revoked=True)
                    if "industry" in changed:
                        remove_unneeded_documents(org, vendor)
                        add_required_documents(org, vendor)
            except IntegrityError:
                return Response(DUPLICATE_EMAIL, status=status.HTTP_400_BAD_REQUEST)

            if "industry" in changed:
                # Reloaded so no cached industry, documents or audit markers carry over
                vendor = Vendor.objects.select_related("industry").get(pk=vendor.pk)
                try:
                    RiskCalculator().calculate(vendor)
                except Exception:
                    logger.exception("vendors.updated | risk recalculation failed vendor=%s", vendor.id)
                    vendor.refresh_from_db()

        logger.info("vendors.updated | vendor=%s fields=%s", vendor.id, changed)
        return Response(VendorDetailSerializer(vendor).data)


class VendorDocumentListView(APIView):
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get(self, request, vendor_id):
        org = get_organization(request)
        if not org:
            return no_org_response()

        if not Vendor.objects.filter(id=vendor_id, organization=org).exists():
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        documents = (
            Document.objects
            .filter(vendor_id=vendor_id, vendor__organization=org)
            .select_related("vendor", "document_type")
            .prefetch_related("validation")
        )

        logger.info(
            "vendors.documents | vendor=%s count=%s user=%s",
            vendor_id, documents.count(), request.user.id,
        )
        return Response(
            DocumentListSerializer(documents, many=True, context={"request": request}).data
        )


class VendorSendEmailsView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def post(self, request):
        if not hasattr(request.data, "get"):
            return invalid_body_response()
        # Form data keeps only the last value under .get()
        if hasattr(request.data, "getlist"):
            vendor_ids = request.data.getlist("vendor_ids")
        else:
            vendor_ids = request.data.get("vendor_ids", [])

        if not vendor_ids:
            return Response({"error": "No vendors selected"}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(vendor_ids, list):
            return Response(
                {"error": "vendor_ids must be a list"}, status=status.HTTP_400_BAD_REQUEST
            )

        if len(vendor_ids) > MAX_EMAIL_VENDORS:
            return Response(
                {"error": f"At most {MAX_EMAIL_VENDORS} vendors can be emailed at once"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        parsed = [parse_uuid(value) for value in vendor_ids]
        if None in parsed:
            return Response(
                {"error": "vendor_ids must contain valid UUIDs"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        org = get_organization(request)
        if not org:
            return no_org_response()

        ids = list(
            Vendor.objects.filter(id__in=parsed, organization=org).values_list("id", flat=True)
        )
        if not ids:
            return Response({"error": "No valid vendors found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            job_id = queue_vendor_emails(org, ids, actor=request.user)
        except EmailQueueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        logger.info(
            "vendors.emails_queued | count=%s user=%s org=%s job=%s",
            len(ids), request.user.id, org.id, job_id,
        )
        return Response({
            "message": f"Emails queued for {len(ids)} vendor(s)",
            "count": len(ids),
            "job_id": job_id,
            "status": "queued",
        })


class VendorEmailJobView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def get(self, request, job_id):
        org = get_organization(request)
        if not org:
            return no_org_response()

        job = get_job(org.id, job_id)
        if job is None:
            return Response({"error": "Email job not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(job)
