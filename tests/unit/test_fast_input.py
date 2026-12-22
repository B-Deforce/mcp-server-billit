from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from mcp_server_billit import BillitClient, BillitConfig, BillitEnvironment
from mcp_server_billit.errors import (
    BillitSafetyError,
    BillitServerError,
    BillitValidationError,
    BillitVerificationError,
)
from mcp_server_billit.models import CreateInvoiceLine, FastInputInvoiceInput
from mcp_server_billit.service import BillitService

PDF = base64.b64encode(b"%PDF-1.4\noriginal PDF").decode()
UPLOAD = {"UploadID": 42, "FileID": "original", "Invalid": False}
INPUT = FastInputInvoiceInput(
    supplier_id=33,
    invoice_number="SUP-123",
    issue_date=date(2026, 12, 1),
    due_date=date(2026, 12, 31),
    currency="EUR",
    expected_total=Decimal("121"),
    lines=[
        CreateInvoiceLine(
            description="Goods",
            quantity=Decimal(1),
            unit_price_excl=Decimal(100),
            vat_percentage=Decimal(21),
        )
    ],
)


@dataclass
class BillitMock:
    queue: list[dict[str, Any]] = field(default_factory=lambda: [UPLOAD.copy()])
    calls: list[tuple[str, str]] = field(default_factory=list)
    saved: dict[str, Any] | None = None
    fail: str | None = None
    expected_post_fields: dict[str, Any] = field(default_factory=dict)
    readback_fields: dict[str, Any] = field(default_factory=dict)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        assert request.headers["PartyID"] == "7"
        if path == "/v1/toProcess":
            return httpx.Response(200, json=self.queue)
        if path == "/v1/parties/33":
            return httpx.Response(
                200,
                json={
                    "PartyID": 33,
                    "PartyType": "Supplier",
                    "Name": "Example",
                    "GLAccountCode": 615200,
                    "VentilationCode": "55",
                },
            )
        if path == "/v1/files/original" or path == "/v1/files/saved":
            content = PDF
            if path.endswith("saved") and self.fail == "pdf":
                content = base64.b64encode(b"%PDF-1.4\ndifferent PDF").decode()
            return httpx.Response(
                200,
                json={
                    "FileID": path.rsplit("/", 1)[1],
                    "FileName": "original.pdf",
                    "MimeType": "application/pdf",
                    "FileContent": content,
                },
            )
        if path == "/v1/orders" and method == "GET":
            assert "OrderDirection eq 'Cost'" in request.url.params["$filter"]
            assert "OrderNumber eq 'SUP-123'" in request.url.params["$filter"]
            assert "CounterParty/PartyID eq 33" in request.url.params["$filter"]
            return httpx.Response(200, json={"Items": [{"OrderID": 99}] if self.saved else []})
        if path == "/v1/orders" and method == "POST":
            data = json.loads(request.content)
            assert request.headers["Idempotent-Key"]
            assert data["SupplierID"] == 33
            assert data["OrderType"] == "Invoice" and data["OrderDirection"] == "Cost"
            assert data["OrderPDF"]["FileContent"] == PDF
            assert "FileID" not in data["OrderPDF"]
            assert "IsSent" not in data
            if self.expected_post_fields:
                assert {
                    key: data.get(key) for key in self.expected_post_fields
                } == self.expected_post_fields
                assert "ToPay" not in data
            else:
                assert "Paid" not in data
            if self.fail == "post":
                return httpx.Response(400, json={"description": "Example validation failure"})
            self.saved = data | {
                "OrderID": 99,
                "TotalIncl": 121,
                "OrderPDF": {"FileID": "saved"},
            }
            self.saved.update(self.readback_fields)
            return httpx.Response(200, json=99)
        if path == "/v1/orders/99":
            return httpx.Response(200, json=self.saved)
        if path == "/v1/toProcess/42" and method == "DELETE":
            assert request.content == b""
            if self.fail == "delete":
                return httpx.Response(503)
            self.queue = [item for item in self.queue if item["UploadID"] != 42]
            return httpx.Response(200)
        raise AssertionError(f"Unexpected Billit request: {method} {path}")


def make_client(
    mock: BillitMock,
    *,
    environment: BillitEnvironment = BillitEnvironment.SANDBOX,
) -> BillitClient:
    config = BillitConfig.model_validate(
        {
            "api_key": "test-key",
            "party_id": 7,
            "environment": environment,
            "get_retries": 0,
        }
    )
    return BillitClient(config, transport=httpx.MockTransport(mock))


