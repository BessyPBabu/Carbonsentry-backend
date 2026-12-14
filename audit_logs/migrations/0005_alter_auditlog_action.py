from django.db import migrations, models


def store_actor_identity(apps, schema_editor):
    """Older entries have no stored identity and would read "system" once the user is deleted."""
    AuditLog = apps.get_model("audit_logs", "AuditLog")
    entries = AuditLog.objects.filter(actor__isnull=False).select_related("actor")
    batch = []
    for entry in entries.iterator(chunk_size=500):
        details = dict(entry.details or {})
        details.setdefault("actor_email", entry.actor.email)
        details.setdefault("actor_name", entry.actor.full_name or entry.actor.email)
        entry.details = details
        batch.append(entry)
        if len(batch) == 500:
            AuditLog.objects.bulk_update(batch, ["details"])
            batch = []
    if batch:
        AuditLog.objects.bulk_update(batch, ["details"])


class Migration(migrations.Migration):

    dependencies = [
        ("audit_logs", "0004_alter_auditlog_action"),
    ]

    operations = [
        migrations.AlterField(
            model_name="auditlog",
            name="action",
            field=models.CharField(
                choices=[
                    ('vendor_created', 'Vendor Created'),
                    ('vendor_updated', 'Vendor Updated'),
                    ('vendor_deleted', 'Vendor Deleted'),
                    ('document_uploaded', 'Document Uploaded'),
                    ('document_deleted', 'Document Deleted'),
                    ('document_reupload_requested', 'Document Reupload Requested'),
                    ('validation_triggered', 'Validation Triggered'),
                    ('validation_completed', 'Validation Completed'),
                    ('review_resolved', 'Review Resolved'),
                    ('message_sent', 'Message Sent'),
                    ('user_created', 'User Created'),
                    ('user_login', 'User Login'),
                    ('user_logout', 'User Logout'),
                    ('login_failed', 'Login Failed'),
                    ('password_reset_requested', 'Password Reset Requested'),
                    ('password_reset_completed', 'Password Reset Completed'),
                    ('password_reset_by_admin', 'Password Reset By Admin'),
                    ('password_changed', 'Password Changed'),
                    ('user_updated', 'User Updated'),
                    ('user_role_confirmed', 'User Role Confirmed'),
                    ('user_enabled', 'User Enabled'),
                    ('user_disabled', 'User Disabled'),
                    ('user_deleted', 'User Deleted'),
                    ('validation_failed', 'Validation Failed'),
                    ('risk_recalculated', 'Risk Recalculated'),
                    ('chat_started', 'Chat Started'),
                    ('report_downloaded', 'Report Downloaded'),
                    ('report_generated', 'Report Generated'),
                    ('report_approved', 'Report Approved'),
                    ('email_sent', 'Email Sent'),
                    ('bulk_upload_completed', 'Bulk Upload Completed'),
                    ('chat_invite_sent', 'Chat Invite Sent'),
                    ('document_expired', 'Document Expired'),
                    ('expiry_reminder_sent', 'Expiry Reminder Sent'),
                ],
                max_length=50,
            ),
        ),
        migrations.RunPython(store_actor_identity, migrations.RunPython.noop),
    ]
