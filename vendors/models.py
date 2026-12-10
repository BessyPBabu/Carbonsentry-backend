import os
import uuid
from django.db import models
from django.utils import timezone


class OrgScopedConfigQuerySet(models.QuerySet):
    def visible_to(self, organization):
        """Global rows (organization is null) plus the organization's own."""
        return self.filter(
            models.Q(organization__isnull=True) | models.Q(organization=organization)
        )


class Industry(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="industries",
    )
    name = models.CharField(
        max_length=255,
        db_index=True,
    )
    description = models.TextField(blank=True)

    objects = OrgScopedConfigQuerySet.as_manager()

    class Meta:
        db_table = "industries"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name"],
                condition=models.Q(organization__isnull=True),
                name="uniq_global_industry_name",
            ),
            models.UniqueConstraint(
                fields=["organization", "name"],
                condition=models.Q(organization__isnull=False),
                name="uniq_org_industry_name",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.name:
            self.name = self.name.strip()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class DocumentType(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="document_types",
    )
    name = models.CharField(
        max_length=255,
        db_index=True,
    )
    description = models.TextField(blank=True)

    objects = OrgScopedConfigQuerySet.as_manager()

    class Meta:
        db_table = "document_types"
        ordering = ["name"]

    def save(self, *args, **kwargs):
        if self.name:
            self.name = self.name.strip()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class IndustryRequiredDocument(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    industry = models.ForeignKey(
        Industry,
        on_delete=models.CASCADE,
        related_name="required_documents",
    )
    document_type = models.ForeignKey(
        DocumentType,
        on_delete=models.CASCADE,
    )
    mandatory = models.BooleanField(default=True)

    class Meta:
        db_table = "industry_required_documents"
        unique_together = ("industry", "document_type")


class Vendor(models.Model):
    COMPLIANCE_STATUS_CHOICES = [
        ("pending", "Pending"),
        ("compliant", "Compliant"),
        ("non_compliant", "Non Compliant"),
        ("expired", "Expired"),
    ]
    RISK_LEVEL_CHOICES = [
        ("unknown", "Unknown"),
        ("low", "Low"),
        ("medium", "Medium"),
        ("high", "High"),
        ("critical", "Critical"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="vendors",
    )
    name = models.CharField(max_length=255)
    industry = models.ForeignKey(Industry, on_delete=models.PROTECT)
    country = models.CharField(max_length=100)
    contact_email = models.EmailField()
    compliance_status = models.CharField(
        max_length=20,
        choices=COMPLIANCE_STATUS_CHOICES,
        default="pending",
        db_index=True,
    )
    risk_level = models.CharField(
        max_length=20,
        choices=RISK_LEVEL_CHOICES,
        default="unknown",
        db_index=True,
    )
    upload_token = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        unique=True,
    )
    upload_token_expires_at = models.DateTimeField(
        null=True,
        blank=True,
    )
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "vendor"
        unique_together = ("organization", "contact_email")
        indexes = [
            models.Index(fields=["organization", "compliance_status"]),
            models.Index(fields=["organization", "risk_level"]),
        ]

    def save(self, *args, **kwargs):
        if self.name:
            self.name = self.name.strip()

        if self.contact_email:
            self.contact_email = self.contact_email.lower().strip()

        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class VendorBulkUpload(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
    )
    uploaded_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    total_rows = models.PositiveIntegerField()
    success_count = models.PositiveIntegerField()
    failure_count = models.PositiveIntegerField()
    error_summary = models.JSONField(default=list, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "vendor_bulk_uploads"
        ordering = ["-uploaded_at"]


def document_upload_path(instance, filename):
    """Random stored name; the vendor's own file name is kept as metadata."""
    ext = os.path.splitext(filename)[1].lower()
    return f"vendor_documents/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{ext}"


class Document(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("uploaded", "Uploaded"),
        ("valid", "Valid"),
        ("expired", "Expired"),
        ("invalid", "Invalid"),
        ("flagged", "Flagged"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.CASCADE,
        related_name="documents",
    )
    document_type = models.ForeignKey(
        DocumentType,
        on_delete=models.PROTECT,
    )
    file = models.FileField(
        upload_to=document_upload_path,
        null=True,
        blank=True,
    )
    file_name = models.CharField(max_length=255, blank=True)
    file_size = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="pending",
        db_index=True,
    )
    upload_attempts = models.IntegerField(default=0)
    expiry_date = models.DateField(null=True, blank=True)
    uploaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "documents"
        unique_together = ("vendor", "document_type")
        indexes = [
            models.Index(fields=["vendor", "status"]),
            models.Index(fields=["expiry_date"]),
        ]


class DocumentVersion(models.Model):
    """One row per successful upload; earlier files are never deleted."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    file = models.FileField(upload_to=document_upload_path)
    file_name = models.CharField(max_length=255, blank=True)
    file_size = models.PositiveBigIntegerField(null=True, blank=True)
    uploaded_at = models.DateTimeField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    version_number = models.PositiveIntegerField()

    class Meta:
        db_table = "document_versions"
        ordering = ["version_number"]
        unique_together = ("document", "version_number")


class EmailCampaign(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="email_campaigns",
    )

    industry = models.ForeignKey(
        "vendors.Industry",
        on_delete=models.PROTECT,
    )

    subject = models.CharField(max_length=255)
    body_template = models.TextField()
    # Queued email job; lets a redelivered task see whom it has already emailed
    job_id = models.UUIDField(null=True, blank=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "email_campaigns"
        ordering = ["-created_at"]


class EmailDispatch(models.Model):
    STATUS_CHOICES = [
        ("sent", "Sent"),
        ("failed", "Failed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    campaign = models.ForeignKey(
        "vendors.EmailCampaign",
        on_delete=models.CASCADE,
        related_name="dispatches",
    )

    vendor = models.ForeignKey(
        "vendors.Vendor",
        on_delete=models.CASCADE,
    )

    recipient_email = models.EmailField()

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="sent",
        db_index=True,
    )

    error_message = models.TextField(blank=True)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "email_dispatches"
        unique_together = ("campaign", "vendor")


class DocumentExpiryReminder(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        related_name="expiry_reminders",
    )
    expiry_date = models.DateField()
    window_days = models.PositiveIntegerField()
    recipient_email = models.EmailField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "document_expiry_reminders"
        unique_together = ("document", "expiry_date", "window_days")
