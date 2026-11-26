# S4.4 — CSV Import & Export

## Overview

`jojoCRM` supports role-gated CSV record import (with column-mapping preview and structured row-level error reporting) and CSV record export across enabled starter CRM objects (`account`, `contact`, `lead`, `deal`, `job`, `appointment`, `visit`, `ticket`, `campaign`, `product`, `invoice`, `payment`, `contract`, `customer_subscription`, `policy`).

## Permissions & Field Rights

- **Capability Switches**:
  - `user_has_role_switch(user, workspace, 'import')` enforces `allow_import` on the caller's effective role (`Owner` always has access).
  - `user_has_role_switch(user, workspace, 'export')` enforces `allow_export` on the caller's effective role (`Owner` always has access).
- **Object & Record Rights**:
  - Import additionally requires `create` permission on the enabled target table.
  - Export additionally requires `read` permission on the enabled target table and filters rows via `build_record_visibility_q(user, workspace)`.
- **Field-Level Permissions**:
  - `hidden` and `read_only` fields are excluded from import target mappings and rejected if submitted.
  - `hidden` fields are excluded from exported CSV columns.

## API Endpoints

- `POST /api/v1/workspaces/<slug>/records/<object_key>/import/preview/`
  - Accepts `multipart/form-data` with `file` (UTF-8 CSV, max 5 MB / 5,000 rows).
  - Returns `headers`, `sample_rows` (up to 5), `total_rows`, `target_fields`, and `suggested_mapping`.
- `POST /api/v1/workspaces/<slug>/records/<object_key>/import/`
  - Accepts `multipart/form-data` with `file` and `mapping` (JSON map `{ csv_header: target_field_key }`).
  - Creates valid rows in per-row transactions and returns `{ total_rows, created_count, failed_count, created_ids, errors: [{ row_number, field, reason }] }`.
  - Unresolved or ambiguous *optional* relation lookups are skipped so the record is created without linking; *required* relation failures fail the row with a structured error.
- `GET /api/v1/workspaces/<slug>/records/<object_key>/export/`
  - Exports all visible records in the table (ignoring active search/filters and pagination, capped at 10,000 rows) as `text/csv; charset=utf-8` with formula-injection neutralization and audit logging.

## Frontend Integration

- `src/service/csvService.js` provides `canUserImport`, `canUserExport`, `previewCsvImport`, `executeCsvImport`, `exportCsvRecords`, and `downloadImportErrorsCsv`.
- `src/components/crm/CsvImportModal.jsx` implements the 3-step modal (file selection, column-mapping preview, and results with structured `Row / Field / Reason` error table + error CSV download).
- `src/components/crm/CrmListPage.jsx` renders `Import CSV` and `Export CSV` buttons (disabled with explanatory tooltips when the role lacks the switch or object permission) across all starter-object list panes.
