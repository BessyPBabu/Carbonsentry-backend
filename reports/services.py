import io
import logging
from decimal import Decimal
from xml.sax.saxutils import escape as _xml_escape
from django.db.models import Avg, Count, Q

from ai_validation.constants import REVIEWER_REASON_PREFIX
from reports.compliance_engine import (
    _get_threshold, filter_period, generate_vendor_compliance_report,
)
from reports.schema import resolve_recommendations

logger = logging.getLogger(__name__)


def _sanitize_for_json(obj):
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_json(i) for i in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    return obj


def _text(value, default="—"):
    if value is None or value == "":
        return default
    return str(value)


def _period(date_from, date_to):
    return {
        'date_from': str(date_from) if date_from else None,
        'date_to':   str(date_to) if date_to else None,
    }


def _format_score(score):
    if score is None:
        return "N/A"
    return f"{float(score):.1f} / 100"


class ReportGenerator:

    def generate(self, report_type, organization, vendor=None, date_from=None, date_to=None):
        logger.info(
            "report.generate | type=%s org=%s vendor=%s",
            report_type, organization.id, vendor.id if vendor else None,
        )

        generators = {
            'vendor_risk':              self._generate_vendor_risk,
            'compliance_summary':       self._generate_compliance_summary,
            'emissions_overview':       self._generate_emissions_overview,
            'document_audit':           self._generate_document_audit,
            'vendor_compliance_report': self._generate_vendor_compliance_report,
        }

        fn = generators.get(report_type)
        if not fn:
            raise ValueError(f"Unknown report type: {report_type}")

        try:
            data = fn(
                organization=organization,
                vendor=vendor,
                date_from=date_from,
                date_to=date_to,
            )
            return _sanitize_for_json(data)
        except Exception:
            logger.exception("report.generate_failed | type=%s org=%s", report_type, organization.id)
            raise

    # ── Vendor Compliance Report  ───────────

    def _generate_vendor_compliance_report(self, organization, vendor, date_from=None, date_to=None):
        if not vendor:
            raise ValueError("vendor is required for vendor_compliance_report")

        try:
            return generate_vendor_compliance_report(
                vendor, organization, date_from=date_from, date_to=date_to,
            )
        except Exception:
            logger.exception(
                "report.vendor_compliance_report_failed | vendor=%s org=%s",
                vendor.id, organization.id,
            )
            raise

    # ── Existing report types  ────────

    def _generate_vendor_risk(self, organization, vendor, date_from=None, date_to=None):
        from vendors.models import Document
        from ai_validation.models import VendorRiskProfile, DocumentValidation
        from ai_validation.services.emissions import select_emission_documents

        if not vendor:
            raise ValueError("vendor is required for vendor_risk report")

        try:
            risk_profile = VendorRiskProfile.objects.get(vendor=vendor)
        except VendorRiskProfile.DoesNotExist:
            risk_profile = None

        docs_qs = filter_period(Document.objects.filter(vendor=vendor), date_from, date_to)

        total_docs   = docs_qs.count()
        valid_docs   = docs_qs.filter(status='valid').count()
        flagged_docs = docs_qs.filter(status='flagged').count()
        expired_docs = docs_qs.filter(status='expired').count()

        validations_qs = filter_period(
            DocumentValidation.objects.filter(document__vendor=vendor),
            date_from, date_to, prefix='document__',
        )
        mean_confidence = validations_qs.aggregate(avg=Avg('overall_confidence'))['avg']
        avg_confidence = float(mean_confidence or 0)

        if date_from or date_to:
            selection = select_emission_documents(vendor, date_from=date_from, date_to=date_to)
            total_co2 = float(selection.total_tonnes or 0)
            exceeds   = total_co2 > 0 and total_co2 > _get_threshold(vendor.industry)['high']
        else:
            total_co2 = float(risk_profile.total_co2_emissions or 0) if risk_profile else 0
            exceeds   = risk_profile.exceeds_threshold if risk_profile else False

        risk_factors = []
        if risk_profile:
            if flagged_docs > 0:
                ratio = round((flagged_docs / total_docs) * 100) if total_docs else 0
                risk_factors.append({'name': 'High flagged document ratio', 'impact': f'{ratio}% flagged'})
            if exceeds:
                risk_factors.append({'name': 'Emissions exceed industry threshold', 'impact': 'High'})
            if mean_confidence is not None and avg_confidence < 60:
                risk_factors.append({'name': 'Low AI confidence scores', 'impact': f'avg {round(avg_confidence)}%'})

        return {
            'vendor': {
                'id': str(vendor.id), 'name': vendor.name,
                'industry': vendor.industry.name if vendor.industry else None,
                'country': vendor.country, 'compliance_status': vendor.compliance_status,
            },
            'risk_summary': {
                'overall_score': float(risk_profile.risk_score) if risk_profile and risk_profile.risk_score is not None else None,
                'risk_level':    risk_profile.risk_level if risk_profile else 'unknown',
                'factors':       risk_factors,
            },
            'emissions': {
                'total_co2':         total_co2,
                'unit':              'tonnes CO2e',
                'exceeds_threshold': exceeds,
            },
            'documents': {
                'total': total_docs, 'valid': valid_docs,
                'flagged': flagged_docs, 'expired': expired_docs,
                'avg_confidence': round(avg_confidence, 1),
            },
            'recommendations': self._build_vendor_recommendations(
                risk_profile=risk_profile,
                flagged_docs=flagged_docs,
                expired_docs=expired_docs,
                avg_confidence=None if mean_confidence is None else avg_confidence,
                exceeds=exceeds,
            ),
            'period': _period(date_from, date_to),
        }

    def _build_vendor_recommendations(self, risk_profile, flagged_docs, expired_docs, avg_confidence, exceeds):
        actions = []
        if expired_docs > 0:
            actions.append("Request updated carbon certificates for expired documents")
        if avg_confidence is not None and avg_confidence < 70:
            actions.append("Review flagged documents and request higher quality scans")
        if risk_profile and risk_profile.risk_level in ('high', 'critical'):
            actions.append("Schedule immediate compliance audit")
        if exceeds:
            actions.append("Request emission reduction plan from vendor")
        if not actions:
            actions.append("Continue standard monitoring procedures")
        return actions

    def _generate_compliance_summary(self, organization, vendor=None, date_from=None, date_to=None):
        from vendors.models import Document, Vendor
        from ai_validation.models import VendorRiskProfile

        vendors_qs = Vendor.objects.filter(organization=organization)
        if vendor:
            vendors_qs = vendors_qs.filter(pk=vendor.pk)
        if date_from or date_to:
            uploaded = filter_period(
                Document.objects.filter(vendor__organization=organization), date_from, date_to,
            )
            vendors_qs = vendors_qs.filter(pk__in=uploaded.values('vendor_id'))
        total       = vendors_qs.count()
        compliant   = vendors_qs.filter(compliance_status='compliant').count()
        non_compliant = vendors_qs.filter(compliance_status='non_compliant').count()
        pending     = vendors_qs.filter(compliance_status='pending').count()
        expired_s   = vendors_qs.filter(compliance_status='expired').count()
        high_risk   = VendorRiskProfile.objects.filter(
            vendor__in=vendors_qs, risk_level__in=['high', 'critical']
        ).count()

        vendor_rows = []
        for v in vendors_qs.select_related('industry')[:50]:
            try:
                rp = VendorRiskProfile.objects.get(vendor=v)
            except VendorRiskProfile.DoesNotExist:
                rp = None
            vendor_rows.append({
                'vendor_id': str(v.id), 'name': v.name,
                'industry': v.industry.name if v.industry else None,
                'country': v.country, 'compliance_status': v.compliance_status,
                'risk_level': rp.risk_level if rp else 'unknown',
            })

        return {
            'summary': {
                'total_vendors': total, 'compliant': compliant,
                'non_compliant': non_compliant, 'pending': pending,
                'expired': expired_s, 'high_risk': high_risk,
            },
            'vendors': vendor_rows,
            'period': _period(date_from, date_to),
        }

    def _generate_emissions_overview(self, organization, vendor=None, date_from=None, date_to=None):
        if date_from or date_to:
            rows = self._period_emission_rows(organization, vendor, date_from, date_to)
        else:
            rows = self._current_emission_rows(organization, vendor)
        rows.sort(key=lambda r: r['total_co2'], reverse=True)

        by_industry = {}
        for row in rows:
            entry = by_industry.setdefault(row['industry'] or 'Unknown', [0, 0])
            entry[0] += row['total_co2']
            entry[1] += 1

        return {
            'summary': {
                'total_vendors_with_data': len(rows),
                'total_emissions': round(sum(r['total_co2'] for r in rows), 4),
                'unit': 'tonnes CO2e',
            },
            'vendor_emissions': rows[:20],
            'by_industry': [
                {'industry': name, 'total_co2': round(total, 4), 'vendor_count': count}
                for name, (total, count) in sorted(by_industry.items(), key=lambda i: i[1][0], reverse=True)
            ],
            'period': _period(date_from, date_to),
        }

    def _emission_row(self, vendor, total_co2, risk_level, exceeds):
        return {
            'vendor_id':   str(vendor.id),
            'vendor_name': vendor.name,
            'industry':    vendor.industry.name if vendor.industry else None,
            'total_co2':   float(total_co2),
            'risk_level':  risk_level,
            'exceeds_threshold': exceeds,
        }

    def _current_emission_rows(self, organization, vendor):
        from ai_validation.models import VendorRiskProfile

        profiles_qs = VendorRiskProfile.objects.filter(
            vendor__organization=organization, total_co2_emissions__isnull=False
        ).select_related('vendor', 'vendor__industry')
        if vendor:
            profiles_qs = profiles_qs.filter(vendor=vendor)

        return [
            self._emission_row(p.vendor, p.total_co2_emissions, p.risk_level, p.exceeds_threshold)
            for p in profiles_qs
        ]

    def _period_emission_rows(self, organization, vendor, date_from, date_to):
        from ai_validation.services.emissions import select_organization_emissions
        from vendors.models import Vendor

        selections = select_organization_emissions(organization, date_from=date_from, date_to=date_to)
        vendors_qs = Vendor.objects.filter(
            organization=organization,
            pk__in=[k for k, s in selections.items() if s.total_tonnes is not None],
        ).select_related('industry', 'risk_profile')
        if vendor:
            vendors_qs = vendors_qs.filter(pk=vendor.pk)

        thresholds = {}
        rows = []
        for v in vendors_qs:
            if v.industry_id not in thresholds:
                thresholds[v.industry_id] = _get_threshold(v.industry)['high']
            total   = selections[v.id].total_tonnes
            profile = getattr(v, 'risk_profile', None)
            rows.append(self._emission_row(
                v, total, profile.risk_level if profile else 'unknown',
                float(total) > thresholds[v.industry_id],
            ))
        return rows

    def _generate_document_audit(self, organization, vendor=None, date_from=None, date_to=None):
        from ai_validation.models import DocumentValidation
        from vendors.models import Vendor

        validations_qs = DocumentValidation.objects.filter(document__vendor__organization=organization)
        validations_qs = filter_period(validations_qs, date_from, date_to, prefix='document__')
        vendors_qs = Vendor.objects.filter(organization=organization)
        if vendor:
            validations_qs = validations_qs.filter(document__vendor=vendor)
            vendors_qs = vendors_qs.filter(pk=vendor.pk)

        total      = validations_qs.count()
        completed  = validations_qs.filter(status='completed').count()
        failed     = validations_qs.filter(status='failed').count()
        processing = validations_qs.filter(status='processing').count()
        flagged    = validations_qs.filter(requires_manual_review=True).count()
        auto_approved = completed - flagged if completed >= flagged else 0

        quality = validations_qs.aggregate(
            avg_overall=Avg('overall_confidence'),
            avg_readability=Avg('readability_score'),
            avg_relevance=Avg('relevance_confidence'),
            avg_authenticity=Avg('authenticity_score'),
        )

        def _f(val):
            return round(float(val), 1) if val is not None else 0

        vendor_summaries = []
        for v in vendors_qs[:30]:
            v_qs = validations_qs.filter(document__vendor=v)
            if not v_qs.exists():
                continue
            agg = v_qs.aggregate(avg_conf=Avg('overall_confidence'), total=Count('id'), flagged=Count('id', filter=Q(requires_manual_review=True)))
            vendor_summaries.append({
                'vendor_id': str(v.id), 'vendor_name': v.name,
                'total_validations': agg['total'],
                'flagged': agg['flagged'],
                'avg_confidence': _f(agg['avg_conf']),
            })

        return {
            'validation_summary': {
                'total_validations': total, 'completed': completed,
                'failed': failed, 'processing': processing,
                'flagged_for_review': flagged, 'auto_approved': auto_approved,
                'auto_approval_rate': round((auto_approved / completed) * 100, 1) if completed else 0,
            },
            'quality_metrics': {
                'avg_overall_confidence':  _f(quality['avg_overall']),
                'avg_readability_score':   _f(quality['avg_readability']),
                'avg_relevance_score':     _f(quality['avg_relevance']),
                'avg_authenticity_score':  _f(quality['avg_authenticity']),
            },
            'vendor_summaries': vendor_summaries,
            'period': _period(date_from, date_to),
        }


