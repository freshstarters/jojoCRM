# Production Hardening (S8.4)

This guide covers the production security, database pooling, caching, offline resilience, active session management, proactive billing warnings, receipt PDFs, and release acceptance verification checklist implemented for **S8.4**.

## 1. Production Security Settings (`jojoCRM/settings.py`)

When `DEBUG=False` (and not running tests), jojoCRM automatically enforces strict defaults and fails closed via `validate_production_settings()`:

- `SECRET_KEY` must not start with `django-insecure-` and must be at least 32 characters long.
- `ALLOWED_HOSTS` must list explicit hostnames (no wildcard `*`).
- `BYPASS_GEO_CHECK` must be `False`.
- `REDIS_URL` or `CACHE_LOCATION` must be configured (local memory / dummy cache backends are refused unless explicitly overridden).
- HTTPS & cookie defaults tighten automatically (env-overridable):
  - `SECURE_PROXY_SSL=True` (`HTTP_X_FORWARDED_PROTO=https`)
  - `SECURE_SSL_REDIRECT=True`
  - `SESSION_COOKIE_SECURE=True`, `CSRF_COOKIE_SECURE=True`
  - `SESSION_COOKIE_HTTPONLY=True`, `SESSION_COOKIE_SAMESITE='Lax'`, `CSRF_COOKIE_SAMESITE='Lax'`
  - `SECURE_HSTS_SECONDS=31536000` (with subdomains + preload)
  - `SECURE_CONTENT_TYPE_NOSNIFF=True`, `SECURE_REFERRER_POLICY='same-origin'`, `X_FRAME_OPTIONS='DENY'`
- `STATIC_ROOT = BASE_DIR / 'staticfiles'` for production static asset collection.

## 2. Database Pooling & Scheduled Tasks

- Persistent PostgreSQL connections: `CONN_MAX_AGE` defaults to `60` seconds (`DB_CONN_MAX_AGE` env var) with `CONN_HEALTH_CHECKS=True` outside automated test runs.
- `CELERY_BEAT_SCHEDULE` runs:
  - `run-scheduled-automations` every 15 minutes (`mainapp.tasks.run_scheduled_automations_task`).
  - `process-due-seat-billing` daily (`mainapp.tasks.process_due_seat_billing_task`) covering day-60 trial charges, card auto-renewals, mobile-money prepay expiry, setup grace expiry, and proactive 7-day / 3-day Owner billing notifications.

## 3. Readiness Audit Command

Run the read-only production audit against any environment:

```bash
python manage.py check_production_readiness
python manage.py check_production_readiness --json
```

It reports:
- **Security**: `DEBUG=False`, strong `SECRET_KEY`, explicit `ALLOWED_HOSTS`, `BYPASS_GEO_CHECK=False`, SSL redirect, secure cookies, HSTS, `X-Frame-Options: DENY`.
- **Infrastructure**: PostgreSQL reachability, `CONN_MAX_AGE`, `CONN_HEALTH_CHECKS`, Redis cache backend & live round-trip probe.
- **Integrations**: SMTP email, IPinfo, Google/Microsoft OAuth, Cloudflare R2, Arkesel SMS + rate, Paystack seat billing + GHS prices, Meta WhatsApp, AI provider, Privacy hosting countries, and Ghana DPC Act 843 registration number.
- **Card Storage Audit**: Confirms zero card PAN/CVV fields exist on any registered Django model.

## 4. Server & Client Caching Summary

- Server-side Redis caching now covers `list_crm_records` and `list_custom_records` GET endpoints (120s TTL, `ETag`, `Cache-Control: private, no-cache`, `Vary: Cookie`, `X-Cache: HIT | MISS`, `304 Not Modified`), strictly isolated by workspace and caller permissions. Free-text search queries (`?q=...`) intentionally bypass Redis (`X-Cache: BYPASS`) to prevent unbounded key cardinality.
- Signal invalidations in `mainapp/signals.py` cover all core, commercial, custom table/field/record, saved view, automation rule, and S7.7 pack object models.
- Client-side caching (`src/utils/clientCache.js`) supports 2–5 minute TTLs, stale-while-revalidate (SWR), in-flight deduplication, strict workspace isolation, cross-tab `BroadcastChannel` invalidation, manual `force: true` refresh, and sidebar hover/idle chunk + data preloading.

## 5. Offline Status Banner & Workspace-Scoped Write Queue

