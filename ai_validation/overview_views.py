import logging
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdminOrOfficer
from vendors.models import Document, Vendor

from .services.emissions import COUNTED_DOCUMENT_STATUSES, select_organization_emissions

logger = logging.getLogger(__name__)

EXPIRY_WINDOW_DAYS = 30
TOP_VENDOR_COUNT = 5
RISK_LEVELS = ('low', 'medium', 'high', 'critical', 'unknown')


def build_emissions_overview(organization, as_of=None):
    if as_of is None:
        as_of = date.today()

    vendors = {
        v['id']: v
        for v in Vendor.objects.filter(organization=organization).values('id', 'name', 'industry__name')
    }
    selections = select_organization_emissions(organization, as_of=as_of)

    total = Decimal('0')
    skipped = 0
    by_industry = defaultdict(lambda: {'total': Decimal('0'), 'vendors': 0})
    vendor_totals = []
    for vendor_id, selection in selections.items():
        skipped += selection.skipped_unknown_unit
        vendor = vendors.get(vendor_id)
        if vendor is None or selection.total_tonnes is None:
            continue

        total += selection.total_tonnes
        industry = vendor['industry__name'] or 'Unknown'
        by_industry[industry]['total'] += selection.total_tonnes
        by_industry[industry]['vendors'] += 1
        vendor_totals.append((selection.total_tonnes, vendor))

    vendor_totals.sort(key=lambda item: (-item[0], str(item[1]['id'])))

    risk_counts = dict.fromkeys(RISK_LEVELS, 0)
    for row in (
        Vendor.objects.filter(organization=organization)
        .values('risk_level').annotate(n=Count('id'))
    ):
        risk_counts[row['risk_level']] = row['n']

    verified_vendors = (
        Document.objects.filter(vendor__organization=organization, status='valid')
        .values('vendor_id').distinct().count()
    )
    coverage = round(verified_vendors / len(vendors) * 100, 1) if vendors else 0

    expiring = Document.objects.filter(
        vendor__organization=organization,
        status__in=COUNTED_DOCUMENT_STATUSES,
        expiry_date__gte=as_of,
        expiry_date__lte=as_of + timedelta(days=EXPIRY_WINDOW_DAYS),
    ).count()

    return {
        'as_of': str(as_of),
        'unit': 'tonnes CO2e',
        'total_co2_tonnes': float(total),
        'by_industry': [
            {
                'industry': name,
                'total_co2_tonnes': float(values['total']),
                'vendor_count': values['vendors'],
            }
            for name, values in sorted(by_industry.items(), key=lambda kv: (-kv[1]['total'], kv[0]))
        ],
        'top_vendors': [
            {
                'vendor_id': str(vendor['id']),
                'vendor_name': vendor['name'],
                'industry': vendor['industry__name'],
                'total_co2_tonnes': float(tonnes),
            }
            for tonnes, vendor in vendor_totals[:TOP_VENDOR_COUNT]
        ],
        'verification_coverage_pct': coverage,
        'total_vendors': len(vendors),
        'risk_levels': risk_counts,
        'documents_expiring_30d': expiring,
        'skipped_unknown_unit': skipped,
    }


class EmissionsOverviewView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrOfficer]

    def get(self, request):
        organization = getattr(request.user, 'organization', None)
        if organization is None:
            return Response({'error': 'No organization found'}, status=status.HTTP_403_FORBIDDEN)

        try:
            return Response(build_emissions_overview(organization))
        except Exception:
            logger.exception("emissions_overview: error for user %s", request.user.id)
            return Response(
                {'error': 'Failed to build emissions overview'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
