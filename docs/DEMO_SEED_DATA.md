# Demo Seed Data for Manual Testing

Implemented in `/home/demiz/Projects/jojo_crm_venv/jojoCRM`.

## Overview

provides a non-production, idempotent Django management command (`manage.py seed_demo_data`) backed by [`mainapp/service/demo_seed_service.py`](../mainapp/service/demo_seed_service.py) that populates verified Owner, Staff, and QA role accounts alongside realistic Ghanaian CRM data across **all 20 starter business types** (or any subset via `--only`).

Self-serve workspace signups (`POST /api/v1/signup/`) are completely unaffected and continue to start empty.

## Command Usage

```bash
# Seed all 20 business-type demo workspaces (DEBUG=True only; idempotent)
python manage.py seed_demo_data

# Seed only specific business types (repeatable or comma-separated)
python manage.py seed_demo_data --only general_services --only healthcare_wellness
python manage.py seed_demo_data --only retail_trading,financial_services

# Cleanly reset and recreate targeted demo workspaces without touching non-seeded workspaces
python manage.py seed_demo_data --reset
python manage.py seed_demo_data --only general_services --reset

# Override the dev password for newly created accounts
python manage.py seed_demo_data --password "CustomQaPass123!"

# Staging / non-debug override (requires --force AND explicit --password + --dev-password or env vars)
python manage.py seed_demo_data --force --password "StagingQaPass99!" --dev-password "StagingDevAdmin99!"
```

## Safety Guardrails

1. **Non-production restriction**: Running `seed_demo_data` with `DEBUG=False` without `--force` is immediately refused (`CommandError`) with zero database writes.
2. **Fail-closed non-debug password**:
 - When `DEBUG=True`, newly created demo users default to `DemoPass123!` unless `--password` or the `DEMO_SEED_PASSWORD` environment variable is supplied.
 - When `DEBUG=False` with `--force`, an explicit `--password` or `DEMO_SEED_PASSWORD` (at least 8 characters) is **required**; omitting it fails closed.
3. **Password Configuration & CLI Output**:
 - Newly created demo accounts resolve their password via `--password`, then `DEMO_SEED_PASSWORD`, then the `DEBUG=True` dev fallback `DemoPass123!`.
 - CLI summary output reports `Password for newly created accounts` matching that exact resolved password (never hardcoding `DemoPass123!` when an override is active).
4. **Strict demo-workspace ownership check on `--reset` and re-runs**:
 - Demo workspaces use deterministic `demo-<pack-key>` slugs (e.g., `demo-general-services`) and `@demo.jojocrm.gh` accounts.
 - Before modifying or deleting an existing workspace matching a demo slug, `_assert_safe_demo_workspace()` verifies that `workspace.created_by` and all workspace Owner users belong to `@demo.jojocrm.gh`. Any colliding non-demo workspace is refused and never modified or deleted.
5. **Non-destructive idempotency**:
 - Plain re-runs (`seed_demo_data` without `--reset`) use `get_or_create` keyed on stable natural keys per workspace, preserving manual QA edits while filling in any missing baseline records.
 - `--reset` deletes only verified targeted demo workspaces (cascading their child rows) and recreates the clean baseline, invalidating all workspace cache domains (`ALL_WORKSPACE_DOMAINS`).

## Seeded Tenants & QA Coverage

All 20 business types from [`mainapp/catalog.py`](../mainapp/catalog.py) are seeded by default, each respecting its exact enabled tables and default Contact label (`Contact`, `Patient`, `Student or Guardian`, or `Donor or Member`).

### Headline QA Workspaces

| Business Type (`pack_key`) | Workspace Name | Slug | Contact Label | Seeded Accounts |
| --- | --- | --- | --- | --- |
| `general_services` | Kora Industrial Services | `demo-general-services` | Contact | `owner.general@demo.jojocrm.gh`, `staff.general@demo.jojocrm.gh`, `coord.general@demo.jojocrm.gh` (`Sales Coordinator`) |
| `retail_trading` | Osu Market & Trading Co. | `demo-retail-trading` | Contact | `owner.retail@demo.jojocrm.gh`, `staff.retail@demo.jojocrm.gh`, `coord.retail@demo.jojocrm.gh` (`Sales Coordinator`) |
| `healthcare_wellness` | Cantonments Care Clinic | `demo-healthcare-wellness` | Patient | `owner.health@demo.jojocrm.gh`, `staff.health@demo.jojocrm.gh`, `coord.health@demo.jojocrm.gh` (`Front Desk Coordinator`) |
| `financial_services` | Accra Ridge Advisory | `demo-financial-services` | Contact | `owner.finance@demo.jojocrm.gh`, `staff.finance@demo.jojocrm.gh`, `coord.finance@demo.jojocrm.gh` (`Sales Coordinator`) |

