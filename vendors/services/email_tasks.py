import logging
import time

from celery import shared_task
from django.conf import settings

from audit_logs.context import SYSTEM

logger = logging.getLogger(__name__)

# Mailtrap sandbox allows ~3 emails/second on free plan.
# We add a 0.5s gap between each send to stay well within limits.
_EMAIL_GAP_SECONDS = 0.5


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_vendor_email_task(self, vendor_id: str, subject: str, body: str, recipient: str):
    from vendors.services.email_service import EmailService
    try:
        EmailService.send(subject=subject, body=body, recipient=recipient)
        logger.info("send_vendor_email_task: sent vendor=%s", vendor_id)
        return
    except Exception as exc:
        error = type(exc).__name__

    logger.warning(
        "send_vendor_email_task: retry vendor=%s attempt=%d error=%s",
        vendor_id, self.request.retries, error,
    )
    # Outside the except block so Celery cannot log the SMTP text (it names the recipient)
    raise self.retry(exc=RuntimeError(error))


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_changes_requested_email_task(self, document_id: str, actor_id: str):
    """Tell the vendor why a reviewer asked for a document again."""
    from accounts.models import User
    from audit_logs.services import log_action
    from vendors.models import Document
    from vendors.serializers.public_upload_serializers import is_uploadable, reviewer_reason
    from vendors.services.email_service import EmailService
    from vendors.services.upload_token_services import UploadTokenService

    # Read now, not at queue time: the vendor may have re-uploaded since
    document = (
        Document.objects
        .select_related("vendor__organization", "document_type", "validation")
        .filter(pk=document_id)
        .first()
    )
    reason = reviewer_reason(document) if document else ""
    if not reason or not is_uploadable(document) or not document.vendor.contact_email:
        logger.info("send_changes_requested_email_task: skipped doc=%s", document_id)
        return

    vendor = document.vendor
    error = None
    try:
        # Keeps links the vendor already has working
        token = UploadTokenService.reuse_or_generate(vendor)
        EmailService.send(
            subject=f"Changes requested — {document.document_type.name}",
            body=_build_changes_requested_body(
                vendor, document.document_type.name, reason,
                f"{settings.FRONTEND_URL}/upload/{token}",
            ),
            recipient=vendor.contact_email,
        )
    except Exception as exc:
        error = type(exc).__name__

    if error:
        logger.warning(
            "send_changes_requested_email_task: retry doc=%s attempt=%d error=%s",
            document_id, self.request.retries, error,
        )
        # Outside the except block so the original text, which can name the
        # recipient, is not carried into Celery's logs
        raise self.retry(exc=RuntimeError(error))

    log_action(
        action="email_sent",
        entity_type="Vendor",
        entity_id=str(vendor.id),
        organization=vendor.organization,
        actor=User.objects.filter(id=actor_id, organization=vendor.organization).first() or SYSTEM,
        details={"vendor_id": str(vendor.id), "name": vendor.name, "document_id": str(document.id)},
    )
    logger.info("send_changes_requested_email_task: sent doc=%s", document_id)


def _build_changes_requested_body(vendor, document_type: str, reason: str, upload_link: str) -> str:
    return f"""Dear {vendor.name} Team,

Our compliance reviewer has asked for changes to a document you submitted.

DOCUMENT:
{document_type}

REASON:
{reason}

UPLOAD LINK (valid 72 hours):
{upload_link}

Best regards,
CarbonSentry Compliance Team
""".strip()


