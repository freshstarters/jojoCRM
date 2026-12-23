# Duplicates & Exact-Match Auto-Merge (S7.2)

jojoCRM prevents duplicate `Account` and `Contact` records inside a workspace by auto-merging exact email or phone matches and surfacing fuzzier matches for human review.

## Exact-Match Rules

Two `Account` records—or two `Contact` records—inside the **same workspace** merge automatically when either matches:

- **Email**: trimmed, case-insensitive exact match (non-empty).
- **Phone**: Ghana-aware E.164 normalization via `sms_wallet_service.normalize_phone_number` (so `024 123 4567`, `233241234567`, and `+233241234567` match). Non-Ghana numbers use strict normalized digits.

Strict boundaries:

- Merges **never** cross workspaces.
- An `Account` **never** merges with a `Contact`.
- The unattended agent does not add a separate merge path.

## When Auto-Merge Runs

Exact-match auto-merge runs on:

- **Create** (`POST /api/v1/workspaces/<slug>/records/<account|contact>/`), including CSV imports and Paste-to-Record AI confirmations.
- **Edit/Update** (`PATCH /api/v1/workspaces/<slug>/records/<account|contact>/<id>/`) when `email` or `phone` changes to match another record in the same workspace.
- **Lead Conversion** (`POST /api/v1/workspaces/<slug>/records/lead/<id>/convert/`) when creating a new Account or Contact (no explicit existing `account_id`/`contact_id` chosen). If an auto-merged Contact has no `account`, it links to the resolved Account; if it already belongs to a different Account, its existing Account link is preserved.

If a create or edit matches multiple existing records (e.g., email matches Record A and phone matches Record B), all matching records merge transitively into the single oldest survivor (lowest `id`) inside one atomic transaction.

## Merge Semantics & Visibility

- **Fields**: the survivor keeps its non-empty values, backfills blank fields from the merged record/payload, concatenates distinct non-empty `notes`, preserves `source_lead` if blank, and sets `Contact.sms_consent = survivor OR merged`.
- **Visibility**: when records with different visibility levels collide, the survivor widens to the broader visibility (`workspace` > `role` > `owner`; colliding distinct `owner`-only owners or distinct `shared_role` roles widen to `workspace`).
- **Relations re-pointed**: all FKs (`Contact.account`, `Lead`, `Deal`, `Job`, `Appointment`, `Visit`, `Ticket`, `Invoice`, `CustomerSubscription`, `Contract`, `Policy`, `CampaignMember`, `SmsMessage`) and polymorphic records (`Activity`, `RecordTag`, `FileAttachment`, `CustomRecordRelation` + `CustomRecord.values`, `InAppNotification`, `AIAssistRun`), safely deduplicating unique constraints.
- **Automations & CSV**: auto-merges that change fields fire `'updated'` automations (not `'created'`) on the surviving record. CSV imports report `merged_count` alongside `created_count`.
- **Audit trail**: one `AuditLog` entry (`field_name="duplicate_merge"`) is written on the surviving record capturing both sides (`survivor` and `merged` snapshots, `match_reasons`, `mode`, `repointed_counts`). Prior audit rows on the merged record remain immutable. Hidden fields are redacted when non-Owners view audit entries.

## Fuzzy Suggestions & Human Review

Any similarity without an exact email or phone match (similar name, shared name terms, exact name with different email/phone, or same non-generic Account email domain) is saved as a `DuplicateSuggestion(status="pending")` and waits for a person.

Actions:

- **Confirm & Merge** (`update` + `delete` rights, both records visible): user picks which record stays primary; merges atomically and records `duplicate_merge`.
- **Dismiss** (`update` right, both records visible): leaves both records separate. Dismissed pairs stay dismissed across future fuzzy scans and Jojo AI runs unless manually reopened (a later exact email/phone edit still auto-merges them).
- **Reopen** (`update` right, both records visible): returns a dismissed pair to Pending.

## API Endpoints

- `GET /api/v1/workspaces/<slug>/duplicates/?object_key=account|contact&status=pending|dismissed|merged|all`
- `POST /api/v1/workspaces/<slug>/duplicates/scan/`
- `POST /api/v1/workspaces/<slug>/duplicates/<suggestion_id>/confirm/`
- `POST /api/v1/workspaces/<slug>/duplicates/<suggestion_id>/dismiss/`
- `POST /api/v1/workspaces/<slug>/duplicates/<suggestion_id>/reopen/`
