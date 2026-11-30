"""
Pydantic schemas for Corporate & Government Bulk Billing module.
Strict validation, Decimal financial fields, proper typing.
"""
from pydantic import BaseModel, ConfigDict, Field, EmailStr, field_validator
from typing import Optional, List, Any
from datetime import date, datetime
from decimal import Decimal
import uuid


class CompanyBaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    company_name: str = Field(..., min_length=1, max_length=200)
    organization_type: str = Field(default="Private Company", max_length=60)
    contact_person: str = Field(..., min_length=1, max_length=120)
    email: str
    alternate_email: Optional[str] = None
    phone: Optional[str] = None
    alternate_phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    state: Optional[str] = None
    pin: Optional[str] = None
    country: str = Field(default="India", max_length=100)
    gstin: Optional[str] = None
    pan: Optional[str] = None
    registration_number: Optional[str] = None
    default_payment_terms: Optional[str] = None
    default_due_days: int = Field(default=30, ge=0, le=365)
    customer_code: Optional[str] = None
    notes: Optional[str] = None
    is_active: bool = True


def _validate_company_phone(v: Optional[str]) -> Optional[str]:
    if not v:
        return v
    cleaned = "".join(c for c in v if c.isdigit() or c in "+- ()")
    if len(cleaned.replace(" ", "").replace("-", "")) < 7:
        raise ValueError("Invalid phone number length")
    return cleaned.strip()