The remaining 16 business types follow the same `demo-<pack-key-hyphenated>` slug convention and `owner.<short>@demo.jojocrm.gh` / `staff.<short>@demo.jojocrm.gh` verified accounts (listed by the CLI output upon execution).

### Pre-Seeded QA Scenarios

- **Deals & Pipeline charts**: Every Deal-enabled workspace seeds Deals spanning all 5 starter pipeline stages (`New`, `Qualified`, `Proposal`, `Won`, `Lost`) with GHS amounts, `target_close_date`, `win_probability`, and `estimated_margin`.
- **Lead conversion & duplicate detection**: Every Lead-enabled workspace includes open leads (including one matching an existing `Account` name for duplicate-reuse QA) plus one already-converted Lead aligned to its converted `Account`, `Contact`, and optional `Deal` (when `deal` is enabled).
- **Healthcare workflow**: `demo-healthcare-wellness` labels `Contact` as `Patient`, keeps `Deal` disabled, seeds `Job` records linked to `Account` records, and seeds `Appointment`s plus `Visit` records with `date`, `reason`, `notes`, and `follow_up`.
- **Roles, field permissions & sharing**: Headline workspaces include starter roles plus a cloned QA role with hidden/read-only fields (e.g., `estimated_margin` hidden on `Deal`, `notes` hidden on `Visit`) and records spanning `workspace`, `role`, and `owner` visibility.
- **Activities & Audit history**: Core `Activity` entries (`note`, `task` including overdue & upcoming, `call`, `meeting`) and `AuditLog` entries (`field_name='record'` / `'role'`, including Deal stage progressions) populate timelines and the Audit Log drawer immediately.

- **Platform Developer (`dev`) Superuser & Workspace**:
 - Dedicated 21st workspace `demo-platform-dev` (`jojoCRM Platform Operations`, `business_type='ict_digital_services'`, `business_type_label='Platform Administration'`) is always ensured on every run, never deleted by `--only <pack> --reset`, and cleanly recreated on full `--reset`.
 - Seeded superuser `dev@demo.jojocrm.gh` (`is_superuser=True`, `is_staff=True`, `email_verified=True`) plus staff `ops.platform@demo.jojocrm.gh`.
 - Uses a separate, stronger password (`--dev-password` or `DEMO_DEV_PASSWORD`, min 12 chars; `DEBUG=True` dev fallback `DevPlatformPass123!`; strictly required when `DEBUG=False --force`).

### Sprint 3–6 Extensions (`mainapp/apps.py`)

Extensions run automatically in deterministic order during `seed_demo_data`:

1. **`sprint3_commercial`** ([`mainapp/service/commercial_seed_service.py`](../mainapp/service/commercial_seed_service.py)):
 - Seeds `Products`, multi-warehouse `InventoryStock` + `StockTransfer` records, `Invoices` (`Draft`, `Issued`, `Partially paid`, `Paid`) with `LineItem`s and `Payment`s, `Contracts`, `CustomerSubscriptions`, and `Policies` (with S4.3 schedule metadata such as `policy_number`, `carrier`, `billing_frequency`, `coverage_amount`, `effective_date`, `expiry_date`, `beneficiary_summary`, `claims_notes`).
2. **`sprint4_tickets`** ([`mainapp/service/sprint4_seed_service.py`](../mainapp/service/sprint4_seed_service.py)):
 - On Ticket-enabled workspaces, adds a pack-tailored custom open `TicketStatus` (`Awaiting Authorization` on `healthcare_wellness`, `Compliance Review` on `financial_services`, `Escalated` on `general_services` and other Ticket packs) and ensures `Ticket` rows span all 6 statuses (`New`, `Open`, `Pending`, custom status, `Resolved`, `Closed`).
3. **`sprint4_pipelines`** ([`mainapp/service/sprint4_seed_service.py`](../mainapp/service/sprint4_seed_service.py)):
 - On every Deal-enabled workspace, backfills `closed_at`, `close_reason`, and cycle duration on closed starter-pipeline deals (when `closed_at` is unset), and creates a secondary **`Renewals & Expansion`** pipeline with custom semantic-outcome stages (`Upcoming Renewal` [open], `Terms Review` [open], `Renewal Proposal` [open], `Renewed` [won], `Churned` [lost]) and representative `Deal` records.
