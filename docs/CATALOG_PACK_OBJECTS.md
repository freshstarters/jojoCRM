# Catalog Pack Objects (S7.7)

Tracks full backend and frontend implementation for the remaining 10 catalog pack objects, delivered in three incremental batches.

## Batch 1 — Supply Chain Pack (`supplier`, `purchase`, `shipment`) + Shared Foundation

### Models & Migrations
- [`mainapp/models/pack_objects.py`](../mainapp/models/pack_objects.py):
  - `Supplier`: `name` (required), `contact_name`, `supplies`, `email`, `phone`, `city`, `status` (`Active`, `Inactive`), `notes`.
  - `Purchase`: `title` (required), `supplier` (required at service layer; `409` delete guard on `Supplier`), `status` (`Draft`, `Ordered`, `Received`, `Cancelled`), `order_date`, `expected_date`, `received_at`, `total_amount` (GHS), `inventory_received`, `notes`.
  - `Shipment`: `reference` (required; duplicates allowed), `status` (`Pending`, `In Transit`, `Delivered`, `Delayed`, `Cancelled`), `origin`, `destination`, `carrier`, `shipped_at`, `expected_date`, `delivered_at`, optional `invoice`, `purchase`, and `account` links (`SET_NULL`), `notes`.
- [`mainapp/models/commercial.py`](../mainapp/models/commercial.py):
  - Added nullable `purchase` FK on `LineItem` and updated `line_item_single_parent_s7_7` constraint to include `purchase`.
- Migration: `mainapp/migrations/0048_purchase_shipment_supplier_and_more.py`.

### Business Rules & Endpoints
- `mainapp/service/pack_object_service.py` + `mainapp/service/inventory_service.py`:
  - Purchase line items are enabled when `line_item` is enabled OR both `product` and `inventory` are enabled (`Energy & Fuel`). Typed `total_amount` is used when no lines are attached.
  - `POST /api/v1/workspaces/<slug>/records/purchase/<id>/receive/` (and plural `purchases`) and `PATCH status='Received'` execute the same atomic receipt flow: defaults missing line warehouses to the workspace default active `Warehouse` (persisting `warehouse` + `warehouse_name` onto the `LineItem`), increments `InventoryStock` with row locks, locks lines, and writes inventory audit entries.
  - Cancelling a received Purchase (`Received -> Cancelled`) atomically reverses received quantities and blocks with `409 Conflict` if any warehouse would go below `0`. Reverting `Received -> Draft/Ordered`, reopening `Cancelled`, or deleting while `inventory_received=True` returns `409 Conflict`.
  - Shipments auto-populate `account` from a linked `invoice.account` when omitted, and auto-stamp `shipped_at` / `delivered_at` when transitioning to `In Transit` / `Delivered` if blank.
- Full cross-cutting support: S2.4 object/field/sharing permissions, `Settings -> Packs` live counts & `409` disable protection, Global Search, CSV import/export, Saved Views, Bulk Actions, Tags, Files, Activities, `Settings -> Layouts`, Account duplicate-merge reparenting (`Shipment.account`), Dashboard summary, Automations, AI Assists, Unattended Agent, and idempotent demo seed (`mainapp/service/pack_objects_seed_service.py`).

### Frontend
- `src/utils/catalogPackConfigs.js`, `src/components/crm/CatalogPackPane.jsx`, `src/screens/CatalogPackPanes.jsx` (`SuppliersPane`, `PurchasesPane`, `ShipmentsPane`).
- Reuses `RecordInspectorDrawer` (live `OrderedRecordSections`), `InvoiceLineItemsEditor` (`parentObjectKey="purchase"`), and adds contextual shortcuts (**New Purchase** on Supplier, **Receive into Inventory** & **Create Shipment** on Purchase).
- Wired in `WorkspaceShell.jsx`, `catalog.js`, `GlobalSearchBar.jsx`, `AuditLogDrawer.jsx`, `RecordLinksSection.jsx`, and `crmService.js`.

## Batch 2 — Education & Hospitality Pack (`program`, `enrollment`, `membership`, `booking`)

