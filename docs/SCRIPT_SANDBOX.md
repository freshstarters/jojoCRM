# Script Sandbox (`S5.2`)

## Overview

Custom table `script` fields execute inside an isolated, deterministic, non-Python expression sandbox (`mainapp/service/script_sandbox_service.py`) with strict resource, workspace-isolation, and SSRF controls.

## Sandbox Guarantees

- **1-Second Runtime Cap**: Every execution enforces a hard `1.0s` wall-clock deadline (`SCRIPT_TIMEOUT_SECONDS`) and a `5,000`-step AST evaluation cap.
- **Same-Workspace Isolation**: All record reads (`FIELD`, `LOOKUP`, `SUM`, `COUNT`, `MIN`, `MAX`, `GET_RECORD`) and writes (`SET`, `WRITE_RECORD`) are strictly scoped to the active `workspace`. Cross-workspace IDs are refused.
- **No Filesystem & No Script Chaining**: The sandbox uses a custom tokenizer and recursive-descent AST evaluator with zero Python `eval`/`exec`, no module imports, and no filesystem access. Scripts cannot invoke other scripts or write to `script` fields.
- **Protected Objects & Fields**: Scripts cannot read or write billing, roles, users, workspace settings, custom table schemas, script allowlists, or audit logs.
- **Audit Logging**: Every field value written by a script logs an `AuditLog` entry with `actor_kind='script'`.
- **Owner-Managed HTTPS Allowlist**:
  - `ScriptAllowedUrl` stores `https://` URL prefixes managed exclusively by the workspace Owner in **Settings → Scripts** (`/api/v1/workspaces/<slug>/scripts/allowlist/`).
  - Private, loopback, link-local, multicast, and reserved IP addresses (including `localhost`, `127.0.0.1`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, and DNS resolutions returning private IPs) are **always refused at runtime**, even if added to the allowlist.
  - HTTP calls (`HTTP_GET`) refuse `3xx` redirects, cap timeout to `<= 0.8s` (within the 1s script budget), cap response size at `64 KB`, and allow at most `2` HTTP calls per script run.

## Supported Functions

- **Arithmetic**: `ROUND`, `ABS`, `FLOOR`, `CEIL`, `POW`, `NUMBER`, `MIN_VAL`, `MAX_VAL`
- **Text**: `CONCAT`, `TEXT`, `UPPER`, `LOWER`, `TRIM`, `LEN`, `LEFT`, `RIGHT`, `SUBSTR`, `REPLACE`, `CONTAINS`, `STARTS_WITH`, `ENDS_WITH`
- **Logic & Empty Checks**: `IF(cond, then_expr, else_expr)`, `IS_EMPTY`, `IS_NOT_EMPTY`, `COALESCE`, `IF_EMPTY`
- **Date Math**: `TODAY`, `NOW`, `DATE`, `PARSE_DATE`, `DATE_ADD`, `DATE_DIFF`, `YEAR`, `MONTH`, `DAY`, `FORMAT_DATE`
- **Relations & Child Rollups**: `LOOKUP(relation_field, target_field)`, `SUM(child_table, value_field, relation_field?)`, `COUNT(child_table, relation_field?)`, `MIN(child_table, value_field, relation_field?)`, `MAX(child_table, value_field, relation_field?)`
- **Same-Workspace Records**: `FIELD(field_key)`, `SET(field_key, value)`, `GET_RECORD(object_key, record_id, field_key)`, `WRITE_RECORD(object_key, record_id, field_key, value)`
- **Allowlisted HTTPS**: `HTTP_GET(url)`, `JSON_GET(data, path)`

## Execution Lifecycle

- Script fields execute automatically when a `CustomRecord` is created or updated, and directly linked parent `CustomRecord` rollups refresh (1-hop, non-recursive) when child rows are created, updated, or deleted.
- If a script fails at runtime, the row still saves and the error is recorded per field in `CustomRecord.script_meta`.
- `POST /api/v1/workspaces/<slug>/custom-tables/<table_key>/scripts/run/` supports both dry-run expression testing (`script_expression` + `record_id`) and persisted re-runs (`persist: true`).

## S2.4 & Domain Safety Enforcement

- When executed in a user context (`user` provided), `LOOKUP`, child rollups (`SUM`, `COUNT`, `MIN`, `MAX`), `GET_RECORD`, and `WRITE_RECORD` enforce `user_can_see_record` visibility scoping and `FIELD_RIGHT_HIDDEN` field permissions.
- `WRITE_RECORD` blocks mutations on non-Draft `Invoice` locked accounting fields (`total_amount`, `amount_paid`, `status`, `invoice_status`, `invoice_status_id`, `invoice_number`, `warehouse`, `warehouse_id`) and sensitive `Policy` fields.
