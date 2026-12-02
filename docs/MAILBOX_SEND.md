# Mailbox Connection & Send from a Record (S6.1)

## Overview

Users can connect a **Google (Gmail)** or **Microsoft (Outlook / Microsoft Graph)** mailbox to send plain-text emails directly from any Activity-enabled CRM record as themselves.

- **Separate from Sign-In**: Connecting or disconnecting a mailbox never creates, modifies, or deletes `ExternalIdentity` records and never changes how a user signs in.
- **Independent & Shared Mailboxes**: A user may authorize any Google or Microsoft mailbox email (it does not have to match their jojoCRM sign-in email), and multiple workspace users may connect the same shared mailbox (e.g., `sales@`).
- **Seamless Replacement**: Connecting a new provider or account automatically revokes the prior token (best-effort) and replaces the user's `MailboxConnection`.
- **Fail Closed**: Missing OAuth credentials return `503`. Revoked or expired refresh tokens transition the connection to `needs_reconnect` and refuse sends until reconnected. No `Activity` is created if a send fails.

## Data Model

- `MailboxConnection` (`mainapp/models/core.py`):
  - One-to-one per `User` (`workspace`, `provider`, `mode='send_only'`, `status='connected'|'needs_reconnect'`, `email`, `provider_account_id`, `granted_scopes`, `encrypted_access_token`, `encrypted_refresh_token`, `token_expires_at`, `last_error`, `last_sent_at`).
  - Access and refresh tokens are encrypted at rest with `cryptography.fernet.Fernet` (`MAILBOX_TOKEN_ENCRYPTION_KEY`, or derived with domain separation from `SECRET_KEY` when unset).
- `Activity` (`mainapp/models/crm.py`):
  - Adds `TYPE_EMAIL = 'email'` and fields `email_subject`, `email_from`, `email_to`, `email_cc`, `email_bcc`, `email_body`, `email_provider`, `email_direction`, `external_message_id`, `sent_at`.
  - Sent `email` activities inherit the target record's `visibility`, `shared_role`, and `owner` (falling back to the sender), cannot be edited (`PATCH` returns `400`), and can be deleted by users with `activity.delete` permission.

## API Endpoints

- `GET /api/v1/mailbox/` — Current user's `mailbox_connection` status and provider configuration flags.
- `GET /api/v1/mailbox/google/start/` & `GET /api/v1/mailbox/google/callback/` — Google PKCE OAuth (`gmail.send`, `userinfo.email`).
- `GET /api/v1/mailbox/microsoft/start/` & `GET /api/v1/mailbox/microsoft/callback/` — Microsoft PKCE OAuth (`Mail.Send`, `User.Read`, `offline_access`).
- `POST|DELETE /api/v1/mailbox/disconnect/` — Best-effort token revocation and deletion of `MailboxConnection`.
- `POST /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/send-email/` — Validates permissions, recipients (`to`, `cc`, `bcc`, deduplicated, max 25 total), `subject`, and plain-text `body`; sends via Gmail API or Microsoft Graph; logs an `email` `Activity` and `AuditLog` entry.

## Environment Variables

Mailbox OAuth defaults to the existing `GOOGLE_OAUTH_*` and `MICROSOFT_OAUTH_*` credentials when dedicated `*_MAILBOX_*` variables are unset:

- `GOOGLE_MAILBOX_CLIENT_ID`, `GOOGLE_MAILBOX_CLIENT_SECRET`, `GOOGLE_MAILBOX_REDIRECT_URI` (default `{APP_BASE_URL}/api/v1/mailbox/google/callback/`)
- `MICROSOFT_MAILBOX_CLIENT_ID`, `MICROSOFT_MAILBOX_CLIENT_SECRET`, `MICROSOFT_MAILBOX_TENANT_ID`, `MICROSOFT_MAILBOX_REDIRECT_URI` (default `{APP_BASE_URL}/api/v1/mailbox/microsoft/callback/`)
- `MAILBOX_TOKEN_ENCRYPTION_KEY` (optional Fernet key)
