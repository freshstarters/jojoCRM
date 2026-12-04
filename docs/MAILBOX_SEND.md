# Mailbox Connection, Send & Two-Way Sync (S6.1 & S6.2)

## Overview

Users can connect a **Google (Gmail)** or **Microsoft (Outlook / Microsoft Graph)** mailbox in either **Send from records** (`send_only`) or **Two-way sync** (`two_way_sync`) mode.

- **Separate from Sign-In**: Connecting or disconnecting a mailbox never creates, modifies, or deletes `ExternalIdentity` records and never changes how a user signs in.
- **Independent & Shared Mailboxes**: A user may authorize any Google or Microsoft mailbox email (it does not have to match their jojoCRM sign-in email), and multiple workspace users may connect the same shared mailbox (e.g., `sales@`).
- **Seamless Replacement**: Connecting a new provider or account automatically revokes the prior token (best-effort) and replaces the user's `MailboxConnection`.
- **Two-Way Sync Matching & No Attachment Storage (S6.2)**:
  - Initial activation pulls up to 50 non-draft messages from the last 7 days, then tracks incremental changes via Gmail `historyId` or Microsoft Graph folder delta links (`inbox` + `sentitems`).
  - Only inbound and outbound messages matching a visible **Contact** email address — or a visible **open Lead** email address when the `Lead` table is enabled — are copied onto that record's timeline as `email` `Activity` metadata and plain-text body.
  - Email file attachments are **never** downloaded or stored in CRM storage (`FileAttachment` / R2); only an integer `email_attachment_count` is recorded.
  - Messages matching no Contact or open Lead stay in the mailbox and are never stored or indexed in CRM search.
  - Disconnecting stops further sends and sync copies immediately while preserving existing copied email activities on records.
- **Fail Closed**: Missing OAuth credentials return `503`. Revoked or expired refresh tokens, or callbacks missing `gmail.readonly`/`Mail.Read` when `two_way_sync` is requested, fail closed or transition the connection to `needs_reconnect`.

## Data Model

- `MailboxConnection` (`mainapp/models/core.py`):
  - One-to-one per `User` (`workspace`, `provider`, `mode='send_only'|'two_way_sync'`, `status='connected'|'needs_reconnect'`, `email`, `provider_account_id`, `granted_scopes`, `encrypted_access_token`, `encrypted_refresh_token`, `token_expires_at`, `last_error`, `last_sent_at`, `sync_cursor`, `last_synced_at`, `last_sync_error`, `sync_started_at`).
  - Access and refresh tokens are encrypted at rest with `cryptography.fernet.Fernet` (`MAILBOX_TOKEN_ENCRYPTION_KEY`, or derived with domain separation from `SECRET_KEY` when unset).
- `Activity` (`mainapp/models/crm.py`):
  - Adds `TYPE_EMAIL = 'email'` and fields `email_subject`, `email_from`, `email_to`, `email_cc`, `email_bcc`, `email_body`, `email_provider`, `email_direction`, `external_message_id`, `internet_message_id`, `email_attachment_count`, `sent_at`.
  - Partial unique constraint `unique_email_activity_per_target_msg` prevents duplicate copies per `(workspace, target_object_type, target_object_id, email_provider, external_message_id)`.
  - Email activities inherit the target record's `visibility`, `shared_role`, and `owner` (falling back to the user), cannot be edited (`PATCH` returns `400`), and can be deleted by users with `activity.delete` permission.

## API Endpoints & CLI

- `GET /api/v1/mailbox/` — Current user's `mailbox_connection` status and provider configuration flags.
- `GET /api/v1/mailbox/google/start/?mode=send_only|two_way_sync` & `GET /api/v1/mailbox/google/callback/` — Google PKCE OAuth (`gmail.send`, `userinfo.email`, plus `gmail.readonly` for `two_way_sync`).
- `GET /api/v1/mailbox/microsoft/start/?mode=send_only|two_way_sync` & `GET /api/v1/mailbox/microsoft/callback/` — Microsoft PKCE OAuth (`Mail.Send`, `User.Read`, `offline_access`, plus `Mail.Read` for `two_way_sync`).
- `PATCH /api/v1/mailbox/mode/` — Switch between `send_only` and `two_way_sync` (returns `requires_reauth: true` with `authorization_url` when upgrading without read scope).
- `POST /api/v1/mailbox/sync/` — Sync matching messages for the signed-in user's two-way mailbox (supports `{"background": true}` with a 60s server cooldown for active-session polling).
- `POST|DELETE /api/v1/mailbox/disconnect/` — Best-effort token revocation and deletion of `MailboxConnection`.
- `POST /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/send-email/` — Validates permissions, recipients (`to`, `cc`, `bcc`, deduplicated, max 25 total), `subject` (rejecting line breaks/control characters), and plain-text `body`; sends via Gmail API or Microsoft Graph; logs an `email` `Activity` and `AuditLog` entry.
- `python manage.py sync_mailboxes [--workspace <slug>] [--user <email>]` — Scheduled/cron command to sync all connected `two_way_sync` mailboxes.

## Environment Variables

Mailbox OAuth defaults to the existing `GOOGLE_OAUTH_*` and `MICROSOFT_OAUTH_*` credentials when dedicated `*_MAILBOX_*` variables are unset:

- `GOOGLE_MAILBOX_CLIENT_ID`, `GOOGLE_MAILBOX_CLIENT_SECRET`, `GOOGLE_MAILBOX_REDIRECT_URI` (default `{APP_BASE_URL}/api/v1/mailbox/google/callback/`)
- `MICROSOFT_MAILBOX_CLIENT_ID`, `MICROSOFT_MAILBOX_CLIENT_SECRET`, `MICROSOFT_MAILBOX_TENANT_ID`, `MICROSOFT_MAILBOX_REDIRECT_URI` (default `{APP_BASE_URL}/api/v1/mailbox/microsoft/callback/`)
- `MAILBOX_TOKEN_ENCRYPTION_KEY` (optional Fernet key)
