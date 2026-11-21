# S3.1 — Invoice

Implements commercial **Products**, **Line items**, **Invoices** (with customizable statuses, issue/due dates, and downloadable PDFs), **Payments**, and **Deal-to-Draft-Invoice / Deal-to-Job** pre-fill across `jojoCRM` and `jojoCRM-frontend`.

> **Scope note:** Warehouse inventory deductions, returns on void, and stock transfers belong to **S3.2 Warehouses** and are not part of this module.

---

## Backend Architecture (`jojoCRM`)

### Models (`mainapp/models/commercial.py` & `mainapp/models/crm.py`)
- **`Product`** (`OBJECT_KEY = 'product'`): workspace-scoped catalog item with `name`, case-insensitive unique non-empty `sku`, `unit_price` (GHS), `description`, and `is_active`.
- **`InvoiceStatus`**: workspace-configurable invoice status list (`name`, `position`, `tone`, `category`). Auto-seeds 5 starter statuses (`Draft`, `Issued`, `Partially paid`, `Paid`, `Void`) when `invoice` is enabled.
- **`Invoice`** (`OBJECT_KEY = 'invoice'`): commercial bill in GHS with auto-generated `INV-YYYY-0001` numbering (editable while Draft), `account`, `contact`, `source_deal`, `issue_date`, `due_date`, `invoice_status`/`status`, `subtotal`, `total_amount`, `amount_paid`, `notes`, `issued_at`, and `voided_at`.
- **`LineItem`** (`OBJECT_KEY = 'line_item'`): belongs to either one `Deal` or one `Invoice` (enforced via `CheckConstraint`), linking an optional `Product` (required when both `product` and `line_item` tables are enabled) and storing `product_name`, `product_sku`, `description`, `quantity`, `unit_price`, and `line_total`.
- **`Payment`** (`OBJECT_KEY = 'payment'`): stores `amount`, `payment_date`, `method` (Bank Transfer, MTN Mobile Money, Telecel Cash, AirtelTigo Money, Cash (GHS), Cheque, Other), `status` (`Recorded`, `Pending`, `Reversed`), `reference`, and `notes` against one `Invoice`. Card fields are explicitly rejected.
- **`Job.source_deal`**: optional FK linking jobs created from a Deal back to the originating Deal.

### Services (`mainapp/service/`)
- **`invoice_status_service.py`**: CRUD, reordering, rename sync (updates `Invoice.status` across existing invoices + audits), and delete replacement guard (`409` if invoices hold the removed status without `replacement_status_id`).
- **`commercial_service.py`**:
  - Enforces Draft line-item locking (`409` on add/edit/delete of line items once an invoice leaves Draft).
  - Auto-syncs `Deal.amount` when Deal line items change.
  - Refuses payments on Draft/Void invoices (`409`), refuses payments exceeding `balance_due` (`400`), prevents editing `amount` on `Recorded` payments (`409`), and supports `Reversed` status / delete recalculation (`Paid` -> `Partially paid` -> `Issued`).
  - Refuses voiding invoices with active `Recorded` payments (`409`).
  - Blocks deleting any `Product` or `Account` referenced by an issued (`issued`, `partially_paid`, `paid`) invoice (`409`).
  - `create_draft_invoice_from_deal` & `create_job_from_deal` pre-fill Account, Contact, and Deal line items.
- **`invoice_pdf_service.py`**: pure-Python PDF 1.4 generator rendering workspace header, invoice number, status, customer Account/Contact, issue/due dates, line items, GHS totals, and notes while respecting S2.4 field visibility.
- **`commercial_seed_service.py`**: Sprint 3 `seed_demo_data` extension (`sprint3_commercial`) registered in `MainappConfig.ready()`, idempotently populating Products, Deal line items, Draft/Issued/Partially paid/Paid Invoices, and Payments.

### Endpoints (`mainapp/views/commercial_views.py` & `mainapp/urls.py`)
- Standard CRM CRUD via `/api/v1/workspaces/<slug>/records/<product|line_item|invoice|payment>/`
- `GET/POST /api/v1/workspaces/<slug>/invoice-statuses/`
- `POST /api/v1/workspaces/<slug>/invoice-statuses/reorder/`
- `PATCH/DELETE /api/v1/workspaces/<slug>/invoice-statuses/<status_id>/`
- `GET /api/v1/workspaces/<slug>/records/invoice/<record_id>/pdf/`
- `POST /api/v1/workspaces/<slug>/records/invoice/<record_id>/issue/`
- `POST /api/v1/workspaces/<slug>/records/invoice/<record_id>/void/`
- `POST /api/v1/workspaces/<slug>/records/deal/<record_id>/create-invoice/`
- `POST /api/v1/workspaces/<slug>/records/deal/<record_id>/create-job/`

---

## Frontend Screens & Components (`jojoCRM-frontend`)

- `src/service/commercialService.js`: API client helpers for invoice statuses, issue/void, PDF download, and Deal-to-Invoice / Deal-to-Job creation.
- `src/screens/ProductsPane.jsx`: Products catalog list, create modal, and inspector drawer.
- `src/screens/InvoicingPane.jsx`: Invoices and Payments subtabs with receivables mix bar, status filter, search, and modals/drawers.
- `src/components/invoicing/`: `InvoiceFormModal.jsx`, `InvoiceInspectorDrawer.jsx`, `InvoiceLineItemsEditor.jsx`, `RecordPaymentModal.jsx`, `InvoicePdfPreviewModal.jsx`, and `DealLineItemsSection.jsx`.
- `src/components/SettingsInvoiceStatusesSection.jsx`: Settings -> Invoice Statuses manager with rename sync and replacement-status modal on delete.
- **Receivables vs All-Statuses Summary Toggle (`crm_service.py`, `InvoicingPane.jsx`)**:
  - `GET /records/invoice/` summary (`total_invoiced`, `total_outstanding`, `total_collected`) and `GET /dashboard/` `invoice_summary` exclude `Draft` and `Void` invoices by default so unpaid receivables stay accurate.
  - Both `receivable_total_*` and `all_total_*` figures are included in the summary payload, and passing `?include_draft_void=1` (toggled via `Include Draft & Void` in `InvoicingPane`) lets users switch totals dynamically.
- `src/screens/DealsPane.jsx` & `src/screens/WorkspaceShell.jsx`: Deal line items editor and one-click **Create Draft Invoice** / **Create Job** navigation.
