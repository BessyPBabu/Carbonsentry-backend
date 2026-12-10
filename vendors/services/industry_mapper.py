import logging
from django.db import transaction
from django.db.models import F
from vendors.models import Industry

logger = logging.getLogger("vendors.industry_mapper")


def get_or_create_industry(raw_name: str, organization=None) -> Industry:
    name = (raw_name or "").strip()

    if not name:
        raise ValueError("Industry name is required")

    try:
        industry = (
            Industry.objects.visible_to(organization)
            .filter(name__iexact=name)
            .order_by(F("organization").asc(nulls_last=True))
            .first()
        )
        if industry:
            return industry

        with transaction.atomic():
            industry = Industry.objects.create(name=name, organization=organization)

        logger.info(
            "Industry created",
            extra={"industry": industry.name},
        )
        return industry

    except Exception:
        logger.exception(
            "Failed to resolve industry",
            extra={"industry": name},
        )
        raise
