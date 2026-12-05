"""
Structured Report PDF Generator matching PATHLAB required layout.
Uses ReportLab to ensure pixel-perfect rendering across all platforms.
Designed for PRE-PRINTED A4 stationery.
"""
import io
import os
import re
import html
from datetime import datetime
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, KeepTogether, Image
)
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT

def _xml_safe(val) -> str:
    """Strip invalid XML 1.0 control characters and escape HTML entities for ReportLab Paragraph."""
    if val is None:
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(val))
    return html.escape(cleaned)


def safe_p(val, style):
    """Safely escapes text before passing into ReportLab Paragraph to prevent XML parsing crashes & XSS."""
    return Paragraph(_xml_safe(val), style)


class PushToBottom(Spacer):
    """
    A custom Spacer that pushes subsequent flowables to the bottom of the current frame.
    If the remaining space is less than required, it forces a page break so the content
    appears at the bottom of the next page.
    """
    def __init__(self, required_space_for_footer):
        Spacer.__init__(self, 1, 1)
        self.required_space = required_space_for_footer

    def wrap(self, aW, aH):
        availWidth, availHeight = aW, aH
        if availHeight < self.required_space:
            self.height = availHeight  # Force a page break
        else:
            self.height = availHeight - self.required_space
        return (availWidth, self.height)


