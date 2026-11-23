# S4.2 — Campaign record

Implements **Campaign** records and explicit **Lead/Contact member lists** for workspaces whose packs include `campaign` (such as **Retail and trading**), while keeping packs without `campaign` (such as **Energy and fuel**) without Campaign tables, API endpoints, sidebar items, or seeded campaign records.

Saving a campaign or adding/removing Leads and Contacts produces **no** outbound email, **no** outbound SMS, and **no** call `Activity` rows (campaign execution waits for Sprint 6).

---

## Backend Architecture (`jojoCRM`)

### Models & Migration (`mainapp/models/crm.py`)
- **`Campaign(WorkspaceRecordBase)`** (`OBJECT_KEY = 'campaign'`):
  - `name` (`CharField(max_length=255)`)
  - `channel` (`CharField(max_length=16)`, choices `email`, `sms`, `call`)
  - `status` (`CharField(max_length=32)`, default `Draft`; S4.2 editable statuses: `Draft`, `Planned`, `Paused`, `Cancelled`; `Sent` reserved for Sprint 6)
  - `start_date` (`DateField()`), `end_date` (`DateField()`, validated `end_date >= start_date`)
  - `subject` (`CharField(max_length=255, blank=True, default='')`) — optional Sprint 6 email draft subject
  - `message_body` (`TextField(blank=True, default='')`) — optional Sprint 6 message/call-script draft
  - `notes` (`TextField(blank=True, default='')`)
  - Indexes on `(workspace, channel, status)` and `(workspace, start_date, end_date)`.
- **`CampaignMember(models.Model)`**:
  - Dedicated campaign list entry table (not a many-to-many field type).
  - `workspace`, `campaign` (`CASCADE`), `member_type` (`contact` | `lead`), `contact` (`ForeignKey(Contact, on_delete=CASCADE)`), `lead` (`ForeignKey(Lead, on_delete=CASCADE)`), `added_by`, `added_at`.
  - Enforces a check constraint (`cmp_member_exactly_one_target`) and partial unique constraints (`unique_campaign_contact_member`, `unique_campaign_lead_member`).
  - Deleting a Contact or Lead cascade-removes its `CampaignMember` rows.
- **`Activity.VALID_TARGET_OBJECTS`**: Extended with `'campaign'`.
- **Migration**: `mainapp/migrations/0025_campaign_campaignmember_and_more.py`.

### Services & Endpoints
- **`mainapp/service/campaign_service.py`** & **`mainapp/views/campaign_views.py`**:
  - `GET /api/v1/workspaces/<slug>/records/campaign/` — paginated list supporting `q`, `channel`, `status`, `contact_id`, `lead_id`, `visibility`, `shared_role_id`, plus summary counts (`draft_count`, `planned_count`, `channel_counts`, `status_counts`).
  - `POST /api/v1/workspaces/<slug>/records/campaign/` — creates a campaign for `email`, `sms`, or `call` (with optional initial `members` list); rejects `Sent` in S4.2 (`400`) and produces zero outbound messages and zero `Activity` rows.
  - `GET / PATCH / PUT / DELETE /api/v1/workspaces/<slug>/records/campaign/<id>/` — retrieves detail (including S2.4 visibility-filtered `members` and `hidden_member_count`), updates fields, or deletes draft/planned campaigns.
  - `GET / POST /api/v1/workspaces/<slug>/records/campaign/<id>/members/` — lists or adds Contact/Lead members (allows non-consented SMS contacts/leads and flags `sms_consent` for UI badges; rejects duplicates with `409 Conflict`; requires `lead` table enabled when adding Leads).
  - `DELETE /api/v1/workspaces/<slug>/records/campaign/<id>/members/<member_id>/` — removes a Contact or Lead from the campaign list and records an `AuditLog` entry.
- **CRM, RBAC, Search, & Audit Integration**:
  - `crm_service.py`: registers `campaign` (`CMP`), `crm/options/` constants (`campaign_channels`, `campaign_statuses`), dashboard recent records, and `campaigns` in `linked_records` on `Contact` and `Lead` detail views.
  - `role_service.py`: registers `campaign` in `S2_4_CONFIGURABLE_OBJECT_KEYS`, `OBJECT_FIELD_SCHEMAS`, `PRIMARY_LABEL_FIELD_BY_OBJECT`, and `_SHARED_RECORD_MODELS`.
  - `catalog_service.py`, `search_service.py`, `audit_service.py`, `signals.py`: table record-count guard, global search (`CMP`), scoped audit logs, and cache invalidation.
- **Demo QA Seeding (`mainapp/service/campaign_seed_service.py`)**:
  - Registers `sprint4_campaigns` extension in `MainappConfig.ready()`.
  - Idempotently seeds 3 Draft/Planned campaigns (`email`, `sms`, `call`) with Contact/Lead member lists on Campaign-enabled workspaces (e.g., `retail_trading`) and skips workspaces without `campaign` (e.g., `energy_fuel`).

---

## Frontend Screens & Components (`jojoCRM-frontend`)

- **`src/service/campaignService.js`**: Channel/status constants, badge/color helpers, and member API clients.
- **`src/screens/CampaignsPane.jsx`**: List view with KPI cards (`Visible campaigns`, `Draft`, `Planned`), Channel mix bar, search/channel/status/sharing filters, and table.
- **`src/components/campaigns/CampaignMemberPicker.jsx`**: Shared Contact/Lead picker and member list used in both creation and inspection, showing `SMS consent` / `No SMS consent` badges on SMS campaigns.
- **`src/components/campaigns/CampaignFormModal.jsx`**: Create modal supporting all 3 channels, dates, optional draft subject/message, notes, sharing, and initial Leads/Contacts.
- **`src/components/campaigns/CampaignInspectorDrawer.jsx`**: Slide-over inspector for editing/deleting campaigns, managing the Lead/Contact member list live, activities, and audit history.
- **Wiring**: `WorkspaceShell.jsx`, `utils/catalog.js`, `GlobalSearchBar.jsx`, `AuditLogDrawer.jsx`, and `RecordLinksSection.jsx`.

---

## Automated Tests

- Backend test suite: `mainapp/tests/test_campaign.py` (`python manage.py test mainapp.tests.test_campaign`).
