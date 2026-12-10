import logging
from decimal import Decimal
from datetime import date, timedelta

from django.db import transaction

from ..models import IndustryEmissionThreshold, VendorRiskProfile
from ..constants import DEFAULT_THRESHOLDS
from .emissions import select_emission_documents

logger = logging.getLogger(__name__)

BAND_FLOORS = (('low', 0), ('medium', 40), ('high', 60), ('critical', 80))
SEVERITY = {name: i for i, (name, _) in enumerate(BAND_FLOORS)}


class RiskCalculator:

    def calculate(self, vendor):
        logger.info("calculate: starting for vendor %s", vendor.id)

        risk_profile, _ = VendorRiskProfile.objects.get_or_create(
            vendor=vendor,
            defaults={'organization': vendor.organization}
        )

        all_docs = vendor.documents.all()
        total_docs = all_docs.count()

        completed = all_docs.filter(
            validation__status='completed'
        ).select_related('validation', 'validation__metadata')

        validated_docs = completed.count()
        flagged_docs = completed.filter(validation__requires_manual_review=True).count()

        confidences = []
        earliest_expiry = None

        for doc in completed:
            v = doc.validation

            if v.overall_confidence:
                confidences.append(float(v.overall_confidence))

            if hasattr(v, 'metadata') and v.metadata:
                meta = v.metadata
                if meta.expiry_date:
                    if earliest_expiry is None or meta.expiry_date < earliest_expiry:
                        earliest_expiry = meta.expiry_date

        selection = select_emission_documents(vendor)
        total_emissions = selection.total_tonnes if selection.total_tonnes is not None else Decimal('0')

        try:
            threshold = self._get_threshold(vendor.industry)
        except Exception as e:
            logger.exception("calculate: failed to get threshold for vendor %s", vendor.id)
            raise

        risk_level = self._risk_level(total_emissions, threshold, total_docs, validated_docs)
        if risk_level == 'unknown':
            risk_score = None
        else:
            raw_score = self._risk_score(total_emissions, threshold, flagged_docs, total_docs, earliest_expiry)
            risk_level, risk_score = self._reconcile(risk_level, raw_score)
        avg_confidence = Decimal(str(sum(confidences) / len(confidences))) if confidences else None

        risk_profile.risk_level = risk_level
        risk_profile.risk_score = None if risk_score is None else Decimal(str(risk_score))
        risk_profile.total_documents = total_docs
        risk_profile.validated_documents = validated_docs
        risk_profile.flagged_documents = flagged_docs
        risk_profile.total_co2_emissions = total_emissions if total_emissions > 0 else None
        risk_profile.exceeds_threshold = total_emissions > threshold.high_threshold if total_emissions > 0 else False
        risk_profile.avg_document_confidence = avg_confidence

        vendor.risk_level = risk_level

        all_statuses = set(
            vendor.documents.values_list('status', flat=True)
        )

        if not all_statuses or all_statuses == {'pending'}:
            compliance_status = 'pending'
        elif 'expired' in all_statuses:
            compliance_status = 'expired'
        elif 'invalid' in all_statuses or 'flagged' in all_statuses:
            compliance_status = 'non_compliant'
        elif all(s in ('valid',) for s in all_statuses if s != 'pending'):
            compliance_status = 'compliant'
        else:
            compliance_status = 'pending'

        # A vendor whose documents are individually valid but whose reported
        # emissions exceed the industry threshold must not be shown as compliant.
        if compliance_status == 'compliant' and (
            risk_profile.exceeds_threshold or risk_level in ('high', 'critical')
        ):
            compliance_status = 'non_compliant'

        if compliance_status == 'compliant' and self._mandatory_pending(vendor):
            compliance_status = 'pending'

        vendor.compliance_status = compliance_status

        try:
            with transaction.atomic():
                risk_profile.save()
                vendor.save(update_fields=['risk_level', 'compliance_status'])
        except Exception:
            logger.exception("calculate: failed to save risk profile and vendor %s", vendor.id)
            raise

        logger.info(
            "calculate: vendor=%s level=%s compliance=%s score=%s emissions=%s",
            vendor.id, risk_level, compliance_status, risk_score, total_emissions,
        )
        return risk_profile

    def _mandatory_pending(self, vendor):
        from vendors.services.vendor_creator import required_documents_for

        mandatory = required_documents_for(
            vendor.organization, [vendor.industry_id]
        ).filter(mandatory=True)
        return vendor.documents.filter(
            status='pending', document_type_id__in=mandatory.values('document_type_id'),
        ).exists()

    def _get_threshold(self, industry):
        try:
            return IndustryEmissionThreshold.objects.get(industry=industry)
        except IndustryEmissionThreshold.DoesNotExist:
            pass

        defaults = DEFAULT_THRESHOLDS.get(industry.name, DEFAULT_THRESHOLDS['default'])
        threshold, created = IndustryEmissionThreshold.objects.get_or_create(
            industry=industry,
            defaults={
                'low_threshold':      Decimal(str(defaults['low'])),
                'medium_threshold':   Decimal(str(defaults['medium'])),
                'high_threshold':     Decimal(str(defaults['high'])),
                'critical_threshold': Decimal(str(defaults['critical'])),
            }
        )
        if created:
            logger.info("_get_threshold: created default threshold for industry %s", industry.name)
        return threshold

    def _risk_level(self, emissions, threshold, total_docs, validated_docs):
        if validated_docs == 0:
            return 'unknown'  

        if emissions == 0:
            coverage = validated_docs / total_docs if total_docs > 0 else 0
            return 'high' if coverage < 0.5 else 'medium'

        if emissions <= threshold.low_threshold:
            return 'low'
        if emissions <= threshold.medium_threshold:
            return 'medium'
        if emissions <= threshold.high_threshold:
            return 'high'
        return 'critical'

    def _reconcile(self, level, score):
        band = 'low'
        for name, floor in BAND_FLOORS:
            if score >= floor:
                band = name

        if SEVERITY[band] > SEVERITY[level]:
            level = band

        floor = dict(BAND_FLOORS)[level]
        return level, round(min(max(score, floor), 100), 2)

    def _risk_score(self, emissions, threshold, flagged, total, expiry_date):
        score = 0.0

        if emissions > 0:
            if emissions > threshold.critical_threshold:
                score += 50
            elif emissions > threshold.high_threshold:
                score += 40
            elif emissions > threshold.medium_threshold:
                score += 25
            elif emissions > threshold.low_threshold:
                score += 15
            else:
                score += 5
        else:
            score += 20  
        
        if total > 0:
            score += (flagged / total) * 25

        if expiry_date:
            today = date.today()
            if expiry_date < today:
                score += 25
            elif expiry_date < today + timedelta(days=30):
                score += 15
            elif expiry_date < today + timedelta(days=90):
                score += 5

        return round(min(score, 100), 2)