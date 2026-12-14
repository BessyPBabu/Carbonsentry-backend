"""Bulk vendor creation from parsed CSV rows, in a fixed number of queries."""
import logging
from collections import defaultdict

from django.db import IntegrityError, transaction
from django.db.models import F
from rest_framework.exceptions import ValidationError as DRFValidationError

from audit_logs.context import current_request
from audit_logs.models import AuditLog
from audit_logs.services import _get_ip, actor_identity
from vendors.models import Document, Industry, Vendor
from vendors.services.vendor_creator import required_documents_for
from vendors.utils.validators import (
    validate_vendor_country,
    validate_vendor_email,
    validate_vendor_name,
)

logger = logging.getLogger("vendors.bulk_import")

BATCH_SIZE = 500
_FIELD_VALIDATORS = (
    ("name", validate_vendor_name),
    ("contact_email", validate_vendor_email),
    ("country", validate_vendor_country),
)


def import_vendors(organization, user, rows):
    """Returns (created_vendors, error_summary) for [(row_number, row), ...]."""
    try:
        return _import(organization, user, rows)
    except IntegrityError:
        # Someone else created the same email or industry meanwhile; validate again.
        logger.warning("bulk_import: conflict, retrying org=%s", organization.id)
        return _import(organization, user, rows)


def _validate_rows(organization, rows):
    existing = {
        email.lower()
        for email in Vendor.objects.filter(organization=organization)
        .values_list("contact_email", flat=True)
    }
    first_seen = {}
    valid, errors = [], []

    for row_number, row in rows:
        cleaned, problems = {}, []
        for field, validator in _FIELD_VALIDATORS:
            try:
                cleaned[field] = validator(row.get(field, ""))
            except DRFValidationError as exc:
                problems.extend(str(detail) for detail in exc.detail)

        industry = (row.get("industry") or "").strip()
        if not industry:
            problems.append("Industry name is required")
        elif len(industry) > 255:
            problems.append("Industry name must be 255 characters or less")

        email = cleaned.get("contact_email")
        if email:
            if email in first_seen:
                problems.append(f"Duplicate email in file (first used in row {first_seen[email]})")
            else:
                first_seen[email] = row_number
            if email in existing:
                problems.append("A vendor with this email already exists")

        if problems:
            errors.append({"row": row_number, "error": "; ".join(problems), "data": row})
        else:
            valid.append((cleaned, industry))

    return valid, errors


def _import(organization, user, rows):
    valid, errors = _validate_rows(organization, rows)
    if not valid:
        return [], errors

    with transaction.atomic():
        industries = {}
        # Global rows first so that the organization's own row wins a name clash.
        for item in Industry.objects.visible_to(organization).order_by(
            F("organization").asc(nulls_first=True)
        ):
            industries[item.name.lower()] = item

        missing = {}
        for _, name in valid:
            if name.lower() not in industries:
                missing.setdefault(name.lower(), Industry(name=name, organization=organization))
        Industry.objects.bulk_create(missing.values(), batch_size=BATCH_SIZE)
        industries.update(missing)

        vendors = [
            Vendor(organization=organization, industry=industries[name.lower()], **cleaned)
            for cleaned, name in valid
        ]
        Vendor.objects.bulk_create(vendors, batch_size=BATCH_SIZE)

        required = defaultdict(list)
        for industry_id, document_type_id in required_documents_for(
            organization, {vendor.industry_id for vendor in vendors}
        ).values_list("industry_id", "document_type_id"):
            required[industry_id].append(document_type_id)

        Document.objects.bulk_create(
            [
                Document(vendor=vendor, document_type_id=type_id, status="pending")
                for vendor in vendors
                for type_id in required[vendor.industry_id]
            ],
            batch_size=BATCH_SIZE,
        )

        # bulk_create skips the post_save signals, so the audit trail is written here.
        request = current_request()
        ip = _get_ip(request) if request else None
        AuditLog.objects.bulk_create(
            [
                AuditLog(
                    organization=organization,
                    actor=user,
                    action="vendor_created",
                    entity_type="Vendor",
                    entity_id=str(vendor.id),
                    details={
                        "vendor_id": str(vendor.id),
                        "name": vendor.name,
                        "source": "bulk_upload",
                        **actor_identity(user),
                    },
                    ip_address=ip,
                )
                for vendor in vendors
            ],
            batch_size=BATCH_SIZE,
        )

    return vendors, errors
