# Seat Billing (S8.1)

## Overview

jojoCRM charges workspaces per **active seat** in **GHS** through **Paystack**. Every feature is included on every paid workspace; there is no free plan.

- **Owner-only management**: Only the workspace Owner (`is_owner` / `can_manage_seat_plan`) can manage the seat plan, change billing intervals, start a trial, pay by card or mobile money, toggle auto-renewal, view masked card metadata/billing history, or hide the Billing tab from non-Owners.
- **Active seat counting & minimum 5 seats**: An active seat is an active, email-verified user who can log in (`count_active_seats(workspace)`). Unaccepted invites and deactivated members do not count as seats. Every workspace includes a minimum of **5 billable seats** by default (`SEAT_MINIMUM_BILLABLE_SEATS=5`), so with `SEAT_PRICE_MONTHLY_GHS=40.00` and `SEAT_PRICE_YEARLY_GHS=400.00`, each workspace pays a minimum of **GHS 200.00/month** or **GHS 2,000.00/year** (and `active_seats * unit_price` once above 5 seats).
- **No mid-cycle proration & high-water mark protection**: Seat count changes update the live preview immediately and determine the exact charge amount on day 60, on each card renewal, and on each mobile-money prepay purchase. `period_peak_active_seats` records the highest active verified seat count reached during the current cycle (whenever a user verifies, accepts an invite, or is reactivated), so deactivating users right before billing and reactivating them after payment cannot reduce the cycle's bill (`billable = max(minimum, selected, active, period_peak_active_seats)`). The peak resets to the current active seat count once a new cycle payment succeeds.
- **Configuration-driven pricing (fail closed)**: Monthly and yearly per-seat GHS prices live in environment configuration (`SEAT_PRICE_MONTHLY_GHS`, `SEAT_PRICE_YEARLY_GHS`). Missing `PAYSTACK_SECRET_KEY` or missing prices fail closed with HTTP `503`.
- **60-day card trial (one per email)**:
  - Requires a Paystack card authorization after email verification (initiated from Settings > Billing or the Owner-only setup banner).
  - Charges a configurable minimal GHS verification amount (`SEAT_TRIAL_CARD_AUTH_AMOUNT_GHS`, default `1.00`) and automatically requests a refund (`SEAT_TRIAL_CARD_AUTH_AUTO_REFUND=True`).
  - Normalized lowercase emails are recorded permanently in `TrialEmailRegistry` (surviving workspace deletion). A second trial on the same email is refused with HTTP `409`.
  - Cards marked `reusable=false` by Paystack are still accepted on day 0 and handled cleanly on day 60 if the charge fails.
  - First subscription charge runs on **day 60**.
- **Card auto-renewal without retries**: Saved card authorizations are charged once per cycle via `POST /transaction/charge_authorization` under row-level locking (`select_for_update(skip_locked=True)`) so overlapping scheduler runs cannot double-charge. Paystack does not retry a failed card charge. On renewal failure, the subscription transitions to `unpaid` with the failure message recorded. Failed optional checkouts (card update, early MoMo prepay, or trial auth) do not lock out an already-active or trialing workspace.
- **Trial-to-card continuity**: Paying early by card during an active 60-day trial extends from `trial_ends_at` (matching mobile-money prepay) so early payers never lose remaining trial days. Updating a card while on an active mobile-money prepaid period stores the new card metadata while keeping `auto_renew=False` until the Owner enables auto-renewal.
- **Pending setup grace window**: Newly created workspaces in `pending_setup` stay writable for a configurable grace period (`SEAT_PENDING_SETUP_GRACE_HOURS=48`, `demo-*` QA workspaces exempt) with a live countdown banner, then auto-transition to `unpaid` read-only (`unpaid_reason: "setup_grace_expired"`) until a card trial or payment is completed.
- **Mobile Money prepay (MTN, Telecel, AirtelTigo)**: Buys one prepaid calendar month or year via Paystack hosted checkout (`channels=['mobile_money']`), extends from `max(now, current_period_end)`, sets `auto_renew=False`, and transitions to `unpaid` when the prepaid period ends without renewing.
- **No card numbers stored**: Card numbers (PAN) and CVVs stay at Paystack. jojoCRM stores only subscription status, opaque Paystack codes (`paystack_customer_code`, `paystack_authorization_code`, `paystack_subscription_code`), and masked display metadata (`card_brand`, `card_last4`, `card_exp_month`, `card_exp_year`).
- **Non-Owner visibility toggle**: Visible read-only (status + active seats only; no card details, history, or actions) by default (`hide_billing_from_non_owners=False`). When enabled by the Owner, the Billing tab is hidden from non-Owners and `GET /billing/` returns `403` for non-Owners.

> Note: Enforcement of the read-only unpaid workspace state is documented below under **Unpaid Workspace Read-Only Mode (S8.2)**.

---

## Unpaid Workspace Read-Only Mode (S8.2)

