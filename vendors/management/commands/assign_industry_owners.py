"""
Give organizations ownership of industries that old CSV uploads created as global.

Dry run by default; pass --apply to write.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from ai_validation.models import IndustryEmissionThreshold
from vendors.models import EmailCampaign, Industry, Vendor

# The industries seeded by sample_data stay global
SEED_NAMES = {
    "manufacturing", "technology", "logistics", "energy", "healthcare", "retail",
}


class Command(BaseCommand):
    help = "Assign global industries used by a single organization to that organization"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the changes")

    def handle(self, *args, **options):
        apply = options["apply"]
        assigned = merged = shared = 0

        with transaction.atomic():
            industries = Industry.objects.filter(organization__isnull=True).order_by("name", "id")
            for industry in industries:
                if industry.name.lower() in SEED_NAMES:
                    continue
                org_ids = sorted(set(
                    Vendor.objects.filter(industry=industry)
                    .values_list("organization_id", flat=True)
                ))
                label = f"'{industry.name}' ({industry.id})"

                if len(org_ids) > 1:
                    shared += 1
                    owners = ", ".join(str(i) for i in org_ids)
                    self.stdout.write(f"shared, unchanged: {label} organizations={owners}")
                    continue
                if not org_ids or industry.required_documents.exists():
                    continue

                org_id = org_ids[0]
                own = Industry.objects.filter(
                    organization_id=org_id, name__iexact=industry.name,
                ).first()
                if own:
                    merged += 1
                    self.stdout.write(f"merge: {label} into {own.id} of organization {org_id}")
                    if apply:
                        self._merge(industry, own, org_id)
                else:
                    assigned += 1
                    self.stdout.write(f"assign: {label} to organization {org_id}")
                    if apply:
                        industry.organization_id = org_id
                        industry.save(update_fields=["organization"])

        mode = "applied" if apply else "dry run, nothing changed"
        self.stdout.write(f"{mode}: assigned={assigned} merged={merged} shared={shared}")

    def _merge(self, source, target, org_id):
        """Move the organization's records to its own row, then drop the global one."""
        Vendor.objects.filter(industry=source, organization_id=org_id).update(industry=target)
        EmailCampaign.objects.filter(industry=source, organization_id=org_id).update(industry=target)
        # Another organization's email history still refers to the global row
        if EmailCampaign.objects.filter(industry=source).exists():
            return
        if not IndustryEmissionThreshold.objects.filter(industry=target).exists():
            IndustryEmissionThreshold.objects.filter(industry=source).update(industry=target)
        source.delete()