# ── PDF Exporter ──

class PDFExporter:

    BRAND_GREEN = (26 / 255, 143 / 255, 112 / 255)
    LIGHT_GRAY  = (0.95, 0.95, 0.95)
    MID_GRAY    = (0.6, 0.6, 0.6)

    def export(self, report):
        logger.info("PDFExporter: building report=%s type=%s", report.id, report.report_type)
        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.units import mm
            from reportlab.platypus import SimpleDocTemplate
        except ImportError:
            raise RuntimeError("reportlab is required for PDF export")

        buffer = io.BytesIO()
        doc    = SimpleDocTemplate(
            buffer, pagesize=A4,
            leftMargin=20*mm, rightMargin=20*mm,
            topMargin=20*mm, bottomMargin=20*mm,
        )

        story  = self._build_cover(report) + self._build_body(report)
        doc.build(story, onFirstPage=self._draw_header_footer, onLaterPages=self._draw_header_footer)

        pdf_bytes = buffer.getvalue()
        buffer.close()
        logger.info("PDFExporter: done report=%s size=%d bytes", report.id, len(pdf_bytes))
        return pdf_bytes

    def _cover_period(self, report, style):
        from reportlab.platypus import Paragraph

        if not (report.date_from or report.date_to):
            return []
        start = report.date_from.strftime("%d %b %Y") if report.date_from else "start"
        end = (report.date_to or report.generated_at).strftime("%d %b %Y")
        return [Paragraph(_xml_escape(f"Period: {start} to {end}"), style)]

    def _build_cover(self, report):
        from reportlab.platypus import Paragraph, Spacer, HRFlowable
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib.enums import TA_CENTER

        title_style = ParagraphStyle('CT', fontSize=24, fontName='Helvetica-Bold',
                                     textColor=self._rl_color(self.BRAND_GREEN), alignment=TA_CENTER, spaceAfter=6)
        sub_style   = ParagraphStyle('CS', fontSize=11, fontName='Helvetica',
                                     textColor=self._rl_color(self.MID_GRAY), alignment=TA_CENTER, spaceAfter=4)

        generated_str = report.generated_at.strftime("%d %b %Y, %H:%M") if report.generated_at else '—'
        if report.generated_by:
            generated_by = report.generated_by.full_name or report.generated_by.email
        else:
            generated_by = '—'

        elements = [
            Spacer(1, 30*mm),
            Paragraph(_xml_escape(report.title), title_style),
            Spacer(1, 4*mm),
            Paragraph(_xml_escape(self._report_type_label(report.report_type)), sub_style),
            Paragraph(_xml_escape(f"Generated by {generated_by} on {generated_str}"), sub_style),
            *self._cover_period(report, sub_style),
            Spacer(1, 6*mm),
            HRFlowable(width='100%', thickness=1, color=self._rl_color(self.BRAND_GREEN)),
            Spacer(1, 10*mm),
        ]

        if report.status == 'approved' and report.approved_by:
            approved_str = report.approved_at.strftime("%d %b %Y") if report.approved_at else '—'
            approver     = report.approved_by.full_name or report.approved_by.email
            ap_style     = ParagraphStyle('Ap', fontSize=10, fontName='Helvetica',
                                          textColor=self._rl_color((0.1, 0.6, 0.3)), alignment=TA_CENTER)
            elements.append(Paragraph(_xml_escape(f"Approved by {approver} on {approved_str}"), ap_style))
            elements.append(Spacer(1, 6*mm))

        return elements
    
    def _build_body(self, report):
        builders = {
            'vendor_risk':              self._build_vendor_risk_body,
            'compliance_summary':       self._build_compliance_summary_body,
            'emissions_overview':       self._build_emissions_overview_body,
            'document_audit':           self._build_document_audit_body,
            'vendor_compliance_report': self._build_vendor_compliance_body,
        }
        builder = builders.get(report.report_type)
        if not builder:
            return []
        return builder(report.data)

    def _build_vendor_compliance_body(self, data):
        elements = []
        vendor = data.get('vendor', {})

        elements += self._section_heading("Vendor Overview")
        elements += self._kv_table([
            ("Vendor",             _text(vendor.get('name'))),
            ("Industry",           _text(vendor.get('industry'))),
            ("Country",            _text(vendor.get('country'))),
            ("Compliance Status",  _text(vendor.get('compliance_status')).upper()),
            ("Risk Level",         _text(vendor.get('risk_level')).upper()),
        ])

        regs = data.get('regulatory_applicability', [])
        if regs:
            elements += self._section_heading("Regulatory Applicability")
            headers = ["Regulation", "Requirement", "Deadline"]
            rows    = [[r['regulation'], r['requirement'], r['deadline']] for r in regs]
            elements += self._data_table(headers, rows)

        ev = data.get('emission_verification', {})
        elements += self._section_heading("Document Verification Status")
        elements += self._kv_table([
            ("Total Documents",         str(ev.get('total_documents', 0))),
            ("Valid",                   str(ev.get('valid_documents', 0))),
            ("Flagged for Review",      str(ev.get('flagged_documents', 0))),
            ("Invalid",                 str(ev.get('invalid_documents', 0))),
            ("Expired",                 str(ev.get('expired_documents', 0))),
            ("Avg AI Confidence",       f"{ev.get('average_ai_confidence', 0):.1f}%"),
            ("Reasonable Assurance",    "MET" if ev.get('reasonable_assurance_met') else "NOT MET"),
        ])

        doc_details = ev.get('document_details', [])
        if doc_details:
            elements += self._section_heading("Document Detail")
            headers = ["Document Type", "Status", "Confidence", "CO2", "Assurance"]
            rows    = [
                [
                    d.get('document_type', '—'),
                    d.get('document_status', '—'),
                    f"{d['confidence']:.1f}%" if d.get('confidence') is not None else '—',
                    f"{d['co2_extracted']:,.2f} {d.get('co2_unit') or 'unit unknown'}"
                    if d.get('co2_extracted') is not None else '—',
                    "Met" if d.get('assurance_met') else "Not met",
                ]
                for d in doc_details
            ]
            elements += self._data_table(headers, rows)
            reviewer_reasons = [
                f"{d.get('document_type', '—')}: {reason}"
                for d in doc_details
                # A reviewer reason is the whole string, so only the first part can be one
                for reason in (d.get('flagged_reasons') or [])[:1]
                if reason.startswith(REVIEWER_REASON_PREFIX)
            ]
            if reviewer_reasons:
                elements += self._bullet_list(reviewer_reasons)

        em = data.get('scope_emissions', {})
        elements += self._section_heading("Emission Data")
        elements += self._kv_table([
            ("Total CO2 Emissions",  f"{em.get('total_co2_tonnes', 0):,.2f} tonnes CO2e"),
            ("Risk Score",           _format_score(em.get('risk_score'))),
            ("Exceeds Threshold",    "Yes" if em.get('exceeds_threshold') else "No"),
        ])

        exposure = data.get('regulatory_risk_exposure', [])
        if exposure:
            elements += self._section_heading("Regulatory Risk & Financial Exposure")
            for e in exposure:
                rows = [("Regulation", e.get('regulation', '—')), ("Status", e.get('status', '—'))]
                if e.get('detail'):
                    rows.append(("Detail", e['detail']))
                fe = e.get('financial_exposure') or {}
                if fe.get('eur') is not None:
                    rows.append(("Estimated CBAM Cost (EUR)", f"EUR {fe['eur']:,.2f}"))
                    rows.append(("Estimated CBAM Cost (INR)", f"INR {fe.get('inr', 0):,.2f}"))
                elif fe.get('inr') is not None:
                    rows.append(("Max NGT Penalty", f"INR {fe['inr']:,.0f}"))
                elements += self._kv_table(rows)

        gaps = data.get('compliance_gap_analysis', [])
        if gaps:
            elements += self._section_heading("Compliance Gaps")
            elements += self._bullet_list([self._format_gap(g) for g in gaps])

        elements += self._section_heading("Recommendations")
        elements += self._bullet_list(resolve_recommendations(data) or ["No recommendations"])

        roadmap = data.get('reduction_roadmap')
        if roadmap:
            elements += self._section_heading("CO2 Reduction Roadmap")
            elements += self._kv_table([
                ("Current Emissions",   f"{roadmap.get('current_emissions_tco2e', 0):,.2f} tCO2e"),
                ("Target Emissions",    f"{roadmap.get('target_emissions_tco2e', 0):,.2f} tCO2e"),
                ("Reduction Needed",    f"{roadmap.get('reduction_needed_tco2e', 0):,.2f} tCO2e "
                                        f"({roadmap.get('reduction_needed_pct', 0)}%)"),
            ])
            strategies = roadmap.get('strategies', [])
            if strategies:
                headers = ["Strategy", "Typical Reduction", "Timeframe", "Cost"]
                rows = [
                    [s['strategy'], f"{s['typical_reduction_pct']}%", s['timeframe'], s['cost_level']]
                    for s in strategies
                ]
                elements += self._data_table(headers, rows)

        credit = data.get('carbon_credit_guidance')
        if credit:
            elements += self._section_heading("Carbon Credit Guidance")
            elements += self._kv_table([
                ("Credits Needed",       f"{credit.get('credits_needed_tco2e', 0):,.2f} tCO2e"),
                ("Estimated Cost (USD)", f"${credit.get('estimated_cost_usd_low', 0):,.0f} - "
                                         f"${credit.get('estimated_cost_usd_high', 0):,.0f}"),
                ("Estimated Cost (INR)", f"INR {credit.get('estimated_cost_inr_low', 0):,.0f} - "
                                         f"INR {credit.get('estimated_cost_inr_high', 0):,.0f}"),
            ])

        retention = data.get('vendor_retention')
        if retention:
            elements += self._section_heading("Vendor Retention Recommendation")
            elements += self._kv_table([
                ("Recommendation",   retention.get('recommendation', '—').replace('_', ' ').title()),
                ("Reason",           retention.get('reason', '—')),
                ("Confidence Level", retention.get('confidence_level', '—').title()),
                ("Review Date",      retention.get('review_date', '—')),
            ])

        actions = data.get('action_checklist')
        if actions:
            elements += self._section_heading("Action Checklist")
            headers = ["#", "Action", "Owner", "Urgency"]
            rows = [
                [str(a['priority']), a['action'], a['owner'], a['urgency'].title()]
                for a in actions
            ]
            elements += self._data_table(headers, rows)

        return elements

    def _build_vendor_risk_body(self, data):
        elements = []
        elements += self._section_heading("Risk Summary")
        elements += self._kv_table([
            ("Overall Risk Score", _format_score(data.get('risk_summary', {}).get('overall_score'))),
            ("Risk Level",         data.get('risk_summary', {}).get('risk_level', '—').upper()),
            ("Compliance Status",  data.get('vendor', {}).get('compliance_status', '—')),
        ])
        factors = data.get('risk_summary', {}).get('factors', [])
        if factors:
            elements += self._section_heading("Risk Factors")
            elements += self._bullet_list([f"{f['name']} — {f['impact']}" for f in factors])
        em = data.get('emissions', {})
        elements += self._section_heading("Emissions Data")
        elements += self._kv_table([
            ("Total CO2",          f"{em.get('total_co2', 0):,.1f} {em.get('unit', 'tonnes')}"),
            ("Exceeds Threshold",  "Yes" if em.get('exceeds_threshold') else "No"),
        ])
        docs = data.get('documents', {})
        elements += self._section_heading("Document Status")
        elements += self._kv_table([
            ("Total", str(docs.get('total', 0))), ("Valid", str(docs.get('valid', 0))),
            ("Flagged", str(docs.get('flagged', 0))), ("Expired", str(docs.get('expired', 0))),
            ("Avg AI Confidence", f"{docs.get('avg_confidence', 0)}%"),
        ])
        recs = data.get('recommendations', [])
        if recs:
            elements += self._section_heading("Recommendations")
            elements += self._bullet_list(recs)
        return elements

    def _build_compliance_summary_body(self, data):
        elements = []
        s = data.get('summary', {})
        elements += self._section_heading("Organisation Summary")
        elements += self._kv_table([
            ("Total Vendors", str(s.get('total_vendors', 0))),
            ("Compliant",     str(s.get('compliant', 0))),
            ("Non-Compliant", str(s.get('non_compliant', 0))),
            ("Pending",       str(s.get('pending', 0))),
            ("High / Critical Risk", str(s.get('high_risk', 0))),
        ])
        vendors = data.get('vendors', [])
        if vendors:
            elements += self._section_heading("Vendor Status")
            elements += self._data_table(
                ["Vendor", "Industry", "Compliance", "Risk"],
                [[v['name'], v.get('industry') or '—', v['compliance_status'], v['risk_level']] for v in vendors[:30]],
            )
        return elements

    def _build_emissions_overview_body(self, data):
        elements = []
        s = data.get('summary', {})
        elements += self._section_heading("Emissions Summary")
        elements += self._kv_table([
            ("Vendors with Data", str(s.get('total_vendors_with_data', 0))),
            ("Total Emissions",   f"{s.get('total_emissions', 0):,.1f} {s.get('unit', 'tonnes CO2e')}"),
        ])
        top = data.get('vendor_emissions', [])
        if top:
            elements += self._section_heading("Top Emitters")
            elements += self._data_table(
                ["Rank", "Vendor", "Industry", "CO2 (tonnes)", "Risk"],
                [[str(i+1), v['vendor_name'], v.get('industry') or '—', f"{v['total_co2']:,.1f}", v['risk_level']] for i, v in enumerate(top[:15])],
            )
        return elements

    def _build_document_audit_body(self, data):
        elements = []
        vs = data.get('validation_summary', {})
        elements += self._section_heading("Validation Summary")
        elements += self._kv_table([
            ("Total Validations",    str(vs.get('total_validations', 0))),
            ("Completed",            str(vs.get('completed', 0))),
            ("Auto-Approved",        str(vs.get('auto_approved', 0))),
            ("Flagged for Review",   str(vs.get('flagged_for_review', 0))),
            ("Auto-Approval Rate",   f"{vs.get('auto_approval_rate', 0)}%"),
        ])
        qm = data.get('quality_metrics', {})
        elements += self._section_heading("Quality Metrics")
        elements += self._kv_table([
            ("Avg Overall Confidence",  f"{qm.get('avg_overall_confidence', 0)}%"),
            ("Avg Relevance Score",     f"{qm.get('avg_relevance_score', 0)}%"),
            ("Avg Authenticity Score",  f"{qm.get('avg_authenticity_score', 0)}%"),
        ])
        vs2 = data.get('vendor_summaries', [])
        if vs2:
            elements += self._section_heading("Per-Vendor Summary")
            elements += self._data_table(
                ["Vendor", "Validations", "Flagged", "Avg Confidence"],
                [[v['vendor_name'], str(v['total_validations']), str(v['flagged']), f"{v['avg_confidence']}%"] for v in vs2[:25]],
            )
        return elements

    def _section_heading(self, text):
        from reportlab.platypus import Paragraph, Spacer
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        style = ParagraphStyle('SH', fontSize=13, fontName='Helvetica-Bold',
                               textColor=self._rl_color(self.BRAND_GREEN), spaceBefore=8*mm, spaceAfter=3*mm)
        return [Paragraph(text, style)]

    def _kv_table(self, rows):
        from reportlab.platypus import Table, TableStyle, Spacer
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        if not rows:
            return []
        t = Table([[k, v] for k, v in rows], colWidths=[80*mm, 90*mm])
        t.setStyle(TableStyle([
            ('FONTNAME',       (0,0), (0,-1), 'Helvetica-Bold'),
            ('FONTNAME',       (1,0), (1,-1), 'Helvetica'),
            ('FONTSIZE',       (0,0), (-1,-1), 10),
            ('TEXTCOLOR',      (0,0), (0,-1),  self._rl_color(self.MID_GRAY)),
            ('TOPPADDING',     (0,0), (-1,-1), 5),
            ('BOTTOMPADDING',  (0,0), (-1,-1), 5),
            ('LEFTPADDING',    (0,0), (-1,-1), 8),
            ('GRID',           (0,0), (-1,-1), 0.25, colors.HexColor('#DDDDDD')),
        ]))
        return [t, Spacer(1, 3*mm)]

    def _data_table(self, headers, rows):
        from reportlab.platypus import Table, TableStyle, Spacer
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        if not rows:
            return []
        t = Table([headers] + rows, repeatRows=1)
        t.setStyle(TableStyle([
            ('BACKGROUND',    (0,0), (-1,0),  self._rl_color(self.BRAND_GREEN)),
            ('TEXTCOLOR',     (0,0), (-1,0),  colors.white),
            ('FONTNAME',      (0,0), (-1,0),  'Helvetica-Bold'),
            ('FONTSIZE',      (0,0), (-1,0),  9),
            ('FONTNAME',      (0,1), (-1,-1), 'Helvetica'),
            ('FONTSIZE',      (0,1), (-1,-1), 9),
            ('TOPPADDING',    (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING',   (0,0), (-1,-1), 6),
            ('GRID',          (0,0), (-1,-1), 0.25, colors.HexColor('#DDDDDD')),
        ]))
        return [t, Spacer(1, 4*mm)]

    def _format_gap(self, gap):
        if isinstance(gap, dict):
            title, detail = gap.get('gap'), gap.get('detail')
            return f"{title}: {detail}" if title and detail else (title or detail or '—')
        return str(gap)

    def _bullet_list(self, items):
        from reportlab.platypus import Paragraph, Spacer
        from reportlab.lib.styles import ParagraphStyle
        style = ParagraphStyle('Bullet', fontSize=10, fontName='Helvetica', leftIndent=12, spaceAfter=3)
        elements = [Paragraph(f"• {_xml_escape(str(item))}", style) for item in items]
        elements.append(Spacer(1, 4))
        return elements

    def _draw_header_footer(self, canvas, doc):
        from reportlab.lib.units import mm
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColorRGB(*self.MID_GRAY)
        canvas.drawString(20*mm, 10*mm, f"Page {canvas.getPageNumber()}")
        canvas.drawRightString(doc.pagesize[0] - 20*mm, 10*mm, "CarbonSentry — Confidential")
        canvas.restoreState()

    def _rl_color(self, rgb):
        from reportlab.lib.colors import Color
        return Color(*rgb)

    def _report_type_label(self, rt):
        return {
            'vendor_risk':              'Vendor Risk Report',
            'compliance_summary':       'Compliance Summary',
            'emissions_overview':       'Emissions Overview',
            'document_audit':           'Document Audit Report',
            'vendor_compliance_report': 'Vendor Compliance Report (SEBI BRSR / EU CBAM)',
        }.get(rt, rt.replace('_', ' ').title())