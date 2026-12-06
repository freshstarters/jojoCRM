# WhatsApp Messaging, Audio & Call Logging (S6.6)

## Overview

Workspaces can connect a **Meta WhatsApp Business Cloud API** phone number (separate from S6.3 Arkesel SMS campaigns) to sync inbound and outbound WhatsApp chats, voice notes/audio recordings, and WhatsApp call logs onto matching **Contact** and open **Lead** (`status = 'Open'`, when enabled) records by normalized phone number.

- **Fail Closed**: Missing Access Token, App Secret, Verify Token, or failed Meta Graph verification (`GET /{phone_number_id}`) fails closed (`503`/`502`/`400`). Incoming webhooks verify `X-Hub-Signature-256` (HMAC-SHA256) before processing any payload.
- **Hybrid Credential Scope**: Owners configure `phone_number_id`, `waba_id`, `access_token`, `app_secret`, `verify_token`, and `calling_enabled` in **Settings → WhatsApp**; `WHATSAPP_APP_SECRET` and `WHATSAPP_WEBHOOK_VERIFY_TOKEN` in `.env` serve as optional platform defaults.
- **Audio-Only Storage Policy (S4.3 R2)**:
  - Inbound/outbound WhatsApp voice notes and audio recordings (`audio/*`) are stored in Cloudflare R2 (`FileAttachment`) and linked via `Activity.audio_file` for inline `<audio controls>` timeline playback (gated by `file.read` permission).
  - Non-audio media (`image`, `video`, `document`, `sticker`) are **never** downloaded or stored in R2; a metadata-only `whatsapp` `Activity` is logged instead.
  - If an inbound audio download or R2 upload fails, the Activity is logged with `whatsapp_status='media_failed'` and the error is recorded on `WhatsAppConnection.last_error`.
- **Unknown Number Skipping**: WhatsApp messages, audio, and calls from phone numbers matching no workspace Contact or open Lead are skipped completely (zero Contacts, Leads, Activities, or Files created; never indexed in search).
- **WhatsApp Calling & Manual Logging**:
  - Calling webhook events (`calls`) upsert one `call` `Activity` (`call_channel='whatsapp'`) per Meta `call_id` per matched record with `call_direction`, `call_status`, `call_duration_seconds`, and `sent_at`.
  - Users can send outbound WhatsApp text, audio (`audio/*`), or approved Meta template messages from Contact/Lead drawers, and can log manual `whatsapp` or structured `call` notes (with optional `audio/*` upload).
  - Disconnecting stops new syncing/sends while preserving existing timeline logs.

## API Endpoints

- `GET /api/v1/workspaces/<slug>/whatsapp/` — Connection status, webhook URLs, and management flag.
- `POST /api/v1/workspaces/<slug>/whatsapp/connect/` — Owner-only connection and Graph API verification.
- `POST /api/v1/workspaces/<slug>/whatsapp/disconnect/` — Owner-only disconnect (preserves timeline logs).
- `POST /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/send-whatsapp/` — Send outbound WhatsApp text, audio (`multipart/form-data`), or template message from a Contact/Lead.
- `GET|POST /api/v1/webhooks/whatsapp/` and `GET|POST /api/v1/webhooks/whatsapp/<slug>/` — Meta webhook challenge verification and signed event ingestion.

## Environment Variables

- `WHATSAPP_GRAPH_API_VERSION` (default `v21.0`)
- `WHATSAPP_GRAPH_BASE_URL` (default `https://graph.facebook.com`)
- `WHATSAPP_HTTP_TIMEOUT` (default `15.0`)
- `WHATSAPP_TOKEN_ENCRYPTION_KEY` (optional Fernet key)
- `WHATSAPP_APP_SECRET` (optional platform fallback for `X-Hub-Signature-256`)
- `WHATSAPP_WEBHOOK_VERIFY_TOKEN` (optional platform fallback for `hub.verify_token`)