4. **`sprint4_campaigns`** ([`mainapp/service/campaign_seed_service.py`](../mainapp/service/campaign_seed_service.py)):
 - On Campaign-enabled workspaces, per-campaign `get_or_create` populates 3 baseline `Campaign` records (`email`, `sms`, `call`) in `Draft`/`Planned` status with `CampaignMember` (`Contact` and `Lead`) lists and zero generated call activities.
5. **`sprint4_tags`** ([`mainapp/service/tag_seed_service.py`](../mainapp/service/tag_seed_service.py)):
 - Seeds workspace `Tags` (`VIP`, `Priority`, `Enterprise`, `Follow-up`, `Renewal`) and `RecordTag` assignments across all enabled CRM objects (`Account`, `Contact`, `Lead`, `Deal`, `Ticket`, `Job`, `Appointment`, `Visit`, `Product`, `Invoice`, `Contract`, `CustomerSubscription`, `Policy`, `Campaign`).
6. **`sprint4_activities_views`** ([`mainapp/service/sprint4_seed_service.py`](../mainapp/service/sprint4_seed_service.py)):
 - Seeds same-day `Appointment` and `Visit` records for Day/Week Agenda views, cross-object `Activity` records across enabled Sprint 3/4 objects (never on `Campaign`), and both Owner-owned and Staff-owned personal + workspace-shared `SavedView` presets (with Owner defaults on `Deal` and `Ticket` when no default already exists, and hidden-field columns included to verify S2.4 stripping for restricted roles).
7. **`sprint5_platform_theme`** ([`mainapp/service/sprint5_seed_service.py`](../mainapp/service/sprint5_seed_service.py)):
 - **Custom Tables, Relations & Saved Views**: Seeds pack-tailored `CustomTable` definitions and `CustomRecord` rows across all 20 business types (`Equipment Asset` + `Site Inspection` with a custom-to-custom relation on `general_services`; `Supplier Shipment` on `retail_trading`; non-diagnostic `Wellness Care Plan` linked to `Patient` on `healthcare_wellness`; `Compliance Filing` on `financial_services`; and `Service Deliverable` on the remaining 16 packs), covering all 8 field types (`text`, `long_text`, `number`, `date`, `single_select`, `checkbox`, `relation`, `script`), `CustomRecordRelation` links, and a shared default `SavedView`.
 - **Sandbox Scripts & Allowlist**: Evaluates both read-only computed script fields (`CONCAT`, `UPPER`, `ROUND`, `MAX_VAL`, `LOOKUP`, `IF_EMPTY`) and field-writing `SET(...)` scripts on newly created `CustomRecord` rows (recorded under `AuditLog.ACTOR_KIND_SCRIPT`), plus one safe public `ScriptAllowedUrl` entry (`https://api.exchangerate.host/`).
 - **Dashboard & Record Layouts**: Ensures workspace-default `DashboardLayout` (`user=None`), seeds a personal `DashboardLayout` override on headline `staff` accounts, and seeds baseline `RecordLayout` configurations for `account`, `deal` (when enabled), `contact` (healthcare), and `visit` (when enabled).
