# Files and Tags

## Overview

adds three cross-cutting capabilities to every CRM record in jojoCRM:

1. **File Attachments** — Upload, download, and delete files stored in Cloudflare R2 (S3-compatible cloud storage). Files are attached to any record (Account, Contact, Deal, Invoice, Contract, Policy, Ticket, Lead, etc.).
2. **Workspace Tags** — Coloured labels created once at the workspace level and applied across any number of records. Removing a tag from one record never affects other records that carry it.
3. **PDF Exports** — Contracts export a commercial summary PDF; Policies export a schedule/certificate PDF. Both have an optional "Save to Files" action that uploads the generated PDF directly into the record's file attachments.

The Policy record is also extended with new schedule/certificate fields (policy number, title, carrier, billing frequency, coverage amount, effective/expiry dates, beneficiary summary, claims notes).

---

## Backend

### New Models (`mainapp/models/crm.py`)

| Model | Purpose |
|-------|---------|
| `Tag` | Workspace-scoped label with a name (case-insensitive unique per workspace) and a colour token |
| `RecordTag` | Many-to-many join: `Tag` ↔ any record (polymorphic via `target_object_type` + `target_object_id`) |
| `FileAttachment` | Metadata row for a file stored in Cloudflare R2; polymorphic target like `RecordTag` |

#### Tag colours

`neutral`, `info`, `success`, `warn`, `danger`, `indigo`, `violet`, `teal`, `orange`, `pink`

#### `FileAttachment` fields

| Field | Description |
|-------|-------------|
| `name` | Original filename |
| `file_size` | Bytes |
| `mime_type` | MIME type (default `application/octet-stream`) |
| `storage_key` | Key path inside the R2 bucket |
| `uploaded_by` | FK to User (nullable) |
| `notes` | Optional free-text note |

### Extended Policy Fields (`mainapp/models/commercial.py`)

| Field | Type | Notes |
|-------|------|-------|
| `policy_number` | CharField(100) | Blank allowed |
| `title` | CharField(255) | Blank allowed |
| `carrier` | CharField(255) | Blank allowed |
| `billing_frequency` | CharField(32) | Choices: monthly, quarterly, semi-annual, annual, one-time |
| `coverage_amount` | DecimalField(14,2) | Nullable |
| `effective_date` | DateField | Nullable |
| `expiry_date` | DateField | Nullable |
| `beneficiary_summary` | TextField | Blank allowed |
| `claims_notes` | TextField | Blank allowed |

> [!CAUTION]
> Bank account and KYC fields are **strictly prohibited** on Policy records. The backend enforces this via `_reject_forbidden_policy_fields()` in `crm_service.py` and returns HTTP 400 if any forbidden key is submitted. The PDF export also never renders or stores these fields.

### Storage Integration (`mainapp/integrations/storage.py`)

Cloud storage uses **Cloudflare R2** via the S3-compatible API (AWS Signature V4, pure Python stdlib — no boto3 dependency).

#### Required environment variables

```
R2_ACCOUNT_ID
R2_ACCESS_KEY_ID
R2_SECRET_ACCESS_KEY
R2_BUCKET_NAME
R2_ENDPOINT_URL # optional override; defaults to https://<account_id>.r2.cloudflarestorage.com
```

#### Fail-closed guarantee

If any required credential is missing or blank, **all upload and download operations immediately fail** with HTTP 400/503 and the message:

> `Cloudflare R2 storage credentials not configured. File storage failed closed.`

No data is silently lost or accepted without working storage.

#### File size limit

Maximum **100 MB** per upload. Exceeding this returns HTTP 400 before any bytes are sent to R2.

### Services

| Service | File | Responsibility |
|---------|------|----------------|
| Tag CRUD | `mainapp/service/tag_service.py` | List/create/delete workspace tags; apply/remove tag links on records |
| File CRUD | `mainapp/service/file_service.py` | Upload/download/delete files via R2; list file metadata |
| Contract PDF | `mainapp/service/contract_pdf_service.py` | Generate commercial summary PDF (PDF 1.4, standard Helvetica) |
| Policy PDF | `mainapp/service/policy_pdf_service.py` | Generate schedule/certificate PDF; never includes bank/KYC data |

### Permissions

File and tag access inherits the parent record's permissions:

| Action | Required right |
|--------|---------------|
| View / download files | `read` on the parent record |
| Upload a file | `update` on the parent record |
| Delete a file | `update` on the parent record **or** being the uploader **or** workspace owner |
| View / apply tags | `read` on the parent record |
| Remove a tag from a record | `update` on the parent record |
| Delete a workspace tag | Workspace owner or admin |

### API Endpoints

#### Tags

```
GET /api/v1/workspaces/<slug>/tags/
POST /api/v1/workspaces/<slug>/tags/
DELETE /api/v1/workspaces/<slug>/tags/<tag_id>/

GET /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/tags/
POST /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/tags/
DELETE /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/tags/<tag_id>/
```

#### Files

```
GET /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/files/
POST /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/files/
GET /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/files/<file_id>/download/
DELETE /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/files/<file_id>/
```

#### PDF export

```
GET /api/v1/workspaces/<slug>/records/contract/<record_id>/pdf/
POST /api/v1/workspaces/<slug>/records/contract/<record_id>/save-pdf-to-files/
GET /api/v1/workspaces/<slug>/records/policy/<record_id>/pdf/
POST /api/v1/workspaces/<slug>/records/policy/<record_id>/save-pdf-to-files/
```

