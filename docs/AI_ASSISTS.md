# Jojo On-Demand AI Assists (S7.1)

Jojo is jojoCRM's permission-scoped, on-demand AI assistant. It supports all 13 S7.1 assists across standard CRM objects, commercial objects, and tenant-created custom tables.

## Provider Configuration (Fail Closed)

Configured via environment variables (never hardcoded):

| Variable | Purpose | Default |
| --- | --- | --- |
| `AI_PROVIDER` | External model provider (`gemini`) | `""` |
| `AI_API_KEY` | Provider API key (sent via `x-goog-api-key` header, never in URLs/logs) | `""` |
| `AI_MODEL` | Model identifier (e.g. `gemini-3.5-flash-lite`) | `""` |
| `AI_GEMINI_BASE_URL` | Gemini REST base URL | `https://generativelanguage.googleapis.com` |
| `AI_HTTP_TIMEOUT` | Upstream HTTP timeout in seconds | `30.0` |
| `AI_ASSIST_RATE_LIMIT_PER_MINUTE` | Per-user rate limit on `/ai/assists/run/` | `30` |

If `AI_PROVIDER`, `AI_API_KEY`, or `AI_MODEL` is missing or unsupported, Jojo **fails closed** with HTTP `503`. The configured external provider (**Google Gemini**) is the provider named in the workspace privacy notice (S8.3).

## The 13 On-Demand Assists

Assists appear only when the workspace enables the required table(s) and the caller's role has permission:

1. **Summarize record (`record_summary`)** — Account, Contact, Deal, Ticket, or readable custom table.
2. **Draft follow-up (`follow_up_draft`)** — Draft an email or note on Account, Contact, Lead, Deal, or Ticket (requires confirmation to send or save).
3. **Suggest next step (`deal_next_step`)** — Next action on a Deal, with optional confirm-to-save as Task.
4. **Draft ticket reply (`ticket_reply_draft`)** — Support reply draft on a Ticket (requires confirmation to send or save).
5. **Ask Jojo (`workspace_question`)** — Two-step grounded Q&A across readable built-in and custom tables (capped at up to 6 selected tables × 25 visible rows) returning cited clickable record links.
6. **Paste to record (`paste_to_record`)** — Extract fields from pasted text (explicit or auto-detect object) to create or update enabled standard objects (`account`, `contact`, `lead`, `deal`, `ticket`, `job`, `appointment`, `campaign`, `contract`, `product`) or custom tables. Requires confirmation before writing.
7. **Win probability (`deal_win_probability`)** — Estimate 0–100% probability on a Deal; confirm to apply `Deal.win_probability`.
8. **Lead score (`lead_score`)** — Score a Lead 0–100; confirm to apply `Lead.lead_score`.
9. **Duplicate suggestions (`duplicate_suggestions`)** — Hybrid deterministic pre-filter + Gemini ranking for Accounts and Contacts in the same workspace. Persists ranked pairs into `DuplicateSuggestion` (skipping already-dismissed pairs) so users can confirm-to-merge or dismiss directly in the UI; see [DUPLICATES.md](DUPLICATES.md) for exact-match auto-merge rules.
10. **Ticket priority & sentiment (`ticket_priority_sentiment`)** — Assess priority (`High`/`Normal`/`Low`) and sentiment (`Positive`/`Neutral`/`Frustrated`/`Negative`); confirm to apply `Ticket.priority` and `Ticket.sentiment`.
11. **Cancellation risk (`subscription_cancellation_risk`)** — Assess churn risk (`Low`/`Medium`/`High`) on a Customer Subscription; confirm to apply `CustomerSubscription.cancellation_risk`.
12. **Campaign message draft (`campaign_message_draft`)** — Draft subject/body for a Campaign; confirm to apply `Campaign.subject` and `Campaign.message_body`.
13. **Contract summary (`contract_summary`)** — Summarize key terms, value (when visible), and renewal attention on a Contract.
14. **Workspace setup advisor (`workspace_setup_advisor`)** — Interactive, multi-turn setup advisor (S7.4) available during onboarding (`/signup`), on the Dashboard onboarding banner, in **Settings -> Packs**, and in Jojo's **Setup Advisor** tab. Recommends a starter business type, catalog tables, optional tables to keep turned off, and an editable `Contact` label with plain-language explanations. Requires explicit confirmation before applying; non-Owners without pack-management permission get read-only preview (`can_apply: false`) and HTTP `403` on confirm.

