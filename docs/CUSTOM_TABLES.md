# Custom Tables (`S5.1`)

## Overview

Tenant-created custom tables let authorized workspace roles extend jojoCRM beyond the 30 starter/pack objects while inheriting full platform parity:

- **Role & Field Rights**: Schema management is gated by the `custom_table` object right (`Owner`: full CRUD; `Staff`: `read` by default). Each custom table also registers its own `custom_*` object key and field keys in **Settings → Roles** (`object_rights` and `field_rights`), with creator-selected initial non-Owner access (`crud`, `read_only`, or `none`).
- **Built-in Primary Field**: Every custom table starts with a primary `text` field (default label `Name`, renameable, cannot be deleted) used for search, audit logs, tags, files, and relation pickers.
- **Supported Field Types**:
  - `text`
  - `long_text`
  - `number`
  - `date`
  - `single_select` (validated option list)
  - `checkbox` (boolean)
  - `relation` (many-to-one pointer to any enabled starter/pack object or another workspace custom table, with configurable `restrict` [Block delete] or `set_null` [Clear reference] on-delete policy)
  - `script` (sandboxed 1-second computed & read/write fields gated on the `scripts` role switch; see `docs/SCRIPT_SANDBOX.md`)
  - *Many-to-many is intentionally not offered; model many-to-many links using a third custom table with two many-to-one relation fields.*
- **Platform Parity**: Custom table records (`CustomRecord`) inherit `WorkspaceRecordBase` ownership and sharing (`workspace`, `role`, `owner`), `RecordTag` tagging, `FileAttachment` uploads, `Activity` timelines, `AuditLog` change history, `SavedView` views, `bulk-action` updates/deletes, `CSV` import/export, and Global Search (`⌘K`).

## Data Model (`mainapp/models/custom_tables.py`)

- `CustomTable`: Workspace-scoped table metadata (`object_key`, `name`, `plural_name`, `description`, `code_prefix`, `icon_key`, `show_in_sidebar`, `default_staff_access`). `icon_key` picks one of 20 curated SVG presets (`table`, `box`, `truck`, `wrench`, `clipboard`, `file-text`, `briefcase`, `building`, `calendar`, `check-square`, `compass`, `cpu`, `credit-card`, `database`, `flag`, `folder`, `globe`, `heart`, `layers`, `shield`).
- `CustomField`: Ordered, typed field definitions per table (`key`, `label`, `field_type`, `is_required`, `is_primary`, `position`, `options`, `relation_target_object_key`, `relation_on_delete`, `script_expression`).
- `CustomRecord(WorkspaceRecordBase)`: JSON-backed typed record values (`values`) with denormalized `primary_label`.
- `CustomRecordRelation`: Indexed many-to-one link table enforcing cardinality and powering fast `restrict` / `set_null` deletion checks.

## API Endpoints

- `GET/POST /api/v1/workspaces/<slug>/custom-tables/`
- `GET/PATCH/DELETE /api/v1/workspaces/<slug>/custom-tables/<table_key>/`
- `POST /api/v1/workspaces/<slug>/custom-tables/<table_key>/fields/`
- `PATCH/DELETE /api/v1/workspaces/<slug>/custom-tables/<table_key>/fields/<field_id>/`
- `POST /api/v1/workspaces/<slug>/custom-tables/<table_key>/fields/reorder/`
- Standard record endpoints (`/records/<table_key>/`, `/records/<table_key>/<id>/`, `/activities/`, `/audit/`, `/tags/`, `/files/`, `/saved-views/<table_key>/`, `/bulk-action/`, `/import/`, `/export/`, and `/search/`).
- **Bidirectional Deep-Linking**: Global Search hits for `custom_*` rows emit `inspect_pane_id: "custom-tables"`, `inspect_subtab_id: "<table_key>"`, and `inspect_record_id`. Standard and custom record detail payloads also include RBAC- and visibility-filtered `linked_records.custom_records` so `RecordLinksSection` and `CustomRecordInspectorDrawer` deep-link directly into `CustomRecordInspectorDrawer`.

## Frontend Architecture (`jojoCRM-frontend`)

- `src/service/customTableService.js`: Schema and field API client.
- `src/screens/CustomTablesPane.jsx`: Multi-table subtabbed workspace pane using `CrmListPage`, `SavedViewBar`, `BulkActionBar`, and `CsvImportModal`.
- `src/components/custom-tables/`: `CustomTableModal.jsx`, `CustomFieldsModal.jsx`, `CustomRecordModal.jsx`, and `CustomRecordInspectorDrawer.jsx`.
- `src/screens/WorkspaceShell.jsx` & `src/utils/catalog.js`: Wires `custom-tables` and optional sidebar-pinned tables (`show_in_sidebar`), plus uniform `1.75` stroke weight across all sidebar and custom table icons.
- `src/components/Icons.jsx` (`CustomTableIcon`), `src/screens/CustomTablesPane.jsx`, `src/components/crm/CrmListPage.jsx`, & `src/components/GlobalSearchBar.jsx`: Renders each table's chosen `icon_key` SVG icon in sidebar entries, Custom Tables subtabs and page title, and Global Search filter pills, result hits, and Quick Navigation commands.
