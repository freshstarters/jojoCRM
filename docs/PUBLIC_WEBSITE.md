# Public Marketing Website (S8.5)

This document describes how jojoCRM implements **S8.5 — Public marketing website** across the Django backend and React web application.

## Public Routes

All public routes render inside `PublicSiteShell` with a sticky frosted topbar, `ThemeToggleButton` (light default + dark mode), and a global footer linking to `/privacy` and Ghana Data Protection Act, 2012 (Act 843) disclosures:

| Route | Screen | Purpose |
| --- | --- | --- |
| `/` | `PublicHomeScreen.jsx` | Hero with kinetic typography, live accent & font previewers, 4-portrait profession strip, interactive 3D spatial workspace stage, 5-column interactive expanding profession showcase (`IndustryPeopleShowcase.jsx` with optimized WebP assets in `src/assets/marketing/`), 5-tab interactive CRM studio (Dashboard & KPIs, Deals Kanban, GHS Invoicing & Stock, Campaigns & Automations, Jojo AI Assistant), spotlight Bento capabilities, live 20-pack explorer, live GHS per-seat pricing breakdown, and Act 843 privacy strip. |
| `/pricing` | `PublicPricingScreen.jsx` | Live GHS per-seat pricing calculator (enforcing configured `minimum_billable_seats`), Monthly/Yearly switcher, cycle high-water mark policy (`period_peak_active_seats`), Card Trial vs Mobile Money Prepay vs SMS Wallet comparison, all-features-included summary, and `/privacy` + `/faq` links. |
| `/about` | `PublicAboutScreen.jsx` | Split hero with 3-photo layered frosted profession collage, product mission for Ghanaian organizations, 4-column full-bleed profession spotlight strip (`IndustryPeopleShowcase.jsx`), single-catalog 20-pack architecture, accurate Ghana connection-location check explanation, Act 843 Controller/Processor transparency, and full 20-pack explorer. |
| `/faq` | `PublicFaqScreen.jsx` | Searchable, category-filtered accordion aligned with `PRD.md` covering Ghana signup check vs global invited logins, no free plan, minimum seat floor, high-water mark, 60-day trial, no Paystack card retries, MoMo prepay, unpaid read-only state, SMS wallet/Arkesel, WhatsApp/mailbox sync, Jojo AI, and Act 843 privacy with `/privacy` link. |
| `/contact` | `PublicContactScreen.jsx` | Globally accessible prospective-tenant inquiry form (required: full name, email, topic, message; optional: company, phone, business type, team size) with client/server validation, honeypot, rate limiting, and confirmation reference code. |
| `/privacy` | `PrivacyNoticeScreen.jsx` | Live hosting regions, active sub-processors, Ghana Act 843 roles, and export/deletion disclosures inside the shared public navigation/footer shell. |
| `/terms` | `PublicTermsScreen.jsx` | Terms and Agreement covering Ghana connection-location eligibility, per-seat GHS billing (minimum seat floor, cycle high-water mark, 60-day trial, MoMo prepay), unpaid read-only state, SMS/messaging rules, script/AI guardrails, commercial exclusions, and Act 843 data ownership/export/deletion. |

### Signed-In Behavior & Signup Handoff

- **Signed-in visitors on marketing routes (`/`, `/about`, `/pricing`, `/faq`, `/contact`, `/privacy`, `/terms`)**: Can browse freely without forced redirects. The topbar replaces `Sign in` / `Create workspace` with a single primary **My Dashboard** button linking directly into `/{slug}` (with session state pre-warmed for immediate responsiveness).
- **Signed-in visitors on `/login` or `/signup`**: Automatically resolve into `/{slug}`.
- **Signup CTA query-param handoff**: CTAs from the Pricing calculator and 20-pack explorer pass `?seats=<n>&interval=<monthly|yearly>` and `?business_type=<key>` to `/signup`, where `SignupScreen.jsx` pre-populates the corresponding selections.
- **Reserved workspace slugs**: `about`, `contact`, `pricing`, `faq`, and `terms` are added to `RESERVED_SLUGS` in `mainapp/views/auth_views.py` so tenant workspace slugs cannot collide with public routes.

## Backend API & Data Model

### `ContactInquiry` (`mainapp/models/public.py`)

Persists validated public `/contact` submissions in PostgreSQL (`mainapp/migrations/0058_contactinquiry.py`) with:
- Unique `reference_code` (`INQ-XXXXXXXX`)
- `full_name`, `email`, `company_name`, `phone`, `business_type`, `team_size`, `topic`, `message`
- `source_ip`, `email_dispatched`, `email_dispatch_status` (`sent` | `skipped_unconfigured` | `failed`), `email_dispatch_error`, `created_at`
- Registered in Django Admin (`ContactInquiryAdmin`) for operator triage.

### Endpoints

| Method | Path | Behavior |
| --- | --- | --- |
| `GET` | `/api/v1/public/contact/` | Returns topic options, team size options, and `public_support_email` (only if `PUBLIC_SUPPORT_EMAIL` is explicitly set; never exposes `CONTACT_INQUIRY_RECIPIENT_EMAIL`). |
| `POST` | `/api/v1/public/contact/` | Open globally (no Ghana IP gate). Checks hidden honeypot (`website`), validates fields (`400` with `field_errors`), enforces per-IP cache rate limiting (`429`), persists `ContactInquiry`, and optionally forwards email (`201` with `reference_code`). |
| `GET` | `/api/v1/public/seat-pricing/` | Returns configured GHS per-seat pricing, `minimum_billable_seats`, `high_water_mark_policy`, `trial_days`, `pending_setup_grace_hours`, `free_plan_available: false`, `all_features_included: true`, and `mobile_money_providers`. When `SEAT_PRICE_MONTHLY_GHS` or `SEAT_PRICE_YEARLY_GHS` is blank, returns `pricing_configured: false` and the frontend displays a warning `FeedbackNotice` instead of inventing prices. |

## Environment Configuration

Add to `.env` (see `.env.example`):

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `CONTACT_INQUIRY_RECIPIENT_EMAIL` | No | `""` | Private forwarding inbox for `/contact` inquiries. Leave blank to store inquiries in PostgreSQL only (`skipped_unconfigured`). When set, also requires configured transactional email (`SERVER_EMAIL` SMTP credentials); missing SMTP credentials fail closed on dispatch (`email_dispatch_status='failed'`) without faking delivery while keeping the inquiry recorded. |
| `PUBLIC_SUPPORT_EMAIL` | No | `""` | Optional separate public-facing support `mailto:` displayed on `/contact` only when explicitly set. |
| `CONTACT_INQUIRY_RATE_LIMIT_PER_WINDOW` | No | `5` | Max contact inquiries per IP per window. |
| `CONTACT_INQUIRY_RATE_LIMIT_WINDOW_SECONDS` | No | `900` | Rate-limit window in seconds (15 minutes). |