@pytest.mark.asyncio
async def test_preview_is_read_only_and_save_verifies_before_deleting() -> None:
    fake = BillitMock(queue=[UPLOAD.copy(), {"UploadID": 41, "FileID": "original"}])
    async with make_client(fake) as client:
        service = BillitService(client)
        listed = await service.list_fast_input_documents(max_results=1)
        assert listed.next_offset == 1
        assert listed.items[0].model_dump() == {
            "upload_id": 42,
            "file_id": "original",
            "invalid": False,
        }
        preview = await service.preview_fast_input_purchase_invoice(42, INPUT)
        assert preview.supplier_name == "Example"
        assert all(method == "GET" for method, _ in fake.calls)

        saved = await service.save_fast_input_purchase_invoice(
            42,
            INPUT,
            preview_revision=preview.preview_revision,
        )
        assert saved.order_id == 99 and saved.created and saved.queue_removed
        assert [item["UploadID"] for item in fake.queue] == [41]
        assert fake.calls[-6:] == [
            ("POST", "/v1/orders"),
            ("GET", "/v1/orders/99"),
            ("GET", "/v1/files/saved"),
            ("GET", "/v1/toProcess"),
            ("DELETE", "/v1/toProcess/42"),
            ("GET", "/v1/toProcess"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("post", BillitValidationError),
        ("pdf", BillitVerificationError),
    ],
)
async def test_failed_save_or_pdf_verification_leaves_upload(
    failure: str,
    error: type[Exception],
) -> None:
    fake = BillitMock(fail=failure)
    async with make_client(fake) as client:
        service = BillitService(client)
        preview = await service.preview_fast_input_purchase_invoice(42, INPUT)
        with pytest.raises(error):
            await service.save_fast_input_purchase_invoice(
                42,
                INPUT,
                preview_revision=preview.preview_revision,
            )
    assert fake.queue == [UPLOAD]
    assert all(method != "DELETE" for method, _ in fake.calls)


@pytest.mark.asyncio
async def test_cleanup_retry_reuses_the_verified_expense() -> None:
    fake = BillitMock(fail="delete")
    async with make_client(fake) as client:
        service = BillitService(client)
        preview = await service.preview_fast_input_purchase_invoice(42, INPUT)
        first = await service.save_fast_input_purchase_invoice(
            42,
            INPUT,
            preview_revision=preview.preview_revision,
        )
        assert first.created and not first.queue_removed and first.cleanup_error
        fake.fail = None
        again = await service.preview_fast_input_purchase_invoice(42, INPUT)
        assert again.existing_order_id == first.order_id
        second = await service.save_fast_input_purchase_invoice(
            42,
            INPUT,
            preview_revision=again.preview_revision,
        )
        assert second.queue_removed and not second.created and second.order_id == first.order_id
        assert fake.calls.count(("POST", "/v1/orders")) == 1


@pytest.mark.asyncio
async def test_stale_preview_and_production_gate_cannot_write() -> None:
    fake = BillitMock()
    async with make_client(fake) as client:
        service = BillitService(client)
        with pytest.raises(BillitSafetyError, match="fresh preview"):
            await service.save_fast_input_purchase_invoice(42, INPUT, preview_revision="0" * 64)
    async with make_client(fake, environment=BillitEnvironment.PRODUCTION) as client:
        service = BillitService(client)
        with pytest.raises(BillitSafetyError, match="Production writes are disabled"):
            await service.save_fast_input_purchase_invoice(42, INPUT, preview_revision="0" * 64)
    assert all(method == "GET" for method, _ in fake.calls)


@pytest.mark.asyncio
async def test_queue_collapses_identical_rows_before_paging_and_saving() -> None:
    other = {"UploadID": 41, "FileID": "original", "Invalid": False}
    fake = BillitMock(queue=[UPLOAD.copy(), other, UPLOAD.copy(), other.copy()])
    async with make_client(fake) as client:
        service = BillitService(client)
        listed = await service.list_fast_input_documents(max_results=1, offset=1)
        assert [item.upload_id for item in listed.items] == [41]
        assert listed.next_offset is None
        preview = await service.preview_fast_input_purchase_invoice(42, INPUT)
        saved = await service.save_fast_input_purchase_invoice(
            42,
            INPUT,
            preview_revision=preview.preview_revision,
        )
        assert saved.queue_removed
        assert fake.queue == [other, other]
        assert fake.calls.count(("DELETE", "/v1/toProcess/42")) == 1