When a card charge fails or a prepaid period ends without a new payment, the workspace enters `status = 'unpaid'` (including lazy expiration on request if `auto_renew=False` or `payment_method != 'card'` and `current_period_end <= now`, writing an `AuditLog` entry).

- **Allowed while unpaid**:
  - Sign-in and all safe read requests (`GET`, `HEAD`, `OPTIONS`), including viewing records, dashboard, search, audit history, CSV exports, PDF exports, and file downloads.
  - Auth and personal account security routes (`/login/`, `/logout/`, `/csrf/`, `/password-reset/*`, `/auth/*`, `/account/*`).
  - Personal light/dark appearance toggle (`PATCH /api/v1/workspaces/<slug>/theme/personal/`).
  - Seat billing endpoints (`/api/v1/workspaces/<slug>/billing/*`) so the Owner can complete payment and lift the restriction.
  - External webhooks (`/api/v1/webhooks/*`, including Paystack).
- **Refused with HTTP `402 Payment Required` (`code: "workspace_unpaid"`, `workspace_read_only: true`)**:
  - All other mutating workspace HTTP requests (create, edit, delete, bulk actions, CSV import, email/SMS/WhatsApp/campaign sends, automations, scripts, AI assists, Jojo chat, invites, role/member/pack/settings edits, saved views, notifications, SMS wallet, and workspace-scoped mailbox mutations).
  - Pending invite acceptance (`POST /api/v1/invites/accept/`).
  - Non-HTTP/background execution in `automation_service`, `script_sandbox_service`, `unattended_agent_service`, `ai_assist_service`, `ai_chat_service`, and `subscription_service` (`run_due`).
- **Frontend UI & live sync**:
  - Persistent `UnpaidWorkspaceBanner` displays on every workspace pane with a direct **Open Billing** CTA (for Owners and non-Owners when Billing is visible) or a **Contact your workspace Owner** note when Billing is hidden. On **Settings > Billing**, the CTA is replaced with *"Complete payment below to restore full access."*
  - Create, edit, delete, import, bulk-action, send, automation, script, and Jojo controls stay visible in a disabled state with an unpaid tooltip while viewing and exporting stay enabled.
  - `X-Permissions-Version` includes the unpaid flag (`:b{0|1}`); any stale-tab `402` immediately flips the UI into read-only mode, and completing a Paystack card payment or mobile-money prepay restores `status = 'active'`, removes the banner, and re-enables editing immediately.

---

## Data Model (`mainapp/models/billing.py`)

- `TrialEmailRegistry`: Permanent lowercase email registry preventing a second 60-day trial on the same email address (even after workspace deletion).
- `WorkspaceSeatSubscription`: One-to-one with `Workspace`. Tracks `status` (`pending_setup`, `trialing`, `active`, `unpaid`), `billing_interval` (`monthly`, `yearly`), `payment_method` (`none`, `card`, `mobile_money`), `mobile_money_provider` (`mtn`, `telecel`, `airteltigo`), `auto_renew`, `hide_billing_from_non_owners`, trial/period timestamps, opaque Paystack tokens, masked card metadata, and last charge outcome/error.
- `SeatBillingPayment`: Immutable ledger of trial authorizations, card update authorizations, card payments, card renewals, mobile-money prepayments, refund tracking, and failure reasons.

---

## API Endpoints

- `GET /api/v1/public/seat-pricing/` — Public configured GHS per-seat pricing & 60-day trial terms.
- `GET /api/v1/workspaces/<slug>/billing/` — Billing overview (full for Owner; restricted read-only for non-Owners when `hide_billing_from_non_owners=False`; `403` for non-Owners when hidden).
- `PATCH /api/v1/workspaces/<slug>/billing/` — Owner-only update for `billing_interval`, `auto_renew` (when a saved card exists), and `hide_billing_from_non_owners`.
- `POST /api/v1/workspaces/<slug>/billing/trial/` — Owner-only Paystack card authorization checkout for the 60-day trial (`409` if email/workspace already used a trial; `503` if unconfigured).
- `POST /api/v1/workspaces/<slug>/billing/card-payment/` — Owner-only card checkout (`mode: "pay"` for full period, or `mode: "update_card"` for refundable card replacement).
- `POST /api/v1/workspaces/<slug>/billing/mobile-money-prepay/` — Owner-only one-time prepaid checkout (`provider`: `mtn` | `telecel` | `airteltigo`, `billing_interval`: `monthly` | `yearly`).
- `POST /api/v1/workspaces/<slug>/billing/verify/` — Owner-only verification of Paystack redirect reference (`billing_reference`).
- `GET /api/v1/workspaces/<slug>/billing/payments/<payment_id>/receipt/` — Owner-only printable GHS PDF receipt download for succeeded payments (`403` non-Owner, `404` cross-tenant, `400` non-succeeded; `?disposition=inline` supported). Auto-refunded verification charges are clearly labeled `Verification Charge (Refunded)`.
- `POST /api/v1/webhooks/paystack/` — Unified HMAC-SHA512 verified Paystack webhook handling both seat billing (`charge.success`, `charge.failed`, `invoice.payment_failed`, `subscription.create`, `subscription.not_renew`, `subscription.disable`) and SMS wallet top-ups.

