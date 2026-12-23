# jojoCRM
AI-enhanced Multi-tenant CRM

Product requirements: [docs/PRD.md](docs/PRD.md).

Project scope: [docs/SCOPE.md](docs/SCOPE.md), [docs/SOW.md](docs/SOW.md), and [docs/BACKLOG.md](docs/BACKLOG.md).

Story documentation:
- [docs/GHANA_WORKSPACE.md](docs/GHANA_WORKSPACE.md) — S1.1 Ghana workspace registration and connection-location check.
- [docs/EMAIL_AND_PASSWORD.md](docs/EMAIL_AND_PASSWORD.md) — S1.2 email verification, password sign-in, and password reset.
- [docs/ADDITIONAL_SIGNIN.md](docs/ADDITIONAL_SIGNIN.md) — S1.3 Google OIDC, Microsoft OIDC, and WebAuthn passkeys.
- [docs/INVITES.md](docs/INVITES.md) — S1.4 workspace invitations, single-workspace enforcement, and location-free acceptance/sign-in.
- [docs/OWNER_STAFF_AND_AUDIT.md](docs/OWNER_STAFF_AND_AUDIT.md) — S1.5 Owner and Staff roles, member deactivation and reactivation, session recovery, account settings, and audit logging.
- [docs/BUSINESS_TYPE_AND_PACKS.md](docs/BUSINESS_TYPE_AND_PACKS.md) — S2.0 20-type workspace catalog, starter packs, Contact labels, empty-table protection, and URL pane/subtab persistence.
- [docs/CORE_AND_PACK_OBJECTS.md](docs/CORE_AND_PACK_OBJECTS.md) — S2.1 Account, Contact, Lead, Deal, Activity, Job, Appointment, and Ticket models, CRUD APIs, role permissions matrix, and workspace panes.
- [docs/LEAD_CONVERSION.md](docs/LEAD_CONVERSION.md) — S2.2 Lead-to-Deal conversion, Account/Contact match detection and reuse, double-conversion protection, converted Lead locks, and pack gating.
- [docs/PIPELINE.md](docs/PIPELINE.md) — S2.3 Editable sales pipeline stages, stage reordering and removal with deal reassignment, interactive Deals Kanban board, and Healthcare pack gating.
- [docs/ROLES_AND_SHARING.md](docs/ROLES_AND_SHARING.md) — S2.4 Custom role cloning, field-level permissions, and record sharing.
- [docs/SEARCH_AND_AUDIT.md](docs/SEARCH_AND_AUDIT.md) — S2.5 Global workspace search, URL record deep-linking, and scoped audit history.
- [docs/VISIT.md](docs/VISIT.md) — S2.6 Healthcare Visit table, Patient-linked records, and follow-up tracking.
- [docs/RESPONSE_AND_WORKSPACE_CACHING.md](docs/RESPONSE_AND_WORKSPACE_CACHING.md) — S2.7 HTTP/Redis response & workspace caching with immediate write invalidation and frontend lookup deduplication.
- [docs/DEMO_SEED_DATA.md](docs/DEMO_SEED_DATA.md) — S2.8 Idempotent non-production demo seed management command (`manage.py seed_demo_data`) across all 20 business types.
- [docs/TICKET.md](docs/TICKET.md) — S4.1 Ticket status lifecycle, custom status definitions, status stepper UI, and role-gated status transitions.
- [docs/CAMPAIGN.md](docs/CAMPAIGN.md) — S4.2 Campaign management, member lists, campaign form, inspector drawer, and demo seed.
- [docs/FILES_AND_TAGS.md](docs/FILES_AND_TAGS.md) — S4.3 File attachments (Cloudflare R2), workspace tags, record tagging, tag filtering, and PDF export for Contracts and Policies.
- [docs/CSV_IMPORT_EXPORT.md](docs/CSV_IMPORT_EXPORT.md) — S4.4 CSV import preview/validation, structured failure summaries, and per-object CSV export.
- [docs/CONTRACT.md](docs/CONTRACT.md) — Contract management, PDF generation, and contract lifecycle tracking.
- [docs/CUSTOMER_SUBSCRIPTION.md](docs/CUSTOMER_SUBSCRIPTION.md) — Customer subscription records, billing cycles, and subscription status.
- [docs/INVOICE.md](docs/INVOICE.md) — Invoice creation, line items, PDF generation, and payment tracking.
- [docs/POLICY.md](docs/POLICY.md) — Insurance policy management, policy PDF generation, and renewal tracking.
- [docs/WAREHOUSES.md](docs/WAREHOUSES.md) — Warehouse and inventory location management.
- [docs/AI_ASSISTS.md](docs/AI_ASSISTS.md) — S7.1 Jojo on-demand AI assists, persistent AI-assisted fields, fail-closed Gemini provider config, and confirmation workflow.

## Demo Accounts

