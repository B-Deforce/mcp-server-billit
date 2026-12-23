"""Business and safety rules around the raw Billit client."""

from __future__ import annotations

import asyncio
import base64
import binascii
import unicodedata
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import ValidationError

from .client import BillitClient
from .config import BillitEnvironment
from .errors import (
    BillitError,
    BillitNotFoundError,
    BillitSafetyError,
    BillitServerError,
    BillitVerificationError,
)
from .mappers import (
    create_invoice_to_billit,
    created_credit_note_from_billit,
    credit_note_from_invoice_to_billit,
    credit_note_send_status_from_billit,
    credit_note_status_from_billit,
    customer_invoice_search_from_billit,
    fast_input_invoice_to_billit,
    invoice_from_billit,
    invoice_send_status_from_billit,
    invoice_status_from_billit,
    payment_status_from_billit,
    peppol_capability_from_billit,
    reference_search_from_billit,
    supplier_document_from_billit,
    supplier_documents_from_billit,
    supplier_invoice_search_from_billit,
    unpaid_invoices_from_billit,
)
from .models import (
    CreatedCreditNote,
    CreatedInvoice,
    CreateInvoiceInput,
    CreditNoteSendStatus,
    CreditNoteStatus,
    CustomerInvoiceSearchResult,
    DownloadedInvoicePdf,
    DownloadedPdf,
    FastInputInvoiceInput,
    FastInputInvoicePreview,
    FastInputItem,
    FastInputList,
    FastInputSaveResult,
    InvoiceDeliveryMethod,
    InvoiceReferenceSearchResult,
    InvoiceSendStatus,
    InvoiceStatus,
    InvoiceView,
    PaymentMethod,
    PaymentStatus,
    PeppolDocumentType,
    PeppolRecipientCapability,
    SupplierDocumentList,
    SupplierDocumentView,
    SupplierInvoiceSearchResult,
    UnpaidInvoiceList,
)

# Shared by request-scoped service instances on the Naos server's event loop.
_fast_input_save_lock = asyncio.Lock()


