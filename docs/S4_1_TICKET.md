# S4.1 — Ticket

Implements **Support Tickets** and **tenant-configurable Ticket Statuses** for workspaces whose packs include `ticket` (such as **Healthcare and wellness**, where `Contact` is labeled **Patient**, Financial services, Education, ICT, Transport, etc.), while keeping packs without `ticket` (such as **Food and beverage**) without the `Ticket` table, sidebar entry, or `Ticket Statuses` settings tab.

---

## Backend Architecture (`jojoCRM`)

### Models & Migration (`mainapp/models/crm.py`)
- **`TicketStatus(models.Model)`**:
  - `workspace` (`ForeignKey(Workspace, on_delete=CASCADE, related_name='ticket_statuses')`)
  - `name` (`CharField(max_length=100)`) — case-insensitive unique per workspace (`unique_ticket_status_name_ci_per_workspace`)
  - `position` (`PositiveIntegerField()`) — ordered `['position', 'id']`, indexed on `(workspace, position)`
  - `tone` (`CharField(max_length=20, choices=PipelineStage.TONE_CHOICES, default=PipelineStage.TONE_INFO)`)
  - `is_closed` (`BooleanField(default=False)`) — classifies open vs closed/resolved statuses for KPI cards and Dashboard queues even after custom renames
  - `STARTER_STATUS_SPECS`:
    1. `New` (`info`, `is_closed=False`)
    2. `Open` (`warn`, `is_closed=False`)
    3. `Pending` (`neutral`, `is_closed=False`)
    4. `Resolved` (`success`, `is_closed=True`)
    5. `Closed` (`neutral`, `is_closed=True`)
- **`Ticket(WorkspaceRecordBase)`**:
  - Linked optionally to `account` (`Account`) and/or `contact` (`Contact` / `Patient`), with Account/Contact compatibility enforced when both are supplied.
  - Added `ticket_status` (`ForeignKey(TicketStatus, null=True, blank=True, on_delete=SET_NULL, related_name='tickets')`) and expanded `status` `max_length` to `100`.
  - Exposes `status_is_closed` property using `ticket_status.is_closed` with fallback to `('Resolved', 'Closed')`.
- **Migration**: `mainapp/migrations/0024_alter_ticket_status_ticketstatus_and_more.py`.

### Services & Endpoints
- **`mainapp/service/ticket_status_service.py`** & **`mainapp/views/ticket_views.py`**:
  - `GET /api/v1/workspaces/<slug>/ticket-statuses/` — lists ordered statuses, per-status `ticket_count`, `tone_choices`, and caller permissions (`404` when `ticket` table is disabled).
  - `POST /api/v1/workspaces/<slug>/ticket-statuses/` — adds a status (max 30 per workspace; Owner or role with `Theme & layouts` or `Users & roles` switch required).
  - `PATCH / PUT /api/v1/workspaces/<slug>/ticket-statuses/<status_id>/` — updates name, tone, or `is_closed`. Renaming atomically updates all tickets holding that status and records per-ticket `status` audit logs.
  - `POST / PUT /api/v1/workspaces/<slug>/ticket-statuses/reorder/` — reorders statuses atomically.
  - `DELETE /api/v1/workspaces/<slug>/ticket-statuses/<status_id>/` — refuses deleting the last status (`400`); refuses deleting a status held by existing tickets without `replacement_status_id` (`409 Conflict`); atomically reassigns affected tickets and records per-ticket `status` audit logs before deleting.
- **CRM & RBAC Integration**:
  - `crm_service.py`: new tickets default to position 1 (`New`); ticket status transitions validate against active workspace `TicketStatus` rows; summary KPIs (`open_count`, `resolved_count`, `status_counts`) and Dashboard `active_tickets` use `ticket_status__is_closed` and `status_tone`; `crm/options/` exposes serialized `constants.ticket_statuses`.
  - `role_service.py` & `audit_service.py`: S2.4 object update rights and `ticket.status` field rights (`hidden` / `read_only`) gate both `status` and `ticket_status_id`, and `ticket_status` audit events are hidden from roles without `ticket` read access.
  - `catalog_service.py`, `signals.py`, `search_service.py`, `demo_seed_service.py`: seed starter statuses on pack/table activation, link seeded demo tickets, invalidate caches, and use configured status tones in global search.

---

## Frontend Screens & Components (`jojoCRM-frontend`)

- **`src/service/ticketService.js`**: Ticket status API helpers and tone/badge normalization.
- **`src/components/SettingsTicketStatusesSection.jsx`** & **`src/screens/SettingsPane.jsx`**:
  - `Settings -> Ticket Statuses` tab (shown only when `ticket` is enabled in `utils/catalog.js`) supporting add, drag-and-drop / Up-Down reorder, inline edit (name, tone, Open/Closed state), and removal modal with mandatory replacement status selection when tickets exist.
- **`src/screens/TicketsPane.jsx`**:
  - Uses dynamic workspace `ticket_statuses` for filters, create modal (defaults to first status `New`), table badges, and inspector dropdown.
  - Includes a **Status Stepper** in the Ticket inspector to move tickets across configured statuses with one click (disabled/locked for roles without `ticket` update permission or with `read_only` status).
  - Adds a **Manage Statuses** toolbar button for authorized settings editors.
- **`src/screens/AccountsPane.jsx`**, **`src/screens/ContactsPane.jsx`**, **`src/screens/WorkspaceShell.jsx`**:
  - Adds **New Ticket** quick-create actions on Account and Contact/Patient inspector headers when `ticket` is enabled and creatable.
- **`src/utils/clientCache.js`**, **`src/components/AuditLogDrawer.jsx`**, **`src/components/dashboard/DashboardBottomBento.jsx`**:
  - Cache domain `ticketStatuses` + invalidation rules, `Ticket status` audit label, and dynamic status tones on Dashboard tickets.

---

## Automated Tests

- Backend tests: `mainapp/tests/test_ticket_statuses.py` (`python manage.py test mainapp.tests.test_ticket_statuses`).
- Frontend cache tests: `src/utils/clientCache.test.mjs` (`node --test src/utils/clientCache.test.mjs`).