8. **`sprint6_messaging_automations`** ([`mainapp/service/sprint6_seed_service.py`](../mainapp/service/sprint6_seed_service.py)):
 - **Email & SMS Timeline Logs**: Seeds outbound and synced inbound email `Activity` logs (text/metadata only with `email_attachment_count`, zero stored attachments and zero fabricated `MailboxConnection` OAuth tokens), plus outbound/inbound SMS `Activity` logs and an SMS opt-out `AuditLog` entry on an unconsented `Contact`.
 - **Prepaid SMS Wallet & Sender IDs**: Seeds `SmsWallet` (`approved_sender_id`), succeeded Paystack `SmsWalletTopUp`, `SmsMessage` dispatches, and reconciled `SmsWalletTransaction` ledger entries (`GHS 150.00` funded baseline; `GHS 0.02` intentionally low-balance wallet on `demo-financial-services` for insufficient-balance refusal QA; dual-track `pending_sender_id` on `general_services` and `healthcare_wellness`).
 - **Campaign Send Logs**: Preserves the 3 Sprint 4 `Draft`/`Planned` campaigns and adds 3 `Sent` campaigns (`Email`, `SMS` with sent + skipped no-consent members, and `Call` with generated Contact call activities) on Campaign-enabled workspaces.
 - **Automations & In-App Notifications**: Seeds an active if/else CRM `AutomationRule` (`send_email` + `in_app_notification`) with both `if` and `else` `AutomationExecution` logs, an active `CustomTable` `record_created` -> `run_script` rule with a `success` run log, a paused private-network webhook rule (`http://127.0.0.1:8080/hook`) with a historical `refused` SSRF execution log on headline packs and `demo-platform-dev`, and unread/read `InAppNotification` records.
 - **WhatsApp & Call Timeline Logs**: Seeds outbound/inbound WhatsApp text chats, a WhatsApp non-audio image notice (`"Image received via WhatsApp — not stored in CRM"`), a WhatsApp call `Activity`, and a manual phone call `Activity` (zero fabricated `WhatsAppConnection` credentials or R2 `FileAttachment` rows).
 - **User PNG Avatars**: Ensures deterministic PNG avatars (`build_demo_user_avatar_png`) for all seeded users across every workspace, including `dev@demo.jojocrm.gh`.
9. **`sprint7_ai_assists_and_agents`** ([`mainapp/service/sprint7_seed_service.py`](../mainapp/service/sprint7_seed_service.py)):
 - **On-Demand AI Assist History (`AIAssistRun`)**: Seeds caller-private history across `Owner`, `Staff`, and `Coordinator` (when present) without fabricating AI API keys or bypassing fail-closed runtime checks. Headline workspaces (`general_services`, `retail_trading`, `healthcare_wellness`, `financial_services`) and `demo-platform-dev` receive all applicable S7.1 assist types spanning `completed`, `pending_confirmation` (fully executable on Confirm without an AI key), `confirmed`, and `declined`; the other 16 packs receive a core representative subset. Keyed non-destructively by `input_summary['seed_key']`.
 - **AI Workspace Setup Advisor Snapshots**: Seeds current-pack optimization snapshots tailored to each business type (`confirmed` for Owner across all 21 workspaces + `pending_confirmation` on headline/dev; read-only `completed` preview for Staff/Coordinator), leaving `setup_advisor_dismissed_at` unset so the Dashboard banner stays testable.
 - **Duplicate Suggestions (`DuplicateSuggestion`) & Exact-Match Merge Audit**: Seeds pending fuzzy `Account` and `Contact` sibling pairs (distinct email/phone so they wait for human confirmation) on all 21 workspaces, plus a `dismissed` pair and a `merged` pair (with exact-match auto-merge `AuditLog` capturing both sides) on headline workspaces and `demo-platform-dev`.
 - **Unattended Agent Rules & Run Logs (`UnattendedAgentRun`)**: Seeds 2 agent `AutomationRule`s per workspace (1 active triage rule + 1 paused policy guardrail rule) with linked `AutomationExecution`, `UnattendedAgentRun`, and `AuditLog(actor_kind='agent')` entries. Completed runs on headline Deal/Visit workspaces include a hidden-field edit (`estimated_margin` on `Deal`, `notes` on `Visit`) for Coordinator redaction QA. `demo-general-services` and `demo-platform-dev` include all 4 refusal categories (`billing`, `roles`, `scripts`, `automations`).

## Sprint 3–5 Extension Hook

Future stories (invoices, payments, stock, warehouses, custom dashboard widgets) can extend `seed_demo_data` without modifying the core seeder by registering callbacks in [`mainapp/service/demo_seed_service.py`](../mainapp/service/demo_seed_service.py):

```python
from mainapp.service.demo_seed_service import register_demo_seed_extension

def seed_sprint3_invoicing(ctx):
 if 'invoice' not in ctx.enabled_tables:
 return {}
 # Create idempotent invoices/payments/stock for ctx.workspace
 return {'invoices': 3}

register_demo_seed_extension('sprint3_invoicing', seed_sprint3_invoicing)
```

## Seeded Assets & Avatars

- Workspace themes and logos (`_seed_themes` in `mainapp/service/sprint5_seed_service.py`) also generate lightweight deterministic PNG profile avatars (`build_demo_user_avatar_png`) for all seeded workspace users idempotently.

## Automated Tests

- Backend suite: [`mainapp/tests/test_demo_seed_data.py`](../mainapp/tests/test_demo_seed_data.py)
