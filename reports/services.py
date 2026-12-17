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

def _humanize(value, default="—"):
    """'non_compliant' -> 'Non Compliant'; keeps the em dash for empty values."""
    if value is None or value == "":
        return default
    return str(value).replace('_', ' ').strip().title()


class PDFExporter:
    """Renders a Report as an A4 PDF.

    Every table cell is a wrapping Paragraph inside fixed column widths, so long
    text grows the row instead of running into the next column. Section headings
    stay with the content that follows them, table header rows repeat on each
    page, and each page carries the same header band and a "Page X of Y" footer.
    """

    # Palette
    C_BRAND      = '#1A8F70'
    C_BRAND_TINT = '#E8F4F0'
    C_TEXT       = '#1F2933'
    C_MUTED      = '#616E7C'
    C_RULE       = '#D9DEE3'
    C_ZEBRA      = '#F6F8F9'
    C_LABEL_BG   = '#F1F4F6'

    STATUS_COLORS = {
        'critical': '#B42318', 'high': '#C4320A', 'non compliant': '#B42318',
        'not met': '#B42318', 'expired': '#B42318', 'invalid': '#B42318',
        'flagged': '#B54708', 'medium': '#B54708', 'pending': '#B54708',
        'at risk': '#B54708', 'yes': '#B42318',
        'low': '#027A48', 'compliant': '#027A48', 'met': '#027A48', 'valid': '#027A48',
        'approved': '#027A48', 'no': '#027A48',
    }

    PAGE_MARGIN_X = 18   # mm
    PAGE_TOP      = 28   # mm, leaves room for the header band
    PAGE_BOTTOM   = 22   # mm, leaves room for the footer

    def __init__(self):
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm

        self._frame_width = A4[0] - 2 * self.PAGE_MARGIN_X * mm
        self._init_styles()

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
            leftMargin=self.PAGE_MARGIN_X*mm, rightMargin=self.PAGE_MARGIN_X*mm,
            topMargin=self.PAGE_TOP*mm, bottomMargin=self.PAGE_BOTTOM*mm,
            title=report.title, author="CarbonSentry",
            subject=self._report_type_label(report.report_type),
        )
        story = self._build_cover(report) + self._build_body(report)
        doc.build(story, canvasmaker=self._canvas_maker(report))

        pdf_bytes = buffer.getvalue()
        buffer.close()
        logger.info("PDFExporter: done report=%s size=%d bytes", report.id, len(pdf_bytes))
        return pdf_bytes

    # ── Styles ──

    def _init_styles(self):
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_RIGHT
        from reportlab.lib.styles import ParagraphStyle

        text, muted, brand = (colors.HexColor(c) for c in (self.C_TEXT, self.C_MUTED, self.C_BRAND))
        base = ParagraphStyle('Base', fontName='Helvetica', fontSize=9.5, leading=13, textColor=text)
        self.styles = {
            'title':     ParagraphStyle('Title', parent=base, fontName='Helvetica-Bold',
                                        fontSize=20, leading=25, spaceAfter=2),
            'subtitle':  ParagraphStyle('Subtitle', parent=base, fontSize=11, leading=15,
                                        textColor=brand, spaceAfter=10),
            'section':   ParagraphStyle('Section', parent=base, fontName='Helvetica-Bold',
                                        fontSize=12, leading=15, textColor=brand),
            'subsection': ParagraphStyle('Subsection', parent=base, fontName='Helvetica-Bold',
                                         fontSize=10, leading=13, spaceBefore=4, spaceAfter=4),
            'label':     ParagraphStyle('Label', parent=base, fontName='Helvetica-Bold',
                                        fontSize=9, leading=12, textColor=muted),
            'cell':      ParagraphStyle('Cell', parent=base, fontSize=8.5, leading=11),
            'cell_r':    ParagraphStyle('CellR', parent=base, fontSize=8.5, leading=11, alignment=TA_RIGHT),
            'head':      ParagraphStyle('Head', parent=base, fontName='Helvetica-Bold', fontSize=8.5,
                                        leading=11, textColor=colors.white),
            'head_r':    ParagraphStyle('HeadR', parent=base, fontName='Helvetica-Bold', fontSize=8.5,
                                        leading=11, textColor=colors.white, alignment=TA_RIGHT),
            'value':     ParagraphStyle('Value', parent=base, fontSize=9.5, leading=13),
            # Hanging indent: wrapped lines line up under the text, not the bullet
            'bullet':    ParagraphStyle('Bullet', parent=base, leftIndent=14, firstLineIndent=-8,
                                        spaceAfter=3),
            'kpi_value': ParagraphStyle('KpiValue', parent=base, fontName='Helvetica-Bold',
                                        fontSize=13, leading=17, textColor=brand),
            'kpi_label': ParagraphStyle('KpiLabel', parent=base, fontSize=8, leading=10, textColor=muted),
            'approved':  ParagraphStyle('Approved', parent=base, fontName='Helvetica-Bold',
                                        textColor=colors.HexColor('#027A48')),
        }

    def _p(self, value, style='cell', colored=False):
        """Escaped, wrapping paragraph. colored=True tints known status words."""
        from reportlab.platypus import Paragraph

        text = _xml_escape(_text(value))
        if colored:
            color = self.STATUS_COLORS.get(str(value).strip().lower().replace('_', ' '))
            if color:
                text = f'<font color="{color}"><b>{text}</b></font>'
        return Paragraph(text, self.styles[style])

    # ── Page decoration (header band, footer, Page X of Y) ──

    def _canvas_maker(self, report):
        from reportlab.pdfgen.canvas import Canvas

        exporter = self
        org_name = getattr(report.organization, 'name', '') or ''
        type_label = self._report_type_label(report.report_type)
        generated = report.generated_at.strftime("%d %b %Y") if report.generated_at else ''

        class NumberedCanvas(Canvas):
            """Buffers pages so the footer can print the total page count."""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._saved_pages = []

            def showPage(self):
                self._saved_pages.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                total = len(self._saved_pages)
                for state in self._saved_pages:
                    self.__dict__.update(state)
                    exporter._draw_page_decor(self, total, org_name, type_label, generated)
                    super().showPage()
                super().save()

        return NumberedCanvas

    def _draw_page_decor(self, canvas, total_pages, org_name, type_label, generated):
        from reportlab.lib import colors
        from reportlab.lib.units import mm

        width, height = canvas._pagesize
        left, right = self.PAGE_MARGIN_X*mm, width - self.PAGE_MARGIN_X*mm

        canvas.saveState()

        # Header: brand bar, wordmark, report type
        canvas.setFillColor(colors.HexColor(self.C_BRAND))
        canvas.rect(0, height - 4*mm, width, 4*mm, stroke=0, fill=1)
        canvas.setFont('Helvetica-Bold', 11)
        canvas.drawString(left, height - 13*mm, "CarbonSentry")
        canvas.setFont('Helvetica', 8.5)
        canvas.setFillColor(colors.HexColor(self.C_MUTED))
        canvas.drawRightString(right, height - 13*mm, self._fit(canvas, type_label, 'Helvetica', 8.5, 110*mm))
        canvas.setStrokeColor(colors.HexColor(self.C_RULE))
        canvas.setLineWidth(0.6)
        canvas.line(left, height - 16*mm, right, height - 16*mm)

        # Footer: rule, organisation on the left, generated date and page count on the right
        canvas.line(left, 15*mm, right, 15*mm)
        canvas.setFont('Helvetica', 7.5)
        footer_right = f"Page {canvas.getPageNumber()} of {total_pages}"
        if generated:
            footer_right = f"Generated {generated}   |   {footer_right}"
        canvas.drawRightString(right, 10*mm, footer_right)
        footer_left = f"{org_name} · Confidential" if org_name else "Confidential"
        room = (right - left) - canvas.stringWidth(footer_right, 'Helvetica', 7.5) - 8*mm
        canvas.drawString(left, 10*mm, self._fit(canvas, footer_left, 'Helvetica', 7.5, room))

        canvas.restoreState()

    @staticmethod
    def _fit(canvas, text, font, size, max_width):
        """Truncate text with an ellipsis so header/footer strings never collide."""
        if canvas.stringWidth(text, font, size) <= max_width:
            return text
        while text and canvas.stringWidth(text + '…', font, size) > max_width:
            text = text[:-1]
        return text.rstrip() + '…'

    # ── Cover block ──

    def _cover_period(self, report):
        if not (report.date_from or report.date_to):
            return "All time"
        start = report.date_from.strftime("%d %b %Y") if report.date_from else "Start"
        end = (report.date_to or report.generated_at).strftime("%d %b %Y")
        return f"{start} to {end}"

    def _build_cover(self, report):
        from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
        from reportlab.lib import colors
        from reportlab.lib.units import mm

        generated_str = report.generated_at.strftime("%d %b %Y, %H:%M") if report.generated_at else '—'
        if report.generated_by:
            generated_by = report.generated_by.full_name or report.generated_by.email
        else:
            generated_by = '—'
        vendor_name = report.vendor.name if report.vendor_id and report.vendor else None

        meta = [
            ("Organisation", getattr(report.organization, 'name', None)),
            ("Report period", self._cover_period(report)),
            ("Vendor", vendor_name) if vendor_name else ("Report status", report.get_status_display()),
            ("Generated", f"{generated_by}, {generated_str}"),
        ]
        if vendor_name:
            meta.append(("Report status", report.get_status_display()))

        # Two label/value pairs per row
        rows = []
        for i in range(0, len(meta), 2):
            row = []
            for label, value in meta[i:i+2]:
                row += [self._p(label, 'label'), self._p(value, 'cell')]
            row += [''] * (4 - len(row))
            rows.append(row)

        w = self._frame_width
        table = Table(rows, colWidths=[0.15*w, 0.35*w, 0.15*w, 0.35*w])
        table.setStyle(TableStyle([
            ('BACKGROUND',    (0, 0), (-1, -1), colors.HexColor(self.C_LABEL_BG)),
            ('VALIGN',        (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING',    (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('LEFTPADDING',   (0, 0), (-1, -1), 7),
            ('RIGHTPADDING',  (0, 0), (-1, -1), 7),
            ('LINEABOVE',     (0, 0), (-1, 0), 1.5, colors.HexColor(self.C_BRAND)),
        ]))

        elements = [
            Paragraph(_xml_escape(report.title), self.styles['title']),
            Paragraph(_xml_escape(self._report_type_label(report.report_type)), self.styles['subtitle']),
            table,
        ]

        if report.status == 'approved' and report.approved_by:
            approved_str = report.approved_at.strftime("%d %b %Y") if report.approved_at else '—'
            approver     = report.approved_by.full_name or report.approved_by.email
            elements += [
                Spacer(1, 3*mm),
                Paragraph(_xml_escape(f"Approved by {approver} on {approved_str}"), self.styles['approved']),
            ]

        elements.append(Spacer(1, 2*mm))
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
        return builder(report.data or {})

    # ── Report bodies ──

    def _build_vendor_compliance_body(self, data):
        elements = []
        vendor = data.get('vendor', {})
        em = data.get('scope_emissions', {})
        ev = data.get('emission_verification', {})

        elements += self._kpi_row([
            ("Risk score",        _format_score(em.get('risk_score'))),
            ("Risk level",        _humanize(vendor.get('risk_level'))),
            ("Total emissions",   f"{em.get('total_co2_tonnes', 0):,.0f} tCO2e"),
            ("Avg AI confidence", f"{ev.get('average_ai_confidence', 0):.1f}%"),
        ])

        elements += self._section_heading("Vendor Overview")
        elements += self._kv_table([
            ("Vendor",             vendor.get('name')),
            ("Industry",           vendor.get('industry')),
            ("Country",            vendor.get('country')),
            ("Compliance Status",  _humanize(vendor.get('compliance_status'))),
            ("Risk Level",         _humanize(vendor.get('risk_level'))),
        ])

        regs = data.get('regulatory_applicability', [])
        if regs:
            elements += self._section_heading("Regulatory Applicability")
            elements += self._data_table(
                ["Regulation", "Requirement", "Deadline"],
                [[r.get('regulation'), r.get('requirement'), r.get('deadline')] for r in regs],
                widths=[3, 6, 2],
            )

        elements += self._section_heading("Document Verification Status")
        elements += self._kv_table([
            ("Total Documents",         str(ev.get('total_documents', 0))),
            ("Valid",                   str(ev.get('valid_documents', 0))),
            ("Flagged for Review",      str(ev.get('flagged_documents', 0))),
            ("Invalid",                 str(ev.get('invalid_documents', 0))),
            ("Expired",                 str(ev.get('expired_documents', 0))),
            ("Avg AI Confidence",       f"{ev.get('average_ai_confidence', 0):.1f}%"),
            ("Reasonable Assurance",    "Met" if ev.get('reasonable_assurance_met') else "Not met"),
        ])

        doc_details = ev.get('document_details', [])
        if doc_details:
            elements += self._section_heading("Document Detail")
            rows = [
                [
                    d.get('document_type'),
                    _humanize(d.get('document_status')),
                    f"{d['confidence']:.1f}%" if d.get('confidence') is not None else None,
                    f"{d['co2_extracted']:,.2f} {d.get('co2_unit') or 'unit unknown'}"
                    if d.get('co2_extracted') is not None else None,
                    "Met" if d.get('assurance_met') else "Not met",
                ]
                for d in doc_details
            ]
            elements += self._data_table(
                ["Document Type", "Status", "Confidence", "CO2", "Assurance"], rows,
                widths=[3.2, 1.8, 1.5, 2.5, 1.5], right_align=(2, 3), colored=(1, 4),
            )
            reviewer_reasons = [
                f"{d.get('document_type', '—')}: {reason}"
                for d in doc_details
                # A reviewer reason is the whole string, so only the first part can be one
                for reason in (d.get('flagged_reasons') or [])[:1]
                if reason.startswith(REVIEWER_REASON_PREFIX)
            ]
            if reviewer_reasons:
                elements += self._subheading("Reviewer notes")
                elements += self._bullet_list(reviewer_reasons)

        elements += self._section_heading("Emission Data")
        elements += self._kv_table([
            ("Total CO2 Emissions",  f"{em.get('total_co2_tonnes', 0):,.2f} tonnes CO2e"),
            ("Risk Score",           _format_score(em.get('risk_score'))),
            ("Exceeds Threshold",    "Yes" if em.get('exceeds_threshold') else "No"),
        ], colored_values=True)

        exposure = data.get('regulatory_risk_exposure', [])
        if exposure:
            elements += self._section_heading("Regulatory Risk & Financial Exposure")
            for e in exposure:
                rows = [("Status", _humanize(e.get('status')))]
                if e.get('detail'):
                    rows.append(("Detail", e['detail']))
                fe = e.get('financial_exposure') or {}
                if fe.get('eur') is not None:
                    rows.append(("Estimated CBAM Cost (EUR)", f"EUR {fe['eur']:,.2f}"))
                    rows.append(("Estimated CBAM Cost (INR)", f"INR {fe.get('inr', 0):,.2f}"))
                elif fe.get('inr') is not None:
                    rows.append(("Max NGT Penalty", f"INR {fe['inr']:,.0f}"))
                elements += self._subheading(_text(e.get('regulation')))
                elements += self._kv_table(rows, colored_values=True)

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
                elements += self._subheading("Reduction strategies")
                elements += self._data_table(
                    ["Strategy", "Typical Reduction", "Timeframe", "Cost"],
                    [
                        [s.get('strategy'), f"{s.get('typical_reduction_pct', 0)}%",
                         s.get('timeframe'), _humanize(s.get('cost_level'))]
                        for s in strategies
                    ],
                    widths=[5, 2, 2, 1.5], right_align=(1,),
                )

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
                ("Recommendation",   _humanize(retention.get('recommendation'))),
                ("Reason",           retention.get('reason')),
                ("Confidence Level", _humanize(retention.get('confidence_level'))),
                ("Review Date",      retention.get('review_date')),
            ])

        actions = data.get('action_checklist')
        if actions:
            elements += self._section_heading("Action Checklist")
            elements += self._data_table(
                ["#", "Action", "Owner", "Urgency"],
                [
                    [str(a.get('priority', '')), a.get('action'), a.get('owner'), _humanize(a.get('urgency'))]
                    for a in actions
                ],
                widths=[0.6, 6, 2.5, 1.4], colored=(3,),
            )

        return elements

    def _build_vendor_risk_body(self, data):
        elements = []
        vendor = data.get('vendor', {})
        risk = data.get('risk_summary', {})
        em = data.get('emissions', {})
        docs = data.get('documents', {})

        elements += self._kpi_row([
            ("Risk score",      _format_score(risk.get('overall_score'))),
            ("Risk level",      _humanize(risk.get('risk_level'))),
            ("Total CO2",       f"{em.get('total_co2', 0):,.0f} tCO2e"),
            ("Documents",       str(docs.get('total', 0))),
        ])

        elements += self._section_heading("Vendor Overview")
        elements += self._kv_table([
            ("Vendor",             vendor.get('name')),
            ("Industry",           vendor.get('industry')),
            ("Country",            vendor.get('country')),
            ("Compliance Status",  _humanize(vendor.get('compliance_status'))),
        ])

        elements += self._section_heading("Risk Summary")
        elements += self._kv_table([
            ("Overall Risk Score", _format_score(risk.get('overall_score'))),
            ("Risk Level",         _humanize(risk.get('risk_level'))),
        ], colored_values=True)
        factors = risk.get('factors', [])
        if factors:
            elements += self._subheading("Risk factors")
            elements += self._data_table(
                ["Factor", "Impact"],
                [[f.get('name'), f.get('impact')] for f in factors],
                widths=[6, 3],
            )

        elements += self._section_heading("Emissions Data")
        elements += self._kv_table([
            ("Total CO2",          f"{em.get('total_co2', 0):,.1f} {em.get('unit', 'tonnes')}"),
            ("Exceeds Threshold",  "Yes" if em.get('exceeds_threshold') else "No"),
        ], colored_values=True)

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
        elements += self._kpi_row([
            ("Total vendors",        str(s.get('total_vendors', 0))),
            ("Compliant",            str(s.get('compliant', 0))),
            ("Non-compliant",        str(s.get('non_compliant', 0))),
            ("High / critical risk", str(s.get('high_risk', 0))),
        ])
        elements += self._section_heading("Organisation Summary")
        elements += self._kv_table([
            ("Total Vendors", str(s.get('total_vendors', 0))),
            ("Compliant",     str(s.get('compliant', 0))),
            ("Non-Compliant", str(s.get('non_compliant', 0))),
            ("Pending",       str(s.get('pending', 0))),
            ("Expired",       str(s.get('expired', 0))),
            ("High / Critical Risk", str(s.get('high_risk', 0))),
        ])
        vendors = data.get('vendors', [])
        if vendors:
            elements += self._section_heading("Vendor Status")
            elements += self._data_table(
                ["Vendor", "Industry", "Country", "Compliance", "Risk"],
                [
                    [v.get('name'), v.get('industry'), v.get('country'),
                     _humanize(v.get('compliance_status')), _humanize(v.get('risk_level'))]
                    for v in vendors[:30]
                ],
                widths=[3.5, 2.5, 1.8, 2, 1.4], colored=(3, 4),
            )
        return elements

    def _build_emissions_overview_body(self, data):
        elements = []
        s = data.get('summary', {})
        unit = s.get('unit', 'tonnes CO2e')
        elements += self._kpi_row([
            ("Vendors with data", str(s.get('total_vendors_with_data', 0))),
            ("Total emissions",   f"{s.get('total_emissions', 0):,.0f} tCO2e"),
        ])
        elements += self._section_heading("Emissions Summary")
        elements += self._kv_table([
            ("Vendors with Data", str(s.get('total_vendors_with_data', 0))),
            ("Total Emissions",   f"{s.get('total_emissions', 0):,.1f} {unit}"),
        ])
        top = data.get('vendor_emissions', [])
        if top:
            elements += self._section_heading("Top Emitters")
            elements += self._data_table(
                ["Rank", "Vendor", "Industry", "CO2 (tonnes)", "Exceeds", "Risk"],
                [
                    [str(i + 1), v.get('vendor_name'), v.get('industry'),
                     f"{v.get('total_co2', 0):,.1f}",
                     "Yes" if v.get('exceeds_threshold') else "No",
                     _humanize(v.get('risk_level'))]
                    for i, v in enumerate(top[:15])
                ],
                widths=[0.8, 3.5, 2.5, 2, 1.2, 1.4], right_align=(0, 3), colored=(4, 5),
            )
        industries = data.get('by_industry', [])
        if industries:
            elements += self._section_heading("Emissions by Industry")
            elements += self._data_table(
                ["Industry", "Vendors", "CO2 (tonnes)"],
                [
                    [i.get('industry'), str(i.get('vendor_count', 0)), f"{i.get('total_co2', 0):,.1f}"]
                    for i in industries
                ],
                widths=[5, 2, 3], right_align=(1, 2),
            )
        return elements

    def _build_document_audit_body(self, data):
        elements = []
        vs = data.get('validation_summary', {})
        qm = data.get('quality_metrics', {})
        elements += self._kpi_row([
            ("Validations",        str(vs.get('total_validations', 0))),
            ("Auto-approval rate", f"{vs.get('auto_approval_rate', 0)}%"),
            ("Flagged for review", str(vs.get('flagged_for_review', 0))),
            ("Avg confidence",     f"{qm.get('avg_overall_confidence', 0)}%"),
        ])
        elements += self._section_heading("Validation Summary")
        elements += self._kv_table([
            ("Total Validations",    str(vs.get('total_validations', 0))),
            ("Completed",            str(vs.get('completed', 0))),
            ("Failed",               str(vs.get('failed', 0))),
            ("Processing",           str(vs.get('processing', 0))),
            ("Auto-Approved",        str(vs.get('auto_approved', 0))),
            ("Flagged for Review",   str(vs.get('flagged_for_review', 0))),
            ("Auto-Approval Rate",   f"{vs.get('auto_approval_rate', 0)}%"),
        ])
        elements += self._section_heading("Quality Metrics")
        elements += self._kv_table([
            ("Avg Overall Confidence",  f"{qm.get('avg_overall_confidence', 0)}%"),
            ("Avg Readability Score",   f"{qm.get('avg_readability_score', 0)}%"),
            ("Avg Relevance Score",     f"{qm.get('avg_relevance_score', 0)}%"),
            ("Avg Authenticity Score",  f"{qm.get('avg_authenticity_score', 0)}%"),
        ])
        vs2 = data.get('vendor_summaries', [])
        if vs2:
            elements += self._section_heading("Per-Vendor Summary")
            elements += self._data_table(
                ["Vendor", "Validations", "Flagged", "Avg Confidence"],
                [
                    [v.get('vendor_name'), str(v.get('total_validations', 0)),
                     str(v.get('flagged', 0)), f"{v.get('avg_confidence', 0)}%"]
                    for v in vs2[:25]
                ],
                widths=[4.5, 1.8, 1.5, 2], right_align=(1, 2, 3),
            )
        return elements

    # ── Building blocks ──

    def _section_heading(self, text):
        from reportlab.platypus import CondPageBreak, Paragraph, Table, TableStyle, Spacer
        from reportlab.lib import colors
        from reportlab.lib.units import mm

        heading = Table([[Paragraph(_xml_escape(text), self.styles['section'])]], colWidths=[self._frame_width])
        heading.setStyle(TableStyle([
            ('LINEBELOW',     (0, 0), (-1, -1), 0.8, colors.HexColor(self.C_BRAND)),
            ('LEFTPADDING',   (0, 0), (-1, -1), 0),
            ('RIGHTPADDING',  (0, 0), (-1, -1), 0),
            ('TOPPADDING',    (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        # Start a new page rather than leave a heading with no room for content under it
        return [CondPageBreak(35*mm), Spacer(1, 6*mm), heading, Spacer(1, 3*mm)]

    def _subheading(self, text):
        from reportlab.platypus import CondPageBreak, Paragraph
        from reportlab.lib.units import mm
        return [CondPageBreak(25*mm), Paragraph(_xml_escape(text), self.styles['subsection'])]

    def _kpi_row(self, items):
        """A strip of headline figures shown above the first section."""
        from reportlab.platypus import Table, TableStyle, Spacer
        from reportlab.lib import colors
        from reportlab.lib.units import mm

        if not items:
            return []
        gap = 3*mm
        col = (self._frame_width - gap * (len(items) - 1)) / len(items)
        cells, widths = [], []
        for i, (label, value) in enumerate(items):
            if i:
                cells.append('')
                widths.append(gap)
            cells.append([self._p(value, 'kpi_value'), self._p(label, 'kpi_label')])
            widths.append(col)

        table = Table([cells], colWidths=widths)
        style = [
            ('VALIGN',        (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING',    (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
            ('LEFTPADDING',   (0, 0), (-1, -1), 8),
            ('RIGHTPADDING',  (0, 0), (-1, -1), 6),
        ]
        for c in range(0, len(cells), 2):
            style += [
                ('BACKGROUND', (c, 0), (c, 0), colors.HexColor(self.C_BRAND_TINT)),
                ('LINEBEFORE', (c, 0), (c, 0), 2.5, colors.HexColor(self.C_BRAND)),
            ]
        table.setStyle(TableStyle(style))
        return [Spacer(1, 5*mm), table]

    def _kv_table(self, rows, colored_values=False):
        from reportlab.platypus import Table, TableStyle
        from reportlab.lib import colors
        from reportlab.lib.units import mm

        if not rows:
            return []
        label_w = 60*mm
        data = [[self._p(k, 'label'), self._p(v, 'value', colored=colored_values)] for k, v in rows]
        t = Table(data, colWidths=[label_w, self._frame_width - label_w])
        t.setStyle(TableStyle([
            ('BACKGROUND',     (0, 0), (0, -1), colors.HexColor(self.C_LABEL_BG)),
            ('VALIGN',         (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING',     (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING',  (0, 0), (-1, -1), 4),
            ('LEFTPADDING',    (0, 0), (-1, -1), 7),
            ('RIGHTPADDING',   (0, 0), (-1, -1), 7),
            ('LINEBELOW',      (0, 0), (-1, -1), 0.4, colors.HexColor(self.C_RULE)),
            ('LINEABOVE',      (0, 0), (-1, 0), 0.4, colors.HexColor(self.C_RULE)),
        ]))
        return [t]

    def _data_table(self, headers, rows, widths=None, right_align=(), colored=()):
        """Full-width table. widths are relative weights per column; every cell wraps."""
        from reportlab.platypus import Table, TableStyle
        from reportlab.lib import colors

        if not rows:
            return []
        weights = widths or [1] * len(headers)
        total = float(sum(weights))
        col_widths = [self._frame_width * w / total for w in weights]

        head = [self._p(h, 'head_r' if i in right_align else 'head') for i, h in enumerate(headers)]
        body = [
            [
                self._p(cell, 'cell_r' if i in right_align else 'cell', colored=i in colored)
                for i, cell in enumerate(row)
            ]
            for row in rows
        ]

        t = Table([head] + body, colWidths=col_widths, repeatRows=1)
        style = [
            ('BACKGROUND',    (0, 0), (-1, 0), colors.HexColor(self.C_BRAND)),
            ('VALIGN',        (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING',    (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LEFTPADDING',   (0, 0), (-1, -1), 6),
            ('RIGHTPADDING',  (0, 0), (-1, -1), 6),
            ('LINEBELOW',     (0, 1), (-1, -1), 0.4, colors.HexColor(self.C_RULE)),
        ]
        for r in range(2, len(body) + 1, 2):
            style.append(('BACKGROUND', (0, r), (-1, r), colors.HexColor(self.C_ZEBRA)))
        t.setStyle(TableStyle(style))
        return [t]

    def _format_gap(self, gap):
        if isinstance(gap, dict):
            title, detail = gap.get('gap'), gap.get('detail')
            return f"{title}: {detail}" if title and detail else (title or detail or '—')
        return str(gap)

    def _bullet_list(self, items):
        from reportlab.platypus import Paragraph
        style = self.styles['bullet']
        return [Paragraph(f"• {_xml_escape(str(item))}", style) for item in items]

    def _report_type_label(self, rt):
        return {
            'vendor_risk':              'Vendor Risk Report',
            'compliance_summary':       'Compliance Summary',
            'emissions_overview':       'Emissions Overview',
            'document_audit':           'Document Audit Report',
            'vendor_compliance_report': 'Vendor Compliance Report (SEBI BRSR / EU CBAM)',
        }.get(rt, rt.replace('_', ' ').title())
