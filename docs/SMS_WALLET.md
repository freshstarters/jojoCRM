# Prepaid SMS Wallet & Arkesel SMS (S6.3)

## Overview

Workspaces send outbound SMS through jojoCRM's platform **Arkesel SMS API v2** account (`https://sms.arkesel.com/api/v2/sms/send`) using each workspace's own approved Sender ID and a prepaid **GHS** SMS wallet funded via **Paystack** (card and mobile money).

> **Note:** Arkesel SMS APIs replace Hubtel for SMS delivery, Sender ID review callbacks, and opt-out webhooks.

- **Separate from Seat Billing**: The prepaid GHS wallet is independent of seat subscriptions and the 60-day trial.
- **Fail Closed**: Missing `ARKESEL_API_KEY`, `ARKESEL_WEBHOOK_SECRET`, `PAYSTACK_SECRET_KEY`, `PAYSTACK_WEBHOOK_SECRET`, or `SMS_RATE_PER_SEGMENT_GHS` fails closed (`503`). There is no credential bypass.
- **Dual-Track Sender ID Approval (max 11 characters)**:
  - The workspace Owner submits a Sender ID (`<= 11` characters).
  - Sending is refused (`409`) until an approved Sender ID exists.
  - Submitting a replacement Sender ID keeps any existing `approved_sender_id` active while the new `pending_sender_id` waits for approval via verified Arkesel webhook, Django Admin (`SmsWalletAdmin`), or `python manage.py approve_sms_sender_id <workspace_slug>`.
- **Consent, Opt-Out Instructions & Provider Opt-Out Audit Logging**:
  - Only Contacts and Leads (when `lead` is enabled) with `sms_consent=True` and a valid phone number are sent SMS; records with `sms_consent=False` are skipped with zero charge.
  - Outbound messages automatically append the workspace's opt-out instruction (`SmsWallet.opt_out_text`, falling back to `SMS_OPT_OUT_TEXT` / `Reply STOP to opt out.`), and segment billing reflects the final message length (GSM-7 `160/153` or UCS-2 `70/67`).
  - Verified Arkesel opt-out webhooks (`X-Arkesel-Webhook-Signature`) strictly scope the target workspace via `provider_message_id`, `workspace_slug`, or `sender_id`, pre-filter candidate rows by trailing phone digits before locking, set `sms_consent=False` on matching Contacts/Leads, and write an `AuditLog` entry (`field_name='sms_consent'`, `previous_value=True`, `new_value=False`, `actor_kind='provider'`, `actor_label='Arkesel SMS opt-out ...'`).
  - Sender ID approvals (`resolve_sender_id_review`) also enforce `validate_sender_id` character and length rules.
- **Atomic Reserve-and-Refund Wallet Protection**:
  - Before dispatching to Arkesel, `SmsWallet` is locked (`select_for_update()`). If `balance_ghs < total_required`, the entire send is refused (`402`) with zero provider calls and zero debits.
  - Consented recipients are debited atomically with `SmsWalletTransaction(kind='sms_debit')` entries, dispatched outside the lock, and any failed Arkesel dispatch immediately credits back an explicit `SmsWalletTransaction(kind='sms_refund')` entry so no invisible partial debit ever remains.
  - Successful sends also create an immutable `sms` `Activity` on the Contact/Lead timeline.

---

## Data Model (`mainapp/models/sms.py`, `mainapp/models/crm.py`, `mainapp/models/core.py`)

