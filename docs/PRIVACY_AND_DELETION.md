# Privacy Notice, Workspace Export & Deletion (S8.3)

This document describes how jojoCRM implements **S8.3 — Privacy and deletion** (PRD Acceptance 14) under the **Ghana Data Protection Act, 2012 (Act 843)**.

## Configuration

Set these variables in `.env` (see `.env.example`):

| Variable | Required | Description |
| --- | --- | --- |
| `DATABASE_HOSTING_COUNTRY` | Yes (for privacy notice) | Region/country hosting the PostgreSQL application database (e.g., `United States (Oregon, US West)`). |
| `FILE_STORAGE_HOSTING_COUNTRY` | Yes (for privacy notice) | Region/country hosting Cloudflare R2 file attachments (e.g., `Western Europe (WEUR)`). |
| `DPC_REGISTRATION_NUMBER` | No | Optional Ghana Data Protection Commission registration reference under Act 843. |
| `PRIVACY_MAIL_PROVIDER_NAME` | No | Optional display override for transactional email; auto-detected from `SERVER_EMAIL_HOST` (e.g., `smtp.gmail.com` → `Google (Gmail SMTP)`). |
| `PRIVACY_WHATSAPP_ENABLED` | No | Optional `'true'` / `'false'` override for Meta WhatsApp disclosure. When blank, auto-detects from `WHATSAPP_APP_SECRET`, `WHATSAPP_WEBHOOK_VERIFY_TOKEN`, or active `WhatsAppConnection` rows. |
| `PRIVACY_NOTICE_VERSION` | No | Version string recorded on `Workspace.privacy_terms_version` at signup (default `2026-01`). |

### Fail-Closed Rules

- `GET /api/v1/public/privacy-notice/` and `GET /api/v1/workspaces/<slug>/privacy/` return **HTTP `503`** when `DATABASE_HOSTING_COUNTRY` or `FILE_STORAGE_HOSTING_COUNTRY` is blank.
- `POST /api/v1/signup/` strictly requires `privacy_terms_accepted: true` (**HTTP `400`** otherwise), persists `privacy_terms_accepted_at` and `privacy_terms_version` on `Workspace`, and writes an `AuditLog` entry. Signup does not block on missing hosting env vars.
- Permanent workspace deletion validates Cloudflare R2 configuration and deletes every `FileAttachment` object from R2 **before** removing database records. If R2 is unconfigured (**`503`**) or returns a non-404 error (**`502`**) when attachments exist, deletion aborts cleanly without deleting DB rows. R2 **`404 Not Found`** is treated as already deleted. Workspaces with zero file attachments skip R2 calls.

## Data Roles & Active Processors

- For CRM records inside a workspace, the **tenant** is the **Data Controller** and **jojoCRM** is the **Data Processor**.
- The privacy notice dynamically reflects configured processors:
  - **Transactional Email**: auto-detected from `SERVER_EMAIL_HOST` (or `PRIVACY_MAIL_PROVIDER_NAME`).
  - **Connected Mailboxes (Optional)**: Google (Gmail) and/or Microsoft (Outlook / Microsoft 365) when OAuth client IDs are set.
  - **SMS Messaging**: Arkesel (active when `ARKESEL_API_KEY` is configured).
  - **WhatsApp Business**: Meta Platforms (WhatsApp Business Cloud API) — shown when WhatsApp sync is configured or connected on the workspace.
  - **Payments & Billing**: Paystack (active when `PAYSTACK_SECRET_KEY` is configured; card numbers stay at Paystack).
  - **AI Model Provider**: resolved via `get_ai_provider_metadata()` (e.g., Google Gemini + active model).
  - **File Storage**: Cloudflare R2 (`FILE_STORAGE_HOSTING_COUNTRY`).
  - **Signup Location Check**: IPinfo (one-time connection-location check at workspace creation).

