"""
Corporate & Government Bulk Invoicing PDF Generator.
Engineered using ReportLab Flowables & Platypus.
Minimalist, high-readability Black & White clinical/accounting design.
Supports dynamic live lab settings, multi-page item tables, automated Indian Rupee words,
computer-generated invoice declaration, payment settlement receipts, and audit verification.
"""
import io
import os
import html
from decimal import Decimal
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether
)
from reportlab.pdfgen import canvas

from backend.app.config import settings
from backend.app.core.currency_words import amount_to_words_inr
from backend.app.core.crypto_vault import decrypt_vault_text


def _safe_str(val) -> str:
    if val is None:
        return ""
    cleaned = "".join(
        ch
        for ch in str(val)
        if ch in ("\t", "\n", "\r")
        or (0x20 <= ord(ch) != 0x7F and not (0xD800 <= ord(ch) <= 0xDFFF))
    )
    return html.escape(cleaned)


def _fmt_money(val) -> str:
    if val is None:
        return "0.00"
    try:
        dec = Decimal(str(val))
        return f"{dec:,.2f}"
    except Exception:
        return _safe_str(val)


class NumberedCanvas(canvas.Canvas):
    """Two-pass canvas for dynamic 'Page X of Y' footer numbering in pure black & white."""
    def __init__(self, *args, lab_name: str = "PATHLAB", **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []
        self._lab_name = (lab_name or "PATHLAB").upper()

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def draw_page_number(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 7.5)
        self.setFillColor(colors.HexColor("#333333"))
        text = f"Page {self._pageNumber} of {page_count}"
        self.drawRightString(A4[0] - 36, 18, text)
        footer_note = f"{self._lab_name}  |  Official Computer-Generated Commercial Tax Invoice"
        self.drawString(36, 18, footer_note)
        self.setStrokeColor(colors.HexColor("#444444"))
        self.setLineWidth(0.5)
        self.line(36, 27, A4[0] - 36, 27)
        self.restoreState()


def generate_corporate_invoice_pdf(invoice, lab_settings: dict = None) -> bytes:
    """
    Generates official A4 commercial invoice PDF for corporate & government billing.
    Pure Minimal Black & White layout optimized for formal accounting and laser printing.
    Dynamically loads effective lab settings if not explicitly passed.
    Returns bytes buffer.
    """
    if not lab_settings:
        try:
            from backend.app.core.lab_settings import get_effective_lab_settings
            lab_settings = get_effective_lab_settings()
        except Exception:
            lab_settings = {}

    lab_name = (lab_settings.get("lab_name") or getattr(settings, 'LAB_NAME', None) or "PATHLAB").strip()
    lab_address = (lab_settings.get("lab_address") or getattr(settings, 'LAB_ADDRESS', None) or "NEAR, PUSHPANJALI MOTORS, PIRPAINDI ROAD, GODDA 814133 JHARKHAND").strip()
    lab_phone = (lab_settings.get("lab_phone") or getattr(settings, 'LAB_PHONE', None) or "9934527801").strip()
    lab_gstin = (lab_settings.get("lab_gstin") or getattr(settings, 'LAB_GSTIN', None) or "").strip()
    lab_upi = (lab_settings.get("lab_upi_vpa") or getattr(settings, 'LAB_UPI_VPA', None) or "kunal90069@ptsbi").strip()
    lab_email = (getattr(settings, 'MAIL_FROM', None) or "accounts@akritidc.in").strip()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()

    # Minimal Black & White Color Palette
    c_black = colors.black
    c_charcoal = colors.HexColor("#1A1A1A")
    c_muted = colors.HexColor("#444444")
    c_light_header = colors.HexColor("#F2F2F2")
    c_border = colors.HexColor("#CCCCCC")
    c_dark_border = colors.black

    # Typography styles
    header_title_style = ParagraphStyle(
        "LabTitleBW",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=16,
        leading=20,
        textColor=c_black,
        alignment=TA_LEFT
    )

    header_sub_style = ParagraphStyle(
        "LabSubBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=11.5,
        textColor=c_muted,
        alignment=TA_LEFT
    )

    inv_badge_style = ParagraphStyle(
        "InvBadgeBW",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=15,
        leading=18,
        textColor=c_black,
        alignment=TA_RIGHT
    )

    inv_meta_style = ParagraphStyle(
        "InvMetaBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=12,
        textColor=c_charcoal,
        alignment=TA_RIGHT
    )

    sec_header_style = ParagraphStyle(
        "SecHeaderBW",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=c_black
    )

    body_style = ParagraphStyle(
        "BodyTextBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=10.5,
        textColor=c_charcoal
    )

    body_bold = ParagraphStyle(
        "BodyBoldBW",
        parent=body_style,
        fontName="Helvetica-Bold",
        textColor=c_black
    )

    tbl_header_style = ParagraphStyle(
        "TblHeaderBW",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9.5,
        textColor=c_black,
        alignment=TA_CENTER
    )

    tbl_cell_left = ParagraphStyle(
        "TblCellLeftBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.5,
        textColor=c_charcoal,
        alignment=TA_LEFT
    )

    tbl_cell_right = ParagraphStyle(
        "TblCellRightBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.5,
        textColor=c_charcoal,
        alignment=TA_RIGHT
    )

    tbl_cell_center = ParagraphStyle(
        "TblCellCenterBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.5,
        textColor=c_charcoal,
        alignment=TA_CENTER
    )

    story = []

    # 1. Header: PathLab Name & Details on Left, Invoice Metadata on Right
    inv_num_display = invoice.invoice_number or "DRAFT INVOICE"
    inv_date_str = invoice.invoice_date.strftime("%d-%b-%Y") if invoice.invoice_date else "—"
    due_date_str = invoice.due_date.strftime("%d-%b-%Y") if invoice.due_date else "—"

    header_left = [
        Paragraph(f"<b>{_safe_str(lab_name)}</b>", header_title_style),
        Spacer(1, 2),
        Paragraph(f"{_safe_str(lab_address)}", header_sub_style),
        Paragraph(f"Phone: {_safe_str(lab_phone)} | Email: {_safe_str(lab_email)}", header_sub_style),
    ]
    if lab_gstin:
        header_left.append(Paragraph(f"GSTIN: <b>{_safe_str(lab_gstin)}</b> | Reg: DL-LAB-2024-998", header_sub_style))
    else:
        header_left.append(Paragraph("Clinical Diagnostic & Automated Laboratory  |  Reg: DL-LAB-2024-998", header_sub_style))

    from backend.app.services.corporate_billing_service import summarize_invoice_refund
    ref_info = summarize_invoice_refund(
        getattr(invoice, "payment_links", None),
        grand_total=invoice.grand_total,
        paid_amount=invoice.paid_amount,
        inv_status=invoice.status,
    )

    is_fully_paid = (invoice.status == "paid") or (invoice.grand_total > 0 and invoice.outstanding_amount == Decimal("0.00") and invoice.status not in ("draft", "cancelled"))
    is_partially_paid = (invoice.status == "partially_paid") or (invoice.paid_amount and invoice.paid_amount > Decimal("0.00") and not is_fully_paid)

    if invoice.status == "cancelled":
        status_line = "[ STATUS: ● CANCELLED ]"
    elif ref_info["refund_type"] == "partial":
        status_line = f"[ STATUS: ● PARTIALLY PAID / PARTIAL REFUND (₹{_fmt_money(ref_info['refund_amount'])}) ]"
    elif is_fully_paid:
        status_line = "[ STATUS: ● PAID IN FULL ]"
    elif is_partially_paid:
        status_line = f"[ STATUS: ● PARTIALLY PAID (₹{_fmt_money(invoice.paid_amount)}) ]"
    elif invoice.status == "overdue":
        status_line = "[ STATUS: ● PAYMENT OVERDUE ]"
    elif invoice.status == "issued":
        status_line = "[ STATUS: ● ISSUED / PAYMENT DUE ]"
    else:
        status_line = "[ STATUS: ● DRAFT INVOICE ]"

    header_right = [
        Paragraph("TAX INVOICE", inv_badge_style),
        Spacer(1, 2),
        Paragraph(f"Invoice No: <b>{_safe_str(inv_num_display)}</b>", inv_meta_style),
        Paragraph(f"Invoice Date: <b>{inv_date_str}</b>", inv_meta_style),
        Paragraph(f"Due Date: <b>{due_date_str}</b>", inv_meta_style),
        Paragraph(f"<b>{_safe_str(status_line)}</b>", inv_meta_style),
    ]
    if invoice.status == "cancelled" and invoice.cancellation_reason:
        header_right.append(Paragraph(f"Reason: {_safe_str(invoice.cancellation_reason)}", inv_meta_style))
    elif ref_info["refund_type"] == "partial":
        r_amt_txt = _fmt_money(ref_info["refund_amount"])
        r_rsn = _safe_str(ref_info["refund_reason"] or "Partial refund adjustment")
        header_right.append(Paragraph(f"Partial Refund: <b>₹{r_amt_txt}</b> ({r_rsn})", inv_meta_style))

    top_table = Table([[header_left, header_right]], colWidths=[315, 208])
    top_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LINEBELOW', (0, 0), (-1, -1), 1.5, c_dark_border),
    ]))
    story.append(top_table)
    story.append(Spacer(1, 8))

    # 2. Bill To & Camp Details (Two column minimalist card box)
    comp = invoice.company
    camp = invoice.camp

    if comp:
        comp_addr1 = decrypt_vault_text(comp.address_line1) or ""
        comp_addr2 = decrypt_vault_text(comp.address_line2) or ""
        comp_gstin = decrypt_vault_text(comp.gstin) or ""
        comp_pan = decrypt_vault_text(comp.pan) or ""
        comp_phone = decrypt_vault_text(comp.phone) or ""
    else:
        comp_addr1 = comp_addr2 = comp_gstin = comp_pan = comp_phone = ""

    comp_lines = [
        Paragraph("<b>BILL TO (ORGANIZATION)</b>", sec_header_style),
        Spacer(1, 2),
        Paragraph(f"<b>{_safe_str(comp.company_name if comp else '—')}</b>", body_bold),
        Paragraph(f"Type: {_safe_str(comp.organization_type if comp else '—')}", body_style),
        Paragraph(f"Attn: {_safe_str(comp.contact_person if comp else '—')}", body_style),
        Paragraph(f"Address: {_safe_str(comp_addr1)} {_safe_str(comp_addr2)}", body_style),
        Paragraph(f"{_safe_str(comp.city if comp else '')}, {_safe_str(comp.state if comp else '')} - {_safe_str(comp.pin if comp else '')}", body_style),
        Paragraph(f"GSTIN: <b>{_safe_str(comp_gstin or 'N/A')}</b> | PAN: {_safe_str(comp_pan or 'N/A')}", body_style),
        Paragraph(f"Phone: {_safe_str(comp_phone or '—')} | Email: {_safe_str(comp.email if comp else '—')}", body_style),
    ]

    camp_lines = [
        Paragraph("<b>CAMP / EVENT & ORDER DETAILS</b>", sec_header_style),
        Spacer(1, 2),
    ]
    if camp:
        start_fmt = camp.start_date.strftime("%d-%b-%Y") if camp.start_date else ""
        end_fmt = camp.end_date.strftime("%d-%b-%Y") if camp.end_date else ""
        dates_disp = f"{start_fmt} to {end_fmt}" if start_fmt != end_fmt else start_fmt
        camp_lines.extend([
            Paragraph(f"Camp Name: <b>{_safe_str(camp.camp_name)}</b>", body_bold),
            Paragraph(f"Type: {_safe_str(camp.camp_type)}", body_style),
            Paragraph(f"Location: {_safe_str(camp.location)}", body_style),
            Paragraph(f"Dates: {dates_disp}", body_style),
        ])
        if camp.department or camp.branch:
            camp_lines.append(Paragraph(f"Dept/Branch: {_safe_str(camp.department or '')} {_safe_str(camp.branch or '')}", body_style))
        if camp.participant_count or camp.employee_count:
            camp_lines.append(Paragraph(f"Beneficiaries: {camp.participant_count or camp.employee_count}", body_style))
    else:
        camp_lines.append(Paragraph("Direct Corporate Diagnostic Services", body_style))

    if invoice.po_number:
        camp_lines.append(Paragraph(f"PO Number: <b>{_safe_str(invoice.po_number)}</b>", body_style))
    if invoice.government_order_number:
        camp_lines.append(Paragraph(f"Govt Order: <b>{_safe_str(invoice.government_order_number)}</b>", body_style))
    if invoice.reference_number:
        camp_lines.append(Paragraph(f"Ref Number: {_safe_str(invoice.reference_number)}", body_style))
    if invoice.payment_terms:
        camp_lines.append(Paragraph(f"Payment Terms: {_safe_str(invoice.payment_terms)}", body_style))

    details_table = Table([[comp_lines, camp_lines]], colWidths=[261, 262])
    details_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOX', (0, 0), (-1, -1), 0.5, c_border),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, c_border),
    ]))
    story.append(details_table)
    story.append(Spacer(1, 8))

    # 3. Item Table with repeated headers (Minimal Black & White)
    headers = [
        Paragraph("<b>S.No</b>", tbl_header_style),
        Paragraph("<b>Test / Service Description</b>", tbl_header_style),
        Paragraph("<b>Qty</b>", tbl_header_style),
        Paragraph("<b>Unit</b>", tbl_header_style),
        Paragraph("<b>Rate (₹)</b>", tbl_header_style),
        Paragraph("<b>Disc (₹)</b>", tbl_header_style),
        Paragraph("<b>Tax (₹)</b>", tbl_header_style),
        Paragraph("<b>Amount (₹)</b>", tbl_header_style),
    ]

    items_data = [headers]
    for idx, item in enumerate(invoice.items or []):
        tax_total = (item.cgst_amount or Decimal("0.00")) + (item.sgst_amount or Decimal("0.00")) + (item.igst_amount or Decimal("0.00"))
        desc_p = [Paragraph(f"<b>{_safe_str(item.service_name)}</b>", tbl_cell_left)]
        if item.category or item.description:
            extra = " — ".join(filter(None, [item.category, item.description]))
            desc_p.append(Paragraph(f"<font color='#555555'>{_safe_str(extra)}</font>", tbl_cell_left))

        items_data.append([
            Paragraph(str(idx + 1), tbl_cell_center),
            desc_p,
            Paragraph(f"{_to_decimal(item.quantity):g}", tbl_cell_right),
            Paragraph(_safe_str(item.unit or "test"), tbl_cell_center),
            Paragraph(_fmt_money(item.rate), tbl_cell_right),
            Paragraph(_fmt_money(item.discount_amount), tbl_cell_right),
            Paragraph(_fmt_money(tax_total), tbl_cell_right),
            Paragraph(f"<b>{_fmt_money(item.total_amount)}</b>", tbl_cell_right),
        ])

    # Table Column Widths (total: 523pt)
    item_col_widths = [26, 207, 36, 42, 52, 48, 48, 64]
    item_table = Table(items_data, colWidths=item_col_widths, repeatRows=1)
    item_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), c_light_header),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('GRID', (0, 0), (-1, -1), 0.5, c_border),
        ('LINEABOVE', (0, 0), (-1, 0), 1, c_dark_border),
        ('LINEBELOW', (0, 0), (-1, 0), 1, c_dark_border),
        ('TOPPADDING', (0, 0), (-1, -1), 3.5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(item_table)
    story.append(Spacer(1, 8))

    # 4. Financial Summary & Notes Block (Minimal Accounting Ledger Layout)
    words_display = invoice.amount_in_words or amount_to_words_inr(invoice.grand_total)

    summary_left = [
        Paragraph("<b>AMOUNT IN WORDS:</b>", sec_header_style),
        Paragraph(f"<b>{_safe_str(words_display)}</b>", body_style),
        Spacer(1, 5),
        Paragraph("<b>BANK &amp; PAYMENT SETTLEMENT DETAILS:</b>", sec_header_style),
        Paragraph("Bank: <b>HDFC Bank Ltd.</b> | Account: <b>50200012345678</b>", body_style),
        Paragraph("IFSC Code: <b>HDFC0001234</b> | Branch: Civil Lines", body_style),
        Paragraph(f"UPI ID: <b>{_safe_str(lab_upi)}</b>", body_style),
        Spacer(1, 5),
    ]
    if invoice.terms_and_conditions or invoice.notes:
        summary_left.extend([
            Paragraph("<b>NOTES &amp; TERMS:</b>", sec_header_style),
            Paragraph(_safe_str(invoice.terms_and_conditions or invoice.notes), body_style),
        ])

    def _summary_row(lbl, val_str, is_bold=False):
        style = body_bold if is_bold else body_style
        return [Paragraph(lbl, style), Paragraph(f"₹ {val_str}", style)]

    summary_right_data = [
        _summary_row("Gross Subtotal:", _fmt_money(invoice.subtotal)),
        _summary_row("Total Discount (-):", _fmt_money(invoice.discount)),
        _summary_row("Taxable Amount:", _fmt_money(invoice.taxable_amount)),
    ]

    if invoice.cgst and invoice.cgst > 0:
        summary_right_data.append(_summary_row("CGST (+):", _fmt_money(invoice.cgst)))
    if invoice.sgst and invoice.sgst > 0:
        summary_right_data.append(_summary_row("SGST (+):", _fmt_money(invoice.sgst)))
    if invoice.igst and invoice.igst > 0:
        summary_right_data.append(_summary_row("IGST (+):", _fmt_money(invoice.igst)))

    if invoice.additional_charges and invoice.additional_charges > 0:
        chg_desc = _safe_str(invoice.additional_charges_description or "Other")
        chg_lbl = f"Addl Charges ({chg_desc}):"
        summary_right_data.append(_summary_row(chg_lbl, _fmt_money(invoice.additional_charges)))

    summary_right_data.append(_summary_row("Round Off:", _fmt_money(invoice.round_off)))
    summary_right_data.append(_summary_row("GRAND TOTAL:", _fmt_money(invoice.grand_total), is_bold=True))
    summary_right_data.append(_summary_row("Total Paid (-):", _fmt_money(invoice.paid_amount)))
    summary_right_data.append(_summary_row("BALANCE OUTSTANDING:", _fmt_money(invoice.outstanding_amount), is_bold=True))

    summary_right_tbl = Table(summary_right_data, colWidths=[125, 75])
    summary_right_tbl.setStyle(TableStyle([
        ('ALIGN', (0, 0), (0, -1), 'LEFT'),
        ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 1.5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('LINEBELOW', (0, 2), (-1, 2), 0.5, c_border),
        ('LINEABOVE', (0, -3), (-1, -3), 1, c_dark_border),
        ('LINEBELOW', (0, -3), (-1, -3), 1, c_dark_border),
        ('LINEBELOW', (0, -1), (-1, -1), 1.5, c_dark_border),
    ]))

    summary_block = Table([[summary_left, summary_right_tbl]], colWidths=[313, 210])
    summary_block.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOX', (0, 0), (-1, -1), 0.5, c_border),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
    ]))
    story.append(KeepTogether(summary_block))

    # 5. Payment Receipts & Settlement History Table (if payments recorded)
    if invoice.payments and len(invoice.payments) > 0:
        story.append(Spacer(1, 8))
        pay_headers = [
            Paragraph("<b>Date</b>", tbl_header_style),
            Paragraph("<b>Payment Mode</b>", tbl_header_style),
            Paragraph("<b>Ref / Cheque No.</b>", tbl_header_style),
            Paragraph("<b>Bank Name</b>", tbl_header_style),
            Paragraph("<b>Amount Paid (₹)</b>", tbl_header_style),
        ]
        pay_rows = [pay_headers]
        for p in invoice.payments:
            p_date = p.payment_date.strftime("%d-%b-%Y") if p.payment_date else "—"
            pay_rows.append([
                Paragraph(p_date, tbl_cell_center),
                Paragraph(_safe_str(p.payment_mode.upper()), tbl_cell_center),
                Paragraph(_safe_str(p.transaction_reference or p.cheque_number or "—"), tbl_cell_center),
                Paragraph(_safe_str(p.bank_name or "—"), tbl_cell_center),
                Paragraph(f"<b>{_fmt_money(p.amount)}</b>", tbl_cell_right),
            ])
        pay_table = Table(pay_rows, colWidths=[80, 100, 140, 93, 110])
        pay_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), c_light_header),
            ('GRID', (0, 0), (-1, -1), 0.5, c_border),
            ('LINEABOVE', (0, 0), (-1, 0), 1, c_dark_border),
            ('LINEBELOW', (0, 0), (-1, 0), 1, c_dark_border),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 4),
            ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ]))
        pay_block = [
            Paragraph("<b>OFFICIAL PAYMENT RECEIPTS &amp; SETTLEMENT HISTORY:</b>", sec_header_style),
            Spacer(1, 3),
            pay_table
        ]
        story.append(KeepTogether(pay_block))

    story.append(Spacer(1, 14))

    # 6. Computer-Generated Invoice Declaration (No physical signature required)
    cg_title_style = ParagraphStyle(
        "ComputerGenTitleBW",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=12,
        textColor=c_black,
        alignment=TA_CENTER,
    )
    cg_sub_style = ParagraphStyle(
        "ComputerGenSubBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.8,
        leading=11,
        textColor=c_charcoal,
        alignment=TA_CENTER,
    )
    cg_meta_style = ParagraphStyle(
        "ComputerGenMetaBW",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.2,
        leading=10,
        textColor=c_muted,
        alignment=TA_CENTER,
    )

    cg_notice_block = [
        Paragraph("THIS IS A COMPUTER-GENERATED BILL", cg_title_style),
        Spacer(1, 2),
        Paragraph(
            f"Electronically generated commercial tax invoice issued by <b>{_safe_str(lab_name)}</b>. "
            "No physical signature or stamp is required.",
            cg_sub_style,
        ),
        Paragraph(
            f"For billing verification or inquiries, contact {_safe_str(lab_email)} | Phone: {_safe_str(lab_phone)}",
            cg_meta_style,
        ),
    ]

    notice_table = Table([[cg_notice_block]], colWidths=[523])
    notice_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), c_light_header),
        ('BOX', (0, 0), (-1, -1), 0.75, c_border),
        ('LINEABOVE', (0, 0), (-1, -1), 1.2, c_dark_border),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('TOPPADDING', (0, 0), (-1, -1), 8),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.append(KeepTogether(notice_table))

    # Build document with dynamic page numbering
    doc.build(story, canvasmaker=lambda *a, **kw: NumberedCanvas(*a, lab_name=lab_name, **kw))
    return buffer.getvalue()


def _to_decimal(val) -> Decimal:
    if val is None:
        return Decimal("0.00")
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))
