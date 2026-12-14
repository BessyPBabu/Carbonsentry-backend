"""Vendor risk score: sum of the rules below, capped at 100.

emissions                   5/15/25/40/50 by industry threshold band
no_emissions_data           20
flagged_documents           25 * flagged / total documents
missing_required_documents  25 * missing / required mandatory types
expired_documents           25; otherwise expiring_soon 15 (<30 days) or 5 (<90 days)
rejected_documents          20
low_ai_confidence           10 (average below MIN_AUTO_APPROVE_CONFIDENCE)
emission_change             15 (year on year change >= RISK_EMISSION_CHANGE_PCT)
peer_outlier                10 (far from same-organization industry peers)
level_floor                 the raise applied by the emissions or coverage floor

Level bands: low 0+, medium 40+, high 60+, critical 80+; the emissions or
coverage level acts as a floor. The level is "unknown" (no score) only when
there is no completed validation and no expired or rejected document.
"""
import logging
import re
import statistics
from decimal import Decimal
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from audit_logs.context import SYSTEM
from audit_logs.services import log_action
from ..models import IndustryEmissionThreshold, VendorRiskProfile
from ..constants import DEFAULT_THRESHOLDS, MIN_AUTO_APPROVE_CONFIDENCE
from .emissions import select_emission_documents
from .units import to_tonnes

logger = logging.getLogger(__name__)

BAND_FLOORS = (('low', 0), ('medium', 40), ('high', 60), ('critical', 80))
SEVERITY = {name: i for i, (name, _) in enumerate(BAND_FLOORS)}

LIVE_STATUSES = ('valid', 'flagged')
YEAR_PATTERN = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')


def expired_documents_q(today):
    """Documents counted as expired; the query form of `_expiry_of`."""
    from_metadata = Q(validation__status='completed', validation__metadata__expiry_date__lt=today)
    return (
        Q(status='expired')
        | Q(status__in=LIVE_STATUSES, expiry_date__lt=today)
        | (Q(status__in=LIVE_STATUSES, expiry_date__isnull=True) & from_metadata)
        | (Q(status='uploaded') & from_metadata)
    )


def _completed_validation(document):
    validation = getattr(document, 'validation', None)
    return validation if validation is not None and validation.status == 'completed' else None


def _metadata_of(document):
    return getattr(_completed_validation(document), 'metadata', None)


def _expiry_of(document):
    """Expiry date that still matters for this document, or None."""
    meta_expiry = getattr(_metadata_of(document), 'expiry_date', None)
    if document.status in LIVE_STATUSES:
        return document.expiry_date or meta_expiry
    if document.status == 'uploaded':
        return meta_expiry
    return None


def _period_year(meta):
    data = meta.raw_extracted_data
    period = data.get('reporting_period') if isinstance(data, dict) else None
    match = YEAR_PATTERN.search(str(period or ''))
    if match:
        return match.group()
    return str(meta.issue_date.year) if meta.issue_date else None


def _names(documents):
    return ', '.join(d.document_type.name for d in documents)


def _rule(code, points, message):
    return {'rule': code, 'points': round(float(points), 2), 'message': message}


def _score_summary(profile):
    score = profile.risk_score
    return {
        'risk_score': None if score is None else float(score),
        'risk_level': profile.risk_level,
    }


class RiskCalculator:

    def calculate(self, vendor, actor=None):
        """actor: the user who asked for it; automatic recalculations have none."""
        from vendors.models import Document

        logger.info("calculate: starting for vendor %s", vendor.id)

        risk_profile, _ = VendorRiskProfile.objects.get_or_create(
            vendor=vendor,
            defaults={'organization': vendor.organization}
        )

        with transaction.atomic():
            # Locked before reading so concurrent runs cannot overwrite history
            risk_profile = VendorRiskProfile.objects.select_for_update().get(pk=risk_profile.pk)
            before = _score_summary(risk_profile)
            profile = self._calculate_locked(vendor, risk_profile)
            after = _score_summary(profile)
            # Automatic runs that change nothing would bury the real actions
            if actor or before != after:
                log_action(
                    action='risk_recalculated',
                    entity_type='Vendor',
                    entity_id=str(vendor.id),
                    organization=vendor.organization,
                    actor=actor or SYSTEM,
                    details={
                        'vendor_id': str(vendor.id),
                        'name': vendor.name,
                        'before': before,
                        'after': after,
                    },
                )
            return profile

    def _calculate_locked(self, vendor, risk_profile):
        from vendors.models import Document

        today = timezone.localdate()
        # Queried directly so a prefetched or cached relation cannot be stale
        documents = list(
            Document.objects.filter(vendor_id=vendor.id)
            .select_related('document_type', 'validation', 'validation__metadata')
            .order_by('document_type__name', 'id')
        )
        total_docs = len(documents)
        completed = [d for d in documents if _completed_validation(d)]
        validated_docs = len(completed)
        flagged = [
            d for d in completed
            if d.validation.requires_manual_review and d.status not in ('valid', 'invalid')
        ]
        rejected = [d for d in documents if d.status == 'invalid']
        expired, expiring = [], []
        for doc in documents:
            expiry = _expiry_of(doc)
            if doc.status == 'expired' or (expiry is not None and expiry < today):
                expired.append(doc)
            elif expiry is not None:
                expiring.append((expiry, doc))

        confidences = [
            float(d.validation.overall_confidence) for d in completed
            if d.validation.overall_confidence is not None
        ]
        average = sum(confidences) / len(confidences) if confidences else None

        selection = select_emission_documents(vendor, as_of=today)
        total_emissions = selection.total_tonnes if selection.total_tonnes is not None else Decimal('0')

        try:
            threshold = self._get_threshold(vendor.industry)
        except Exception:
            logger.exception("calculate: failed to get threshold for vendor %s", vendor.id)
            raise

        required, missing = self._missing_required(vendor, documents)
        history = self._emission_history(risk_profile.emission_history, documents)

        assessable = bool(validated_docs or expired or rejected)
        risk_level = self._risk_level(total_emissions, threshold, total_docs, validated_docs, assessable)
        if risk_level == 'unknown':
            risk_score = None
            explanation = [_rule(
                'not_assessed', 0, 'Not yet assessed: no document has completed validation.',
            )]
            if missing:
                explanation.append(self._missing_rule(required, missing, 0))
        else:
            explanation = [self._emissions_rule(total_emissions, threshold)]
            if flagged:
                explanation.append(_rule(
                    'flagged_documents', len(flagged) / total_docs * 25,
                    f'{len(flagged)} of {total_docs} documents flagged for review: {_names(flagged)}.',
                ))
            if missing:
                explanation.append(self._missing_rule(required, missing, 25 * len(missing) / len(required)))
            explanation += self._expiry_rules(expired, expiring, today)
            if rejected:
                explanation.append(_rule('rejected_documents', 20, f'Rejected documents: {_names(rejected)}.'))
            if average is not None and average < MIN_AUTO_APPROVE_CONFIDENCE:
                explanation.append(_rule(
                    'low_ai_confidence', 10,
                    f'Average AI confidence {average:.1f}% is below {MIN_AUTO_APPROVE_CONFIDENCE:.0f}%.',
                ))
            explanation += self._emission_change_rules(history, documents)
            explanation += self._peer_rules(vendor, total_emissions)
            raw_score = self._risk_score(explanation)
            risk_level, risk_score = self._reconcile(risk_level, raw_score)
            if risk_score > raw_score:
                explanation.append(self._floor_rule(
                    risk_level, risk_score, raw_score, total_emissions, validated_docs, total_docs,
                ))
        avg_confidence = Decimal(str(average)) if average is not None else None

        risk_profile.risk_level = risk_level
        risk_profile.risk_score = None if risk_score is None else Decimal(str(risk_score))
        risk_profile.risk_explanation = explanation
        risk_profile.emission_history = history
        risk_profile.total_documents = total_docs
        risk_profile.validated_documents = validated_docs
        risk_profile.flagged_documents = len(flagged)
        risk_profile.total_co2_emissions = total_emissions if total_emissions > 0 else None
        risk_profile.exceeds_threshold = total_emissions > threshold.high_threshold if total_emissions > 0 else False
        risk_profile.avg_document_confidence = avg_confidence

        vendor.risk_level = risk_level

        all_statuses = {d.status for d in documents}

        if not all_statuses or all_statuses == {'pending'}:
            compliance_status = 'pending'
        elif expired:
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

        if compliance_status == 'compliant' and missing:
            compliance_status = 'pending'

        vendor.compliance_status = compliance_status

        try:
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

    def _missing_required(self, vendor, documents):
        """(required type ids, {missing type id: name}) for mandatory documents."""
        from vendors.services.vendor_creator import required_documents_for

        required = dict(
            required_documents_for(vendor.organization, [vendor.industry_id])
            .filter(mandatory=True)
            .order_by('document_type__name', 'document_type_id')
            .values_list('document_type_id', 'document_type__name')
        )
        supplied = {d.document_type_id for d in documents if d.status != 'pending'}
        return required, {k: v for k, v in required.items() if k not in supplied}

    def _missing_rule(self, required, missing, points):
        return _rule(
            'missing_required_documents', points,
            f'{len(missing)} of {len(required)} required documents missing: {", ".join(missing.values())}.',
        )

    def _emissions_rule(self, emissions, threshold):
        if emissions <= 0:
            return _rule('no_emissions_data', 20, 'No usable emissions data is available.')

        if emissions > threshold.critical_threshold:
            points, band = 50, 'above the critical threshold'
        elif emissions > threshold.high_threshold:
            points, band = 40, 'above the high threshold'
        elif emissions > threshold.medium_threshold:
            points, band = 25, 'above the medium threshold'
        elif emissions > threshold.low_threshold:
            points, band = 15, 'above the low threshold'
        else:
            points, band = 5, 'within the low threshold'
        return _rule('emissions', points, f'Reported emissions of {emissions:.2f} tCO2e are {band}.')

    def _floor_rule(self, level, score, raw_score, emissions, validated_docs, total_docs):
        if emissions > 0:
            reason = f'Emissions of {emissions:.2f} tCO2e are in the {level} band of the industry thresholds'
        else:
            reason = (
                f'There is no emissions data and {validated_docs} of {total_docs} documents are validated, '
                f'which sets the level to {level}'
            )
        return _rule('level_floor', score - raw_score, f'{reason}, so the score is at least {score:.0f}.')

    def _expiry_rules(self, expired, expiring, today):
        if expired:
            return [_rule('expired_documents', 25, f'Expired documents: {_names(expired)}.')]
        for days, points in ((30, 15), (90, 5)):
            soon = [d for expiry, d in expiring if expiry < today + timedelta(days=days)]
            if soon:
                return [_rule(
                    'expiring_soon', points, f'Documents expiring within {days} days: {_names(soon)}.',
                )]
        return []

    def _emission_history(self, stored, documents):
        """{year: {document type id: {"tonnes": str, "file": source file name}}}"""
        history = {year: dict(types) for year, types in (stored or {}).items()}
        for doc in documents:
            meta = _metadata_of(doc)
            year = _period_year(meta) if meta else None
            type_id = str(doc.document_type_id)
            source = doc.file.name or ''
            if doc.status == 'invalid':
                # Only what the rejected file supplied; earlier accepted periods stay
                for key in (history if source else [year]):
                    if history.get(key, {}).get(type_id, {}).get('file') == source:
                        del history[key][type_id]
            elif doc.status in ('valid', 'flagged', 'expired') and year is not None:
                tonnes = to_tonnes(meta.co2_value, meta.co2_unit)
                if tonnes is None:
                    continue
                if source:
                    # The same file read again may now report a different period
                    for types in history.values():
                        if types.get(type_id, {}).get('file') == source:
                            del types[type_id]
                history.setdefault(year, {})[type_id] = {'tonnes': str(tonnes), 'file': source}
        return {year: types for year, types in history.items() if types}

    def _emission_change_rules(self, history, documents):
        if not history:
            return []
        latest = max(history, key=int)
        previous = str(int(latest) - 1)
        common = sorted(set(history[latest]) & set(history.get(previous, {})))
        before = sum((Decimal(history[previous][t]['tonnes']) for t in common), Decimal('0'))
        if before <= 0:
            return []
        after = sum((Decimal(history[latest][t]['tonnes']) for t in common), Decimal('0'))
        change = float((after - before) / before * 100)
        if abs(change) < settings.RISK_EMISSION_CHANGE_PCT:
            return []
        names = ', '.join(d.document_type.name for d in documents if str(d.document_type_id) in common)
        return [_rule(
            'emission_change', 15,
            f'Emissions {"rose" if change > 0 else "fell"} {abs(change):.0f}% from {before:.2f} tCO2e '
            f'in {previous} to {after:.2f} tCO2e in {latest}'
            + (f' ({names}).' if names else '.'),
        )]

    def _peer_rules(self, vendor, emissions):
        if emissions <= 0:
            return []
        peers = [
            float(value) for value in VendorRiskProfile.objects.filter(
                organization_id=vendor.organization_id,
                vendor__organization_id=vendor.organization_id,
                vendor__industry_id=vendor.industry_id,
                total_co2_emissions__isnull=False,
            ).exclude(vendor_id=vendor.id).order_by('vendor_id')
            .values_list('total_co2_emissions', flat=True)
        ]
        if not peers or len(peers) < settings.RISK_PEER_MIN_COUNT:
            return []
        mean = statistics.fmean(peers)
        stdev = statistics.pstdev(peers)
        if mean <= 0:
            return []
        value = float(emissions)
        difference = (value - mean) / mean * 100
        # Identical peers have no spread, so only the percentage difference applies
        if (
            (stdev > 0 and abs(value - mean) / stdev < settings.RISK_PEER_ZSCORE)
            or abs(difference) < settings.RISK_PEER_MIN_DIFFERENCE_PCT
        ):
            return []
        return [_rule(
            'peer_outlier', 10,
            f'Emissions of {value:.2f} tCO2e are {abs(difference):.0f}% '
            f'{"above" if difference > 0 else "below"} the average of {mean:.2f} tCO2e '
            f'for {len(peers)} industry peers.',
        )]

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

    def _risk_level(self, emissions, threshold, total_docs, validated_docs, assessable):
        if not assessable:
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

    def _risk_score(self, rules):
        return round(min(sum((r['points'] for r in rules), 0.0), 100.0), 2)