## API Endpoints

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| `GET` | `/api/v1/public/privacy-notice/` | Public | Hosting locations, controller/processor terms, active providers, Act 843 status. |
| `GET` | `/api/v1/workspaces/<slug>/privacy/` | Any workspace member | Same notice plus workspace-specific WhatsApp status, acceptance timestamp/version, Owner capability flags, and export inventory counts. |
| `GET` | `/api/v1/workspaces/<slug>/export/` | **Owner only** | Downloads a `.zip` archive of the full workspace. **Allowed when unpaid.** Records an `AuditLog` entry. |
| `POST` | `/api/v1/workspaces/<slug>/delete/` | **Owner only** | Requires `confirm_slug`, `confirm_permanent: true`, and `password` (when Owner has a usable password). **Allowed when unpaid.** |

## Workspace Export Archive (`ZIP`)

Filename: `<slug>-workspace-export-<YYYYMMDD-HHMMSS>.zip`

- `manifest.json` — format version, UTC timestamp, exporter email, workspace metadata, Act 843 notice, theme logo flag, and record counts.
- `workspace.json` — workspace profile, privacy acceptance, active packs, enabled tables, roles, members, invites, identities, passkey metadata, notification/appearance preferences, pipelines & stages, invoice/ticket statuses, warehouses, tags, saved views, automations & executions, script allowlist, mailbox/WhatsApp connection metadata, SMS wallet ledger, and seat billing status/payment ledger.
- `theme/theme.json` & `theme/<logo_filename>` — workspace theme tokens and the actual binary logo file (when uploaded).
- `layouts/dashboard_layouts.json` & `layouts/record_layouts.json` — dashboard widget layouts and record page layouts.
- `custom_tables/schemas.json` & `custom_tables/rows/<table_object_key>.json` — custom table/field definitions, rows, and relations.
- `records/<object_key>.json` — all 5 core objects, all 25 catalog pack objects, plus `line_items.json`, `inventory_stock.json`, `stock_transfers.json`, `campaign_members.json`, and `record_tags.json`.
- `files_metadata.json` — metadata for all `FileAttachment` records (binaries remain in Cloudflare R2).
- `audit_logs.json` — workspace audit entries.
- `ai_history.json` — `AIAssistRun`, `DuplicateSuggestion`, `UnattendedAgentRun`, `AIConversation`, and `AIConversationMessage` rows.

**Excluded secrets**: password hashes, invite/action `token_hash`, encrypted OAuth/WhatsApp tokens and secrets, WebAuthn `public_key`, Paystack customer/authorization/subscription/access codes, and raw avatar/logo byte arrays in JSON.

## Workspace Deletion Lifecycle

1. Verify caller is workspace Owner (`403` otherwise).
2. Verify `confirm_permanent === true`, exact `confirm_slug` match (`400`), and Owner password when `has_usable_password()` is true (`400`/`403`).
3. If `FileAttachment` rows exist, validate R2 config and call `delete_object(storage_key, ignore_not_found=True)` for each attachment (aborting before DB changes on config or non-404 errors).
4. Inside `transaction.atomic()`:
   - Clear `first_workspace` and `first_workspace_slug` on matching `TrialEmailRegistry` rows while retaining the email entry (preserving S8.1's one-trial-per-email rule).
   - Revoke active sessions for all workspace members via `invalidate_user_sessions`.
   - Delete `Workspace`, cascading across all workspace-scoped models.
5. Purge workspace caches across all domains and log out the caller's session.

## Frontend Screens

- **`/privacy`** (`PrivacyNoticeScreen.jsx`): Public privacy notice and processing terms page linked from `/signup`, `/login`, `/accept-invite`, and **Settings → Privacy**.
- **`/signup`** (`SignupScreen.jsx`): Inline privacy notice summary naming hosting regions, active providers (including Meta when enabled), and controller/processor terms; full-terms modal; required acceptance checkbox.
- **Settings → Privacy** (`SettingsPrivacySection.jsx`): Visible to all workspace members for reading the notice; Export Workspace (`.zip`) and Delete Workspace controls are gated to the Owner.