### Models & Migrations
- [`mainapp/models/pack_objects.py`](../mainapp/models/pack_objects.py):
  - `Program`: `name` (required), `code` (duplicates allowed), `status` (`Draft`, `Active`, `Completed`, `Archived`), `start_date`, `end_date`, `capacity`, `fee` (GHS), `description`, `notes`.
  - `Enrollment`: `contact` (required; `409` delete guard on `Contact`), `program` (required; `409` delete guard on `Program`), `status` (`Pending`, `Active`, `Completed`, `Withdrawn`), `start_date` (defaults to today), `end_date`, `notes`. Multiple enrollments per `(Contact, Program)` and enrolling into `Completed`/`Archived` programs are allowed.
  - `Membership`: `plan_name` (required), `contact` (required; `409` delete guard on `Contact`), `account` (auto-linked from `contact.account`), `renewed_from` (`self` FK for renewal lineage), `status` (`Active`, `Pending`, `Expired`, `Renewed`, `Cancelled`), `start_date`, `end_date`, `fee` (GHS), `notes`.
  - `Booking`: `title` (required), `contact` (required; `409` delete guard on `Contact`), `account` (auto-linked from `contact.account`), `resource_name`, date-only `start_date` / `end_date` (`end_date >= start_date`), `status` (`Pending`, `Confirmed`, `Checked In`, `Completed`, `Cancelled`), `amount` (GHS), `notes`.
- Migration: `mainapp/migrations/0049_program_enrollment_booking_membership_and_more.py`.

### Business Rules & Endpoints
- `Program` soft capacity counts **strictly `Active`** enrollments (`active_enrolled_count`, `is_at_capacity`) without hard-blocking over-capacity enrollments.
- `POST /api/v1/workspaces/<slug>/records/membership/<id>/renew/` (and plural `memberships`) renews `Active`, `Expired`, or `Pending` memberships into a linked successor (`renewed_from=prior`), marks the prior `Renewed`, and blocks `Renewed` / `Cancelled` (`400`).
- `Booking` allows overlapping reservations on the same `resource_name` and supports `date_from`/`date_to` (`agenda_start`/`agenda_end`) overlap filtering for Day/Week Agenda views.
- Wired across S2.4 rights, Global Search, CSV import/export, Saved Views, Bulk Actions, Tags, Files, Activities, `Settings -> Layouts`, Contact & Account duplicate-merge reparenting, Dashboard summary, Automations, AI Assists, Unattended Agent, and idempotent demo seed data.

### Frontend
- Added `program`, `enrollment`, `membership`, and `booking` configs in `src/utils/catalogPackConfigs.js` and exported `ProgramsPane`, `EnrollmentsPane`, `MembershipsPane`, and `BookingsPane` in `src/screens/CatalogPackPanes.jsx`.
- Extended `ScheduleAgendaView.jsx` for date-only overlapping `booking` rows (`List` / `Day` / `Week` subtabs).
- Added **Enroll {contactLabel}** shortcut on `Program` and pre-filled **Renew Membership** modal on `Membership` in `CatalogPackPane.jsx`.

## Batch 3 — Operations & Assets Pack (`vehicle`, `property`, `asset`) + Final Parity

### Models & Migrations
- [`mainapp/models/pack_objects.py`](../mainapp/models/pack_objects.py):
  - `Vehicle`: `name` (required), `registration_number` (duplicates allowed), `vehicle_type`, `status` (`Active`, `In Service`, `Maintenance`, `Inactive`), optional `assignee` (`User`), optional `account` / `contact` (`SET_NULL`), `notes`.
  - `Property`: `name` (required), `address`, `city`, `property_type`, `status` (`Available`, `Occupied`, `Under Construction`, `Maintenance`, `Sold`), optional `assignee` (`User`), optional `account` / `contact` (`SET_NULL`), `notes`.
  - `Asset`: `name` (required), `serial_number` (duplicates allowed), `category`, `status` (`Active`, `In Use`, `Maintenance`, `Retired`), `location`, `purchase_date`, `value` (GHS), optional `assignee` (`User`), optional `account` / `contact` (`SET_NULL`), `notes`.
- Migration: `mainapp/migrations/0050_asset_property_vehicle.py`.

### Parity & Bidirectional Reverse Links
- Wired bidirectional reverse links in `crm_service._build_linked_records`:
  - `Account`: `shipments`, `bookings`, `memberships`, `vehicles`, `properties`, `assets`.
  - `Contact`: `enrollments`, `memberships`, `bookings`, `vehicles`, `properties`, `assets`.
  - `Invoice`: `shipments`.
- Added `vehicle`, `property`, and `asset` to `bulk_action_service.ASSIGNEE_OBJECTS` (`set_assignee`) and `STATUS_OBJECTS` (`set_status`).
- Retired `#pane-directory-preview` from `WorkspaceShell.jsx` so all 20 business-type workspaces render live API-backed panes with zero placeholder screens.
