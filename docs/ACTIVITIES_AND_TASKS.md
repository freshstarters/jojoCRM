# Activities, Tasks, Schedule Agenda, and Commercial Renewals (S4.6)

## Cross-Record Activities Workspace View

The **Activities** pane (`activities`) provides a unified workspace view across all readable parent CRM objects (`account`, `contact`, `lead`, `deal`, `job`, `appointment`, `visit`, `ticket`, `campaign`, `product`, `invoice`, `payment`, `contract`, `customer_subscription`, `policy`).

- **Backend listing (`GET /api/v1/workspaces/<slug>/records/activity/`)**:
  - Supports filtering by `activity_type` (`note`, `task`, `call`, `whatsapp`, `meeting`, `email`, `sms`), `is_completed` (`true`/`false`/`open`/`completed`), `assignee_id`, and search query `q` (matching summary or assignee email).
  - `whatsapp` activities and structured `call` activities (`call_channel`: `phone` | `whatsapp`) support Meta WhatsApp Cloud API / Calling webhook sync (with audio-only R2 storage and inline playback, see [WHATSAPP_AND_CALLS.md](WHATSAPP_AND_CALLS.md)) as well as manual logging. Synced WhatsApp records are immutable (`PATCH` returns `400`).
  - `email` activities are created by `POST /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/send-email/` or copied onto matching `Contact` and open `Lead` records via two-way mailbox sync (`POST /api/v1/mailbox/sync/` / `sync_mailboxes`, see [MAILBOX_SEND.md](MAILBOX_SEND.md)); they are immutable after creation (deletable with `activity.delete`) and never store email file attachments.
  - Enforces S2.4 object, field, and sharing permissions on both `activity` and parent records.
  - Serializes `target_pane_id` for direct navigation to the parent record's workspace pane.
  - Computes `summary` counters (`total_count`, `open_task_count`, `completed_task_count`, `overdue_task_count`, `by_type`).
- **Frontend (`src/screens/ActivitiesPane.jsx`)**:
  - Displays KPI stats, saved views, bulk actions, filters, inline **Complete / Reopen** toggle for tasks, clickable parent record chips, `ActivityFormModal`, and `ActivityInspectorDrawer`.

## Home Dashboard Quick To-Do

- `get_cached_dashboard_summary_bundle` includes `task_summary.can_create` and `task_summary.creatable_target_types` (intersection of `Activity.VALID_TARGET_OBJECTS` and `readable_object_keys`, gated by `activity.create` and field rights).
- `DashboardVelocityBento.jsx` renders an inline quick To-Do form under Action Items when `task_summary.can_create` is true, plus a **View all** link to the Activities pane.

## Appointments & Visits Day/Week Agenda Toggle

- **Backend**:
  - `appointment` list supports `scheduled_from` and `scheduled_to` query parameters (when `scheduled_at` is visible).
  - `visit` list supports `date_from` and `date_to` query parameters (when `date` is visible).
- **Frontend (`src/components/crm/ScheduleAgendaView.jsx`)**:
  - `AppointmentsPane.jsx` and `VisitsPane.jsx` include a `List | Day | Week` `Subtabs` switcher persisted in the URL subtab (`list` | `day` | `week`).
  - Displays visible scheduled slots chronologically in the user's timezone, with Prev/Today/Next navigation and a per-assignee load summary strip while omitting hidden fields.

## One-Click Renew Contract & Renew Policy

- **Models**: `Contract.STATUS_RENEWED = 'Renewed'` and `Policy.STATUS_RENEWED = 'Renewed'` added to `DEFAULT_STATUSES`.
- **Backend endpoints**:
  - `POST /api/v1/workspaces/<slug>/records/contract/<id>/renew/` (`renew_contract_record`)
  - `POST /api/v1/workspaces/<slug>/records/policy/<id>/renew/` (`renew_policy_record`)
  - Rejects already-`Renewed` records with `400`, carries forward commercial/coverage fields, advances term/renewal dates, copies contract line items, marks the prior record `Renewed`, records `AuditLog` entries on both records, and links the prior and successor records via `Activity` notes.
- **Frontend**:
  - `ContractInspectorDrawer` and `PolicyInspectorDrawer` expose **Renew Contract** / **Renew Policy** when the user has create+update rights and the record is not already `Renewed`.
  - Pre-fills `ContractFormModal` (default `Draft`) and `PolicyFormModal` (default `Active`) and calls the renew endpoint on save.
