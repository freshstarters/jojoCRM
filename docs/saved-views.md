# Saved Views, Server Sorting, Bulk Actions & Global Search Commands (S4.5)

## Overview

S4.5 introduces persistent list views, server-side sorting, multi-row bulk actions, URL view/page/inspect state preservation, and Global Search quick-navigation commands + zero-match quick-create shortcuts across jojoCRM.

## Saved Views

### Data Model (`mainapp.models.core.SavedView`)

- `workspace` (`ForeignKey` to `Workspace`)
- `created_by` (`ForeignKey` to `User`) — creator/owner of the view
- `object_key` (`CharField`, e.g. `account`, `contact`, `lead`, `deal`, `job`, `appointment`, `visit`, `ticket`, `campaign`, `product`, `invoice`, `contract`, `policy`)
- `name` (`CharField`)
- `columns` (`JSONField`) — ordered list of visible column keys
- `filters` (`JSONField`) — active search/filter dictionary (including `q`, `status`, `stage`, `tag_ids`, etc.)
- `sort_by` (`CharField`) & `sort_dir` (`asc` | `desc`)
- `is_default` (`BooleanField`) — per-user default view opened automatically when visiting the pane without `?view=`
- `is_shared` (`BooleanField`) — when `True`, other workspace members with read access to `object_key` can open the view (read-only unless owner/creator/admin)

### Field-Level Security (S2.4 Interaction)

- `serialize_saved_view` and `list_crm_records` enforce `get_user_field_rights(user, workspace, object_key)`.
- Any column, filter key, or `sort_by` field marked `hidden` for the caller's role is stripped before returning the saved view or applying sorting.

### API Endpoints

- `GET /api/v1/workspaces/<slug>/saved-views/<object_key>/` — list caller's personal views and workspace-shared views for `object_key`.
- `POST /api/v1/workspaces/<slug>/saved-views/<object_key>/` — create a new saved view.
- `GET / PATCH / DELETE /api/v1/workspaces/<slug>/saved-views/<object_key>/<view_id>/` — retrieve, update, or delete a saved view.
- `POST /api/v1/workspaces/<slug>/saved-views/<object_key>/<view_id>/set-default/` — mark a view as the caller's default for `object_key`.

## Server-Side Sorting

- `GET /api/v1/workspaces/<slug>/records/<object_key>/?sort_by=<key>&sort_dir=asc|desc`
- Allowlisted per object in `SORTABLE_FIELDS_BY_OBJECT` (`mainapp/service/crm_service.py`).
- Unknown keys or keys mapped to a `hidden` field for the caller's role are ignored.

## Bulk Row Actions

- `POST /api/v1/workspaces/<slug>/records/<object_key>/bulk-action/`
- Body: `{ "action": "<action>", "record_ids": [...], "payload": { ... } }` (max 100 IDs per call).
- Supported actions:
  - `set_stage` (Deals)
  - `set_status` (Leads, Jobs, Appointments, Tickets, Campaigns, Contracts, Policies, Subscriptions)
  - `set_owner`
  - `set_assignee` (Jobs, Appointments, Visits, Tickets, Activities)
  - `add_tags` / `remove_tags`
  - `delete`
- Checks caller's object-level (`update` / `delete`) and field-level permissions. Executes best-effort across selected IDs, auditing each successful mutation via `AuditLog`, and returns `updated_count`, `skipped_count`, `updated_ids`, `errors`, and `message`.

## URL State & Deep Linking

- `buildWorkspacePath` (`src/utils/catalog.js`) and `parseLocation` (`src/App.jsx`) preserve `?view=<id>&page=<N>&inspect=<recordId>` across browser refresh and history navigation.

## Global Search Commands & Quick-Create

- `GET /api/v1/workspaces/<slug>/search/?q=...` returns:
  - `commands`: permission-aware quick-navigation shortcuts (e.g., Dashboard, Deals Board with `subtab: "kanban"`, Activities, and Audit Log).
  - `quick_create`: when `results` is empty and `q` is non-empty, creatable objects pre-filled with `q` (auto-detected as `email`, `phone`, or `name`/`title`).

### S5.3 Saved View Controls

- **Dirty-state (`Modified`) indicator**: When active filters, search query, sort order, or visible columns diverge from the active Saved View, `SavedViewBar` displays a `Modified` badge.
- **Save as Copy**: Available whenever any Saved View is active (and highlighted on modified read-only shared views) to clone the current state into a new personal view.
- **Inline Rename**: Editable active views expose an inline `Rename` control in `SavedViewBar` that persists via `PATCH /api/v1/workspaces/<slug>/views/<object_key>/<view_id>/`.