Run `python manage.py seed_demo_data` (non-production only) to idempotently seed all 21 demo workspaces.

- **Default demo user password** (newly created users): `DemoPass123!` (override with `--password` or `DEMO_SEED_PASSWORD`)
- **Platform dev superuser** (`dev@demo.jojocrm.gh`): `DevPlatformPass123!` (override with `--dev-password` or `DEMO_DEV_PASSWORD`)

| Business Type | Workspace | Slug | Accounts |
| --- | --- | --- | --- |
| `retail_trading` | Osu Market & Trading Co. | `demo-retail-trading` | `owner.retail@demo.jojocrm.gh`, `staff.retail@demo.jojocrm.gh`, `coord.retail@demo.jojocrm.gh` |
| `wholesale_distribution` | Tema Bulk Distribution Ltd | `demo-wholesale-distribution` | `owner.wholesale@demo.jojocrm.gh`, `staff.wholesale@demo.jojocrm.gh` |
| `agriculture_agribusiness` | Techiman Agro & Produce Ltd | `demo-agriculture-agribusiness` | `owner.agri@demo.jojocrm.gh`, `staff.agri@demo.jojocrm.gh` |
| `food_beverage` | Labone Kitchen & Roastery | `demo-food-beverage` | `owner.food@demo.jojocrm.gh`, `staff.food@demo.jojocrm.gh` |
| `financial_services` | Accra Ridge Advisory | `demo-financial-services` | `owner.finance@demo.jojocrm.gh`, `staff.finance@demo.jojocrm.gh`, `coord.finance@demo.jojocrm.gh` |
| `education` | Legon Crest Academy | `demo-education` | `owner.edu@demo.jojocrm.gh`, `staff.edu@demo.jojocrm.gh` |
| `healthcare_wellness` | Cantonments Care Clinic | `demo-healthcare-wellness` | `owner.health@demo.jojocrm.gh`, `staff.health@demo.jojocrm.gh`, `coord.health@demo.jojocrm.gh` |
| `construction_real_estate` | Airport City Estates & Build | `demo-construction-real-estate` | `owner.build@demo.jojocrm.gh`, `staff.build@demo.jojocrm.gh` |
| `transport_logistics_storage` | Takoradi Corridor Logistics | `demo-transport-logistics-storage` | `owner.logistics@demo.jojocrm.gh`, `staff.logistics@demo.jojocrm.gh` |
| `ict_digital_services` | Spintex Cloud & Systems | `demo-ict-digital-services` | `owner.ict@demo.jojocrm.gh`, `staff.ict@demo.jojocrm.gh` |
| `professional_services` | Dzorwulu Legal & Consulting | `demo-professional-services` | `owner.pro@demo.jojocrm.gh`, `staff.pro@demo.jojocrm.gh` |
| `hospitality_tourism` | Cape Coast Heritage Suites | `demo-hospitality-tourism` | `owner.hospitality@demo.jojocrm.gh`, `staff.hospitality@demo.jojocrm.gh` |
| `manufacturing_light_industry` | Tema Light Plastics & Pack | `demo-manufacturing-light-industry` | `owner.mfg@demo.jojocrm.gh`, `staff.mfg@demo.jojocrm.gh` |
| `telecom_airtime_services` | Adom Fibre & Airtime Ltd | `demo-telecom-airtime-services` | `owner.telecom@demo.jojocrm.gh`, `staff.telecom@demo.jojocrm.gh` |
| `nonprofit_faith_membership` | Accra Youth Hope Foundation | `demo-nonprofit-faith-membership` | `owner.nonprofit@demo.jojocrm.gh`, `staff.nonprofit@demo.jojocrm.gh` |
| `beauty_personal_care` | East Legon Glow Studio | `demo-beauty-personal-care` | `owner.beauty@demo.jojocrm.gh`, `staff.beauty@demo.jojocrm.gh` |
| `automotive` | Abossey Okai Auto Works | `demo-automotive` | `owner.auto@demo.jojocrm.gh`, `staff.auto@demo.jojocrm.gh` |
| `media_creative_agencies` | Osu Creative & Media House | `demo-media-creative-agencies` | `owner.media@demo.jojocrm.gh`, `staff.media@demo.jojocrm.gh` |
| `energy_fuel` | Takoradi Solar & Fuel Depot | `demo-energy-fuel` | `owner.energy@demo.jojocrm.gh`, `staff.energy@demo.jojocrm.gh` |
| `general_services` | Kora Industrial Services | `demo-general-services` | `owner.general@demo.jojocrm.gh`, `staff.general@demo.jojocrm.gh`, `coord.general@demo.jojocrm.gh` |
| `ict_digital_services` | jojoCRM Platform Operations | `demo-platform-dev` | `dev@demo.jojocrm.gh`, `ops.platform@demo.jojocrm.gh` |