## Proactive Expiry Warnings (S8.4)

Workspace Owners receive advance in-app warning banners and deduplicated Notification Center (`category='billing'`) notifications at **7 days** (dismissible per browser session) and **3 days** (persistent/non-dismissible) ahead of:

- Day-60 trial charge (`status='trialing'`, based on `trial_ends_at`)
- Mobile-money prepaid expiry (`status='active'`, `payment_method='mobile_money'`)
- Paused card expiry (`status='active'`, `auto_renew=False`)

Warnings are deduplicated per subscription via `last_warning_milestone` (`<due_iso>:<7d|3d>`) and never expose sensitive billing metadata to non-Owners.

---

## Scheduled Billing Processor

Run daily via cron/systemd or Celery Beat (`mainapp.tasks.process_due_seat_billing_task`):

```bash
python manage.py process_due_seat_billing
```

Optional flags:
- `--workspace <slug>` — Process a single workspace.
- `--as-of <ISO-8601>` — Override current timestamp for testing/backfill.

Behavior:
- `trialing` where `trial_ends_at <= now` and `active` card subscriptions with `auto_renew=True` and `current_period_end <= now`: charges `max(SEAT_MINIMUM_BILLABLE_SEATS, count_active_seats(workspace)) * configured_price` once. On failure, sets `status='unpaid'` and records `last_charge_error` with no retries.
- Non-auto-renew subscriptions (`mobile_money` prepay or paused card) where `current_period_end <= now`: transitions to `status='unpaid'` without charging.

---

## Environment Variables & Paystack Dashboard Setup Guide

Add these variables to your `.env` file:

```env
PAYSTACK_SECRET_KEY=sk_test_...          # Use sk_live_... in production
PAYSTACK_PUBLIC_KEY=pk_test_...          # Use pk_live_... in production
PAYSTACK_WEBHOOK_SECRET=                 # Optional whsec_... for Paystack-Signature header; leave blank for classic X-Paystack-Signature
PAYSTACK_PLAN_MONTHLY_CODE=              # Optional dashboard plan code (PLN_...)
PAYSTACK_PLAN_YEARLY_CODE=               # Optional dashboard plan code (PLN_...)

SEAT_PRICE_MONTHLY_GHS=40.00             # Required: per-seat monthly price (5-seat minimum = GHS 200.00/month)
SEAT_PRICE_YEARLY_GHS=400.00             # Required: per-seat yearly price (5-seat minimum = GHS 2,000.00/year)
SEAT_MINIMUM_BILLABLE_SEATS=5            # Minimum billable seats included per workspace
SEAT_TRIAL_DAYS=60
SEAT_TRIAL_CARD_AUTH_AMOUNT_GHS=1.00
SEAT_TRIAL_CARD_AUTH_AUTO_REFUND=True
```

### How to get your Paystack credentials

1. Sign in to the [Paystack Dashboard](https://dashboard.paystack.com/) and switch between **Test Mode** (for local/staging) and **Live Mode** (for production).
2. Go to **Settings > API Keys & Webhooks**.
3. Copy **Test Secret Key** (`sk_test_...`) into `PAYSTACK_SECRET_KEY` and **Test Public Key** (`pk_test_...`) into `PAYSTACK_PUBLIC_KEY` (use **Live** keys in production).
4. Set **Webhook URL** to your publicly reachable backend endpoint:
   ```text
   https://<your-api-domain>/api/v1/webhooks/paystack/
   ```
   (For local testing, use a tunnel URL such as ngrok pointing to your Django server.)
5. If Paystack shows a dedicated webhook signing secret (`whsec_...`), paste it into `PAYSTACK_WEBHOOK_SECRET`. Otherwise leave `PAYSTACK_WEBHOOK_SECRET` blank and jojoCRM will verify classic `X-Paystack-Signature` using `PAYSTACK_SECRET_KEY`.
6. Optional: Under **Products > Plans**, you can create GHS Monthly and Yearly plans and place their `PLN_...` codes into `PAYSTACK_PLAN_MONTHLY_CODE` and `PAYSTACK_PLAN_YEARLY_CODE`. Dynamic per-seat renewals run through `charge_authorization`, so plan codes are optional.
7. Under **Settings > Preferences**, ensure **Card** and **Mobile Money** payment channels are enabled for your Ghana merchant account.
8. Set `SEAT_PRICE_MONTHLY_GHS` and `SEAT_PRICE_YEARLY_GHS` to your chosen GHS per-seat rates and restart the Django server.
