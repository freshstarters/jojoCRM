# Layout Builder (S5.3)

S5.3 introduces persisted dashboard widget layouts and record page section/field layouts without free-form canvases or custom HTML.

## Data Model

- `DashboardLayout` (`mainapp/models/layouts.py`):
  - `workspace`: ForeignKey to `Workspace`.
  - `user`: Nullable ForeignKey to `User`. `NULL` stores the workspace default layout; non-null stores a user's personal snapshot.
  - `widgets`: Ordered JSON list of `{ id, type, preset, title, span }` where `type` is `number | chart | list` and `span` is `sm | md | lg`.
- `RecordLayout` (`mainapp/models/layouts.py`):
  - `workspace`: ForeignKey to `Workspace`.
  - `object_key`: Built-in CRM object key (`account`, `contact`, `lead`, `deal`, etc.) or `custom:<slug>`.
  - `sections`: Ordered JSON list of `{ id, title, fields: [<field_key>, ...] }`.

## Permissions

- **Personal Dashboard**: Any verified active workspace member can drag-and-drop reorder their own dashboard widgets (`PUT /api/v1/workspaces/<slug>/layouts/dashboard/`) and reset to the workspace default (`DELETE /api/v1/workspaces/<slug>/layouts/dashboard/`).
- **Workspace Default Dashboard & Record Page Layouts**: Only the workspace Owner or a role with `theme_and_layouts=True` can update the workspace default dashboard (`PUT /api/v1/workspaces/<slug>/layouts/dashboard/default/`) or edit/reset record page layouts (`PUT/DELETE /api/v1/workspaces/<slug>/layouts/records/<object_key>/`).
- **S2.4 Enforcement**: All widget metrics, presets (`low_stock_reorder`, `receivables_summary`, `pipeline_funnel`, etc.), and record layout fields respect caller object read rights, record sharing (`build_record_visibility_q`), and hidden field rights (`FIELD_RIGHT_HIDDEN`).

## Dashboard Period & Pipeline Analytics

`GET /api/v1/workspaces/<slug>/dashboard/?period=<period>&pipeline_id=<pipeline_id>` supports:

- `period`: `this_month`, `quarter`, `ytd`, or `all_time` (default).
- `pipeline_id`: `all` (default) or a specific `Pipeline` ID to scope Cycle Velocity and Win/Loss Analytics.
- `inventory_summary`: Low-stock reorder count and items when `product` is enabled and readable.
- `invoice_summary`: Period-scoped billed/collected totals plus live open receivables, overdue count, and `top_receivables` when `invoice` is enabled and readable.
- **Quick To-Do Creation**: The `action_items` dashboard widget supports inline quick task creation (`target_type`, `target_id`, `summary`) when the caller has create rights on `activity`.
