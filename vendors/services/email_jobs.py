"""State of queued vendor-email jobs, kept in the cache under an org-scoped key."""
import logging
import uuid

from django.core.cache import cache

logger = logging.getLogger("vendors.email_jobs")

JOB_TTL_SECONDS = 24 * 60 * 60


class EmailQueueError(Exception):
    pass


def _key(organization_id, job_id):
    return f"email_job:{organization_id}:{job_id}"


def get_job(organization_id, job_id):
    return cache.get(_key(organization_id, job_id))


def save_job(organization_id, state):
    """Called by the worker; a cache outage must not stop the sending."""
    try:
        cache.set(_key(organization_id, state["job_id"]), state, JOB_TTL_SECONDS)
    except Exception:
        logger.warning("email_jobs: could not save job=%s", state["job_id"], exc_info=True)


def new_state(job_id, total):
    return {
        "job_id": job_id, "status": "queued", "total": total,
        "sent": 0, "failed": 0, "skipped": 0,
    }


def queue_vendor_emails(organization, vendor_ids, actor=None, document_ids=None):
    from vendors.services.email_tasks import send_bulk_vendor_emails_task

    job_id = str(uuid.uuid4())
    try:
        cache.set(
            _key(organization.id, job_id),
            new_state(job_id, len(vendor_ids)),
            JOB_TTL_SECONDS,
        )
        send_bulk_vendor_emails_task.delay({
            "organization_id": str(organization.id),
            "vendor_ids": [str(v) for v in vendor_ids],
            "job_id": job_id,
            "actor_id": str(actor.id) if actor else None,
            "document_ids": [str(d) for d in document_ids] if document_ids else None,
        })
    except Exception as exc:
        logger.exception("email_jobs: could not queue org=%s", organization.id)
        raise EmailQueueError("Emails could not be queued. Please try again later.") from exc
    return job_id
