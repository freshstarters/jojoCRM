# S3.2 — Warehouses

Implements multi-warehouse **Inventory** management, **Stock Transfers**, **Invoice Line Warehouse Fulfillment** (deducting stock on issue, restoring on unpaid void, leaving stock unchanged on payment), **Pack Gating**, and **Demo QA Seeding** across `jojoCRM` and `jojoCRM-frontend`.

---

## Backend Architecture (`jojoCRM`)

### Models (`mainapp/models/commercial.py`)
- **`Warehouse`**: workspace-scoped fulfillment depot (`name`, optional `code`, `location`, `is_default`, `is_active`, `created_by`). Enforces case-insensitive unique `name` and non-empty `code`, plus a partial `UniqueConstraint` ensuring at most one default warehouse per workspace. Real workspaces start with zero warehouses until the user creates their first warehouse (which automatically becomes default).
- **`InventoryStock`**: per-warehouse stock record for a `Product` (`quantity_on_hand`, `reorder_level`), unique per `(workspace, warehouse, product)` with non-negative `CheckConstraint` guards.
- **`StockTransfer`**: immutable transfer ledger (`product`, `from_warehouse`, `to_warehouse`, `quantity`, `notes`, `transferred_by`, `created_at`) with `CheckConstraint` guards requiring `quantity > 0` and distinct source/destination warehouses.
- **`LineItem.warehouse` / `LineItem.warehouse_name`**: optional FK to `Warehouse` plus snapshot `warehouse_name` for commercial PDFs and historical stability.
- **`Invoice.stock_deducted`**: boolean tracking whether issuing the invoice deducted warehouse stock so voiding a Draft never adds stock and voiding an unpaid Issued invoice restores the exact deducted quantities once.

### Services (`mainapp/service/`)
- **`inventory_service.py`**:
  - Strictly gates all warehouse/inventory endpoints behind `is_table_enabled(workspace, 'inventory')` (`404` when disabled, e.g., General services) and S2.4 `inventory` CRUD rights (`read`, `create`, `update`, `delete`).
  - Warehouse lifecycle: `list_warehouses`, `create_warehouse` (first warehouse automatically becomes default), `update_warehouse` (switching default atomically clears previous default; refuses unsetting/deactivating the active default), `delete_warehouse` (hard-delete permitted only when zero stock, zero transfer history, and zero invoice line references exist; otherwise returns `409` so the user can deactivate instead).
  - `get_inventory_overview` & `upsert_inventory_stock`: multi-warehouse stock matrix (`In Stock`, `Low Stock`, `Out of Stock`) and per-warehouse `quantity_on_hand` / `reorder_level` updates with audit logging.
  - `create_stock_transfer` & `list_stock_transfers`: validates `quantity <= source.quantity_on_hand` (`400` otherwise), locks both `InventoryStock` rows deterministically, updates both warehouses, records `transferred_by=user`, and writes **both sides** (`inventory` updates on source and destination) plus the `stock_transfer` entry to `AuditLog`.
  - `deduct_stock_for_invoice` & `restore_stock_for_invoice`: atomic, lock-ordered stock deduction on invoice issue (`409` if insufficient stock, `400` if any product line lacks an active warehouse) and restoration on void of unpaid Issued invoices.
- **`commercial_service.py` & `crm_service.py`**:
  - Invoice lines on Inventory-enabled workspaces require an explicit active `warehouse_id` (`400` if omitted).
  - Deal-to-Draft-Invoice handoff copies Deal line items with `warehouse=None`; issuing that Draft invoice is blocked (`400`) until every product line has an active warehouse selected.
  - Payments remain decoupled from `InventoryStock` (paying an invoice never moves stock; voiding `Partially paid` or `Paid` invoices or any invoice with active `Recorded` payments is refused with `409`).
  - `assert_product_can_be_deleted` also refuses deleting products holding non-zero stock or stock transfer history (`409`).
  - Product detail serialization includes read-only `warehouse_stocks` when `inventory` is enabled and readable.
- **`invoice_pdf_service.py`**: renders each line item's fulfillment warehouse on the commercial PDF when present.
- **`commercial_seed_service.py`**: extends `seed_demo_data` so Inventory-enabled demo tenants idempotently receive 3 Ghana warehouses (`Accra Central` default, `Tema Port Depot`, `Kumasi Hub`), multi-warehouse stock levels, invoice line warehouse links (`stock_deducted=True` on issued invoices), and 2 sample transfers with two-sided audit logs. Non-Inventory tenants (e.g. General services) receive 0 warehouses.

### Endpoints (`mainapp/views/inventory_views.py` & `mainapp/urls.py`)
- `GET / POST /api/v1/workspaces/<slug>/warehouses/` (`GET` uses S2.7 caching via `get_cached_warehouses_bundle` with `ETag`, `X-Cache`, and `304`)
- `PATCH / DELETE /api/v1/workspaces/<slug>/warehouses/<warehouse_id>/`
- `GET /api/v1/workspaces/<slug>/inventory/` (`GET` uses S2.7 caching via `get_cached_inventory_overview_bundle` with `ETag`, `X-Cache`, and `304`)
- `PUT / PATCH /api/v1/workspaces/<slug>/inventory/stock/`
- `GET / POST /api/v1/workspaces/<slug>/inventory/transfers/`

---

## Frontend Screens & Components (`jojoCRM-frontend`)

- `src/service/inventoryService.js`: API client helpers for warehouses, inventory matrix, stock adjustments, and stock transfers.
- `src/components/invoicing/WarehousesInventorySection.jsx`: Inventory subtab UI under `Invoicing & Stock` with empty-warehouse onboarding, summary stat cards, depot utilization bars, multi-warehouse stock matrix, inline stock transfer form, and recent transfers table.
- `src/components/invoicing/WarehouseManageModal.jsx`: modal to add, edit, switch default, deactivate/activate, and delete unused warehouses.
- `src/components/invoicing/StockAdjustModal.jsx`: modal to update quantity on hand and reorder level per `(product, warehouse)`.
- `src/components/invoicing/InvoiceLineItemsEditor.jsx`, `InvoiceFormModal.jsx`, `InvoiceInspectorDrawer.jsx`, `InvoicePdfPreviewModal.jsx`, `InvoicingPane.jsx`: explicit per-line warehouse selection, Deal-copied unset warehouse warning, warehouse column in Invoices table, and PDF preview warehouse display (hidden on packs without Inventory).
- `src/screens/ProductsPane.jsx`: read-only **Warehouse Stock** breakdown inside the Product inspector drawer with a quick link to the `Inventory` subtab.
