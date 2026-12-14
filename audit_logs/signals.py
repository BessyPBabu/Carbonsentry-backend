import logging
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver

from .context import AI
from .services import log_action

logger = logging.getLogger(__name__)


def _safe_connect():
    try:
        from vendors.models import Vendor, Document
        from ai_validation.models import DocumentValidation, ManualReviewQueue
        from ai_validation.services.errors import error_category

        @receiver(post_save, sender=Vendor, weak=False)
        def on_vendor_save(sender, instance, created, **kwargs):
            # risk_calculator saves only risk_level + compliance_status, and upload
            # links only the token fields — don't log those
            update_fields = set(kwargs.get('update_fields') or [])
            system_only = {
                'risk_level', 'compliance_status', 'last_updated',
                'upload_token', 'upload_token_expires_at',
            }
            if not created and update_fields and update_fields.issubset(system_only):
                return
            details = {
                'vendor_id': str(instance.id),
                'name': instance.name,
                'industry': str(instance.industry),
            }
            changes = getattr(instance, '_audit_changes', None)
            if changes and not created:
                details['changes'] = changes
            changed = getattr(instance, '_audit_changed_fields', None)
            if changed:
                details['changed_fields'] = changed
            try:
                log_action(
                    action='vendor_created' if created else 'vendor_updated',
                    entity_type='Vendor',
                    entity_id=str(instance.id),
                    organization=instance.organization,
                    actor=getattr(instance, '_audit_actor', None),
                    details=details,
                )
            except Exception:
                logger.exception("on_vendor_save: error for vendor=%s", instance.id)

        @receiver(post_delete, sender=Vendor, weak=False)
        def on_vendor_delete(sender, instance, **kwargs):
            try:
                log_action(
                    action='vendor_deleted',
                    entity_type='Vendor',
                    entity_id=str(instance.id),
                    organization=instance.organization,
                    details={'vendor_id': str(instance.id), 'name': instance.name},
                )
            except Exception:
                logger.exception("on_vendor_delete: error for vendor=%s", instance.id)

        @receiver(post_save, sender=Document, weak=False)
        def on_document_save(sender, instance, created, **kwargs):
            # A row created without a file is a placeholder, not an upload
            if not created or not instance.file:
                return
            try:
                log_action(
                    action='document_uploaded',
                    entity_type='Document',
                    entity_id=str(instance.id),
                    organization=instance.vendor.organization,
                    details={
                        'vendor': instance.vendor.name,
                        'vendor_id': str(instance.vendor_id),
                        'document_type': str(instance.document_type),
                        'status': instance.status,
                    },
                )
            except Exception:
                logger.exception("on_document_save: error for document=%s", instance.id)

        @receiver(post_save, sender=DocumentValidation, weak=False)
        def on_validation_save(sender, instance, created, **kwargs):
            # The start is logged by the task. An outcome is the save that sets the status.
            update_fields = kwargs.get('update_fields')
            if created or (update_fields and 'status' not in update_fields):
                return
            action = {
                'completed': 'validation_completed',
                'failed': 'validation_failed',
            }.get(instance.status)
            if not action:
                return
            try:
                confidence = instance.overall_confidence
                details = {
                    'document_id': str(instance.document.id),
                    'vendor_id':   str(instance.document.vendor_id),
                    'status':      instance.status,
                    'confidence':  None if confidence is None else str(confidence),
                    'flagged':     instance.requires_manual_review,
                }
                if instance.status == 'failed':
                    # Raw exception text can quote the document; log the short code only
                    details['error'] = error_category(instance.error_message, 'system_error')
                log_action(
                    action=action,
                    entity_type='DocumentValidation',
                    entity_id=str(instance.id),
                    organization=instance.document.vendor.organization,
                    actor=AI,
                    details=details,
                )
            except Exception:
                logger.exception("on_validation_save: error for validation=%s", instance.id)

        @receiver(post_save, sender=ManualReviewQueue, weak=False)
        def on_review_save(sender, instance, created, **kwargs):
            # needs_changes leaves the item open; assign() saves with update_fields
            needs_changes = (
                instance.resolution_decision == 'needs_changes'
                and not kwargs.get('update_fields')
            )
            if instance.status != 'resolved' and not needs_changes:
                return
            try:
                log_action(
                    action='review_resolved',
                    entity_type='ManualReviewQueue',
                    entity_id=str(instance.id),
                    organization=instance.document_validation.document.vendor.organization,
                    actor=instance.assigned_to,
                    details={
                        'decision':    instance.resolution_decision,
                        'document_id': str(instance.document_validation.document.id),
                        'vendor':      instance.document_validation.document.vendor.name,
                        'vendor_id':   str(instance.document_validation.document.vendor_id),
                        'reviewer':    instance.assigned_to.email if instance.assigned_to else None,
                        'comment':     instance.reviewer_notes,
                    },
                )
            except Exception:
                logger.exception("on_review_save: error for review=%s", instance.id)

        logger.info("audit_logs.signals: all handlers connected")

    except Exception:
        logger.exception("audit_logs.signals: failed to connect handlers")


_safe_connect()