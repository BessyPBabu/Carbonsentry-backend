import uuid
from django.db import models
from django.conf import settings


class AuditLog(models.Model):
    ACTION_CHOICES = [
        ('vendor_created',              'Vendor Created'),
        ('vendor_updated',              'Vendor Updated'),
        ('vendor_deleted',              'Vendor Deleted'),
        ('document_uploaded',           'Document Uploaded'),
        ('document_deleted',            'Document Deleted'),
        ('document_reupload_requested', 'Document Reupload Requested'),
        ('validation_triggered',        'Validation Triggered'),
        ('validation_completed',        'Validation Completed'),
        ('review_resolved',             'Review Resolved'),
        ('message_sent',                'Message Sent'),
        ('user_created',                'User Created'),
        ('user_login',                  'User Login'),
        ('user_logout',                 'User Logout'),
        ('login_failed',                'Login Failed'),
        ('password_reset_requested',    'Password Reset Requested'),
        ('password_reset_completed',    'Password Reset Completed'),
        ('password_reset_by_admin',     'Password Reset By Admin'),
        ('password_changed',            'Password Changed'),
        ('user_updated',                'User Updated'),
        ('user_role_confirmed',         'User Role Confirmed'),
        ('user_enabled',                'User Enabled'),
        ('user_disabled',               'User Disabled'),
        ('user_deleted',                'User Deleted'),
        ('validation_failed',           'Validation Failed'),
        ('risk_recalculated',           'Risk Recalculated'),
        ('chat_started',                'Chat Started'),
        ('report_downloaded',           'Report Downloaded'),
        ('report_generated',            'Report Generated'),
        ('report_approved',             'Report Approved'),
        ('report_submitted',            'Report Submitted'),
        ('report_returned',             'Report Returned'),
        ('email_sent',                  'Email Sent'),
        ('bulk_upload_completed',       'Bulk Upload Completed'),
        ('chat_invite_sent',            'Chat Invite Sent'),
        ('document_expired',            'Document Expired'),
        ('expiry_reminder_sent',        'Expiry Reminder Sent'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        'accounts.Organization',
        on_delete=models.CASCADE,
        related_name='audit_logs',
        null=True, blank=True,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='audit_logs',
    )
    action    = models.CharField(max_length=50, choices=ACTION_CHOICES)
    entity_type = models.CharField(max_length=50, blank=True)
    entity_id   = models.CharField(max_length=100, blank=True)
    details     = models.JSONField(default=dict, blank=True)
    ip_address  = models.GenericIPAddressField(null=True, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes  = [
            models.Index(fields=['organization', '-created_at']),
            models.Index(fields=['action']),
            models.Index(fields=['entity_type', 'entity_id']),
        ]

    def __str__(self):
        actor = self.actor.email if self.actor else 'system'
        return f"{actor} — {self.action} — {self.entity_type}:{self.entity_id}"