The `GET /pdf/` endpoints return a streaming `application/pdf` response (download). 
The `POST /save-pdf-to-files/` endpoints generate the PDF, upload it to R2 as a `FileAttachment`, and return the new file metadata as JSON.

### Migration

```
mainapp/migrations/0026_policy_beneficiary_summary_policy_billing_frequency_and_more.py
```

Run `manage.py migrate` to apply.

---

## Frontend

### New Service (`src/service/fileAndTagService.js`)

All tag and file API calls go through this module:

- `fetchWorkspaceTags(slug, q)` — list workspace tags (with optional name search)
- `createWorkspaceTag(slug, { name, color })` — create tag
- `deleteWorkspaceTag(slug, tagId)` — delete workspace tag
- `fetchRecordTags(slug, objectKey, recordId)` — list tags on a record
- `addRecordTag(slug, objectKey, recordId, { name, color })` — apply/create tag on a record
- `removeRecordTag(slug, objectKey, recordId, tagId)` — remove tag from record
- `fetchRecordFiles(slug, objectKey, recordId)` — list file attachments
- `uploadRecordFile(slug, objectKey, recordId, formData)` — upload a file (FormData + CSRF)
- `deleteRecordFile(slug, objectKey, recordId, fileId)` — delete attachment
- `getRecordFileDownloadUrl(slug, objectKey, recordId, fileId)` — build download URL
- `formatFileSize(bytes)` — human-readable size (KB/MB)
- `TAG_TONES` — array of valid colour token strings
- `getTagBadgeClass(color)` — maps tag colour to badge CSS class

Updated `src/service/commercialService.js` adds:

- `getContractPdfUrl(slug, recordId)` — download URL for contract PDF
- `saveContractPdfToFiles(slug, recordId)` — POST save-to-files
- `getPolicyPdfUrl(slug, recordId)` — download URL for policy PDF
- `savePolicyPdfToFiles(slug, recordId)` — POST save-to-files
- `POLICY_BILLING_FREQUENCIES` — array of `{ value, label }` for the billing frequency select

### New Shared Components

| Component | File | Purpose |
|-----------|------|---------|
| `RecordTagChips` | `src/components/crm/RecordTagsControl.jsx` | Named export — compact read-only tag chips for list rows |
| `RecordTagsControl` | `src/components/crm/RecordTagsControl.jsx` | Default export — editable tag control for record inspector header |
| `RecordFilesSection` | `src/components/crm/RecordFilesSection.jsx` | File list + drag-drop upload panel for record inspector |
| `TagFilterDropdown` | `src/components/crm/TagFilterDropdown.jsx` | Multi-select tag filter popover for list page toolbars |
| `PolicyScheduleFieldsSection` | `src/components/policies/PolicyScheduleFieldsSection.jsx` | Reusable section for all new policy schedule/certificate fields |

### Updated Components

#### `RecordInspectorDrawer`

- `RecordTagsControl` appears below the record code badge in the inspector header (all object types)
- `RecordFilesSection` appears between linked records and the activity timeline

#### `CrmListPage`

- Accepts `tagFilterWorkspaceSlug`, `selectedTagIds`, `onTagFilterChange` props
- Renders `TagFilterDropdown` in the toolbar when these props are provided

#### Contract inspector (`ContractInspectorDrawer`)

- **Download PDF** link (opens inline / triggers browser download)
- **Save to Files** button — uploads the PDF as a file attachment to the contract record

#### Policy inspector (`PolicyInspectorDrawer`) and modal (`PolicyFormModal`)

- **Schedule & Coverage** section with all new fields (injected via `PolicyScheduleFieldsSection`)
- Security notice: bank/KYC fields are prohibited
- **Download PDF** and **Save to Files** buttons on the inspector

### Tag Filter in List Pages

Tag filter (`TagFilterDropdown`) and list-row tag chips (`RecordTagChips`, up to 3 visible + overflow count) are wired across all 13 CRM record panes:

- Accounts, Contacts, Leads, Deals, Invoicing, Contracts, Policies
- Tickets, Jobs, Appointments, Visits, Products, Campaigns

Workspace tags and sample tag links across these object types are also seeded idempotently by the Sprint 4 demo seed extension (`mainapp/service/tag_seed_service.py`, registered in `mainapp/apps.py`).

---

## Testing

| Test file | Tests |
|-----------|-------|
| `mainapp/tests/test_files_and_tags.py` | R2 fail-closed, file upload/download/delete, 100MB limit, tag CRUD across two records, permission guard |
| `mainapp/tests/test_contract_policy_pdf.py` | Contract PDF export + save-to-files, Policy schedule fields + KYC field rejection |

Run:
```bash
/path/to/venv/bin/python manage.py test mainapp.tests.test_files_and_tags mainapp.tests.test_contract_policy_pdf
```

---

## Security Notes

- Django mediates **all** file transfers; R2 is never exposed directly to the browser.
- R2 CORS configuration is not required (all traffic goes through Django).
- File permissions are enforced at the service layer before any R2 call.
- Policy PDFs never render bank account numbers, sort codes, or KYC documents regardless of what fields exist on the model.
- The fail-closed guarantee means misconfiguration causes explicit errors, never silent data loss.
