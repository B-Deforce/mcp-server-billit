# Changelog

All notable changes to this project will be documented here.

## 0.9.0

- Carry reviewed accounting and existing full-payment details through Fast Input expense creation.
- Verify explicitly provided account, VAT, payment method and payment date before queue removal.

## 0.8.1

- Deduplicate identical Fast Input entries by upload ID. Conflicting entries stop processing.

## 0.8.0

- List Fast Input uploads, read the original PDF and preview a purchase invoice.
- Save the reviewed expense and remove the source only after verifying the invoice and PDF.

## 0.7.0 - 2026-09-22

- Add read-only `download_invoice_pdf`, which resolves `OrderPDF.FileID`, retrieves
  `GET /v1/files/{FileID}`, validates the returned PDF, and exposes it as an embedded MCP resource.

## 0.6.0 - 2026-09-17

- Add `mark_invoice_sent` to set `IsSent=true` on an outgoing sales invoice without email or
  Peppol delivery.
- Verify invoice type, direction, and the persisted sent state before returning success.

## 0.1.0 - 2026-09-03

- Add async Billit client with typed, redacted errors and conservative GET retries.
- Add normalized invoice models and mapping.
- Add `get_invoice`, `mark_invoice_paid`, and basic `create_invoice` MCP tools.
- Add read-only `find_invoices_by_payment_reference` with a safely escaped, fixed OData filter.
- Add production-write guard, write verification, and idempotent invoice creation.
- Add unit tests, read-only sandbox integration test, CI, and security documentation.
