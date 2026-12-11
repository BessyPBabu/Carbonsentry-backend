import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from audit_logs.context import SYSTEM
from audit_logs.services import log_action
# Celery only autodiscovers <app>.tasks; this registers the email tasks on workers
from vendors.services import email_tasks  # noqa: F401

logger = logging.getLogger(__name__)

EXPIRABLE_STATUSES = ('valid', 'flagged')
EXPIRY_BATCH_SIZE = 500


@shared_task
def expire_overdue_documents(batch_size=EXPIRY_BATCH_SIZE):
    from ai_validation.services.risk_calculator import RiskCalculator
    from vendors.models import Document, Vendor

    batch_size = max(int(batch_size), 1)
    today = timezone.now().date()
    expired = 0
    affected_vendor_ids = set()
    organizations = {}

    while True:
        rows = list(
            Document.objects.filter(status__in=EXPIRABLE_STATUSES, expiry_date__lt=today)
            .order_by('expiry_date', 'id')
            .values(
                'id', 'vendor_id', 'vendor__organization_id',
                'document_type__name', 'expiry_date',
            )[:batch_size]
        )
        if not rows:
            break

        with transaction.atomic():
            updated = Document.objects.filter(
                id__in=[r['id'] for r in rows], status__in=EXPIRABLE_STATUSES,
            ).update(status='expired')

        expired += updated
        for row in rows:
            affected_vendor_ids.add(row['vendor_id'])
            log_action(
                action='document_expired',
                entity_type='document',
                entity_id=row['id'],
                details={
                    'vendor_id': str(row['vendor_id']),
                    'document_type': row['document_type__name'],
                    'expiry_date': str(row['expiry_date']),
                },
                organization=_organization(organizations, row['vendor__organization_id']),
                actor=SYSTEM,
            )

    # Documents that entered the 30 or 90 day warning window today change the score
    entering_window = set(
        Document.objects.filter(
            status__in=EXPIRABLE_STATUSES,
            expiry_date__in=[today + timedelta(days=29), today + timedelta(days=89)],
        ).values_list('vendor_id', flat=True)
    )

    recalculated = 0
    calculator = RiskCalculator()
    for vendor in Vendor.objects.filter(
        id__in=affected_vendor_ids | entering_window,
    ).select_related('industry'):
        try:
            calculator.calculate(vendor)
            recalculated += 1
        except Exception:
            logger.exception("expire_overdue_documents: risk recalculation failed for vendor %s", vendor.id)

    logger.info(
        "expire_overdue_documents: expired=%d vendors_recalculated=%d entering_window=%d",
        expired, recalculated, len(entering_window),
    )
    return {'expired': expired, 'vendors_recalculated': recalculated}


@shared_task
def send_document_expiry_reminders():
    from vendors.models import Document, DocumentExpiryReminder
    from vendors.services.email_tasks import send_vendor_email_task

    window_days = settings.DOCUMENT_EXPIRY_REMINDER_DAYS
    today = timezone.now().date()
    horizon = today + timedelta(days=window_days)

    documents = (
        Document.objects.filter(
            status__in=EXPIRABLE_STATUSES,
            expiry_date__gte=today,
            expiry_date__lte=horizon,
        )
        .select_related('vendor', 'document_type')
        .order_by('vendor_id', 'expiry_date')
    )

    by_vendor = {}
    for document in documents:
        by_vendor.setdefault(document.vendor_id, []).append(document)

    sent = skipped_no_email = 0
    organizations = {}
    for vendor_documents in by_vendor.values():
        vendor = vendor_documents[0].vendor

        already = set(
            DocumentExpiryReminder.objects.filter(
                document__in=vendor_documents, window_days=window_days,
            ).values_list('document_id', 'expiry_date')
        )
        due = [d for d in vendor_documents if (d.id, d.expiry_date) not in already]
        if not due:
            continue

        recipient = (vendor.contact_email or '').strip()
        if not recipient:
            skipped_no_email += 1
            logger.warning("send_document_expiry_reminders: vendor %s has no email, skipping", vendor.id)
            continue

        reminders = []
        try:
            with transaction.atomic():
                reminders = [
                    DocumentExpiryReminder.objects.create(
                        document=d, expiry_date=d.expiry_date,
                        window_days=window_days, recipient_email=recipient,
                    )
                    for d in due
                ]
                send_vendor_email_task.delay(
                    str(vendor.id), _subject(due), _body(vendor, due, window_days), recipient,
                )
        except Exception:
            logger.exception("send_document_expiry_reminders: failed for vendor %s", vendor.id)
            continue

        sent += 1
        log_action(
            action='expiry_reminder_sent',
            entity_type='vendor',
            entity_id=vendor.id,
            details={
                'vendor_id': str(vendor.id),
                'document_ids': [str(r.document_id) for r in reminders],
                'recipient': recipient,
                'window_days': window_days,
            },
            organization=_organization(organizations, vendor.organization_id),
            actor=SYSTEM,
        )

    logger.info(
        "send_document_expiry_reminders: vendors_emailed=%d skipped_no_email=%d",
        sent, skipped_no_email,
    )
    return {'vendors_emailed': sent, 'skipped_no_email': skipped_no_email}


def _organization(cache, organization_id):
    from accounts.models import Organization

    if organization_id not in cache:
        cache[organization_id] = Organization.objects.filter(id=organization_id).first()
    return cache[organization_id]


def _subject(documents):
    return f"Compliance documents expiring soon ({len(documents)})"


def _body(vendor, documents, window_days):
    lines = "\n".join(
        f"- {d.document_type.name}: expires {d.expiry_date.isoformat()}" for d in documents
    )
    return f"""Dear {vendor.name} Team,

The following carbon compliance documents expire within the next {window_days} days:

{lines}

Please upload renewed documents before they expire to keep your compliance status current.

For support: compliance@carbonsentry.com

Best regards,
CarbonSentry Compliance Team
""".strip()
