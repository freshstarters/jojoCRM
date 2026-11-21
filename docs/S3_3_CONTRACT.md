# S3.3 — Contract

Implements commercial **Contracts** (linking an **Account** and a **Contact**, status lifecycle, start/end/renewal dates, typed GHS value, and catalog line items), **Deal-to-Contract pre-fill**, and **Product/Account commercial deletion guards** across `jojoCRM` and `jojoCRM-frontend`.

> **Scope note:** Customer subscriptions (`S3.4`) and file attachments (`S4.3`) are outside this module.

---

## Backend Architecture (`jojoCRM`)

### Models (`mainapp/models/commercial.py`)
- **`Contract`** (`OBJECT_KEY = 'contract'`): workspace-scoped commercial agreement storing:
  - `title`, `account` (FK to `Account`), `contact` (FK to `Contact`), `source_deal` (optional FK to `Deal`)
  - `status` (`Draft`, `Active`, `Expired`, `Terminated`; defaults to `Draft`)
  - `start_date`, `end_date`, optional `renewal_date`
  - `value` (typed GHS `DecimalField`, independent of catalog line totals)
  - `notes`
- **`LineItem`**: extended with nullable `contract` FK (`on_delete=CASCADE`) and updated `CheckConstraint` (`line_item_single_parent_s3_3`) enforcing that each line item belongs to exactly one parent (`Deal`, `Invoice`, or `Contract`).
- **`Activity.VALID_TARGET_OBJECTS`**: includes `'contract'` for activity timelines on contracts.

### Services (`mainapp/service/`)
- **`commercial_service.py`**:
  - `assert_product_can_be_deleted`: blocks deleting a `Product` (`409`) while referenced by any `Contract` line item (in addition to issued invoices, non-zero stock, and stock transfers).
  - `assert_account_can_be_deleted`: blocks deleting an `Account` (`409`) while referenced by any `Contract` (in addition to issued invoices).
  - `replace_contract_line_items`: validates Contract inline line items using `prepare_line_item_values(..., is_invoice_line=False)` (enforcing Product rules when `product` + `line_item` are enabled, without requiring a warehouse or altering `Contract.value`).
  - `create_contract_from_deal`: pre-fills a Contract directly from a Deal's `Account`, `Contact`, GHS value, default 1-year dates (renewal 30 days prior to end), and Deal line items (accepting reviewed modal overrides while enforcing Account/Contact presence and compatibility).
- **`crm_service.py`**:
  - Registers `'contract'` (`CTR-<id>`) for CRUD, list filtering (`q`, `status`, `account_id`, `contact_id`, `source_deal_id`), summary metrics (`active_value`, `renewing_this_year_count`, `status_counts`), and bidirectional `linked_records` on `Account`, `Contact`, `Deal`, and `Contract`.
  - Extends `line_item` CRUD to accept `contract_id` without overwriting `Contract.value`.
- **`role_service.py`**, **`search_service.py`**, **`audit_service.py`**, **`catalog_service.py`**, **`signals.py`**:
  - S2.4 object/field/sharing permissions (`contract` field schema), global search (`CTR-` & text/relation matching), scoped audit trail (`inspect_pane_id: 'contracts'`), and cache invalidation.
- **`commercial_seed_service.py`**:
  - Idempotently seeds sample Contracts (`Active`, `Draft`, `Expired`) and Contract line items when `contract` is enabled in `seed_demo_data`.

### Endpoints (`mainapp/views/commercial_views.py` & `mainapp/urls.py`)
- Standard CRM CRUD via `/api/v1/workspaces/<slug>/records/contract/` and `/api/v1/workspaces/<slug>/records/line_item/` (`contract_id`).
- `POST /api/v1/workspaces/<slug>/records/deal/<record_id>/create-contract/` (and `/deals/` alias).

---

## Frontend Screens & Components (`jojoCRM-frontend`)

- **`src/service/commercialService.js`**: `createContractFromDeal`, `CONTRACT_STATUSES`, status badge & color helpers.
- **`src/screens/ContractsPane.jsx`**: Contracts list screen with KPI cards (`Visible contracts`, `Active value`, `Renew in <year>`), status mix bar (`Draft`, `Active`, `Expired`, `Terminated`), search/status/account/sharing filters, and table.
- **`src/components/contracts/ContractFormModal.jsx`**: Reusable modal for both standalone Contract creation and pre-filled Deal-to-Contract handoff (including Deal line-item preview).
- **`src/components/contracts/ContractInspectorDrawer.jsx`**: Slide-over inspector for editing Contract fields, viewing linked records, managing catalog lines via `InvoiceLineItemsEditor` (`parentObjectKey="contract"`), and explicitly copying the line total into the typed GHS value via **Sync from lines**.
- **`src/components/invoicing/DealLineItemsSection.jsx` & `src/screens/DealsPane.jsx`**: Adds **Create Contract** in the Deal "Next Commercial Step" bar, opening the pre-filled modal and navigating to the new Contract in `ContractsPane`.
