# Unattended Agent (`S7.3`)

The unattended agent runs exclusively as an automation action (`run_agent`) inside `jojoCRM` automations. It executes without asking a person to confirm, using the fail-closed external AI provider configured via `AI_PROVIDER`, `AI_API_KEY`, and `AI_MODEL` (see [AI_ASSISTS.md](AI_ASSISTS.md)).

## Role Switch Governance

- **Authoring & management**: Creating, editing, toggling, deleting, or manually running any automation rule containing a `run_agent` step strictly requires the `unattended_agent` role switch (in addition to `automations`). Users with only `automations` see agent-bearing rules in read-only mode.
- **Runtime enforcement**: When the automation fires, the bound `run_as_role` (or Owner) must still hold both `automations` and `unattended_agent`; otherwise the run fails closed with a stored refusal.

## Configuration

Each `run_agent` automation action specifies:

- `instruction`: Plain-language instruction (supports `{{record.*}}` placeholders, max `2000` characters).
- `allowed_objects`: Enabled non-forbidden starter objects or custom tables the agent may update or create.
- `allow_send_email`: Boolean toggle permitting the agent to send up to `1` email per run without confirmation.
- `email_sender_mode`: `connected_mailbox` (default) or `transactional`. Fails closed if unconfigured or needing reconnection.

## Hard Refusal Boundaries & Atomic Refusal

The unattended agent cannot change, create, or affect:

- **Billing & commercial objects**: `invoice`, `payment`, `customer_subscription`, `contract`, `policy`, `sms_wallet`, refunds, charges, or workspace billing.
- **Roles & access**: `role`, `user`, `invite`, permissions, or role switches.
- **Scripts**: `script`, `script_allowed_url`, `custom_field`, or any `CustomField(field_type='script')` field.
- **Automations**: `automation`, `automation_rule`, workflows, triggers, or rules.
- **Deletions & merges**: The agent never deletes records and adds no duplicate-merge path (see [DUPLICATES.md](DUPLICATES.md)).

Rules with restricted instructions or multiple agent steps may be saved with non-blocking warnings so refusals and skipped steps can be tested and audited. At runtime, **mixed instructions fail closed atomically**: if any part of the instruction or proposed model output touches a restricted domain, the entire agent step is refused with zero record edits and zero emails sent.

## Single Agent Step per Run

At most **one** `run_agent` action executes per automation run. If a branch contains a second `run_agent` step, it does not invoke the model and is logged in `AutomationExecution.action_results` with `status='skipped'`.

## Mutation Scope, Caps, and Email Guardrails

- **Scope**: May update the triggering record or directly linked visible records, and create linked `Activity` or child records within `allowed_objects`.
- **Caps**: At most **5 mutations** (`updates + creates`) and **1 email** per run.
- **Recordless / `InventoryStock` triggers**: Refused cleanly (`refusal_category='scope'`) when there is no supported CRM or custom table triggering record.
- **Email recipients**: Restricted strictly to valid email addresses grounded in the visible triggering/linked records or explicitly written in the instruction. Sent emails are logged as outbound `Activity(activity_type='email')` records.
- **Hidden fields**: Fields marked `hidden` for the acting role are stripped before constructing the LLM prompt and redacted from `field_changes` when viewed by roles that cannot see them.

## Record Storage & Audit Trail

- Every execution creates an `UnattendedAgentRun` storing `instruction`, `allowed_objects`, `allow_send_email`, `status` (`completed` / `refused` / `failed`), `result_summary`, `refusal_reason`, `refusal_category`, `field_changes`, `affected_records`, `email_sent`, `provider`, `model`, `error_message`, and `duration_ms`.
- Refusals are also recorded on `AutomationExecution.agent_refusal`.
- The **Unattended Agent Runs** section in the record inspector displays runs where the record was either the trigger or an affected linked record (hidden when a record has zero runs).
- Summary `AuditLog(actor_kind='agent')` entries are written on each touched record and on the triggering record for refusals.

## API Endpoints

- `GET /api/v1/workspaces/<slug>/records/<object_key>/<record_id>/agent-runs/`
- `GET /api/v1/workspaces/<slug>/automations/<rule_id>/target-records/`