@pytest.mark.asyncio
async def test_conflicting_queue_rows_cannot_be_saved_or_deleted() -> None:
    fake = BillitMock(queue=[UPLOAD.copy(), UPLOAD | {"FileID": "different"}])
    async with make_client(fake) as client:
        service = BillitService(client)
        with pytest.raises(BillitServerError, match="conflicting records"):
            await service.save_fast_input_purchase_invoice(
                42,
                INPUT,
                preview_revision="0" * 64,
            )
    assert fake.calls == [("GET", "/v1/toProcess")]


CARD_INVOICE = FastInputInvoiceInput.model_validate(
    INPUT.model_dump()
    | {
        "account_code": 615200,
        "ventilation_code": "55",
        "expected_vat": "21",
        "recorded_payment": {"paid_date": "2026-12-01", "method": "Visa"},
    }
)
CARD_POST = {
    "Paid": True,
    "PaidDate": "2026-12-01T00:00:00",
    "PaymentMethod": "Visa",
    "AccountCode": 615200,
    "VentilationCode": "55",
}


@pytest.mark.asyncio
async def test_save_verifies_accounting_and_existing_card_payment_before_removal() -> None:
    fake = BillitMock(expected_post_fields=CARD_POST, readback_fields={"ToPay": 0, "TotalVAT": 21})
    async with make_client(fake) as client:
        service = BillitService(client)
        preview = await service.preview_fast_input_purchase_invoice(42, CARD_INVOICE)
        assert preview.supplier_account_code == 615200
        assert preview.supplier_ventilation_code == "55"
        assert preview.invoice.recorded_payment == CARD_INVOICE.recorded_payment
        saved = await service.save_fast_input_purchase_invoice(
            42,
            CARD_INVOICE,
            preview_revision=preview.preview_revision,
        )
    assert saved.queue_removed
    assert saved.verified_account_code == 615200
    assert saved.verified_ventilation_code == "55"
    assert saved.verified_vat == Decimal("21")
    assert saved.verified_recorded_payment == CARD_INVOICE.recorded_payment


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mismatch",
    [
        {"Paid": False},
        {"PaidDate": "2026-12-02T00:00:00"},
        {"PaymentMethod": "Wired"},
        {"ToPay": 1},
        {"AccountCode": 615100},
        {"VentilationCode": "21"},
        {"TotalVAT": 20},
        {"OrderLines": [{"AccountCode": 615100}]},
    ],
)
async def test_accounting_or_payment_mismatch_leaves_upload(mismatch: dict[str, Any]) -> None:
    fake = BillitMock(
        expected_post_fields=CARD_POST,
        readback_fields={"ToPay": 0, "TotalVAT": 21} | mismatch,
    )
    async with make_client(fake) as client:
        service = BillitService(client)
        preview = await service.preview_fast_input_purchase_invoice(42, CARD_INVOICE)
        with pytest.raises(BillitVerificationError, match="Fast Input upload was not removed"):
            await service.save_fast_input_purchase_invoice(
                42,
                CARD_INVOICE,
                preview_revision=preview.preview_revision,
            )
    assert fake.queue == [UPLOAD]
    assert all(method != "DELETE" for method, _ in fake.calls)


@pytest.mark.asyncio
async def test_wrong_source_vat_fails_before_any_request() -> None:
    fake = BillitMock()
    async with make_client(fake) as client:
        service = BillitService(client)
        with pytest.raises(BillitSafetyError, match="line VAT"):
            await service.preview_fast_input_purchase_invoice(
                42,
                CARD_INVOICE.model_copy(update={"expected_vat": Decimal("0")}),
            )
    assert fake.calls == []


@pytest.mark.asyncio
async def test_adding_a_payment_after_preview_requires_fresh_approval() -> None:
    fake = BillitMock()
    async with make_client(fake) as client:
        service = BillitService(client)
        preview = await service.preview_fast_input_purchase_invoice(42, INPUT)
        added = INPUT.model_copy(update={"recorded_payment": CARD_INVOICE.recorded_payment})
        with pytest.raises(BillitSafetyError, match="fresh preview"):
            await service.save_fast_input_purchase_invoice(
                42,
                added,
                preview_revision=preview.preview_revision,
            )
    assert all(method == "GET" for method, _ in fake.calls)