class CompanyCreateSchema(CompanyBaseSchema):
    company_name: str = Field(..., min_length=2, max_length=200)
    contact_person: str = Field(..., min_length=2, max_length=120)
    email: EmailStr
    alternate_email: Optional[EmailStr] = None
    phone: str = Field(..., min_length=7, max_length=20)
    alternate_phone: Optional[str] = Field(None, max_length=20)
    address_line1: str = Field(..., min_length=2, max_length=255)
    city: str = Field(..., min_length=2, max_length=100)
    state: str = Field(..., min_length=2, max_length=100)
    pin: str = Field(..., min_length=3, max_length=10)

    @field_validator("phone", "alternate_phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        return _validate_company_phone(v)


class CompanyUpdateSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    company_name: Optional[str] = Field(None, min_length=2, max_length=200)
    organization_type: Optional[str] = Field(None, max_length=60)
    contact_person: Optional[str] = Field(None, min_length=2, max_length=120)
    email: Optional[EmailStr] = None
    alternate_email: Optional[EmailStr] = None
    phone: Optional[str] = Field(None, max_length=20)
    alternate_phone: Optional[str] = Field(None, max_length=20)
    address_line1: Optional[str] = Field(None, min_length=2, max_length=255)
    address_line2: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    state: Optional[str] = Field(None, min_length=2, max_length=100)
    pin: Optional[str] = None
    country: Optional[str] = None
    gstin: Optional[str] = None
    pan: Optional[str] = None
    registration_number: Optional[str] = None
    default_payment_terms: Optional[str] = None
    default_due_days: Optional[int] = Field(None, ge=0, le=365)
    customer_code: Optional[str] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None

    @field_validator("phone", "alternate_phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        return _validate_company_phone(v)


class CompanyResponseSchema(CompanyBaseSchema):
    id: uuid.UUID
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    total_invoices: int = 0
    total_billed: Decimal = Decimal("0.00")
    total_paid: Decimal = Decimal("0.00")
    total_outstanding: Decimal = Decimal("0.00")
    overdue_amount: Decimal = Decimal("0.00")


class CampBaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    camp_name: str = Field(..., min_length=2, max_length=200)
    camp_type: str = Field(default="Corporate Health Checkup", max_length=100)
    location: str = Field(..., min_length=2, max_length=255)
    start_date: date
    end_date: date
    department: Optional[str] = Field(None, max_length=120)
    branch: Optional[str] = Field(None, max_length=120)
    project: Optional[str] = Field(None, max_length=120)
    reference_id: Optional[str] = Field(None, max_length=100)
    government_order_number: Optional[str] = Field(None, max_length=100)
    work_order_number: Optional[str] = Field(None, max_length=100)
    po_number: Optional[str] = Field(None, max_length=100)
    internal_camp_id: Optional[str] = Field(None, max_length=100)
    participant_count: Optional[int] = Field(None, ge=0)
    employee_count: Optional[int] = Field(None, ge=0)
    notes: Optional[str] = None


class CampCreateSchema(CampBaseSchema):
    company_id: uuid.UUID


class CampUpdateSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    camp_name: Optional[str] = None
    camp_type: Optional[str] = None
    location: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    department: Optional[str] = None
    branch: Optional[str] = None
    project: Optional[str] = None
    reference_id: Optional[str] = None
    government_order_number: Optional[str] = None
    work_order_number: Optional[str] = None
    po_number: Optional[str] = None
    internal_camp_id: Optional[str] = None
    participant_count: Optional[int] = None
    employee_count: Optional[int] = None
    notes: Optional[str] = None


class CampResponseSchema(CampBaseSchema):
    id: uuid.UUID
    company_id: uuid.UUID
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class InvoiceItemInputSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    service_id: Optional[uuid.UUID] = None
    item_type: str = Field(default="test", max_length=20)  # test, custom
    service_name: str = Field(..., min_length=1, max_length=200)
    category: Optional[str] = Field(None, max_length=100)
    description: Optional[str] = None
    quantity: Decimal = Field(default=Decimal("1.00"), gt=0)
    unit: str = Field(default="test", max_length=50)
    rate: Decimal = Field(default=Decimal("0.00"), ge=0)
    discount_type: str = Field(default="percentage", max_length=20)  # percentage, fixed
    discount_value: Decimal = Field(default=Decimal("0.00"), ge=0)
    tax_rate: Decimal = Field(default=Decimal("0.00"), ge=0, le=100)


class InvoiceItemResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID
    item_order: int
    service_id: Optional[uuid.UUID] = None
    item_type: str
    service_name: str
    category: Optional[str] = None
    description: Optional[str] = None
    quantity: Decimal
    unit: str
    rate: Decimal
    discount_type: str
    discount_value: Decimal
    discount_amount: Decimal
    taxable_amount: Decimal
    tax_rate: Decimal
    cgst_rate: Decimal
    cgst_amount: Decimal
    sgst_rate: Decimal
    sgst_amount: Decimal
    igst_rate: Decimal
    igst_amount: Decimal
    total_amount: Decimal


class InvoiceCreateDraftSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    company_id: uuid.UUID
    camp_id: Optional[uuid.UUID] = None
    camp_details: Optional[CampBaseSchema] = None  # Inline create camp if not already created

    invoice_date: date = Field(default_factory=date.today)
    due_date: Optional[date] = None
    payment_terms: Optional[str] = Field(None, max_length=255)
    po_number: Optional[str] = Field(None, max_length=100)
    government_order_number: Optional[str] = Field(None, max_length=100)
    reference_number: Optional[str] = Field(None, max_length=100)
    billing_period: Optional[str] = Field(None, max_length=100)

    tax_type: str = Field(default="gst_split", max_length=20)  # gst_split, igst, none
    additional_charges: Decimal = Field(default=Decimal("0.00"), ge=0)
    additional_charges_description: Optional[str] = Field(None, max_length=255)
    round_off: Optional[Decimal] = None  # Auto-calculated if None
    notes: Optional[str] = None
    terms_and_conditions: Optional[str] = None

    items: List[InvoiceItemInputSchema] = Field(..., min_length=1)


class InvoiceUpdateDraftSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    company_id: Optional[uuid.UUID] = None
    camp_id: Optional[uuid.UUID] = None
    invoice_date: Optional[date] = None
    due_date: Optional[date] = None
    payment_terms: Optional[str] = None
    po_number: Optional[str] = None
    government_order_number: Optional[str] = None
    reference_number: Optional[str] = None
    billing_period: Optional[str] = None

    tax_type: Optional[str] = None
    additional_charges: Optional[Decimal] = None
    additional_charges_description: Optional[str] = None
    round_off: Optional[Decimal] = None
    notes: Optional[str] = None
    terms_and_conditions: Optional[str] = None

    items: Optional[List[InvoiceItemInputSchema]] = None


class InvoiceCancelSchema(BaseModel):
    cancellation_reason: str = Field(..., min_length=3, max_length=500)


class PaymentCreateSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    amount: Decimal = Field(..., gt=0)
    payment_date: date = Field(default_factory=date.today)
    payment_mode: str = Field(default="bank_transfer", max_length=30)
    transaction_reference: Optional[str] = Field(None, max_length=100)
    bank_name: Optional[str] = Field(None, max_length=100)
    cheque_number: Optional[str] = Field(None, max_length=50)
    notes: Optional[str] = None


class PaymentResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID
    amount: Decimal
    payment_date: date
    payment_mode: str
    transaction_reference: Optional[str] = None
    bank_name: Optional[str] = None
    cheque_number: Optional[str] = None
    notes: Optional[str] = None
    recorded_by: uuid.UUID
    recorded_by_name: Optional[str] = None
    created_at: datetime


class EmailLogResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID
    recipient: str
    cc: Optional[str] = None
    bcc: Optional[str] = None
    subject: str
    body_preview: Optional[str] = None
    attachment_name: Optional[str] = None
    status: str
    failure_reason: Optional[str] = None
    retry_count: int
    sent_by: uuid.UUID
    sent_by_name: Optional[str] = None
    sent_at: datetime


class SendInvoiceEmailSchema(BaseModel):
    to_email: EmailStr
    cc_email: Optional[str] = None
    bcc_email: Optional[str] = None
    subject: str = Field(..., min_length=3, max_length=200)
    message: str = Field(..., min_length=10)
    include_payment_link: bool = True
    payment_link_amount: Optional[Decimal] = Field(None, gt=0)


class CorporatePaymentLinkGenerateRequest(BaseModel):
    amount: Optional[Decimal] = Field(None, gt=0)
    recipient_email: Optional[str] = Field(None, max_length=254)


class CorporatePaymentLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID
    invoice_number: Optional[str] = None
    invoice_status: Optional[str] = None
    invoice_grand_total: Optional[Decimal] = None
    invoice_outstanding_amount: Optional[Decimal] = None
    company_id: uuid.UUID
    company_name: Optional[str] = None
    recipient_email: Optional[str] = None
    cashfree_env: str = "sandbox"
    link_id: str
    cf_link_id: Optional[str] = None
    link_url: str
    amount: Decimal
    amount_paid: Decimal = Decimal("0.00")
    currency: str = "INR"
    status: str
    gateway_status: Optional[str] = None
    cashfree_order_id: Optional[str] = None
    cf_payment_id: Optional[str] = None
    bank_reference: Optional[str] = None
    payment_method: Optional[str] = None
    corporate_payment_id: Optional[uuid.UUID] = None
    refund_id: Optional[str] = None
    refund_status: Optional[str] = None
    refund_amount: Optional[Decimal] = None
    refund_reason: Optional[str] = None
    expires_at: Optional[datetime] = None
    paid_at: Optional[datetime] = None
    last_verified_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    reused: bool = False
    message: Optional[str] = None


class InvoiceResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_number: Optional[str] = None
    company_id: uuid.UUID
    company_name: Optional[str] = None
    camp_id: Optional[uuid.UUID] = None
    camp_name: Optional[str] = None
    invoice_date: date
    due_date: date
    payment_terms: Optional[str] = None
    po_number: Optional[str] = None
    government_order_number: Optional[str] = None
    reference_number: Optional[str] = None
    billing_period: Optional[str] = None

    subtotal: Decimal
    discount: Decimal
    discount_type: str
    discount_rate: Decimal
    taxable_amount: Decimal
    tax_type: str
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    additional_charges: Decimal
    additional_charges_description: Optional[str] = None
    round_off: Decimal
    grand_total: Decimal
    paid_amount: Decimal
    outstanding_amount: Decimal
    amount_in_words: Optional[str] = None

    status: str
    notes: Optional[str] = None
    terms_and_conditions: Optional[str] = None

    created_by: uuid.UUID
    created_by_name: Optional[str] = None
    issued_by: Optional[uuid.UUID] = None
    issued_by_name: Optional[str] = None
    issued_at: Optional[datetime] = None
    cancelled_by: Optional[uuid.UUID] = None
    cancelled_by_name: Optional[str] = None
    cancelled_at: Optional[datetime] = None
    cancellation_reason: Optional[str] = None

    refund_type: Optional[str] = None  # "full" | "partial"
    refund_status: Optional[str] = None
    refund_amount: Optional[Decimal] = None
    refund_reason: Optional[str] = None

    created_at: datetime
    updated_at: datetime

    company: Optional[CompanyBaseSchema] = None
    camp: Optional[CampBaseSchema] = None
    items: List[InvoiceItemResponseSchema] = []
    payments: List[PaymentResponseSchema] = []
    email_logs: List[EmailLogResponseSchema] = []


class InvoiceListItemSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_number: Optional[str] = None
    company_id: uuid.UUID
    company_name: str
    camp_name: Optional[str] = None
    invoice_date: date
    due_date: date
    grand_total: Decimal
    paid_amount: Decimal
    outstanding_amount: Decimal
    status: str
    email_status: Optional[str] = None
    cancellation_reason: Optional[str] = None
    refund_type: Optional[str] = None  # "full" | "partial"
    refund_status: Optional[str] = None
    refund_amount: Optional[Decimal] = None
    refund_reason: Optional[str] = None
    created_by_name: Optional[str] = None
    created_at: datetime


class InvoiceListResponse(BaseModel):
    items: List[InvoiceListItemSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class CorporateDashboardStats(BaseModel):
    total_invoices: int
    total_billed: Decimal
    total_paid: Decimal
    total_outstanding: Decimal
    total_overdue: Decimal
    draft_count: int
    issued_count: int
    partially_paid_count: int
    paid_count: int
    cancelled_count: int