- `SmsWallet`: One-to-one per `Workspace` (`balance_ghs >= 0` check constraint, `approved_sender_id`, `pending_sender_id`, `pending_sender_id_status`, `opt_out_text`, `inbound_shortcode`).
- `SmsWalletTopUp`: Paystack top-up initialization and idempotent settlement tracking (`amount_ghs > 0`, `currency='GHS'`, `channels=['card', 'mobile_money']`, `payment_channel`, `status`).
- `SmsMessage`: Per-recipient dispatch log (`sender_id`, `recipient_object_type`, `recipient_object_id`, `normalized_phone`, `final_body`, `segment_count`, `rate_per_segment_ghs`, `cost_ghs`, `status`, `provider_message_id`).
- `SmsWalletTransaction`: Immutable ledger (`top_up`, `sms_debit`, `sms_refund`, `balance_before_ghs`, `balance_after_ghs`).
- `Activity`: Extended with `TYPE_SMS = 'sms'` and immutable SMS metadata (`sms_sender_id`, `sms_to_phone`, `sms_body`, `sms_segments`, `sms_cost_ghs`, `sms_provider`, `sms_status`, `sms_message`).
- `AuditLog`: Extended with `ACTOR_KIND_PROVIDER = 'provider'`.

---

## API Endpoints & CLI

- `GET /api/v1/workspaces/<slug>/sms-wallet/` — Wallet balance, Sender ID status, config readiness, ledger, recent messages, and Owner-only top-up history.
- `POST /api/v1/workspaces/<slug>/sms-wallet/sender-id/` — Owner submits/replaces a Sender ID (1–11 chars).
- `PATCH /api/v1/workspaces/<slug>/sms-wallet/settings/` — Owner updates workspace `opt_out_text`.
- `POST /api/v1/workspaces/<slug>/sms-wallet/top-ups/` — Owner initializes a Paystack GHS top-up (min `SMS_WALLET_MIN_TOPUP_GHS`, default `5.00`).
- `POST /api/v1/workspaces/<slug>/sms-wallet/top-ups/verify/` — Owner verifies a Paystack top-up reference on redirect return (idempotent).
- `POST /api/v1/workspaces/<slug>/sms-wallet/send/` — Sends SMS to selected Contacts/Leads (Owner or role with `activity.create`), enforcing approved Sender ID, consent, opt-out footer, and prepaid balance.
- `POST /api/v1/webhooks/paystack/` — HMAC-SHA512 verified Paystack webhook (supports both `X-Paystack-Signature` signed with `PAYSTACK_SECRET_KEY` and modern `Paystack-Signature: t=...,v1=whk_...:<hex>` signed with `PAYSTACK_WEBHOOK_SECRET`).
- `POST /api/v1/webhooks/arkesel/sms/` — HMAC-SHA256 verified Arkesel webhook (`X-Arkesel-Webhook-Signature`) for opt-outs and Sender ID review callbacks.
- `python manage.py approve_sms_sender_id <workspace_slug> [--sender-id <id>] [--reject --reason "..."]` — Operator CLI to record Arkesel Sender ID approval/rejection.

---

## Environment Variables

- `ARKESEL_API_KEY` — jojoCRM's Arkesel SMS API key (Main API key also enables automatic `POST /api/v3/sender-ids/registrations` forwarding)
- `ARKESEL_SMS_BASE_URL` — Default `https://sms.arkesel.com`
- `ARKESEL_WEBHOOK_SECRET` — HMAC-SHA256 webhook secret for Arkesel callbacks
- `ARKESEL_SANDBOX` — Boolean (`False` default)
- `PAYSTACK_SECRET_KEY`, `PAYSTACK_PUBLIC_KEY` — Paystack merchant credentials
- `PAYSTACK_WEBHOOK_SECRET` — Optional `whsec_...` signing secret (leave blank to verify classic `X-Paystack-Signature` using `PAYSTACK_SECRET_KEY`)
- `SMS_RATE_PER_SEGMENT_GHS` — Configured GHS price charged to tenant wallets per SMS segment (e.g. `0.20`)
- `SMS_WALLET_MIN_TOPUP_GHS` — Minimum GHS top-up amount (default `5.00`)
- `SMS_OPT_OUT_TEXT` — Platform default opt-out instruction (default `Reply STOP to opt out.`)