def _section_heading_flowable(title_text: str, heading_style: ParagraphStyle) -> Table:
    """Centered bold monochrome section heading framed by crisp architectural hairlines."""
    line_style = TableStyle([
        ('LINEBELOW', (0, 0), (0, 0), 0.75, colors.HexColor('#1A1A1A')),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ])
    left_rule = Table([[""]], colWidths=[72], rowHeights=[4])
    left_rule.setStyle(line_style)
    right_rule = Table([[""]], colWidths=[72], rowHeights=[4])
    right_rule.setStyle(line_style)

    heading_row = Table(
        [[left_rule, safe_p(title_text, heading_style), right_rule]],
        colWidths=[76, 371, 76],
    )
    heading_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (0, 0), 'RIGHT'),
        ('ALIGN', (1, 0), (1, 0), 'CENTER'),
        ('ALIGN', (2, 0), (2, 0), 'LEFT'),
        ('TOPPADDING', (0, 0), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    heading_row.keepWithNext = True
    return heading_row


def generate_structured_report_pdf(patient, booked_tests_data, verification_hash: str = "", letterhead_mode: bool = False) -> bytes:
    """
    Generate the official PATHLAB patient diagnostic report PDF
    in a crisp, bold minimal black-and-white clinical layout compatible with
    both pre-printed A4 stationery and digital letterhead delivery.
    """
    buffer = io.BytesIO()

    # A4 = 595.27 x 841.89 points
    # topMargin 140 points clears physical pre-printed stationery header.
    # When letterhead_mode=True (e.g. WhatsApp digital delivery), topMargin is 30 points and digital header is added.
    top_margin = 30 if letterhead_mode else 140
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=36,
        rightMargin=36,
        topMargin=top_margin,
        bottomMargin=100
    )

    styles = getSampleStyleSheet()

    # Minimal Black & White Premium Palette (Crisp solid black ink)
    ink_black = colors.black
    ink_dark = colors.HexColor('#0A0A0B')
    ink_muted = colors.HexColor('#27272A')
    row_alt_bg = colors.HexColor('#FAFAFA')
    abnormal_bg = colors.HexColor('#F1F1F3')
    note_bg = colors.HexColor('#F7F7F8')
    hairline = colors.HexColor('#D4D4D8')
    mid_rule = colors.HexColor('#A1A1AA')

    label_style = ParagraphStyle(
        'DemoLabel',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=11,
        textColor=ink_black
    )

    value_style = ParagraphStyle(
        'DemoValue',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9.2,
        leading=12,
        textColor=ink_black
    )

    value_bold_style = ParagraphStyle(
        'DemoValueBold',
        parent=value_style,
        fontName='Helvetica-Bold',
        fontSize=9.5,
        textColor=ink_black
    )

    test_heading_style = ParagraphStyle(
        'TestHeading',
        parent=styles['Heading2'],
        fontName='Helvetica-Bold',
        fontSize=10.5,
        leading=14,
        textColor=ink_black,
        alignment=TA_CENTER,
        spaceBefore=0,
        spaceAfter=0
    )

    th_style = ParagraphStyle(
        'TableHead',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=11,
        textColor=colors.white
    )

    td_style = ParagraphStyle(
        'TableCellNormal',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=12.5,
        textColor=ink_black
    )

    td_bold_style = ParagraphStyle(
        'TableCellBold',
        parent=td_style,
        fontName='Helvetica-Bold',
        fontSize=9.5,
        textColor=ink_black
    )

    td_ref_style = ParagraphStyle(
        'TableCellRef',
        parent=td_style,
        fontSize=8.7,
        textColor=ink_dark
    )

    end_of_report_style = ParagraphStyle(
        'EndOfReport',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8.5,
        leading=12,
        textColor=ink_black,
        alignment=TA_CENTER,
        spaceBefore=0,
        spaceAfter=0
    )

    story = []

    from backend.app.config import settings
    try:
        from backend.app.core.lab_settings import get_effective_lab_settings
        eff_settings = get_effective_lab_settings()
    except Exception:
        eff_settings = {}
    lab_name = eff_settings.get("lab_name") or getattr(settings, 'LAB_NAME', 'PATHLAB')
    lab_addr = eff_settings.get("lab_address") or getattr(settings, 'LAB_ADDRESS', '')
    lab_phone = eff_settings.get("lab_phone") or getattr(settings, 'LAB_PHONE', '')
    report_footer = (eff_settings.get("report_footer") or "").strip()

    # 0. Digital Pathology Letterhead Header (Included for WhatsApp / Digital delivery)
    if letterhead_mode:
        lab_title_style = ParagraphStyle(
            'LabTitleHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=18,
            leading=22,
            textColor=ink_black,
            alignment=TA_CENTER
        )
        lab_sub_style = ParagraphStyle(
            'LabSubHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8.5,
            leading=11.5,
            textColor=ink_black,
            alignment=TA_CENTER
        )
        lab_info_style = ParagraphStyle(
            'LabInfoLine',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=8,
            leading=11,
            textColor=ink_dark,
            alignment=TA_CENTER
        )

        story.append(Paragraph(_xml_safe(lab_name.upper()), lab_title_style))
        story.append(Spacer(1, 2))
        story.append(Paragraph("ADVANCED CLINICAL PATHOLOGY &amp; DIAGNOSTIC SERVICES", lab_sub_style))
        story.append(Spacer(1, 2))
        contact_parts = [p for p in [lab_addr, f"Contact: {lab_phone}" if lab_phone else ""] if p]
        if contact_parts:
            story.append(Paragraph(_xml_safe("   |   ".join(contact_parts)), lab_info_style))
            story.append(Spacer(1, 1))
        story.append(Paragraph("Govt. Regd. Fully Computerized &amp; Automated Testing Laboratory   |   Open All 7 Days", lab_info_style))
        story.append(Spacer(1, 7))

        # Bold double architectural monochrome rule
        divider = Table([[""], [""]], colWidths=[523], rowHeights=[2.0, 2.5])
        divider.setStyle(TableStyle([
            ('LINEABOVE', (0, 0), (-1, 0), 1.8, ink_black),
            ('LINEBELOW', (0, 1), (-1, 1), 0.5, mid_rule),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ]))
        story.append(divider)
        story.append(Spacer(1, 8))

    # 1. Patient Demographics Block (Exact field order & coordinates preserved)
    gender_str = patient.gender.value[0].upper() + patient.gender.value[1:] if hasattr(patient.gender, 'value') else str(patient.gender).capitalize()
    sample_date_str = patient.sample_date.strftime('%d-%b-%Y') if patient.sample_date else datetime.now().strftime('%d-%b-%Y')
    report_date_str = datetime.now().strftime('%d-%b-%Y')
    doctor_name = f"Dr. {patient.doctor.name}" if hasattr(patient, 'doctor') and patient.doctor else "SELF"

    demo_data = [
        [
            Paragraph("NAME", label_style),
            safe_p(patient.name.upper(), value_bold_style),
            Paragraph("PATIENT ID", label_style),
            safe_p(str(patient.patient_code), value_bold_style)
        ],
        [
            Paragraph("NUMBER", label_style),
            safe_p(patient.mobile or "—", value_style),
            Paragraph("GENDER", label_style),
            safe_p(gender_str, value_style)
        ],
        [
            Paragraph("AGE", label_style),
            safe_p(f"{patient.age} Years", value_style),
            Paragraph("REFERRED BY", label_style),
            safe_p(doctor_name.upper(), value_style)
        ],
        [
            Paragraph("COLLECTION DATE", label_style),
            safe_p(sample_date_str, value_style),
            Paragraph("REPORT DATE", label_style),
            safe_p(report_date_str, value_style)
        ]
    ]

    demo_table = Table(demo_data, colWidths=[98, 163, 95, 167])
    # pyrefly: ignore [bad-argument-type]
    demo_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.white),
        ('BACKGROUND', (0, 0), (-1, 0), row_alt_bg),
        ('LINEABOVE', (0, 0), (-1, 0), 1.6, ink_black),
        ('LINEBELOW', (0, -1), (-1, -1), 1.1, ink_black),
        ('LINEBEFORE', (0, 0), (0, -1), 0.5, mid_rule),
        ('LINEAFTER', (-1, 0), (-1, -1), 0.5, mid_rule),
        ('LINEBELOW', (0, 0), (-1, -2), 0.4, hairline),
        ('LINEAFTER', (1, 0), (1, -1), 0.75, mid_rule),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 5.5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
    ]))
    story.append(demo_table)
    story.append(Spacer(1, 8))

    # 2. Test Results Sections
    col_widths = [190, 110, 110, 113]  # Total 523pt

    for test_group in booked_tests_data:
        story.append(_section_heading_flowable(f"REPORT OF {test_group['test_name'].upper()}", test_heading_style))

        # Check if this test is descriptive / narrative (e.g. imaging, USG, X-ray where unit & reference are empty)
        has_params = bool(test_group["parameters"])
        is_descriptive = has_params and all(
            not (p.get("unit") or "").strip() and not (p.get("reference") or "").strip()
            for p in test_group["parameters"]
        )

        abnormal_row_indices = []
        if is_descriptive:
            desc_widths = [160, 363]  # Total 523pt
            table_rows = [
                [
                    Paragraph("INVESTIGATION / PARAMETER", th_style),
                    Paragraph("OBSERVATIONS / FINDINGS", th_style),
                ]
            ]
            for row_idx, p in enumerate(test_group["parameters"], start=1):
                val_str = p["value"]
                is_abn = bool(p.get("is_abnormal"))
                if is_abn:
                    abnormal_row_indices.append(row_idx)
                table_rows.append([
                    safe_p(p["name"], td_bold_style if is_abn else td_style),
                    safe_p(val_str, td_bold_style if is_abn else td_style),
                ])
            t = Table(table_rows, colWidths=desc_widths, repeatRows=1)
        else:
            table_rows = [
                [
                    Paragraph("INVESTIGATION", th_style),
                    Paragraph("RESULT", th_style),
                    Paragraph("UNIT", th_style),
                    Paragraph("REFERENCE RANGE", th_style)
                ]
            ]

            for row_idx, p in enumerate(test_group["parameters"], start=1):
                val_str = p["value"]
                unit_str = p.get("unit") or ""
                ref_str = p.get("reference") or ""
                is_abn = bool(p.get("is_abnormal"))
                if is_abn:
                    abnormal_row_indices.append(row_idx)

                table_rows.append([
                    safe_p(p["name"], td_bold_style if is_abn else td_style),
                    safe_p(val_str, td_bold_style if is_abn else td_style),
                    safe_p(unit_str, td_ref_style),
                    safe_p(ref_str, td_ref_style)
                ])

            t = Table(table_rows, colWidths=col_widths, repeatRows=1)

        t_style = [
            ('BACKGROUND', (0, 0), (-1, 0), ink_dark),
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LINEABOVE', (0, 0), (-1, 0), 1.0, ink_black),
            ('LINEBELOW', (0, 0), (-1, 0), 1.0, ink_black),
            ('LINEBELOW', (0, -1), (-1, -1), 1.0, ink_black),
            ('TOPPADDING', (0, 0), (-1, 0), 6),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
            ('LEFTPADDING', (0, 0), (-1, -1), 7),
            ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ]
        if len(table_rows) > 1:
            t_style.extend([
                ('TOPPADDING', (0, 1), (-1, -1), 5.5),
                ('BOTTOMPADDING', (0, 1), (-1, -1), 5.5),
            ])
        if len(table_rows) > 2:
            t_style.append(('LINEBELOW', (0, 1), (-1, -2), 0.45, hairline))
        # Subtle monochrome alternating row tint for effortless horizontal scanning
        for row_idx in range(1, len(table_rows)):
            if row_idx in abnormal_row_indices:
                t_style.append(('BACKGROUND', (0, row_idx), (-1, row_idx), abnormal_bg))
            elif row_idx % 2 == 0:
                t_style.append(('BACKGROUND', (0, row_idx), (-1, row_idx), row_alt_bg))

        # pyrefly: ignore [bad-argument-type]
        t.setStyle(TableStyle(t_style))
        story.append(t)

        # Render doctor / staff clinical note if provided
        note = (test_group.get("interpretation_note") or "").strip()
        if note:
            story.append(Spacer(1, 5))
            note_table = Table([[
                Paragraph(f"<b>Remarks / Clinical Note:</b> {_xml_safe(note)}", td_style)
            ]], colWidths=[523])
            note_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), note_bg),
                ('BOX', (0, 0), (-1, -1), 0.6, mid_rule),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
                ('LEFTPADDING', (0, 0), (-1, -1), 8),
                ('RIGHTPADDING', (0, 0), (-1, -1), 8),
            ]))
            story.append(note_table)

    # 3. End of Report Marker (Centered in same position with clean minimal framing)
    story.append(Spacer(1, 14))
    end_rule_style = TableStyle([
        ('LINEBELOW', (0, 0), (0, 0), 0.5, mid_rule),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ])
    er_left = Table([[""]], colWidths=[110], rowHeights=[4])
    er_left.setStyle(end_rule_style)
    er_right = Table([[""]], colWidths=[110], rowHeights=[4])
    er_right.setStyle(end_rule_style)
    end_marker = Table(
        [[er_left, Paragraph("END OF REPORT", end_of_report_style), er_right]],
        colWidths=[186, 151, 186],
    )
    end_marker.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (0, 0), 'RIGHT'),
        ('ALIGN', (1, 0), (1, 0), 'CENTER'),
        ('ALIGN', (2, 0), (2, 0), 'LEFT'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    if verification_hash:
        ver_style = ParagraphStyle(
            'VerificationToken',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=7.2,
            leading=10,
            textColor=ink_muted,
            alignment=TA_CENTER,
            spaceBefore=3,
            spaceAfter=0,
        )
        story.append(safe_p(f"Digital Verification ID: {str(verification_hash)[:24].upper()}", ver_style))

    if letterhead_mode and report_footer:
        footer_text_style = ParagraphStyle(
            'DynamicReportFooter',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=8,
            leading=11,
            textColor=ink_dark,
            alignment=TA_CENTER,
            spaceBefore=4,
            spaceAfter=0
        )
        story.append(safe_p(report_footer, footer_text_style))

    # 4. Final Page Certification Block (Exact positions & names preserved)
    # The space required for the signature block is approximately 80 points.
    story.append(PushToBottom(required_space_for_footer=80))

    # Prepare signature image
    sig_path = os.path.join(os.path.dirname(__file__), "..", "assets", "dr_signature.png")
    sig_flowable = None
    if os.path.exists(sig_path):
        try:
            # The signature must not be huge or tiny. We preserve aspect ratio by setting a fixed height.
            from reportlab.lib.utils import ImageReader
            img_reader = ImageReader(sig_path)
            iw, ih = img_reader.getSize()
            target_height = 30
            target_width = (iw * target_height) / ih
            sig_flowable = Image(sig_path, width=target_width, height=target_height)
            sig_flowable.hAlign = 'CENTER'
        except Exception:
            sig_flowable = Spacer(1, 30)
    else:
        sig_flowable = Spacer(1, 30)

    # Styles for the names and credentials
    name_center_style = ParagraphStyle(
        'NameCenter',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9.5,
        leading=12.5,
        textColor=ink_black,
        alignment=TA_CENTER
    )
    qual_center_style = ParagraphStyle(
        'QualCenter',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=11,
        textColor=ink_muted,
        alignment=TA_CENTER
    )

    sig_rule_style = TableStyle([
        ('LINEABOVE', (0, 0), (0, 0), 0.75, ink_dark),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ])
    left_sig_rule = Table([[""]], colWidths=[125], rowHeights=[1])
    left_sig_rule.setStyle(sig_rule_style)
    left_sig_rule.hAlign = 'CENTER'

    right_sig_rule = Table([[""]], colWidths=[125], rowHeights=[1])
    right_sig_rule.setStyle(sig_rule_style)
    right_sig_rule.hAlign = 'CENTER'

    left_block = [
        left_sig_rule,
        Paragraph("Rajeev Ranjan", name_center_style),
        Paragraph("DMLT", qual_center_style)
    ]

    right_block = [
        sig_flowable,
        right_sig_rule,
        Paragraph("Dr. M. K. Hansda", name_center_style),
        Paragraph("MBBS, CAS", qual_center_style)
    ]

    cert_table = Table([[left_block, right_block]], colWidths=[261, 262])
    cert_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))

    story.append(cert_table)

    # Build PDF
    doc.build(story)
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes
