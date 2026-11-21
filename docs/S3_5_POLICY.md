# S3.5 — Policy

Implements **Policies** for the **Financial services** pack (and any workspace where the `policy` table is enabled) while keeping **Retail and trading** workspaces without Policy unless explicitly enabled.

A Policy records a **finance product** (hybrid optional `Product` link + required `product_name` snapshot/text), **premium** (GHS `>= 0`), **status** (`Draft`, `Active`, `Pending Renewal`, `Expired`, `Cancelled`; defaults to `Active`), and **renewal date**, linked to an **Account** or **Contact** (or both). Policies intentionally **do not** collect bank account numbers or KYC documents.

---

## Backend Architecture (`jojoCRM`)

### Models (`mainapp/models/commercial.py` & `mainapp/models/crm.py`)
- **`Policy(WorkspaceRecordBase)`** (`OBJECT_KEY = 'policy'`):
  - `product` (`ForeignKey(Product, null=True, blank=True, on_delete=SET_NULL, related_name='policies')`)
  - `product_name` (`CharField(max_length=255)`)
  - `product_sku` (`CharField(max_length=80, blank=True, default='')`)
  - `account` (`ForeignKey('mainapp.Account', null=True, blank=True, on_delete=SET_NULL, related_name='policies')`)
  - `contact` (`ForeignKey('mainapp.Contact', null=True, blank=True, on_delete=SET_NULL, related_name='policies')`)
  - `premium` (`DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))`)
  - `status` (`CharField(max_length=32, default='Active')`)
  - `renewal_date` (`DateField()`)
  - `notes` (`TextField(blank=True, default='')`)
  - Ordering: `['renewal_date', '-id']`; indexes on `(workspace, status, renewal_date)`, `(workspace, account)`, `(workspace, contact)`, and `(workspace, product)`.
- **`Activity.VALID_TARGET_OBJECTS`**: Extended with `'policy'` so notes, tasks, calls, and meetings attach to Policies.
- **Migration**: `mainapp/migrations/0023_policy.py`.

### Services, Guardrails, & Endpoints (`mainapp/service/`)
- **Endpoints** (served via `/api/v1/workspaces/<slug>/records/policy/` and `/policies/`):
  - `GET /records/policy/` — paginated list supporting `q`, `status`, `account_id`, `contact_id`, `product_id`, `visibility`, `shared_role_id`, plus summary metrics (`active_premium`, `renewing_this_year_count`, `status_counts`).
  - `POST /records/policy/` — requires `product_id` or `product_name`, `premium` (`>= 0`), `renewal_date` (or `renewal` alias), and at least one of `account_id` or `contact_id` (validating compatibility when both are supplied).
  - `GET / PATCH / DELETE /records/policy/<id>/`, plus `/activities/` and `/audit/`.
- **Bank-Account & KYC Guardrail (`crm_service.py`)**:
  - `FORBIDDEN_POLICY_SENSITIVE_KEYS` explicitly refuses (`400 Bad Request`) payloads containing bank-account or KYC keys (`bank_account`, `bank_account_number`, `account_number`, `iban`, `swift`, `swift_code`, `routing_number`, `sort_code`, `bban`, `mobile_money_number`, `momo_number`, `kyc`, `kyc_document`, `kyc_file`, `kyc_status`, `ghana_card`, `ghana_card_number`, `national_id`, `id_document`, `passport_number`, `tin_number`, `bvn`, `ssn`, `tax_id`).
- **Delete & Table Guards**:
  - Deleting an `Account`, `Contact`, or `Product` linked to any Policy returns `409 Conflict` (`commercial_service.py` & `crm_service.py`).
  - `catalog_service.py` registers `'policy': 'Policy'` so disabling `policy` in `Settings -> Packs` is refused (`409`) once Policy records exist.
- **Roles, Search, Audit, & Seeding**:
  - `role_service.py`: registers `policy` in `S2_4_CONFIGURABLE_OBJECT_KEYS`, `OBJECT_FIELD_SCHEMAS`, `PRIMARY_LABEL_FIELD_BY_OBJECT`, and `_SHARED_RECORD_MODELS`.
  - `search_service.py`: registers `SearchObjectSpec('policy', 'policies', 'POL')`.
  - `audit_service.py`: registers `'policy'` (`POL`, `inspect_pane_id: 'policies'`).
  - `commercial_seed_service.py`: seeds sample Policies when `policy` is enabled (e.g., Financial services), and skips workspaces without `policy` (e.g., Retail and trading).

---

## Frontend Screens & Components (`jojoCRM-frontend`)

- **`src/service/commercialService.js`**: `POLICY_STATUSES`, `getPolicyStatusBadgeClass`, `getPolicyStatusColor`.
- **`src/screens/PoliciesPane.jsx`**: List view with KPI cards (`Visible policies`, `Active premium`, `Renew in <year>`), status mix bar, search/status/account/sharing filters, and table.
- **`src/components/policies/PolicyFormModal.jsx`**: Modal for creating Policies with Catalog Product picker (optional) + Finance product name, Account/Contact pickers, Premium (GHS), Status, Renewal date, Notes, and Sharing — with zero bank-account or KYC upload fields.
- **`src/components/policies/PolicyInspectorDrawer.jsx`**: Slide-over inspector for viewing/editing/deleting Policies, linked records, activities, and audit history.
- **Shortcuts & Wiring**:
  - `AccountsPane.jsx` & `ContactsPane.jsx` add a **New Policy** inspector header action when `policy` is enabled and creatable.
  - `WorkspaceShell.jsx`, `utils/catalog.js`, `RecordLinksSection.jsx`, `GlobalSearchBar.jsx`, and `AuditLogDrawer.jsx` wire `policies` across navigation, deep-linking, search, and audit.

---

## Automated Tests

- Backend test suite: `mainapp/tests/test_policy.py`.
