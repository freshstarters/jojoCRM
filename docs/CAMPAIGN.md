# Campaign record & send (S4.2 & S6.4)

Implements **Campaign** records, explicit **Lead/Contact member lists**, bulk enrollment from Contacts/Leads list and saved views, and **Campaign Send** across Email, SMS, and Phone-call channels for workspaces whose packs include `campaign` (such as **Retail and trading**), while keeping packs without `campaign` (such as **Energy and fuel**) without Campaign tables, API endpoints, sidebar items, or seeded campaign records.

Saving a campaign or adding/removing Leads and Contacts produces **no** outbound email, **no** outbound SMS, and **no** call `Activity` rows until the campaign is explicitly sent via S6.4.

---

## Backend Architecture (`jojoCRM`)

### Models & Migration (`mainapp/models/crm.py`)
- **`Campaign(WorkspaceRecordBase)`** (`OBJECT_KEY = 'campaign'`):
 - `name` (`CharField(max_length=255)`)
 - `channel` (`CharField(max_length=16)`, choices `email`, `sms`, `call`)
 - `status` (`CharField(max_length=32)`, default `Draft`; editable statuses: `Draft`, `Planned`, `Paused`, `Cancelled`; `Sent` set by S6.4 execution)
 - `start_date` (`DateField()`), `end_date` (`DateField()`, validated `end_date >= start_date`)
 - `subject` (`CharField(max_length=255, blank=True, default='')`) — email subject
 - `message_body` (`TextField(blank=True, default='')`) — email/SMS body or phone-call script
 - `notes` (`TextField(blank=True, default='')`)
 - `sent_at` (`DateTimeField`), `sent_by` (`ForeignKey(User)`), `sending_started_at` (`DateTimeField` concurrency claim), `send_summary` (`JSONField`)
 - Indexes on `(workspace, channel, status)` and `(workspace, start_date, end_date)`.
- **`CampaignMember(models.Model)`**:
 - Dedicated campaign list entry table (not a many-to-many field type).
 - `workspace`, `campaign` (`CASCADE`), `member_type` (`contact` | `lead`), `contact` (`ForeignKey(Contact, on_delete=CASCADE)`), `lead` (`ForeignKey(Lead, on_delete=CASCADE)`), `added_by`, `added_at`.
 - Per-member S6.4 delivery tracking: `delivery_status` (`pending` | `sent` | `activity_created` | `skipped` | `failed`), `delivery_detail`, `delivered_at`, `activity` (`ForeignKey(Activity, on_delete=SET_NULL)`).
 - Enforces a check constraint (`cmp_member_exactly_one_target`) and partial unique constraints (`unique_campaign_contact_member`, `unique_campaign_lead_member`).
 - Deleting a Contact or Lead cascade-removes its `CampaignMember` rows.
- **`SmsMessage.campaign`** (`mainapp/models/sms.py`): nullable `ForeignKey(Campaign, on_delete=SET_NULL)` linking campaign SMS dispatches and opt-out skips.
- **`Activity.VALID_TARGET_OBJECTS`**: Extended with `'campaign'`.
- **Migration**: `mainapp/migrations/0025_campaign_campaignmember_and_more.py`.

### Services & Endpoints
- **`mainapp/service/campaign_service.py`** & **`mainapp/views/campaign_views.py`**:
 - `GET /api/v1/workspaces/<slug>/records/campaign/` — paginated list supporting `q`, `channel`, `status`, `contact_id`, `lead_id`, `visibility`, `shared_role_id`, plus summary counts (`draft_count`, `planned_count`, `channel_counts`, `status_counts`).
 - `POST /api/v1/workspaces/<slug>/records/campaign/` — creates a campaign for `email`, `sms`, or `call` (with optional initial `members` list); rejects `Sent` in (`400`) and produces zero outbound messages and zero `Activity` rows.
 - `GET / PATCH / PUT / DELETE /api/v1/workspaces/<slug>/records/campaign/<id>/` — retrieves detail (including visibility-filtered `members` and `hidden_member_count`), updates fields, or deletes draft/planned campaigns.
 - `GET / POST /api/v1/workspaces/<slug>/records/campaign/<id>/members/` — lists or adds Contact/Lead members (allows non-consented SMS contacts/leads and flags `sms_consent` for UI badges; rejects duplicates with `409 Conflict`; requires `lead` table enabled when adding Leads).
 - `DELETE /api/v1/workspaces/<slug>/records/campaign/<id>/members/<member_id>/` — removes a Contact or Lead from the campaign list and records an `AuditLog` entry.
 - `GET /api/v1/workspaces/<slug>/records/campaign/<id>/send-preview/` — returns channel readiness, visible/eligible/skipped member counts, mailbox or SMS wallet cost estimate, or call task owner/due-date preview.
 - `POST /api/v1/workspaces/<slug>/records/campaign/<id>/send/` — executes the campaign atomically using `sending_started_at` concurrency claim:
   - **Email**: requires connected `MailboxConnection`, non-empty subject/body, deduplicates by email, skips missing emails, sends via Gmail/Graph, logs outbound `email` `Activity` per sent member.
   - **SMS**: delegates to S6.3 `send_sms_to_recipients` (approved 11-char Sender ID, `sms_consent=True` only, opt-out footer, deduplicated normalized phone, atomic prepaid GHS wallet balance check & auto-refund on failure), logs `sms` `Activity` per sent member.
   - **Phone calls**: creates one open `call` `Activity` per visible member assigned to `campaign.owner` (due `end_date` at 17:00 caller timezone) with zero emails or SMS.
   - **Visibility & Zero-Eligible Guard**: silently skips members hidden by S2.4 sharing, refuses (`400`) if 0 visible members are eligible, and marks `Sent` when at least one delivery/activity succeeds.
 - `POST /api/v1/workspaces/<slug>/records/<contact|lead>/bulk-action/` (`action="add_to_campaign"`) — permission-checked bulk enrollment (`contact.read`/`lead.read` + `campaign.update` + editable `campaign.members`), rejecting `Sent` and `Cancelled` campaigns (`409`).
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
- **`src/components/campaigns/CampaignInspectorDrawer.jsx`**: Slide-over inspector for editing/deleting campaigns, managing the Lead/Contact member list live, triggering **Send Campaign** / **Create Call Activities** (disabled when unsaved edits exist), viewing **Send summary**, activities, and audit history.
- **`src/components/campaigns/CampaignSendModal.jsx`**: Pre-send readiness modal showing mailbox/SMS wallet/call assignment preview and executing the campaign send.
- **`src/components/crm/BulkActionBar.jsx`** (`ContactsPane.jsx`, `LeadsPane.jsx`): Inline **Add to Campaign** bulk action for enrolling selected Contacts or Leads from filtered lists or saved views.
- **Wiring**: `WorkspaceShell.jsx`, `utils/catalog.js`, `GlobalSearchBar.jsx`, `AuditLogDrawer.jsx`, and `RecordLinksSection.jsx`.

---

## Automated Tests

- Backend test suites: `mainapp/tests/test_campaign.py` and `mainapp/tests/test_campaign_send.py` (`python manage.py test mainapp.tests.test_campaign mainapp.tests.test_campaign_send`).
