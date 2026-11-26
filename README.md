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
