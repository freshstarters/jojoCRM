# Automations & Notification Center (`S6.5`)

## Overview

`S6.5` adds role-gated **if/else automations**, an SSRF-hardened **webhook client**, a **topbar Notification Center** (in-app notifications, persistent mailbox `needs_reconnect` alerts, and configurable per-user reminders), and **Celery + Celery Beat** scheduling backed by Redis.

## Permissions & Sharing

- **Edit Access**: Only roles with the `automations` switch enabled (or the workspace Owner) can create, edit, toggle, delete, or manually run rules.
- **Read-Only Visibility**: `AutomationRule` supports S2.4-style sharing (`visibility`: `workspace`, `role`, `owner`, plus `shared_role`). Users without the `automations` switch can view visible rules and their execution history in read-only mode.
- **Role-Bound Runtime Execution**: Each rule binds to `run_as_is_owner` or `run_as_role` (defaulting to the creator's role). At runtime, the engine verifies the bound role still exists, retains the `automations` switch, and holds S2.4 object, visibility, and field rights before reading condition fields or mutating records—failing closed with `status='refused'` if rights were revoked.

## Triggers, Conditions & Branches

- **Triggers**:
  - `record_created` — Fires synchronously when a starter object or `CustomTable` record is created.
  - `record_updated` — Fires synchronously when a starter object or `CustomTable` record is updated.
  - `field_changed` — Fires synchronously when `trigger_config.field_key` changes (with optional `from_value` / `to_value` filters).
  - `low_stock` — Fires synchronously when `Inventory` is enabled and `InventoryStock.quantity_on_hand` crosses at or below `reorder_level` (or `<= 0`).
  - `date_offset` — Fires via scheduled runner when `record_date + offset_days == today` (deduplicated per day per record).
  - `daily_schedule` — Fires once per day via scheduled runner (deduplicated per day).
- **Conditions**: Field comparisons (`equals`, `not_equals`, `contains`, `not_contains`, `starts_with`, `ends_with`, `greater_than`, `greater_or_equal`, `less_than`, `less_or_equal`, `is_empty`, `is_not_empty`) combined with `all` (AND) or `any` (OR).
- **If / Else Branches & Hard Guards**:
  - **No loops and no custom code steps**: Action types such as `loop`, `for`, `while`, `code`, `custom_code`, or nested loop/code keys are rejected with `400`.
  - **Single Script per Branch**: At most one `run_script` action is permitted on `if_actions` and at most one on `else_actions`, referencing an existing `CustomField(field_type='script')` under S5.2 sandbox rules.
  - **Recursion Guard**: Thread-local `MAX_AUTOMATION_DEPTH = 1` prevents chained automations from looping.

## Actions & Outbound Safety

- `create_record` / `update_record`: Creates or updates starter objects or `CustomTable` records within the bound role's S2.4 permissions, logging `AuditLog(actor_kind='automation')`.
- `send_email`: Supports explicit `sender_mode`:
  - `transactional`: Fails closed unless transactional SMTP / sender settings are configured.
  - `connected_mailbox`: Uses the acting user's connected `MailboxConnection` (failing closed if missing or `needs_reconnect`), sends via Gmail/Microsoft Graph, and logs an `email` `Activity` on the target record.
- `in_app_notification`: Creates `InAppNotification` rows for `record_owner`, `rule_owner`, `specific_user`, `role`, or `workspace_all` (active workspace users only).
- `webhook` (`mainapp/integrations/webhook_http_client.py`):
  - Rules with private/non-HTTPS URLs may be saved with a non-blocking warning and are **refused at runtime** and logged in `AutomationExecution(status='refused')`.
  - Refuses private, loopback, link-local, multicast, reserved, and unspecified IPv4/IPv6 addresses (including `localhost`, `.local`, `.internal`, and DNS resolutions returning private IPs), connects via `_PinnedHttpsConnection` to prevent DNS rebinding, refuses non-HTTPS schemes and `3xx` redirects, caps timeout (`<= 5.0s`, default `3.0s`), and caps response size at `64 KB`.
- `run_script`: Executes an S5.2 `CustomTable` script field on the target `CustomRecord`, persisting `self_writes`, `script_meta`, and `AuditLog(actor_kind='script')`.
- `run_agent`: Executes the S7.3 unattended agent (gated by `unattended_agent`, max one step per automation run, atomic refusal for billing/commercial, roles, scripts, and automations). See [UNATTENDED_AGENT.md](UNATTENDED_AGENT.md).

## Execution & Refusal History

- `AutomationExecution` records `triggered_at`, `trigger_type`, `trigger_object_type`, `trigger_object_id`, `trigger_record_label`, `matched_branch` (`if` / `else` / `none`), `status` (`success` / `partial_error` / `failed` / `refused`), per-action `action_results`, `error_message`, `duration_ms`, and `agent_refusal` (for S7.3 unattended-agent refusals).

## Notification Center & Per-User Reminders

- **Topbar Notification Center** (`NotificationCenterPopover.jsx`):
  - Badge displays `unread in-app notifications + persistent mailbox needs_reconnect alerts` (with an amber dot when only reminders exist).
  - **Inbox** tab: Persistent `needs_reconnect` mailbox alerts (linking to **Settings → Account & Security**) and automation in-app notifications with mark-as-read, mark-all-read, dismiss, and click-to-open linked record.
  - **Reminders** tab: Dynamically computed per user, respecting `WorkspaceTable.is_enabled`, S2.4 object `read` rights, record visibility, and hidden-field rights:
    - Overdue assigned `Activity` tasks
    - Upcoming `Appointments` (`7`, `14`, or `30` days)
    - `Visits` flagged with non-empty `follow_up`
    - Expiring `Contracts` (`7`, `14`, or `30` days)
    - `Policies` approaching `renewal_date` (`7`, `14`, or `30` days)
    - Due `CustomerSubscriptions` (`next_billing_date <= today` + `0`, `7`, `14`, or `30` days)
- **Settings → Notifications**: Per-user `UserNotificationPreference` toggles and lead-time window selectors.

## Scheduled Execution (Celery + Redis & CLI)

- **Celery + Celery Beat** (`jojoCRM/celery.py`, `mainapp/tasks.py`):
  - Start worker + beat in development (with local Redis running):
    ```bash
    celery -A jojoCRM worker -B -l info
    ```
  - Production: run `celery -A jojoCRM worker -l info` and `celery -A jojoCRM beat -l info` as separate processes.
- **Management Command**:
  ```bash
  python manage.py run_scheduled_automations [--workspace <slug>] [--as-of YYYY-MM-DD]
  ```

## API Endpoints

- `GET/POST /api/v1/workspaces/<slug>/automations/`
- `GET/PATCH/DELETE /api/v1/workspaces/<slug>/automations/<rule_id>/`
- `GET /api/v1/workspaces/<slug>/automations/<rule_id>/executions/`
- `POST /api/v1/workspaces/<slug>/automations/<rule_id>/run/`
- `POST /api/v1/workspaces/<slug>/automations/run-scheduled/`
- `GET /api/v1/workspaces/<slug>/notifications/`
- `POST /api/v1/workspaces/<slug>/notifications/<notification_id>/read/`
- `POST /api/v1/workspaces/<slug>/notifications/read-all/`
- `POST /api/v1/workspaces/<slug>/notifications/<notification_id>/dismiss/`
- `GET/PATCH /api/v1/workspaces/<slug>/notifications/preferences/`