class BillitService:
    def __init__(self, client: BillitClient) -> None:
        self.client = client

    async def get_invoice(self, invoice_id: int, *, include_raw: bool = False) -> InvoiceView:
        raw = await self.client.get_invoice_raw(invoice_id)
        return invoice_from_billit(raw, include_raw=include_raw)

    async def download_invoice_pdf(self, invoice_id: int) -> DownloadedInvoicePdf:
        """Fetch and validate the main PDF for an incoming or outgoing invoice."""
        order = await self.client.get_invoice_raw(invoice_id)
        if str(order.get("OrderType", "")).lower() != "invoice":
            raise BillitSafetyError(f"Order {invoice_id} is not an invoice; no PDF was downloaded.")

        pdf = order.get("OrderPDF")
        if not isinstance(pdf, dict):
            raise BillitNotFoundError(f"Invoice {invoice_id} has no main PDF reference in Billit.")
        file_id_value = pdf.get("FileID") or pdf.get("fileID") or pdf.get("file_id")
        if not isinstance(file_id_value, str) or not file_id_value.strip():
            raise BillitNotFoundError(f"Invoice {invoice_id} has no downloadable PDF FileID.")
        file_id = file_id_value.strip()

        downloaded = await self._download_pdf(
            file_id,
            reference_filename=pdf.get("FileName") or f"invoice-{invoice_id}.pdf",
            reference_mime=pdf.get("MimeType"),
        )
        return DownloadedInvoicePdf(invoice_id=invoice_id, **downloaded.model_dump())

    async def _download_pdf(
        self,
        file_id: str,
        *,
        reference_filename: object = None,
        reference_mime: object = None,
    ) -> DownloadedPdf:
        raw_file = await self.client.get_file_raw(file_id)
        returned_id = raw_file.get("FileID") or raw_file.get("fileID") or raw_file.get("file_id")
        if returned_id is not None and str(returned_id) != file_id:
            raise BillitServerError(
                "Billit returned a file that did not match the requested FileID."
            )

        filename_value = raw_file.get("FileName") or raw_file.get("filename") or reference_filename
        filename = str(filename_value).strip() if filename_value is not None else ""
        if not filename:
            filename = f"{file_id}.pdf"
        mime_value = raw_file.get("MimeType") or raw_file.get("mimeType") or reference_mime
        mime_type = str(mime_value).strip().lower() if mime_value is not None else ""
        if mime_type != "application/pdf":
            raise BillitServerError(
                f"Billit returned {mime_type or 'an unknown media type'} for file {file_id}; "
                "expected application/pdf."
            )

        content_value = raw_file.get("FileContent") or raw_file.get("fileContent")
        if not isinstance(content_value, str) or not content_value.strip():
            raise BillitServerError("Billit returned the PDF reference without file content.")
        content_base64 = "".join(content_value.split())
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError):
            raise BillitServerError("Billit returned invalid Base64 PDF content.") from None
        if not content.startswith(b"%PDF-"):
            raise BillitServerError("Billit returned content that is not a valid PDF file.")

        return DownloadedPdf(
            file_id=file_id,
            filename=filename,
            mime_type=mime_type,
            size_bytes=len(content),
            content_base64=content_base64,
        )

    async def _fast_input_items(self) -> list[FastInputItem]:
        raw = await self.client.list_fast_input_raw()
        try:
            items = [
                FastInputItem.model_validate(
                    {k: v for k, v in entry.items() if k in {"UploadID", "FileID", "Invalid"}}
                )
                for entry in raw
            ]
        except ValidationError:
            raise BillitServerError("Billit returned an invalid Fast Input entry.") from None
        # Billit can repeat identical rows in the queue. Each UploadID is one delete target.
        entries_by_id: dict[int, FastInputItem] = {}
        for item in items:
            previous = entries_by_id.setdefault(item.upload_id, item)
            if previous != item:
                raise BillitServerError(
                    f"Billit returned conflicting records for Fast Input upload {item.upload_id}."
                )
        return list(entries_by_id.values())

    async def list_fast_input_documents(
        self,
        *,
        max_results: int = 20,
        offset: int = 0,
    ) -> FastInputList:
        self._validate_max_results(max_results)
        items = sorted(await self._fast_input_items(), key=lambda item: -item.upload_id)
        end = offset + max_results
        return FastInputList(
            items=items[offset:end],
            next_offset=end if end < len(items) else None,
        )

    async def _queued_item(self, upload_id: int) -> FastInputItem:
        for item in await self._fast_input_items():
            if item.upload_id == upload_id:
                return item
        raise BillitNotFoundError(f"Upload {upload_id} was not found in Fast Input.")

    async def get_fast_input_document(self, upload_id: int) -> DownloadedPdf:
        item = await self._queued_item(upload_id)
        if item.invalid or not item.file_id:
            raise BillitSafetyError(f"Upload {upload_id} has no valid downloadable file.")
        return await self._download_pdf(item.file_id)

    async def preview_fast_input_purchase_invoice(
        self,
        upload_id: int,
        invoice: FastInputInvoiceInput,
    ) -> FastInputInvoicePreview:
        preview, _ = await self._prepare_fast_input_invoice(upload_id, invoice)
        return preview

    async def _prepare_fast_input_invoice(
        self,
        upload_id: int,
        invoice: FastInputInvoiceInput,
    ) -> tuple[FastInputInvoicePreview, DownloadedPdf]:
        cents = Decimal("0.01")
        calculated_total = sum(
            (line.quantity * line.unit_price_excl * (1 + line.vat_percentage / 100)).quantize(
                cents, rounding=ROUND_HALF_UP
            )
            for line in invoice.lines
        )
        if calculated_total != invoice.expected_total:
            raise BillitSafetyError(
                "The lines, including VAT rounded per line, must sum to the PDF total."
            )
        if invoice.expected_vat is not None:
            calculated_excl = sum(
                (line.quantity * line.unit_price_excl).quantize(cents, rounding=ROUND_HALF_UP)
                for line in invoice.lines
            )
            if calculated_total - calculated_excl != invoice.expected_vat:
                raise BillitSafetyError("The line VAT must sum to the stated invoice VAT.")

        pdf = await self.get_fast_input_document(upload_id)
        supplier = await self.client.get_party_raw(invoice.supplier_id)
        name = supplier.get("DisplayName") or supplier.get("Name")
        if (
            str(supplier.get("PartyID")) != str(invoice.supplier_id)
            or str(supplier.get("PartyType", "")).casefold() != "supplier"
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise BillitSafetyError("The specified PartyID could not be verified as a supplier.")
        vat = supplier.get("VATNumber") or None
        account = str(supplier.get("GLAccountCode") or "")
        ventilation = str(supplier.get("VentilationCode") or "")
        default_account = int(account) if account.isdecimal() else None
        default_ventilation = ventilation if ventilation.isdecimal() else None

        existing = await self.client.find_supplier_invoices_by_number_raw(
            invoice.invoice_number,
            supplier_id=invoice.supplier_id,
            max_results=2,
        )
        matches = existing.get("Items")
        if not isinstance(matches, list):
            raise BillitServerError("Billit returned an invalid duplicate-check result.")
        if len(matches) > 1 or existing.get("NextPageLink") or existing.get("nextPageLink"):
            raise BillitSafetyError("Multiple existing expenses match. Reconcile them in Billit.")
        existing_order_id = None
        if matches:
            order_id = matches[0].get("OrderID") if isinstance(matches[0], dict) else None
            if not isinstance(order_id, int) or isinstance(order_id, bool) or order_id <= 0:
                raise BillitServerError("Billit returned an invalid existing expense ID.")
            await self._verify_fast_input_expense(order_id, invoice, pdf)
            existing_order_id = order_id

        digest = sha256(base64.b64decode(pdf.content_base64)).hexdigest()
        revision = sha256(
            repr(
                (
                    self.client.config.party_id,
                    upload_id,
                    pdf.file_id,
                    digest,
                    name,
                    vat,
                    default_account,
                    default_ventilation,
                    invoice.model_dump_json(),
                )
            ).encode()
        ).hexdigest()
        preview = FastInputInvoicePreview(
            upload_id=upload_id,
            file_id=pdf.file_id,
            filename=pdf.filename,
            supplier_name=name,
            supplier_vat_number=vat,
            supplier_account_code=default_account,
            supplier_ventilation_code=default_ventilation,
            invoice=invoice,
            existing_order_id=existing_order_id,
            preview_revision=revision,
        )
        return preview, pdf

    async def _verify_fast_input_expense(
        self,
        order_id: int,
        invoice: FastInputInvoiceInput,
        source: DownloadedPdf,
    ) -> None:
        try:
            saved = await self.get_supplier_invoice(order_id, include_raw=True)
            raw = saved.raw or {}
            supplier_id = raw.get("SupplierID") or (
                saved.supplier_details.supplier_id if saved.supplier_details else None
            )
            if (
                saved.order_id != order_id
                or str(supplier_id) != str(invoice.supplier_id)
                or saved.document_number != invoice.invoice_number
                or not saved.issue_date
                or saved.issue_date.date() != invoice.issue_date
                or not saved.due_date
                or saved.due_date.date() != invoice.due_date
                or saved.total != invoice.expected_total
                or saved.currency != invoice.currency
                or (
                    invoice.payment_reference
                    and saved.payment_reference != invoice.payment_reference
                )
                or not saved.pdf
                or not saved.pdf.file_id
            ):
                raise BillitVerificationError("The expense fields did not match the preview.")
            try:
                self._verify_fast_input_accounting(raw, invoice)
            except (ValueError, InvalidOperation):
                raise BillitVerificationError(
                    "Billit returned invalid accounting fields."
                ) from None
            attached = await self._download_pdf(
                saved.pdf.file_id,
                reference_filename=saved.pdf.filename,
                reference_mime=saved.pdf.mime_type or source.mime_type,
            )
            if base64.b64decode(attached.content_base64) != base64.b64decode(source.content_base64):
                raise BillitVerificationError("The saved expense did not contain the original PDF.")
        except BillitVerificationError as exc:
            raise BillitVerificationError(
                f"Expense {order_id}: {exc} The Fast Input upload was not removed."
            ) from None
        except (BillitError, ValueError, KeyError):
            raise BillitVerificationError(
                f"Expense {order_id} could not be verified as matching the proposed expense "
                "and original PDF. The Fast Input upload was not removed. Review it in Billit."
            ) from None

    @staticmethod
    def _verify_fast_input_accounting(
        raw: dict[str, object],
        invoice: FastInputInvoiceInput,
    ) -> None:
        for key, expected in (
            ("AccountCode", invoice.account_code),
            ("VentilationCode", invoice.ventilation_code),
        ):
            if expected is None:
                continue
            if str(raw.get(key)) != str(expected):
                raise BillitVerificationError(f"Billit did not save the previewed {key}.")
            lines = raw.get("OrderLines") or raw.get("Orderlines")
            if isinstance(lines, list) and any(
                isinstance(line, dict)
                and line.get(key) is not None
                and str(line[key]) != str(expected)
                for line in lines
            ):
                raise BillitVerificationError(f"Billit returned a conflicting line {key}.")
        if (
            invoice.expected_vat is not None
            and Decimal(str(raw.get("TotalVAT"))) != invoice.expected_vat
        ):
            raise BillitVerificationError("Billit did not save the previewed VAT amount.")
        payment = invoice.recorded_payment
        if payment is None:
            return
        if (
            raw.get("Paid") is not True
            or datetime.fromisoformat(str(raw.get("PaidDate"))).date() != payment.paid_date
            or raw.get("PaymentMethod") != payment.method.value
            or Decimal(str(raw.get("ToPay"))) != 0
        ):
            raise BillitVerificationError("Billit did not save the full payment as previewed.")

    async def save_fast_input_purchase_invoice(
        self,
        upload_id: int,
        invoice: FastInputInvoiceInput,
        *,
        preview_revision: str,
    ) -> FastInputSaveResult:
        self._ensure_write_allowed()
        async with _fast_input_save_lock:
            preview, pdf = await self._prepare_fast_input_invoice(upload_id, invoice)
            if preview.preview_revision != preview_revision:
                raise BillitSafetyError("The upload or invoice changed. Review a fresh preview.")
            order_id = preview.existing_order_id
            created = order_id is None
            if order_id is None:
                key = str(
                    uuid5(
                        NAMESPACE_URL,
                        f"billit:expense:{self.client.config.party_id}:"
                        f"{invoice.supplier_id}:{invoice.invoice_number}",
                    )
                )
                order_id = await self.client.save_purchase_invoice_raw(
                    fast_input_invoice_to_billit(invoice, pdf),
                    idempotency_key=key,
                )
                await self._verify_fast_input_expense(order_id, invoice, pdf)

            result = FastInputSaveResult(
                upload_id=upload_id,
                order_id=order_id,
                invoice_number=invoice.invoice_number,
                created=created,
                queue_removed=False,
                verified_account_code=invoice.account_code,
                verified_ventilation_code=invoice.ventilation_code,
                verified_vat=invoice.expected_vat,
                verified_recorded_payment=invoice.recorded_payment,
            )
            try:
                items = await self._fast_input_items()
                current = next((item for item in items if item.upload_id == upload_id), None)
                if current is not None:
                    if current.file_id != preview.file_id or current.invalid:
                        result.cleanup_error = "The queue entry changed and was not deleted."
                        return result
                    await self.client.delete_fast_input(upload_id)
                    items = await self._fast_input_items()
                result.queue_removed = all(item.upload_id != upload_id for item in items)
                if not result.queue_removed:
                    result.cleanup_error = "The upload is still visible in Fast Input."
            except BillitError:
                result.cleanup_error = (
                    "The expense was verified, but queue cleanup could not be verified. "
                    "Check Fast Input before retrying."
                )
            return result

    async def find_invoices_by_payment_reference(
        self,
        payment_reference: str,
        *,
        max_results: int = 10,
    ) -> InvoiceReferenceSearchResult:
        reference = payment_reference.strip()
        if not reference:
            raise ValueError("payment_reference must not be empty")
        raw = await self.client.find_invoices_by_payment_reference_raw(
            reference,
            max_results=max_results,
        )
        return reference_search_from_billit(raw)

    async def list_unpaid_invoices(self, *, max_results: int = 10) -> UnpaidInvoiceList:
        if not 1 <= max_results <= 100:
            raise ValueError("max_results must be between 1 and 100")
        raw = await self.client.list_unpaid_invoices_raw(max_results=max_results)
        return unpaid_invoices_from_billit(raw, max_results=max_results)

    async def get_supplier_invoice(
        self,
        invoice_id: int,
        *,
        include_raw: bool = False,
    ) -> SupplierDocumentView:
        raw = await self.client.get_invoice_raw(invoice_id)
        self._ensure_supplier_document(raw, invoice_id, expected_type="invoice")
        return supplier_document_from_billit(raw, include_raw=include_raw)

    async def list_supplier_invoices(
        self,
        *,
        max_results: int = 10,
        unpaid_only: bool = False,
    ) -> SupplierDocumentList:
        self._validate_max_results(max_results)
        raw = await self.client.list_supplier_invoices_raw(
            max_results=max_results,
            unpaid_only=unpaid_only,
        )
        return supplier_documents_from_billit(raw, max_results=max_results)

    async def list_supplier_credit_notes(
        self,
        *,
        max_results: int = 10,
    ) -> SupplierDocumentList:
        self._validate_max_results(max_results)
        raw = await self.client.list_supplier_credit_notes_raw(max_results=max_results)
        return supplier_documents_from_billit(raw, max_results=max_results)

    async def find_supplier_invoices_by_number(
        self,
        invoice_number: str,
        *,
        max_results: int = 10,
    ) -> SupplierInvoiceSearchResult:
        query = invoice_number.strip()
        if not query:
            raise ValueError("invoice_number must not be empty")
        self._validate_max_results(max_results)
        raw = await self.client.find_supplier_invoices_by_number_raw(
            query,
            max_results=max_results,
        )
        return supplier_invoice_search_from_billit(
            raw,
            query=query,
            max_results=max_results,
        )

    async def find_supplier_invoices_by_supplier_name(
        self,
        supplier_name: str,
        *,
        max_results: int = 10,
        unpaid_only: bool = False,
    ) -> SupplierInvoiceSearchResult:
        query = supplier_name.strip()
        if not query:
            raise ValueError("supplier_name must not be empty")
        self._validate_max_results(max_results)

        supplier_data = await self.client.search_suppliers_raw(query, max_results=100)
        normalized_query = _normalize_name(query)
        matched_ids: list[int] = []
        for party in _items(supplier_data):
            party_id = _party_id(party)
            names = _party_names(party)
            if party_id is not None and any(
                normalized_query in _normalize_name(name) for name in names
            ):
                matched_ids.append(party_id)
        matched_ids = list(dict.fromkeys(matched_ids))

        invoices = await self.client.find_supplier_invoices_by_supplier_ids_raw(
            matched_ids,
            max_results=max_results,
            unpaid_only=unpaid_only,
        )
        supplier_results_have_more = bool(
            supplier_data.get("NextPageLink") or supplier_data.get("nextPageLink")
        )
        return supplier_invoice_search_from_billit(
            invoices,
            query=query,
            matched_supplier_count=len(matched_ids),
            max_results=max_results,
            supplier_results_have_more=supplier_results_have_more,
        )

    async def find_invoices_by_customer_name(
        self,
        customer_name: str,
        *,
        max_results: int = 10,
    ) -> CustomerInvoiceSearchResult:
        query = customer_name.strip()
        if not query:
            raise ValueError("customer_name must not be empty")
        if not 1 <= max_results <= 100:
            raise ValueError("max_results must be between 1 and 100")

        customer_data = await self.client.search_customers_raw(query, max_results=100)
        normalized_query = _normalize_name(query)
        matched_ids: list[int] = []
        for party in _items(customer_data):
            party_id = _party_id(party)
            names = _party_names(party)
            if party_id is not None and any(
                normalized_query in _normalize_name(name) for name in names
            ):
                matched_ids.append(party_id)
        matched_ids = list(dict.fromkeys(matched_ids))

        invoices = await self.client.find_invoices_by_customer_ids_raw(
            matched_ids,
            max_results=max_results,
        )
        customer_results_have_more = bool(
            customer_data.get("NextPageLink") or customer_data.get("nextPageLink")
        )
        return customer_invoice_search_from_billit(
            invoices,
            query=query,
            matched_customer_count=len(matched_ids),
            max_results=max_results,
            customer_results_have_more=customer_results_have_more,
        )

    async def check_peppol_recipient(self, invoice_id: int) -> PeppolRecipientCapability:
        current = await self.client.get_invoice_raw(invoice_id)
        self._ensure_outgoing_sales_invoice(current, invoice_id, operation="Peppol check")
        return await self._check_peppol_for_order(
            current,
            invoice_id,
            required_document_type=PeppolDocumentType.INVOICE,
        )

    async def mark_invoice_paid(
        self,
        invoice_id: int,
        *,
        paid_at: datetime,
        note: str | None = None,
        payment_method: PaymentMethod | None = None,
    ) -> PaymentStatus:
        self._ensure_write_allowed()
        current = await self.client.get_invoice_raw(invoice_id)
        self._ensure_outgoing_sales_invoice(current, invoice_id, operation="payment")
        if bool(current.get("Paid", False)):
            return payment_status_from_billit(current, already_paid=True)

        await self.client.mark_invoice_paid(
            invoice_id,
            paid_at=paid_at,
            internal_info=note,
            payment_method=payment_method,
        )
        updated = await self.client.get_invoice_raw(invoice_id)
        if not bool(updated.get("Paid", False)):
            raise BillitVerificationError(
                f"Billit accepted the update for invoice {invoice_id}, but Paid=true "
                "was not visible during verification. Check Billit before retrying."
            )
        return payment_status_from_billit(updated, already_paid=False)

    async def mark_invoice_sent(self, invoice_id: int) -> InvoiceStatus:
        self._ensure_write_allowed()
        current = await self.client.get_invoice_raw(invoice_id)
        self._ensure_outgoing_sales_invoice(current, invoice_id, operation="sent-status update")
        if bool(current.get("IsSent", False)):
            return invoice_status_from_billit(current, already_sent=True)

        await self.client.mark_order_sent(invoice_id)
        updated = await self.client.get_invoice_raw(invoice_id)
        if not bool(updated.get("IsSent", False)):
            raise BillitVerificationError(
                f"Billit accepted the update for invoice {invoice_id}, but IsSent=true "
                "was not visible during verification. Check Billit before retrying."
            )
        return invoice_status_from_billit(updated)

    async def create_invoice(
        self,
        invoice: CreateInvoiceInput,
        *,
        idempotency_key: str | None = None,
    ) -> CreatedInvoice:
        self._ensure_write_allowed()
        key = idempotency_key or str(uuid4())
        invoice_id = await self.client.create_invoice_raw(
            create_invoice_to_billit(invoice),
            idempotency_key=key,
        )
        return CreatedInvoice(
            invoice_id=invoice_id,
            invoice_number=invoice.invoice_number,
            idempotency_key=key,
            sent=False,
        )

    async def create_credit_note_from_invoice(
        self,
        invoice_id: int,
        *,
        credit_note_number: str,
        issue_date: date,
        due_date: date | None = None,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> CreatedCreditNote:
        self._ensure_write_allowed()
        number = credit_note_number.strip()
        if not number:
            raise ValueError("credit_note_number must not be empty")
        if due_date is not None and due_date < issue_date:
            raise ValueError("due_date must be on or after issue_date")

        source = await self.client.get_invoice_raw(invoice_id)
        self._ensure_outgoing_sales_invoice(source, invoice_id, operation="credit-note creation")
        key = idempotency_key or str(uuid4())
        try:
            payload = credit_note_from_invoice_to_billit(
                source,
                credit_note_number=number,
                issue_date=issue_date,
                due_date=due_date,
                reason=reason.strip() if reason and reason.strip() else None,
            )
        except ValueError as error:
            raise BillitSafetyError(
                f"Invoice {invoice_id} cannot be converted safely: {error} Nothing was created."
            ) from error

        credit_note_id = await self.client.create_credit_note_raw(
            payload,
            idempotency_key=key,
        )
        created = await self.client.get_invoice_raw(credit_note_id)
        self._ensure_outgoing_credit_note(created, credit_note_id, operation="verification")
        if str(created.get("OrderNumber", "")) != number or str(
            created.get("AboutInvoiceNumber", "")
        ) != str(source.get("OrderNumber", "")):
            raise BillitVerificationError(
                f"Billit created order {credit_note_id}, but its credit-note number or source "
                "invoice link could not be verified. Inspect Billit before retrying."
            )
        return created_credit_note_from_billit(
            created,
            source_invoice_id=invoice_id,
            idempotency_key=key,
        )

    async def mark_credit_note_paid(
        self,
        credit_note_id: int,
        *,
        paid_at: datetime,
        note: str | None = None,
        payment_method: PaymentMethod | None = None,
    ) -> CreditNoteStatus:
        self._ensure_write_allowed()
        current = await self.client.get_invoice_raw(credit_note_id)
        self._ensure_outgoing_credit_note(current, credit_note_id, operation="payment")
        if bool(current.get("Paid", False)):
            return credit_note_status_from_billit(current, already_paid=True)

        await self.client.mark_invoice_paid(
            credit_note_id,
            paid_at=paid_at,
            internal_info=note,
            payment_method=payment_method,
        )
        updated = await self.client.get_invoice_raw(credit_note_id)
        if not bool(updated.get("Paid", False)):
            raise BillitVerificationError(
                f"Billit accepted the update for credit note {credit_note_id}, but Paid=true "
                "was not visible during verification. Check Billit before retrying."
            )
        return credit_note_status_from_billit(updated)

    async def mark_credit_note_sent(self, credit_note_id: int) -> CreditNoteStatus:
        self._ensure_write_allowed()
        current = await self.client.get_invoice_raw(credit_note_id)
        self._ensure_outgoing_credit_note(current, credit_note_id, operation="sent-status update")
        if bool(current.get("IsSent", False)):
            return credit_note_status_from_billit(current, already_sent=True)

        await self.client.mark_order_sent(credit_note_id)
        updated = await self.client.get_invoice_raw(credit_note_id)
        if not bool(updated.get("IsSent", False)):
            raise BillitVerificationError(
                f"Billit accepted the update for credit note {credit_note_id}, but IsSent=true "
                "was not visible during verification. Check Billit before retrying."
            )
        return credit_note_status_from_billit(updated)

    async def send_credit_note(
        self,
        credit_note_id: int,
        *,
        transport: InvoiceDeliveryMethod,
    ) -> CreditNoteSendStatus:
        self._ensure_write_allowed()
        current = await self.client.get_invoice_raw(credit_note_id)
        self._ensure_outgoing_credit_note(current, credit_note_id, operation="delivery")

        if bool(current.get("IsSent", False)):
            return credit_note_send_status_from_billit(
                current,
                transport=transport,
                already_sent=True,
            )

        if transport is InvoiceDeliveryMethod.EMAIL:
            self._ensure_customer_email(current, credit_note_id, label="Credit note")

        peppol_capability = None
        if transport is InvoiceDeliveryMethod.PEPPOL:
            peppol_capability = await self._check_peppol_for_order(
                current,
                credit_note_id,
                required_document_type=PeppolDocumentType.CREDIT_NOTE,
            )
            if not peppol_capability.can_receive_required_document:
                raise BillitSafetyError(
                    f"Credit note {credit_note_id} was not sent: {peppol_capability.reason}"
                )

        await self.client.send_credit_note(credit_note_id, transport=transport)
        updated = await self.client.get_invoice_raw(credit_note_id)
        if not bool(updated.get("IsSent", False)):
            raise BillitVerificationError(
                f"Billit accepted the send command for credit note {credit_note_id}, but "
                "IsSent=true was not visible during verification. Check Billit before retrying."
            )
        return credit_note_send_status_from_billit(
            updated,
            transport=transport,
            already_sent=False,
            peppol_capability=peppol_capability,
        )

    async def send_invoice(
        self,
        invoice_id: int,
        *,
        transport: InvoiceDeliveryMethod,
    ) -> InvoiceSendStatus:
        self._ensure_write_allowed()
        current = await self.client.get_invoice_raw(invoice_id)
        self._ensure_outgoing_sales_invoice(current, invoice_id, operation="delivery")

        if bool(current.get("IsSent", False)):
            return invoice_send_status_from_billit(
                current,
                transport=transport,
                already_sent=True,
            )

        if transport is InvoiceDeliveryMethod.EMAIL:
            self._ensure_customer_email(current, invoice_id, label="Invoice")

        peppol_capability = None
        if transport is InvoiceDeliveryMethod.PEPPOL:
            peppol_capability = await self._check_peppol_for_order(
                current,
                invoice_id,
                required_document_type=PeppolDocumentType.INVOICE,
            )
            if not peppol_capability.can_receive_required_document:
                raise BillitSafetyError(
                    f"Invoice {invoice_id} was not sent: {peppol_capability.reason}"
                )

        await self.client.send_invoice(invoice_id, transport=transport)
        updated = await self.client.get_invoice_raw(invoice_id)
        if not bool(updated.get("IsSent", False)):
            raise BillitVerificationError(
                f"Billit accepted the send command for invoice {invoice_id}, but IsSent=true "
                "was not visible during verification. Check Billit before retrying."
            )
        return invoice_send_status_from_billit(
            updated,
            transport=transport,
            already_sent=False,
            peppol_capability=peppol_capability,
        )

    async def _check_peppol_for_order(
        self,
        order: dict[str, object],
        order_id: int,
        *,
        required_document_type: PeppolDocumentType,
    ) -> PeppolRecipientCapability:
        customer = order.get("Customer")
        if not isinstance(customer, dict):
            customer = order.get("CounterParty")
        if not isinstance(customer, dict):
            raise BillitSafetyError(
                f"Order {order_id} has no customer data for a Peppol capability check."
            )

        identifiers = _peppol_identifiers(customer)
        if not identifiers:
            raise BillitSafetyError(
                f"Order {order_id} has no customer VAT or Peppol identifier; nothing was sent."
            )
        customer_name = next(iter(_party_names(customer)), None)
        fallback: PeppolRecipientCapability | None = None
        for identifier in identifiers:
            raw = await self.client.get_peppol_participant_raw(identifier)
            capability = peppol_capability_from_billit(
                raw,
                invoice_id=order_id,
                customer=customer_name,
                checked_identifier=identifier,
                required_document_type=required_document_type,
            )
            if capability.can_receive_required_document:
                return capability
            if fallback is None or capability.registered:
                fallback = capability
        assert fallback is not None
        return fallback

    def _ensure_write_allowed(self) -> None:
        config = self.client.config
        if (
            config.environment is BillitEnvironment.PRODUCTION
            and not config.allow_production_writes
        ):
            raise BillitSafetyError(
                "Production writes are disabled. Set BILLIT_ALLOW_PRODUCTION_WRITES=true only "
                "after reviewing the invoice and operation."
            )

    @staticmethod
    def _ensure_outgoing_sales_invoice(
        invoice: dict[str, object],
        invoice_id: int,
        *,
        operation: str,
    ) -> None:
        order_type = str(invoice.get("OrderType", "")).lower()
        order_direction = str(invoice.get("OrderDirection", "")).lower()
        if order_type != "invoice" or order_direction != "income":
            raise BillitSafetyError(
                f"Order {invoice_id} is not an outgoing sales invoice; "
                f"no {operation} action was taken."
            )

    @staticmethod
    def _ensure_outgoing_credit_note(
        order: dict[str, object],
        order_id: int,
        *,
        operation: str,
    ) -> None:
        order_type = str(order.get("OrderType", "")).lower()
        order_direction = str(order.get("OrderDirection", "")).lower()
        if order_type != "creditnote" or order_direction != "income":
            raise BillitSafetyError(
                f"Order {order_id} is not an outgoing sales credit note; "
                f"no {operation} action was taken."
            )

    @staticmethod
    def _ensure_supplier_document(
        order: dict[str, object],
        order_id: int,
        *,
        expected_type: str,
    ) -> None:
        order_type = str(order.get("OrderType", "")).lower()
        order_direction = str(order.get("OrderDirection", "")).lower()
        if order_type != expected_type or order_direction != "cost":
            raise BillitSafetyError(
                f"Order {order_id} is not a supplier {expected_type}; nothing was returned."
            )

    @staticmethod
    def _validate_max_results(max_results: int) -> None:
        if not 1 <= max_results <= 100:
            raise ValueError("max_results must be between 1 and 100")

    @staticmethod
    def _ensure_customer_email(
        order: dict[str, object],
        order_id: int,
        *,
        label: str,
    ) -> None:
        customer = order.get("Customer")
        if not isinstance(customer, dict):
            customer = order.get("CounterParty")
        email = customer.get("Email") if isinstance(customer, dict) else None
        if not isinstance(email, str) or not email.strip():
            raise BillitSafetyError(
                f"{label} {order_id} has no customer email address; nothing was sent."
            )


def _items(data: dict[str, object]) -> list[dict[str, object]]:
    raw_items = data.get("Items") or data.get("items") or data.get("value") or []
    if not isinstance(raw_items, list):
        return []
    return [item for item in raw_items if isinstance(item, dict)]


def _party_id(party: dict[str, object]) -> int | None:
    value = party.get("PartyID") or party.get("CustomerID")
    try:
        return int(str(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _party_names(party: dict[str, object]) -> list[str]:
    values = [party.get("DisplayName"), party.get("Name"), party.get("CommercialName")]
    return [str(value).strip() for value in values if value is not None and str(value).strip()]


def _normalize_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return " ".join("".join(char for char in decomposed if not unicodedata.combining(char)).split())


def _peppol_identifiers(customer: dict[str, object]) -> list[str]:
    identifiers: list[str] = []
    for key in ("VATNumber", "EnterpriseNumber", "CompanyNumber", "CBE"):
        value = customer.get(key)
        if value is not None and str(value).strip():
            identifiers.append(str(value).strip())

    raw_identifiers = customer.get("Identifiers") or []
    if isinstance(raw_identifiers, list):
        for item in raw_identifiers:
            if isinstance(item, str) and item.strip():
                identifiers.append(item.strip())
                continue
            if not isinstance(item, dict):
                continue
            value = item.get("Identifier") or item.get("Value")
            if value is None or not str(value).strip():
                continue
            identifier = str(value).strip()
            scheme = item.get("SchemeID") or item.get("Scheme")
            if scheme is not None and str(scheme).strip() and ":" not in identifier:
                identifier = f"{str(scheme).strip()}:{identifier}"
            identifiers.append(identifier)
    return list(dict.fromkeys(identifiers))
