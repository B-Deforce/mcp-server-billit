"""Context-efficient public models for Billit invoice operations."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PaymentMethod(StrEnum):
    WIRED = "Wired"
    VISA = "Visa"
    BANCONTACT = "Bancontact"
    CASH = "Contant"
    DIRECT_DEBIT = "Domiciliation"
    ONLINE = "Online"
    OTHER = "Other"
    PRIVATE_ACCOUNT = "PrivateAccount"


class InvoiceDeliveryMethod(StrEnum):
    EMAIL = "email"
    PEPPOL = "peppol"


class PeppolDocumentType(StrEnum):
    INVOICE = "invoice"
    CREDIT_NOTE = "credit_note"


class InvoiceAddress(APIModel):
    name: str | None = None
    street: str | None = None
    street_number: str | None = None
    box: str | None = None
    zipcode: str | None = None
    city: str | None = None
    country_code: str | None = None


class CustomerView(APIModel):
    customer_id: int | None = None
    name: str | None = None
    vat_number: str | None = None
    email: str | None = None
    address: InvoiceAddress | None = None


class InvoiceLineView(APIModel):
    description: str | None = None
    quantity: Decimal | None = None
    unit_price_excl: Decimal | None = None
    vat_percentage: Decimal | None = None
    total_excl: Decimal | None = None
    total_vat: Decimal | None = None
    total_incl: Decimal | None = None
    reference: str | None = None


class FileReference(APIModel):
    file_id: str | None = None
    filename: str | None = None
    mime_type: str | None = None


class DownloadedPdf(APIModel):
    file_id: str
    filename: str
    mime_type: str
    size_bytes: int
    content_base64: str = Field(repr=False)


class DownloadedInvoicePdf(DownloadedPdf):
    invoice_id: int


class FastInputItem(APIModel):
    upload_id: int = Field(gt=0, validation_alias="UploadID")
    file_id: str | None = Field(default=None, validation_alias="FileID")
    invalid: bool = Field(default=False, validation_alias="Invalid")


class FastInputList(APIModel):
    items: list[FastInputItem]
    next_offset: int | None = None


class SupplierView(APIModel):
    supplier_id: int | None = None
    name: str | None = None
    vat_number: str | None = None
    email: str | None = None
    iban: str | None = None
    bic: str | None = None
    address: InvoiceAddress | None = None


class SupplierDocumentSummary(APIModel):
    order_id: int
    document_type: str | None = None
    supplier: str | None = None
    document_number: str | None = None
    issue_date: datetime | None = None
    due_date: datetime | None = None
    total: Decimal | None = None
    currency: str | None = None
    paid: bool = False
    amount_to_pay: Decimal | None = None
    billit_status: str | None = None
    overdue: bool = False
    days_overdue: int | None = None
    approval_status: str | None = None
    external_provider: str | None = None
    pdf: FileReference | None = None
    attachment_count: int = 0


class SupplierDocumentView(SupplierDocumentSummary):
    supplier_details: SupplierView | None = None
    payment_reference: str | None = None
    purchase_order_reference: str | None = None
    comments: str | None = None
    delivery_date: datetime | None = None
    period_from: datetime | None = None
    period_till: datetime | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    lines: list[InvoiceLineView] = Field(default_factory=list)
    attachments: list[FileReference] = Field(default_factory=list)
    raw: dict[str, Any] | None = None


class SupplierDocumentList(APIModel):
    returned_count: int
    max_results: int
    has_more: bool
    documents: list[SupplierDocumentSummary] = Field(default_factory=list)


class SupplierInvoiceSearchResult(SupplierDocumentList):
    query: str
    found: bool
    matched_supplier_count: int | None = None


class InvoiceView(APIModel):
    invoice_id: int
    invoice_number: str | None = None
    order_type: str | None = None
    order_direction: str | None = None
    issue_date: datetime | None = None
    due_date: datetime | None = None
    currency: str | None = None
    customer: CustomerView | None = None
    lines: list[InvoiceLineView] = Field(default_factory=list)
    total_excl: Decimal | None = None
    total_vat: Decimal | None = None
    total_incl: Decimal | None = None
    amount_to_pay: Decimal | None = None
    paid: bool = False
    paid_at: datetime | None = None
    payment_method: str | None = None
    sent: bool = False
    created_at: datetime | None = None
    modified_at: datetime | None = None
    pdf: FileReference | None = None
    delivery: dict[str, Any] | None = None
    raw: dict[str, Any] | None = None


class InvoiceReferenceMatch(APIModel):
    invoice_id: int
    payment_reference: str | None = None
    customer: str | None = None
    invoice_number: str | None = None
    issue_date: datetime | None = None
    due_date: datetime | None = None
    paid: bool = False
    sent: bool = False
    amount_remaining: Decimal | None = None
    billit_status: str | None = None
    overdue: bool = False
    days_overdue: int | None = None
    total: Decimal | None = None
    currency: str | None = None


class InvoiceReferenceSearchResult(APIModel):
    found: bool
    matches: list[InvoiceReferenceMatch] = Field(default_factory=list)


class CustomerInvoiceSearchResult(APIModel):
    query: str
    found: bool
    matched_customer_count: int
    returned_count: int
    max_results: int
    has_more: bool
    invoices: list[InvoiceReferenceMatch] = Field(default_factory=list)


class UnpaidInvoiceList(APIModel):
    returned_count: int
    max_results: int
    has_more: bool
    invoices: list[InvoiceReferenceMatch] = Field(default_factory=list)


class PaymentStatus(APIModel):
    invoice_id: int
    paid: bool
    paid_at: datetime | None = None
    payment_method: str | None = None
    already_paid: bool = False


class InvoiceStatus(APIModel):
    invoice_id: int
    invoice_number: str | None = None
    paid: bool
    sent: bool
    already_sent: bool = False


class PeppolRecipientCapability(APIModel):
    invoice_id: int
    customer: str | None = None
    checked_identifier: str
    registered: bool
    required_document_type: PeppolDocumentType
    can_receive_required_document: bool
    can_receive_invoices: bool
    can_receive_credit_notes: bool
    document_types: list[str] = Field(default_factory=list)
    reason: str


class InvoiceSendStatus(APIModel):
    invoice_id: int
    invoice_number: str | None = None
    requested_transport: InvoiceDeliveryMethod
    sent: bool
    already_sent: bool = False
    delivery_confirmed: bool | None = None
    peppol_capability: PeppolRecipientCapability | None = None


class CreditNoteStatus(APIModel):
    credit_note_id: int
    credit_note_number: str | None = None
    source_invoice_number: str | None = None
    paid: bool
    paid_at: datetime | None = None
    sent: bool
    already_paid: bool = False
    already_sent: bool = False


class CreatedCreditNote(CreditNoteStatus):
    source_invoice_id: int
    total: Decimal | None = None
    currency: str | None = None
    idempotency_key: str


class CreditNoteSendStatus(APIModel):
    credit_note_id: int
    credit_note_number: str | None = None
    source_invoice_number: str | None = None
    requested_transport: InvoiceDeliveryMethod
    sent: bool
    already_sent: bool = False
    delivery_confirmed: bool | None = None
    peppol_capability: PeppolRecipientCapability | None = None


class CreateInvoiceLine(APIModel):
    description: str = Field(min_length=1, max_length=1000)
    quantity: Decimal = Field(gt=0)
    unit_price_excl: Decimal = Field(ge=0)
    vat_percentage: Decimal = Field(ge=0, le=100)
    reference: str | None = Field(default=None, max_length=250)


class CreateInvoiceAddress(APIModel):
    street: str = Field(min_length=1, max_length=250)
    street_number: str = Field(min_length=1, max_length=50)
    zipcode: str = Field(min_length=1, max_length=30)
    city: str = Field(min_length=1, max_length=150)
    country_code: str = Field(min_length=2, max_length=2)
    box: str | None = Field(default=None, max_length=50)

    @field_validator("country_code", mode="before")
    @classmethod
    def uppercase_country_code(cls, value: object) -> str:
        return str(value).upper()


class CreateCustomer(APIModel):
    name: str = Field(min_length=1, max_length=250)
    vat_number: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=320)
    address: CreateInvoiceAddress | None = None


class CreateInvoiceInput(APIModel):
    invoice_number: str = Field(min_length=1, max_length=100)
    issue_date: date
    due_date: date
    customer: CreateCustomer
    lines: list[CreateInvoiceLine] = Field(min_length=1, max_length=500)
    currency: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    payment_reference: str | None = Field(default=None, max_length=250)
    purchase_order_reference: str | None = Field(default=None, max_length=250)
    buyer_reference: str | None = Field(default=None, max_length=250)
    delivery_date: date | None = None

    @field_validator("currency", mode="before")
    @classmethod
    def uppercase_currency(cls, value: object) -> str:
        return str(value).upper()

    @model_validator(mode="after")
    def validate_dates(self) -> CreateInvoiceInput:
        if self.due_date < self.issue_date:
            raise ValueError("due_date must be on or after issue_date")
        return self


class CreatedInvoice(APIModel):
    invoice_id: int
    invoice_number: str
    idempotency_key: str
    sent: bool = False


class RecordedPurchasePayment(APIModel):
    paid_date: date = Field(description="Date the supplier received the existing full payment.")
    method: PaymentMethod = Field(description="Use Visa for Visa, Mastercard or Amex in Billit.")


class FastInputInvoiceInput(APIModel):
    supplier_id: int = Field(gt=0, description="Existing Billit supplier PartyID.")
    invoice_number: str = Field(min_length=1, max_length=100)
    issue_date: date
    due_date: date
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    expected_total: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    lines: list[CreateInvoiceLine] = Field(min_length=1, max_length=500)
    payment_reference: str | None = Field(default=None, max_length=250)
    account_code: int | None = Field(default=None, gt=0, le=2147483647)
    ventilation_code: str | None = Field(default=None, pattern=r"^[0-9]{1,10}$")
    expected_vat: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    recorded_payment: RecordedPurchasePayment | None = None

    @field_validator("invoice_number", mode="before")
    @classmethod
    def strip_invoice_number(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_dates(self) -> FastInputInvoiceInput:
        if self.due_date < self.issue_date:
            raise ValueError("due_date must be on or after issue_date")
        return self


class FastInputInvoicePreview(APIModel):
    upload_id: int
    file_id: str
    filename: str
    supplier_name: str
    supplier_vat_number: str | None = None
    supplier_account_code: int | None = None
    supplier_ventilation_code: str | None = None
    invoice: FastInputInvoiceInput
    existing_order_id: int | None = None
    preview_revision: str


class FastInputSaveResult(APIModel):
    upload_id: int
    order_id: int
    invoice_number: str
    created: bool
    queue_removed: bool
    cleanup_error: str | None = None
    verified_account_code: int | None = None
    verified_ventilation_code: str | None = None
    verified_vat: Decimal | None = None
    verified_recorded_payment: RecordedPurchasePayment | None = None