@shared_task(bind=True, max_retries=2)
def send_bulk_vendor_emails_task(self, campaign_data: dict):
    
    from vendors.models import Vendor, Document
    from vendors.serializers.public_upload_serializers import uploadable_q
    from vendors.services.upload_token_services import UploadTokenService
    from vendors.services.email_service import EmailService
    from vendors.models import EmailCampaign, EmailDispatch
    from accounts.models import Organization

    from accounts.models import User
    from audit_logs.services import log_action
    from vendors.services.email_jobs import new_state, save_job

    org_id    = campaign_data['organization_id']
    vendor_ids = campaign_data['vendor_ids']
    job_id = campaign_data.get('job_id')
    document_ids = campaign_data.get('document_ids')
    state = new_state(job_id, len(vendor_ids))

    def record(outcome=None):
        if outcome:
            state[outcome] += 1
        if job_id:
            save_job(org_id, state)

    try:
        organization = Organization.objects.get(id=org_id)
    except Organization.DoesNotExist:
        logger.error("send_bulk_vendor_emails_task: org %s not found", org_id)
        state.update(status='completed', failed=state['total'])
        record()
        return

    actor = None
    if campaign_data.get('actor_id'):
        actor = User.objects.filter(
            id=campaign_data['actor_id'], organization=organization,
        ).first()

    vendors = Vendor.objects.filter(
        id__in=vendor_ids,
        organization=organization,
    ).select_related('industry')

    # A redelivered or retried job must not email anyone a second time
    if job_id:
        already_sent = EmailDispatch.objects.filter(
            campaign__organization=organization, campaign__job_id=job_id, status='sent',
        ).values_list('vendor_id', flat=True)
        state['sent'] = len(set(already_sent))
        vendors = vendors.exclude(id__in=already_sent)

    def finish():
        # Whatever was neither sent nor failed (e.g. deleted vendors) was skipped
        state['skipped'] = state['total'] - state['sent'] - state['failed']
        state['status'] = 'completed'
        record()

    from collections import defaultdict
    grouped = defaultdict(list)
    for v in vendors:
        grouped[v.industry].append(v)

    def send_all():
        for industry, vendor_list in grouped.items():
            campaign = EmailCampaign.objects.create(
                organization=organization,
                industry=industry,
                subject=f"Carbon Compliance Documents Required — {industry.name}",
                body_template="",
                job_id=job_id,
            )

            for vendor in vendor_list:
                pending_docs = Document.objects.filter(uploadable_q(), vendor=vendor)
                if document_ids:
                    pending_docs = pending_docs.filter(id__in=document_ids)

                if not pending_docs.exists():
                    logger.info("send_bulk_vendor_emails_task: skipping vendor=%s no pending docs", vendor.id)
                    record('skipped')
                    continue

                # The address may have been changed since the job started
                email = Vendor.objects.filter(pk=vendor.pk).values_list(
                    'contact_email', flat=True,
                ).first()
                if email is None:
                    record('skipped')
                    continue
                vendor.contact_email = email

                try:
                    token = UploadTokenService.generate_for_vendor(vendor)
                    doc_list = "\n".join([f"- {d.document_type.name}" for d in pending_docs])
                    upload_link = f"{settings.FRONTEND_URL}/upload/{token}"
                    body = _build_email_body(vendor, doc_list, upload_link)

                    # Rate-limit gap — critical for Mailtrap sandbox
                    time.sleep(_EMAIL_GAP_SECONDS)

                    EmailService.send(
                        subject=campaign.subject,
                        body=body,
                        recipient=vendor.contact_email,
                    )

                    EmailDispatch.objects.create(
                        campaign=campaign,
                        vendor=vendor,
                        recipient_email=vendor.contact_email,
                        status='sent',
                    )
                    record('sent')
                    log_action(
                        action='email_sent',
                        entity_type='Vendor',
                        entity_id=str(vendor.id),
                        organization=organization,
                        actor=actor or SYSTEM,
                        details={
                            'vendor_id': str(vendor.id),
                            'name': vendor.name,
                            'campaign_id': str(campaign.id),
                        },
                    )
                    logger.info("send_bulk_vendor_emails_task: sent vendor=%s", vendor.id)

                except Exception as exc:
                    record('failed')
                    logger.error(
                        "send_bulk_vendor_emails_task: failed vendor=%s error=%s",
                        vendor.id, type(exc).__name__,
                    )
                    EmailDispatch.objects.create(
                        campaign=campaign,
                        vendor=vendor,
                        recipient_email=vendor.contact_email,
                        status='failed',
                        error_message=str(exc)[:500],
                    )

    try:
        send_all()
    except Exception:
        logger.exception("send_bulk_vendor_emails_task: aborted job=%s org=%s", job_id, org_id)
        # Report the partial counts; the rest counts as failed
        state['failed'] = state['total'] - state['sent'] - state['skipped']
        finish()
        if not self.request.is_eager:
            raise
        # Raised eagerly this would reach the request as "could not be queued",
        # and sending again would double-email the vendors already done.
        return

    logger.info(
        "send_bulk_vendor_emails_task: done org=%s sent=%d failed=%d",
        org_id, state['sent'], state['failed'],
    )

    # Retry a total failure on a real worker only: run eagerly, retry() would
    # raise into the web request.
    if (state['sent'] == 0 and state['failed'] > 0
            and not self.request.is_eager and self.request.retries < self.max_retries):
        raise self.retry(
            exc=RuntimeError(
                f"All {state['failed']} vendor emails failed for org {org_id}"
            ),
            countdown=60 * (self.request.retries + 1),
        )

    finish()


def _build_email_body(vendor, document_list: str, upload_link: str) -> str:
    return f"""Dear {vendor.name} Team,

Greetings from CarbonSentry Compliance Platform!

We require the following carbon compliance documents from your organization:

REQUIRED DOCUMENTS:
─────────────────────────────────────────────────────────
{document_list}
─────────────────────────────────────────────────────────

UPLOAD LINK (valid 72 hours):
{upload_link}

INSTRUCTIONS:
1. Click the upload link above
2. Select the document type
3. Upload your file (PDF, JPG, PNG — max 10MB)
4. Repeat for each required document

For support: compliance@carbonsentry.com

Best regards,
CarbonSentry Compliance Team
""".strip()