## New Persistent AI-Assisted Fields

Added to models, `OBJECT_FIELD_SCHEMAS` (default `editable`, governable as `read_only` or `hidden`), inspectors, and list-view badges:

- `Lead.lead_score` (`0`–`100` nullable integer)
- `Ticket.sentiment` (`Positive`, `Neutral`, `Frustrated`, `Negative`)
- `CustomerSubscription.cancellation_risk` (`Low`, `Medium`, `High`)

## Permissions, Field Hiding, and Confirmation Guarantees

- **Hidden fields never leave Django**: Records are serialized through permission-checked serializers and stripped of all `hidden` fields *before* constructing LLM prompts.
- **Confirm before sending or editing**: Mutating/sending assists create an `AIAssistRun(status='pending_confirmation')` and make zero writes to CRM records or the mailbox outbox.
- **Decline guarantee**: Declining transitions `status='declined'`, writes an `ai_assist.declined` audit entry, and leaves records and the outbox completely unchanged.
- **Caller-private history**: Each user can view, confirm, or decline only their own `AIAssistRun` records inside the workspace.
- **Send email fallback**: Follow-up and ticket reply drafts offer **Confirm & Send Email** (via the caller's connected Google/Microsoft mailbox; disabled with a link to **Settings → Mailbox** when disconnected) and **Confirm & Save Note** (when the caller can create Activities).

## Conversational Chat Drawer (S7.8)

Clicking **Jojo** in the topbar opens a right-sidebar frosted `32rem` `<Drawer>` (`JojoChatDrawer`) with three subtabs: **Chat**, **Threads**, and **History**.

- **Server-persisted, caller-private threads**: `AIConversation` and `AIConversationMessage` persist conversations per `(workspace, user)`. Deleting a thread removes the conversation while keeping `AIAssistRun` records intact (`SET_NULL`).
- **Strict S2.4 re-validation on every follow-up**: `conversation_history` is rebuilt strictly on the server from persisted turns. Any prior message referencing a table or record the caller can no longer read is omitted from LLM context and redacted on read. Hidden fields are always stripped fresh from the database before every prompt.
- **Hybrid intent routing + explicit composer pills**: Natural-language turns route across `workspace_question`, `paste_to_record`, `duplicate_suggestions`, `workspace_setup_advisor`, and record-level assists. Ambiguous record matches return interactive candidate buttons inside Jojo's bubble instead of guessing. Explicit composer pills (`Ask`, `Paste`, `Draft`, `Duplicates`, `Setup`) remain available for deterministic control.
- **Pane & record context awareness**: Quick-prompt chips adapt to the active pane and switch to permitted record-level assist chips when a record is attached/pinned. `RecordAiAssistModal` remains available in `RecordInspectorDrawer` with a **Continue in Jojo Chat** action.
- **Inline confirmation safety**: Every mutating or sending assist renders an inline **Confirm / Decline** card inside the message bubble. Earlier pending cards remain pending while the user asks follow-up questions; threads with open pending cards display a pending badge in **Threads**.

## API Endpoints

- `GET /api/v1/workspaces/<slug>/ai/assists/` (includes permission-scoped `quick_prompts`, `follow_up_objects`, and `pinnable_objects`)
- `POST /api/v1/workspaces/<slug>/ai/assists/run/`
- `POST /api/v1/workspaces/<slug>/ai/assists/<run_id>/confirm/`
- `POST /api/v1/workspaces/<slug>/ai/assists/<run_id>/decline/`
- `GET /POST /api/v1/workspaces/<slug>/ai/conversations/`
- `GET /DELETE /api/v1/workspaces/<slug>/ai/conversations/<conversation_id>/`
- `PATCH /api/v1/workspaces/<slug>/ai/conversations/<conversation_id>/context/`
- `POST /api/v1/workspaces/<slug>/ai/conversations/<conversation_id>/messages/`
- `POST /api/v1/workspaces/<slug>/ai/chat/`
- `POST /api/v1/catalog/setup-advisor/` (onboarding `/signup`, gated by Ghana connection check `403`, IP rate limit `429`, CSRF token, and fail-closed AI config `503`)

For the unattended agent automation action (`S7.3`), see [UNATTENDED_AGENT.md](UNATTENDED_AGENT.md).