- `src/utils/offlineQueue.js` + `src/components/OfflineStatusBanner.jsx` surface a non-blocking frosted banner when offline, reconnecting, or resolving sync conflicts.
- Eligible JSON writes (`POST`/`PATCH`/`PUT`/`DELETE` to CRM records, tags, layouts, saved views, notifications, warehouses, inventory, and customer subscriptions) are queued in `localStorage` scoped by both `workspaceSlug` and `userId` (capped at 50 items, purged on logout, workspace delete, or `401` expiry).
- Auth, billing/Paystack, messaging sends, exports, deletes, AI assists/chat, script runs, automation runs, and binary uploads are excluded from offline queueing.
- On reconnect, queued writes replay FIFO, continuing past independent errors and exposing conflicts with server error details plus per-item **Retry** / **Dismiss**. Reconnection emits `jojocrm:reconnected` to invalidate caches and resync live lookups/permissions.

## 6. Active Sessions & Sign Out Other Devices

- Tracked in `UserSession` (`mainapp/models/core.py`) with parsed browser/OS label, IP address, signed-in time, and throttled 5-minute `last_seen_at`.
- Endpoints (always reachable under `/api/v1/account/*` even on unpaid workspaces):
  - `GET /api/v1/account/sessions/`
  - `POST /api/v1/account/sessions/sign-out-others/`
  - `DELETE /api/v1/account/sessions/<session_id>/`
- UI: **Active sessions** card inside `Settings -> Account & Security` with `Current device` badge, per-session **Sign out**, and **Sign out all other devices** behind a confirmation modal (no password re-entry so passwordless OAuth/Passkey accounts work seamlessly).

## 7. Proactive Billing Warnings & Receipt PDFs

- Workspace Owners receive proactive 7-day (session-dismissible banner) and 3-day (persistent banner) in-app warnings plus deduplicated Notification Center `billing` notifications ahead of:
  - Day-60 trial charge (`trialing`)
  - Mobile-money prepay expiry (`active`, `payment_method='mobile_money'`)
  - Paused card expiry (`active`, `auto_renew=False`)
- Succeeded seat billing payments expose a printable GHS PDF receipt via:
  - `GET /api/v1/workspaces/<slug>/billing/payments/<payment_id>/receipt/` (Owner-only `403`, workspace-scoped `404`, succeeded-only `400`).
  - Auto-refunded verification authorizations are clearly marked `Verification Charge (Refunded)`.

## 8. Notification Center Enhancements

- Saving preferences in `Settings -> Notifications` immediately refreshes the topbar Notification Center.
- Reminders support auto-acknowledgement on open, **Snooze 1d**, **Snooze 3d**, and **Dismiss**, automatically resurfacing if the underlying record's due date changes.

## 9. Release Acceptance & Exclusions Walkthrough Checklist

Walk through all 14 PRD acceptance items on the production host once provisioned:

1. Ghana-only workspace creation across 20 business types; invited user joins & logs in from outside Ghana.
2. Email/password, Google, Microsoft, and Passkey on the same account; mailbox connect separate from sign-in.
3. Invite user, clone Staff role, hide a field, and test owner-only / role / workspace sharing.
4. General services: lead conversion -> Account/Contact/Deal, kanban move, Job creation, audit history.
5. Retail & trading: invoice with line items + warehouse, PDF download, payment, stock drop/return on void, transfer.
6. Healthcare & wellness: Contact labeled Patient, Appointment, Visit with follow-up, Customer subscription Draft invoice.
7. Retail & trading campaigns: email, SMS (approved sender ID, consent + wallet enforced), call campaign.
8. Two-way mail sync copies only messages matching a Contact.
9. Custom table + many-to-one relation, script field write + private-network refusal, if/else email automation.
10. Logo + color tokens, dashboard/record layout reorder, saved list view.
11. On-demand AI assists within permissions, confirmation before send/edit, exact auto-merge & fuzzy suggestion.
12. Unattended agent action runs from automation, logs edits, refuses billing/roles/scripts/automations.
13. 60-day card trial, card/MoMo seat payments, SMS wallet top-up, unpaid read-only lock & recovery.
14. Workspace export and delete; privacy notice names hosting countries & active processors.

Confirm PRD exclusions remain absent: no Quote object, no GRA e-invoicing, no tenant-customer card collection, no custom CSS/HTML canvas, no native mobile apps, no free plan, no Ghana Card/nationality checks, no login geoblocking, no Ghana-residency requirement, no fuzzy auto-merge, no free-roaming autonomous chat agent, no many-to-many field type, no loops/custom code inside automations, no shared SMS sender ID, no tenant-supplied SMS keys, and no unmatched mailbox imports.
