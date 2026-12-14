import logging
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ..models import ExtractedMetadata
from .units import to_tonnes

logger = logging.getLogger(__name__)

COUNTED_DOCUMENT_STATUSES = ('valid', 'flagged')


@dataclass(frozen=True)
class CountedDocument:
    document_id: str
    document_type: str
    status: str
    issue_date: date | None
    co2_tonnes: Decimal


@dataclass
class EmissionSelection:
    documents: list[CountedDocument] = field(default_factory=list)
    total_tonnes: Decimal | None = None
    skipped_unknown_unit: int = 0


def _reference_date(meta):
    if meta.issue_date is not None:
        return meta.issue_date
    uploaded_at = meta.document.uploaded_at
    if uploaded_at is not None:
        return uploaded_at.date()
    return None


def _expiry_date(meta):
    if meta.expiry_date is not None:
        return meta.expiry_date
    return meta.document.expiry_date


def _recency_key(item):
    meta, reference = item
    completed_at = meta.document_validation.completed_at
    return (
        reference is not None,
        reference or date.min,
        completed_at.timestamp() if completed_at is not None else 0,
        str(meta.document_id),
    )


def _in_range(reference, date_from, date_to):
    if date_from is None and date_to is None:
        return True
    if reference is None:
        return False
    if date_from is not None and reference < date_from:
        return False
    if date_to is not None and reference > date_to:
        return False
    return True


def _default_as_of(date_to):
    """Expiry is judged at the end of a past period, otherwise today."""
    today = date.today()
    return min(date_to, today) if date_to else today


def _candidate_metadata(as_of):
    statuses = COUNTED_DOCUMENT_STATUSES
    # A document that has expired since was still good for a past period
    if as_of < date.today():
        statuses = (*statuses, 'expired')
    return ExtractedMetadata.objects.filter(
        document__status__in=statuses,
        document_validation__status='completed',
        co2_value__isnull=False,
    ).select_related('document', 'document__document_type', 'document_validation')


def _build_selection(candidates, as_of, date_from, date_to):
    latest_per_type = {}
    for meta in candidates:
        expiry = _expiry_date(meta)
        if expiry is not None and expiry < as_of:
            continue

        reference = _reference_date(meta)
        if not _in_range(reference, date_from, date_to):
            continue

        type_id = meta.document.document_type_id
        current = latest_per_type.get(type_id)
        if current is None or _recency_key((meta, reference)) > _recency_key(current):
            latest_per_type[type_id] = (meta, reference)

    selection = EmissionSelection()
    total = None
    for meta, reference in sorted(latest_per_type.values(), key=_recency_key, reverse=True):
        tonnes = to_tonnes(meta.co2_value, meta.co2_unit)
        if tonnes is None:
            selection.skipped_unknown_unit += 1
            logger.warning(
                "select_emission_documents: skipping document %s, unknown CO2 unit %r",
                meta.document_id, meta.co2_unit,
            )
            continue

        total = tonnes if total is None else total + tonnes
        selection.documents.append(CountedDocument(
            document_id=str(meta.document_id),
            document_type=meta.document.document_type.name,
            status=meta.document.status,
            issue_date=reference,
            co2_tonnes=tonnes,
        ))

    selection.total_tonnes = total
    return selection


def select_emission_documents(vendor, as_of=None, date_from=None, date_to=None):
    if as_of is None:
        as_of = _default_as_of(date_to)

    candidates = _candidate_metadata(as_of).filter(document__vendor=vendor)
    return _build_selection(candidates, as_of, date_from, date_to)


def select_organization_emissions(organization, as_of=None, date_from=None, date_to=None):
    if as_of is None:
        as_of = _default_as_of(date_to)

    by_vendor = {}
    candidates = _candidate_metadata(as_of).filter(document__vendor__organization=organization)
    for meta in candidates:
        by_vendor.setdefault(meta.document.vendor_id, []).append(meta)

    return {
        vendor_id: _build_selection(metas, as_of, date_from, date_to)
        for vendor_id, metas in by_vendor.items()
    }
