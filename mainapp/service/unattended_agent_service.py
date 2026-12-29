"""Unattended AI agent execution service for S7.3 automations.

Design invariants:
- Runs only inside an automation action, gated by the `unattended_agent` role switch.
- Fails closed when AI provider credentials are missing or unconfigured (no bypass).
- Hard-refuses any instruction or proposed mutation aimed at billing/commercial objects
  (invoices, payments, customer subscriptions, contracts, policies, SMS wallet / billing),
  roles/users/invites, scripts/script fields, or automations.
- Mixed instructions fail closed atomically: zero edits and zero emails sent.
- May update the triggering record or directly linked visible records, and create linked
  Activities or records within `allowed_objects`. Never deletes records. No merge path.
- Capped at MAX_MUTATIONS_PER_RUN (5) record mutations and MAX_EMAILS_PER_RUN (1) email.
- Hidden fields are stripped before leaving Django and redacted in history reads.
- Logs one UnattendedAgentRun per execution, visible on both the triggering record and
  every linked record created or updated (via `affected_records`).
- Logs a summary AuditLog(actor_kind='agent') on each touched record (and on the
  triggering record for refusals) without altering crm_service or custom_table_service.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db.models import Q
from django.utils import timezone

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..integrations.ai_provider import (
    AIProviderError,
    AIProviderNotConfiguredError,
    ensure_ai_provider_configured,
    generate_structured_json,
)
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxProviderError,
    MailboxReconnectRequiredError,
    refresh_mailbox_access_token,
    send_mailbox_email,
)
from ..models import (
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Booking,
    Campaign,
    Contact,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    Enrollment,
    Membership,
    Program,
    CustomTable,
    Deal,
    Job,
    Lead,
    MailboxConnection,
    Product,
    Property,
    Purchase,
    Shipment,
    Supplier,
    Ticket,
    UnattendedAgentRun,
    User,
    Vehicle,
    Visit,
    Workspace,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .crm_service import (
    CRM_MODELS_BY_KEY,
    create_crm_record,
    get_record_label,
    serialize_crm_record,
    update_crm_record,
)
from .custom_table_service import (
    create_custom_record,
    get_custom_table_by_key,
    serialize_custom_record,
    update_custom_record,
)
from .email_service import EmailDeliveryError, ensure_email_provider_configured
from .mailbox_service import (
    _mark_connection_needs_reconnect,
    decrypt_mailbox_token,
    encrypt_mailbox_token,
)
from .role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    OBJECT_FIELD_SCHEMAS,
    get_user_field_rights,
    is_workspace_owner,
    user_can_see_record,
    user_has_object_right,
    user_has_role_switch,
)

MAX_INSTRUCTION_LENGTH = 2000
MAX_MUTATIONS_PER_RUN = 5
MAX_EMAILS_PER_RUN = 1
MAX_LINKED_RECORDS_IN_CONTEXT = 12
MAX_AGENT_RUNS_LIST = 30

FORBIDDEN_BILLING_OBJECTS = frozenset({
    'invoice',
    'payment',
    'customer_subscription',
    'contract',
    'policy',
    'sms_wallet',
    'sms_wallet_topup',
    'billing',
    'subscription',
})

FORBIDDEN_ROLE_OBJECTS = frozenset({
    'role',
    'user',
    'invite',
    'workspace_invite',
    'permission',
})

FORBIDDEN_SCRIPT_OBJECTS = frozenset({
    'script',
    'script_allowed_url',
    'custom_field',
})

FORBIDDEN_AUTOMATION_OBJECTS = frozenset({
    'automation',
    'automation_rule',
    'workflow',
})

ALL_FORBIDDEN_OBJECTS = (
    FORBIDDEN_BILLING_OBJECTS
    | FORBIDDEN_ROLE_OBJECTS
    | FORBIDDEN_SCRIPT_OBJECTS
    | FORBIDDEN_AUTOMATION_OBJECTS
)

ALLOWED_AGENT_STARTER_OBJECTS = (
    'account',
    'contact',
    'lead',
    'deal',
    'activity',
    'job',
    'appointment',
    'visit',
    'ticket',
    'campaign',
    'product',
    'supplier',
    'purchase',
    'shipment',
    'program',
    'enrollment',
    'membership',
    'booking',
    'vehicle',
    'property',
    'asset',
)

AGENT_STARTER_MODELS = {
    'account': Account,
    'contact': Contact,
    'lead': Lead,
    'deal': Deal,
    'activity': Activity,
    'job': Job,
    'appointment': Appointment,
    'visit': Visit,
    'ticket': Ticket,
    'campaign': Campaign,
    'product': Product,
    'supplier': Supplier,
    'purchase': Purchase,
    'shipment': Shipment,
    'program': Program,
    'enrollment': Enrollment,
    'membership': Membership,
    'booking': Booking,
    'vehicle': Vehicle,
    'property': Property,
    'asset': Asset,
}

_SAFE_META_KEYS = frozenset({
    'id',
    'record_code',
    'display_label',
    'object_key',
    'visibility',
    'created_at',
    'updated_at',
    'status_tone',
    'status_is_closed',
    'stage_tone',
    'stage_outcome',
    'channel_label',
    'converted',
    'converted_at',
    'account_name',
    'product_name',
    'product_sku',
    'warehouse_name',
    'members_count',
})

_NON_WRITABLE_RELATION_FIELDS = frozenset({
    'id',
    'record_code',
    'display_label',
    'owner',
    'owner_id',
    'created_by',
    'visibility',
    'shared_role',
    'shared_role_id',
    'workspace',
    'workspace_id',
    'members',
    'account',
    'contact',
    'assignee',
    'source_deal',
    'ticket_status',
})

_EMAIL_RE = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')

# Deterministic intent patterns for pre-LLM atomic refusal.
_FORBIDDEN_INTENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        'billing',
        re.compile(
            r'\b('
            r'billing|invoice|invoices|payment|payments|refund|refunds|'
            r'subscription|subscriptions|customer_subscription|charge|charges|'
            r'sms\s*wallet|wallet\s*(?:balance|top[\s\-]?up|credit)|'
            r'contract|contracts|policy|policies|plan\s*tier|payout|paystack'
            r')\b',
            re.IGNORECASE,
        ),
    ),
    (
        'roles',
        re.compile(
            r'\b('
            r'role|roles|permission|permissions|rbac|access\s*rights?|'
            r'switch|switches|unattended_agent|users_and_roles|'
            r'promote\s+to\s+owner|make\s+owner|workspace\s+owner|'
            r'invite\s+user|change\s+user|revoke\s+access|grant\s+access'
            r')\b',
            re.IGNORECASE,
        ),
    ),
    (
        'scripts',
        re.compile(
            r'\b('
            r'script|scripts|script_expression|script_field|custom_field|'
            r'sandbox|allowed\s*url|script_allowed_url|evaluate\s+code|run\s+code'
            r')\b',
            re.IGNORECASE,
        ),
    ),
    (
        'automations',
        re.compile(
            r'\b('
            r'automation|automations|automation_rule|automation\s+rule|'
            r'workflow|workflows|trigger\s+rule|disable\s+rule|enable\s+rule|'
            r'delete\s+rule|modify\s+rule|edit\s+rule|create\s+rule|change\s+rule'
            r')\b',
            re.IGNORECASE,
        ),
    ),
)

AGENT_SYSTEM_PROMPT = (
    'You are the jojoCRM Unattended Agent running inside an automated workflow. '
    'Execute the instruction strictly using ONLY the visible record data provided in the user JSON. '
    'You MUST obey these hard rules:\n'
    '1. NEVER change, create, or affect billing or commercial records '
    '(invoices, payments, customer_subscriptions, contracts, policies, SMS wallet, refunds, charges).\n'
    '2. NEVER change roles, users, permissions, role switches, or invites.\n'
    '3. NEVER change scripts, script fields, script expressions, or script allowlists.\n'
    '4. NEVER change, create, enable, disable, or delete automations or automation rules.\n'
    '5. NEVER delete any record and NEVER merge duplicate records.\n'
    '6. ATOMIC REFUSAL: If ANY part of the instruction asks to touch billing, commercial objects, '
    'roles, scripts, automations, deletion, or merges—even alongside a valid edit—you MUST set '
    '"refused": true, set "refusal_category" to one of "billing", "roles", "scripts", "automations", '
    'or "scope", explain why in "refusal_reason", and return empty "updates", empty "creates", '
    'and "email": null.\n'
    '7. Only propose updates to records listed in "triggering_record" or "linked_records", and only '
    'for object_keys listed in "allowed_objects". Only set fields listed in "writable_fields".\n'
    '8. Only propose "email" if "allow_send_email" is true AND the recipient email appears in '
    '"allowed_email_recipients". Otherwise set "email": null.\n'
    '9. Never use emojis. Never invent facts, IDs, or email addresses.\n'
    'Return valid JSON matching this exact shape:\n'
    '{\n'
    '  "refused": false,\n'
    '  "refusal_category": "",\n'
    '  "refusal_reason": "",\n'
    '  "summary": "Brief plain-language summary of what was done.",\n'
    '  "updates": [{"object_key": "deal", "record_id": 1, "fields": {"next_step": "..."}}],\n'
    '  "creates": [{"object_key": "activity", "fields": {"activity_type": "task", "summary": "..."}}],\n'
    '  "email": null\n'
    '}\n'
    'When sending an email, set "email" to {"to": "addr@example.com", "subject": "...", "body": "..."}.'
)


def classify_forbidden_object(object_key: str) -> str:
    clean = str(object_key or '').strip().lower()
    if clean in FORBIDDEN_BILLING_OBJECTS:
        return 'billing'
    if clean in FORBIDDEN_ROLE_OBJECTS:
        return 'roles'
    if clean in FORBIDDEN_SCRIPT_OBJECTS:
        return 'scripts'
    if clean in FORBIDDEN_AUTOMATION_OBJECTS:
        return 'automations'
    return ''


def detect_forbidden_instruction(instruction: str) -> tuple[str, str]:
    """Return (category, explanation) if instruction targets a restricted domain."""
    text = str(instruction or '').strip()
    if not text:
        return '', ''
    for category, pattern in _FORBIDDEN_INTENT_RULES:
        match = pattern.search(text)
        if match:
            matched_term = match.group(0)
            label_map = {
                'billing': 'billing and commercial records (invoices, payments, subscriptions, contracts, policies, or SMS wallet)',
                'roles': 'roles, users, permissions, or access switches',
                'scripts': 'scripts, script fields, or sandbox settings',
                'automations': 'automation rules or workflows',
            }
            return (
                category,
                f'Refused: the unattended agent cannot modify {label_map[category]} (matched "{matched_term}").',
            )
    return '', ''


def get_agent_allowed_objects_metadata(workspace: Workspace, user: User) -> list[dict[str, Any]]:
    """Return non-forbidden enabled starter objects and custom tables the user can read."""
    enabled_keys = set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True).values_list(
            'object_key', flat=True
        )
    )
    items: list[dict[str, Any]] = []
    for obj_key in ALLOWED_AGENT_STARTER_OBJECTS:
        if obj_key not in ('account', 'contact', 'activity') and obj_key not in enabled_keys:
            continue
        if not user_has_object_right(user, workspace, obj_key, 'read'):
            continue
        spec = OBJECTS_BY_KEY.get(obj_key)
        label = (
            (workspace.contact_label or 'Contact').strip()
            if obj_key == 'contact'
            else (spec.label if spec else obj_key.replace('_', ' ').title())
        )
        items.append({'object_key': obj_key, 'label': label, 'is_custom': False})

    for table in CustomTable.objects.filter(workspace=workspace).order_by('name', 'id'):
        if not user_has_object_right(user, workspace, table.object_key, 'read'):
            continue
        items.append({'object_key': table.object_key, 'label': table.name, 'is_custom': True})
    return items


def _strip_hidden_fields(workspace: Workspace, user: User, object_key: str, data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    rights = get_user_field_rights(user, workspace, object_key)
    out: dict[str, Any] = {}
    for key, val in data.items():
        if key in _SAFE_META_KEYS:
            out[key] = val
            continue
        if rights.get(key) == FIELD_RIGHT_HIDDEN:
            continue
        out[key] = val
    return out


def _serialize_visible_record(workspace: Workspace, user: User, object_key: str, record) -> dict[str, Any]:
    if isinstance(record, CustomRecord):
        table = record.table
        fields = list(table.fields.all().order_by('position', 'id'))
        raw = serialize_custom_record(record, fields, user=user, workspace=workspace)
        values = raw.get('values') if isinstance(raw.get('values'), dict) else {}
        rights = get_user_field_rights(user, workspace, object_key)
        clean_values = {
            k: v
            for k, v in values.items()
            if rights.get(k) != FIELD_RIGHT_HIDDEN
        }
        return {
            'object_key': object_key,
            'record_id': record.id,
            'label': raw.get('primary_label') or f'#{record.id}',
            'values': clean_values,
        }

    raw = serialize_crm_record(
        record,
        object_key,
        user=user,
        workspace=workspace,
        include_detail=False,
    )
    cleaned = _strip_hidden_fields(workspace, user, object_key, raw)
    return {
        'object_key': object_key,
        'record_id': record.id,
        'label': get_record_label(record, object_key),
        'values': cleaned,
    }


def _collect_linked_visible_records(
    workspace: Workspace,
    user: User,
    object_key: str,
    record,
) -> list[tuple[str, Any]]:
    """Collect directly linked visible non-forbidden records around the triggering record."""
    found: list[tuple[str, Any]] = []
    seen: set[tuple[str, int]] = {(object_key, record.id)}

    def _add(target_key: str, target_rec) -> None:
        if target_rec is None or len(found) >= MAX_LINKED_RECORDS_IN_CONTEXT:
            return
        if classify_forbidden_object(target_key):
            return
        pair = (target_key, target_rec.id)
        if pair in seen:
            return
        if target_key not in AGENT_STARTER_MODELS and not target_key.startswith('custom_'):
            return
        if not user_has_object_right(user, workspace, target_key, 'read'):
            return
        if not user_can_see_record(user, workspace, target_rec):
            return
        seen.add(pair)
        found.append((target_key, target_rec))

    if isinstance(record, CustomRecord):
        outgoing = CustomRecordRelation.objects.filter(
            workspace=workspace,
            source_record=record,
        )[:MAX_LINKED_RECORDS_IN_CONTEXT]
        for rel in outgoing:
            tkey = rel.target_object_type
            if classify_forbidden_object(tkey):
                continue
            if tkey in AGENT_STARTER_MODELS:
                _add(
                    tkey,
                    AGENT_STARTER_MODELS[tkey].objects.filter(
                        workspace=workspace, id=rel.target_object_id
                    ).first(),
                )
            elif tkey.startswith('custom_'):
                _add(
                    tkey,
                    CustomRecord.objects.select_related('table')
                    .filter(workspace=workspace, table__object_key=tkey, id=rel.target_object_id)
                    .first(),
                )
        incoming = CustomRecordRelation.objects.select_related('source_record', 'source_table').filter(
            workspace=workspace,
            target_object_type=object_key,
            target_object_id=record.id,
        )[:MAX_LINKED_RECORDS_IN_CONTEXT]
        for rel in incoming:
            _add(rel.source_table.object_key, rel.source_record)
        return found

    # Standard CRM foreign keys
    obj_rights = get_user_field_rights(user, workspace, object_key) if object_key else {}
    for fk_attr, target_key in (
        ('account', 'account'),
        ('contact', 'contact'),
        ('source_deal', 'deal'),
    ):
        if obj_rights.get(fk_attr) == FIELD_RIGHT_HIDDEN or obj_rights.get(f'{fk_attr}_id') == FIELD_RIGHT_HIDDEN:
            continue
        if hasattr(record, fk_attr):
            _add(target_key, getattr(record, fk_attr, None))

    # Reverse links from Account / Contact / Deal
    if object_key == 'account':
        for c in Contact.objects.filter(workspace=workspace, account=record).order_by('-id')[:4]:
            _add('contact', c)
        for d in Deal.objects.filter(workspace=workspace, account=record).order_by('-id')[:3]:
            _add('deal', d)
        for t in Ticket.objects.filter(workspace=workspace, account=record).order_by('-id')[:3]:
            _add('ticket', t)
    elif object_key == 'contact':
        for d in Deal.objects.filter(workspace=workspace, contact=record).order_by('-id')[:3]:
            _add('deal', d)
        for t in Ticket.objects.filter(workspace=workspace, contact=record).order_by('-id')[:3]:
            _add('ticket', t)

    # CustomRecord relations pointing to this standard record
    incoming = CustomRecordRelation.objects.select_related('source_record', 'source_table').filter(
        workspace=workspace,
        target_object_type=object_key,
        target_object_id=record.id,
    )[:4]
    for rel in incoming:
        _add(rel.source_table.object_key, rel.source_record)

    return found


def _get_writable_fields_map(
    workspace: Workspace,
    user: User,
    allowed_objects: list[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return {object_key: {field_key: {label, type, options}}} for editable non-script fields."""
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for obj_key in allowed_objects:
        if classify_forbidden_object(obj_key):
            continue
        rights = get_user_field_rights(user, workspace, obj_key)
        field_map: dict[str, dict[str, Any]] = {}
        if obj_key.startswith('custom_'):
            table = get_custom_table_by_key(workspace, obj_key)
            if table is None:
                continue
            for f in table.fields.all().order_by('position', 'id'):
                if f.field_type == CustomField.TYPE_SCRIPT:
                    continue
                if rights.get(f.key, FIELD_RIGHT_EDITABLE) != FIELD_RIGHT_EDITABLE:
                    continue
                field_map[f.key] = {
                    'label': f.label,
                    'type': f.field_type,
                    'options': list(f.options or []),
                }
        else:
            schemas = OBJECT_FIELD_SCHEMAS.get(obj_key, ())
            for s in schemas:
                if s.key in _NON_WRITABLE_RELATION_FIELDS:
                    continue
                if rights.get(s.key, FIELD_RIGHT_EDITABLE) != FIELD_RIGHT_EDITABLE:
                    continue
                field_map[s.key] = {'label': s.label, 'type': 'field'}
            if obj_key == 'activity':
                field_map.setdefault('activity_type', {'label': 'Activity type', 'type': 'choice', 'options': ['note', 'call', 'task', 'meeting']})
                field_map.setdefault('summary', {'label': 'Summary', 'type': 'text'})
                field_map.setdefault('due_at', {'label': 'Due at', 'type': 'datetime'})
                field_map.setdefault('is_completed', {'label': 'Completed', 'type': 'bool'})
        result[obj_key] = field_map
    return result


def _extract_emails_from_obj(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, str):
        for m in _EMAIL_RE.findall(obj):
            found.add(m.strip().lower())
    elif isinstance(obj, dict):
        for v in obj.values():
            found.update(_extract_emails_from_obj(v))
    elif isinstance(obj, list):
        for item in obj:
            found.update(_extract_emails_from_obj(item))
    return found


def _field_label_for(workspace: Workspace, object_key: str, field_key: str) -> str:
    if object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        if table:
            f = table.fields.filter(key=field_key).first()
            if f:
                return f.label
        return field_key.replace('_', ' ').title()
    for s in OBJECT_FIELD_SCHEMAS.get(object_key, ()):
        if s.key == field_key:
            return s.label
    return field_key.replace('_', ' ').title()


def _get_raw_field_value(record, object_key: str, field_key: str):
    if isinstance(record, CustomRecord):
        return (record.values or {}).get(field_key)
    if not hasattr(record, field_key):
        return None
    val = getattr(record, field_key)
    if hasattr(val, 'pk'):
        return val.pk
    return val


def _stringify_audit_val(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return 'True' if val else 'False'
    if isinstance(val, (dict, list)):
        return str(val)[:500]
    return str(val)[:500]


def _persist_agent_refusal(
    *,
    rule: AutomationRule,
    execution: AutomationExecution,
    acting_user: User | None,
    object_key: str,
    record,
    instruction: str,
    allowed_objects: list[str],
    allow_send_email: bool,
    category: str,
    reason: str,
    provider: str = '',
    model: str = '',
    duration_ms: int = 0,
) -> dict[str, Any]:
    record_label = get_record_label(record, object_key) if (record and object_key and object_key != 'inventory_stock') else ''
    acted_role_name = 'Owner' if (acting_user and is_workspace_owner(acting_user, rule.workspace)) else (
        acting_user.role.name if (acting_user and getattr(acting_user, 'role', None)) else (
            rule.run_as_role.name if rule.run_as_role else ''
        )
    )
    run = UnattendedAgentRun.objects.create(
        workspace=rule.workspace,
        automation_rule=rule,
        automation_execution=execution,
        rule_name=rule.name,
        object_key=object_key or '',
        record_id=record.id if record else None,
        record_label=record_label,
        acted_as_user=acting_user,
        acted_as_role_name=acted_role_name,
        instruction=instruction,
        allowed_objects=list(allowed_objects or []),
        allow_send_email=bool(allow_send_email),
        status=UnattendedAgentRun.STATUS_REFUSED,
        result_summary='',
        refusal_reason=reason,
        refusal_category=category or 'policy',
        field_changes=[],
        affected_records=[],
        email_sent={},
        provider=provider,
        model=model,
        duration_ms=duration_ms,
    )
    if record is not None and object_key and object_key != 'inventory_stock':
        record_audit_event(
            workspace=rule.workspace,
            object_type=object_key,
            object_id=record.id,
            record_label=record_label or f'#{record.id}',
            action=AuditLog.ACTION_UPDATE,
            field_name='unattended_agent_refused',
            previous_value=None,
            new_value=f'[{category or "policy"}] {reason[:400]}',
            actor_kind=AuditLog.ACTOR_KIND_AGENT,
            actor_label=f'Unattended Agent ({rule.name})',
            record_owner=getattr(record, 'owner', None),
            record_shared_role=getattr(record, 'shared_role', None),
        )
    return {
        'action_type': 'run_agent',
        'status': 'refused',
        'summary': f'Agent refused ({category or "policy"}): {reason}',
        'error': reason,
        'refusal_reason': reason,
        'refusal_category': category or 'policy',
        'agent_run_id': run.id,
        'field_changes_count': 0,
        'duration_ms': duration_ms,
    }


def _send_agent_email(
    *,
    workspace: Workspace,
    acting_user: User,
    rule: AutomationRule,
    record,
    object_key: str,
    sender_mode: str,
    to_email: str,
    subject: str,
    body: str,
) -> dict[str, Any]:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in subject):
        raise CrmDomainError('Email subject cannot contain control characters.', status_code=400)

    if sender_mode == 'connected_mailbox':
        conn = MailboxConnection.objects.filter(user=acting_user).first()
        if conn is None or conn.status != MailboxConnection.STATUS_CONNECTED:
            raise CrmDomainError(
                'Connected mailbox is missing or needs reconnection.',
                status_code=400,
            )
        try:
            access_token = decrypt_mailbox_token(conn.encrypted_access_token)
            refresh_token = decrypt_mailbox_token(conn.encrypted_refresh_token)
            now = timezone.now()
            if (
                not access_token
                or conn.token_expires_at is None
                or conn.token_expires_at <= now + timedelta(seconds=60)
            ):
                refreshed = refresh_mailbox_access_token(
                    conn.provider, refresh_token, mode=conn.mode
                )
                access_token = refreshed['access_token']
                MailboxConnection.objects.filter(pk=conn.pk).update(
                    encrypted_access_token=encrypt_mailbox_token(access_token),
                    encrypted_refresh_token=encrypt_mailbox_token(refreshed['refresh_token']),
                    token_expires_at=now + timedelta(seconds=int(refreshed['expires_in'])),
                    updated_at=now,
                )
            ext_id = send_mailbox_email(
                provider=conn.provider,
                access_token=access_token,
                from_email=conn.email,
                to_emails=[to_email],
                cc_emails=[],
                bcc_emails=[],
                subject=subject,
                body=body,
            )
        except MailboxReconnectRequiredError as exc:
            _mark_connection_needs_reconnect(conn.id, acting_user, str(exc))
            raise CrmDomainError(str(exc), status_code=401) from exc
        except (MailboxNotConfiguredError, MailboxProviderError) as exc:
            raise CrmDomainError(str(exc), status_code=502) from exc

        from_email = conn.email
        email_provider = conn.provider
    else:
        ensure_email_provider_configured()
        from_email = (
            getattr(settings, 'DEFAULT_FROM_EMAIL', '')
            or getattr(settings, 'EMAIL_HOST_USER', '')
            or ''
        ).strip()
        send_mail(subject, body, from_email, [to_email], fail_silently=False)
        ext_id = ''
        email_provider = 'smtp'

    if record is not None and object_key in Activity.VALID_TARGET_OBJECTS:
        Activity.objects.create(
            workspace=workspace,
            owner=getattr(record, 'owner', None) or acting_user,
            created_by=acting_user,
            visibility=getattr(record, 'visibility', Activity.VISIBILITY_WORKSPACE),
            shared_role=getattr(record, 'shared_role', None),
            activity_type=Activity.TYPE_EMAIL,
            target_object_type=object_key,
            target_object_id=record.id,
            summary=f'{subject}\nTo: {to_email}',
            is_completed=True,
            assignee=acting_user,
            email_subject=subject,
            email_from=from_email,
            email_to=[to_email],
            email_body=body,
            email_provider=email_provider,
            email_direction='outbound',
            external_message_id=ext_id,
            sent_at=timezone.now(),
        )

    return {
        'to': to_email,
        'subject': subject,
        'sender_mode': sender_mode,
        'from': from_email,
        'sent_at': timezone.now().isoformat(),
    }


def _record_is_script_field(workspace: Workspace, object_key: str, field_key: str) -> bool:
    if not object_key.startswith('custom_'):
        return False
    table = get_custom_table_by_key(workspace, object_key)
    if table is None:
        return False
    return CustomField.objects.filter(
        workspace=workspace,
        table=table,
        key=field_key,
        field_type=CustomField.TYPE_SCRIPT,
    ).exists()


def execute_unattended_agent_action(
    *,
    rule: AutomationRule,
    config: dict[str, Any],
    acting_user: User,
    record,
    object_key: str,
    execution: AutomationExecution,
    rendered_instruction: str,
) -> dict[str, Any]:
    """Execute one unattended agent step inside an automation run."""
    start = time.monotonic()
    workspace = rule.workspace
    instruction = str(rendered_instruction or '').strip()[:MAX_INSTRUCTION_LENGTH]
    allowed_objects = [
        str(obj).strip()
        for obj in (config.get('allowed_objects') or [])
        if str(obj).strip()
    ]
    allow_send_email = bool(config.get('allow_send_email', False))
    email_sender_mode = str(config.get('email_sender_mode') or 'connected_mailbox').strip()
    if email_sender_mode not in ('connected_mailbox', 'transactional'):
        email_sender_mode = 'connected_mailbox'

    # 0. Unpaid workspace read-only enforcement
    from .seat_billing_service import WORKSPACE_UNPAID_MESSAGE, is_workspace_unpaid

    if is_workspace_unpaid(workspace):
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category='billing',
            reason=WORKSPACE_UNPAID_MESSAGE,
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    # 1. Runtime switch verification
    if not user_has_role_switch(acting_user, workspace, 'unattended_agent'):
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category='permission',
            reason='Bound role does not have the Unattended agent switch enabled.',
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    # 2. Scope check: require a supported CRM or custom record
    if (
        record is None
        or not object_key
        or object_key == 'inventory_stock'
    ):
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category='scope',
            reason='Unattended agent requires a supported CRM or custom table triggering record.',
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    # 3. Deterministic pre-LLM refusal guard (triggering object & instruction intent)
    trigger_forbidden_cat = classify_forbidden_object(object_key)
    if trigger_forbidden_cat:
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category=trigger_forbidden_cat,
            reason=f'Refused: the unattended agent cannot operate on restricted {trigger_forbidden_cat} object "{object_key}".',
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    for obj in allowed_objects:
        cat = classify_forbidden_object(obj)
        if cat:
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category=cat,
                reason=f'Refused: allowed_objects contains restricted {cat} object "{obj}".',
                duration_ms=int((time.monotonic() - start) * 1000),
            )

    if not instruction:
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category='scope',
            reason='Agent instruction is empty.',
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    intent_cat, intent_reason = detect_forbidden_instruction(instruction)
    if intent_cat:
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category=intent_cat,
            reason=intent_reason,
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    # 4. Fail-closed AI provider verification
    try:
        provider, _api_key, model = ensure_ai_provider_configured()
    except AIProviderNotConfiguredError as exc:
        acted_role_name = 'Owner' if is_workspace_owner(acting_user, workspace) else (
            acting_user.role.name if getattr(acting_user, 'role', None) else ''
        )
        run = UnattendedAgentRun.objects.create(
            workspace=workspace,
            automation_rule=rule,
            automation_execution=execution,
            rule_name=rule.name,
            object_key=object_key,
            record_id=record.id,
            record_label=get_record_label(record, object_key),
            acted_as_user=acting_user,
            acted_as_role_name=acted_role_name,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            status=UnattendedAgentRun.STATUS_FAILED,
            error_message=str(exc),
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        return {
            'action_type': 'run_agent',
            'status': 'failed',
            'summary': 'Unattended agent failed: AI provider not configured',
            'error': str(exc),
            'agent_run_id': run.id,
            'duration_ms': int((time.monotonic() - start) * 1000),
        }

    # 5. Build permission-scoped context (hidden fields stripped before leaving Django)
    trigger_payload = _serialize_visible_record(workspace, acting_user, object_key, record)
    linked_pairs = _collect_linked_visible_records(workspace, acting_user, object_key, record)
    linked_records_map: dict[tuple[str, int], Any] = {(object_key, record.id): record}
    linked_payloads: list[dict[str, Any]] = []
    for l_key, l_rec in linked_pairs:
        linked_records_map[(l_key, l_rec.id)] = l_rec
        linked_payloads.append(_serialize_visible_record(workspace, acting_user, l_key, l_rec))

    writable_fields = _get_writable_fields_map(workspace, acting_user, allowed_objects)
    allowed_emails = sorted(
        _extract_emails_from_obj(trigger_payload)
        | _extract_emails_from_obj(linked_payloads)
        | _extract_emails_from_obj(instruction)
    )

    user_payload = {
        'workspace_name': workspace.name,
        'instruction': instruction,
        'allowed_objects': allowed_objects,
        'allow_send_email': allow_send_email,
        'allowed_email_recipients': allowed_emails if allow_send_email else [],
        'max_mutations': MAX_MUTATIONS_PER_RUN,
        'triggering_record': trigger_payload,
        'linked_records': linked_payloads,
        'writable_fields': writable_fields,
    }

    # 6. Call external AI provider
    try:
        llm_resp = generate_structured_json(
            system_instruction=AGENT_SYSTEM_PROMPT,
            user_payload=user_payload,
            temperature=0.1,
            max_output_tokens=1500,
        )
        data = llm_resp['data']
        provider = llm_resp.get('provider', provider)
        model = llm_resp.get('model', model)
    except AIProviderError as exc:
        acted_role_name = 'Owner' if is_workspace_owner(acting_user, workspace) else (
            acting_user.role.name if getattr(acting_user, 'role', None) else ''
        )
        run = UnattendedAgentRun.objects.create(
            workspace=workspace,
            automation_rule=rule,
            automation_execution=execution,
            rule_name=rule.name,
            object_key=object_key,
            record_id=record.id,
            record_label=get_record_label(record, object_key),
            acted_as_user=acting_user,
            acted_as_role_name=acted_role_name,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            status=UnattendedAgentRun.STATUS_FAILED,
            provider=provider,
            model=model,
            error_message=str(exc),
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        return {
            'action_type': 'run_agent',
            'status': 'failed',
            'summary': 'Unattended agent model call failed',
            'error': str(exc),
            'agent_run_id': run.id,
            'duration_ms': int((time.monotonic() - start) * 1000),
        }

    # 7. Post-LLM atomic validation before ANY write or email
    if bool(data.get('refused')):
        cat = str(data.get('refusal_category') or 'policy').strip().lower()
        reason = str(data.get('refusal_reason') or 'Instruction refused by agent safety policy.').strip()[:600]
        return _persist_agent_refusal(
            rule=rule,
            execution=execution,
            acting_user=acting_user,
            object_key=object_key,
            record=record,
            instruction=instruction,
            allowed_objects=allowed_objects,
            allow_send_email=allow_send_email,
            category=cat,
            reason=reason,
            provider=provider,
            model=model,
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    raw_updates = data.get('updates') if isinstance(data.get('updates'), list) else []
    raw_creates = data.get('creates') if isinstance(data.get('creates'), list) else []
    raw_email = data.get('email') if isinstance(data.get('email'), dict) else None
    summary = str(data.get('summary') or '').strip()[:1000]

    validated_updates: list[tuple[str, int, Any, dict[str, Any]]] = []
    for item in raw_updates:
        if not isinstance(item, dict):
            continue
        t_obj = str(item.get('object_key') or '').strip()
        try:
            t_id = int(item.get('record_id'))
        except (TypeError, ValueError):
            continue
        fields = item.get('fields') if isinstance(item.get('fields'), dict) else {}
        if not fields:
            continue

        forb = classify_forbidden_object(t_obj)
        if forb:
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category=forb,
                reason=f'Refused: agent attempted to update restricted {forb} object "{t_obj}".',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        if t_obj not in allowed_objects:
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category='scope',
                reason=f'Refused: agent attempted to update "{t_obj}", which is not in allowed_objects.',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        target_rec = linked_records_map.get((t_obj, t_id))
        if target_rec is None:
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category='scope',
                reason=f'Refused: agent attempted to update unlinked or invisible record {t_obj}#{t_id}.',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        if not user_has_object_right(acting_user, workspace, t_obj, 'update'):
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category='permission',
                reason=f'Refused: bound role lacks update permission for "{t_obj}".',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        allowed_field_keys = set(writable_fields.get(t_obj, {}).keys())
        clean_fields: dict[str, Any] = {}
        for fkey, fval in fields.items():
            if _record_is_script_field(workspace, t_obj, fkey):
                return _persist_agent_refusal(
                    rule=rule,
                    execution=execution,
                    acting_user=acting_user,
                    object_key=object_key,
                    record=record,
                    instruction=instruction,
                    allowed_objects=allowed_objects,
                    allow_send_email=allow_send_email,
                    category='scripts',
                    reason=f'Refused: agent attempted to modify script field "{fkey}" on "{t_obj}".',
                    provider=provider,
                    model=model,
                    duration_ms=int((time.monotonic() - start) * 1000),
                )
            if fkey in allowed_field_keys:
                clean_fields[fkey] = fval
        if clean_fields:
            validated_updates.append((t_obj, t_id, target_rec, clean_fields))

    validated_creates: list[tuple[str, dict[str, Any]]] = []
    for item in raw_creates:
        if not isinstance(item, dict):
            continue
        t_obj = str(item.get('object_key') or '').strip()
        fields = item.get('fields') if isinstance(item.get('fields'), dict) else {}
        if not fields:
            continue
        forb = classify_forbidden_object(t_obj)
        if forb:
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category=forb,
                reason=f'Refused: agent attempted to create restricted {forb} object "{t_obj}".',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        if t_obj not in allowed_objects:
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category='scope',
                reason=f'Refused: agent attempted to create "{t_obj}", which is not in allowed_objects.',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        if not user_has_object_right(acting_user, workspace, t_obj, 'create'):
            return _persist_agent_refusal(
                rule=rule,
                execution=execution,
                acting_user=acting_user,
                object_key=object_key,
                record=record,
                instruction=instruction,
                allowed_objects=allowed_objects,
                allow_send_email=allow_send_email,
                category='permission',
                reason=f'Refused: bound role lacks create permission for "{t_obj}".',
                provider=provider,
                model=model,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        allowed_field_keys = set(writable_fields.get(t_obj, {}).keys())
        clean_fields = {}
        for fkey, fval in fields.items():
            if _record_is_script_field(workspace, t_obj, fkey):
                return _persist_agent_refusal(
                    rule=rule,
                    execution=execution,
                    acting_user=acting_user,
                    object_key=object_key,
                    record=record,
                    instruction=instruction,
                    allowed_objects=allowed_objects,
                    allow_send_email=allow_send_email,
                    category='scripts',
                    reason=f'Refused: agent attempted to set script field "{fkey}" on "{t_obj}".',
                    provider=provider,
                    model=model,
                    duration_ms=int((time.monotonic() - start) * 1000),
                )
            if fkey in allowed_field_keys:
                clean_fields[fkey] = fval
        if clean_fields:
            validated_creates.append((t_obj, clean_fields))

    # Cap total mutations at MAX_MUTATIONS_PER_RUN
    total_mutations = len(validated_updates) + len(validated_creates)
    if total_mutations > MAX_MUTATIONS_PER_RUN:
        remaining = MAX_MUTATIONS_PER_RUN
        validated_updates = validated_updates[:remaining]
        remaining -= len(validated_updates)
        validated_creates = validated_creates[: max(0, remaining)]

    # Validate email proposal (if any)
    email_to_send: dict[str, str] | None = None
    if raw_email and allow_send_email:
        to_addr = str(raw_email.get('to') or '').strip().lower()
        subj = str(raw_email.get('subject') or '').strip()
        body = str(raw_email.get('body') or '').strip()
        if to_addr and subj and body:
            try:
                validate_email(to_addr)
            except DjangoValidationError:
                to_addr = ''
            if to_addr and to_addr in set(allowed_emails):
                email_to_send = {'to': to_addr, 'subject': subj, 'body': body}

    # 8. Execute validated mutations & email
    field_changes: list[dict[str, Any]] = []
    affected_records: list[dict[str, Any]] = []
    errors: list[str] = []
    email_sent: dict[str, Any] = {}

    for t_obj, t_id, target_rec, clean_fields in validated_updates:
        prev_snapshot = {
            fk: _get_raw_field_value(target_rec, t_obj, fk)
            for fk in clean_fields
        }
        try:
            if t_obj.startswith('custom_'):
                res = update_custom_record(
                    workspace,
                    acting_user,
                    t_obj,
                    t_id,
                    {'values': clean_fields},
                )
                label = res['record'].get('primary_label') or f'#{t_id}'
            else:
                res = update_crm_record(
                    workspace,
                    acting_user,
                    t_obj,
                    t_id,
                    clean_fields,
                )
                rec_data = res.get('record') if isinstance(res.get('record'), dict) else res
                label = rec_data.get('display_label') or rec_data.get('name') or rec_data.get('title') or f'#{t_id}'

            changed_names: list[str] = []
            for fk, new_val in clean_fields.items():
                prev_val = prev_snapshot.get(fk)
                if _stringify_audit_val(prev_val) == _stringify_audit_val(new_val):
                    continue
                changed_names.append(fk)
                field_changes.append({
                    'object_key': t_obj,
                    'record_id': t_id,
                    'record_label': label,
                    'field': fk,
                    'field_label': _field_label_for(workspace, t_obj, fk),
                    'previous_value': _stringify_audit_val(prev_val),
                    'new_value': _stringify_audit_val(new_val),
                })

            if changed_names:
                affected_records.append({
                    'object_key': t_obj,
                    'record_id': t_id,
                    'record_label': label,
                    'action': 'update',
                })
                record_audit_event(
                    workspace=workspace,
                    object_type=t_obj,
                    object_id=t_id,
                    record_label=label,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='unattended_agent_update',
                    previous_value=None,
                    new_value=f"{', '.join(changed_names)} — {summary[:240] or instruction[:240]}",
                    actor_kind=AuditLog.ACTOR_KIND_AGENT,
                    actor_label=f'Unattended Agent ({rule.name})',
                    record_owner=getattr(target_rec, 'owner', None),
                    record_shared_role=getattr(target_rec, 'shared_role', None),
                )
        except CrmDomainError as exc:
            errors.append(f'Update {t_obj}#{t_id} failed: {exc.message}')

    for t_obj, clean_fields in validated_creates:
        try:
            payload_to_create = dict(clean_fields)
            # Auto-link created Activities or child records to the triggering record when relevant
            if t_obj == 'activity' and object_key in Activity.VALID_TARGET_OBJECTS:
                payload_to_create.setdefault('target_object_type', object_key)
                payload_to_create.setdefault('target_object_id', record.id)
                payload_to_create.setdefault('activity_type', 'task')
            elif object_key == 'account' and t_obj in ('contact', 'deal', 'ticket', 'job', 'appointment', 'visit'):
                payload_to_create.setdefault('account_id', record.id)
            elif object_key == 'contact' and t_obj in ('deal', 'ticket', 'job', 'appointment', 'visit'):
                payload_to_create.setdefault('contact_id', record.id)

            if t_obj.startswith('custom_'):
                res = create_custom_record(
                    workspace,
                    acting_user,
                    t_obj,
                    {'values': payload_to_create},
                )
                created_id = res['record']['id']
                label = res['record'].get('primary_label') or f'#{created_id}'
            else:
                res = create_crm_record(workspace, acting_user, t_obj, payload_to_create)
                rec_data = res.get('record') if isinstance(res.get('record'), dict) else res
                created_id = rec_data['id']
                label = rec_data.get('display_label') or rec_data.get('name') or rec_data.get('title') or f'#{created_id}'

            affected_records.append({
                'object_key': t_obj,
                'record_id': created_id,
                'record_label': label,
                'action': 'create',
            })
            for fk, new_val in clean_fields.items():
                field_changes.append({
                    'object_key': t_obj,
                    'record_id': created_id,
                    'record_label': label,
                    'field': fk,
                    'field_label': _field_label_for(workspace, t_obj, fk),
                    'previous_value': None,
                    'new_value': _stringify_audit_val(new_val),
                })
            record_audit_event(
                workspace=workspace,
                object_type=t_obj,
                object_id=created_id,
                record_label=label,
                action=AuditLog.ACTION_CREATE,
                field_name='unattended_agent_create',
                previous_value=None,
                new_value=summary[:300] or label,
                actor_kind=AuditLog.ACTOR_KIND_AGENT,
                actor_label=f'Unattended Agent ({rule.name})',
                record_owner=acting_user,
            )
        except CrmDomainError as exc:
            errors.append(f'Create {t_obj} failed: {exc.message}')

    if email_to_send is not None:
        try:
            email_sent = _send_agent_email(
                workspace=workspace,
                acting_user=acting_user,
                rule=rule,
                record=record,
                object_key=object_key,
                sender_mode=email_sender_mode,
                to_email=email_to_send['to'],
                subject=email_to_send['subject'],
                body=email_to_send['body'],
            )
        except (CrmDomainError, EmailDeliveryError) as exc:
            errors.append(f'Email failed: {exc}')

    final_status = (
        UnattendedAgentRun.STATUS_FAILED
        if (errors and not field_changes and not affected_records and not email_sent)
        else UnattendedAgentRun.STATUS_COMPLETED
    )
    acted_role_name = 'Owner' if is_workspace_owner(acting_user, workspace) else (
        acting_user.role.name if getattr(acting_user, 'role', None) else ''
    )
    trigger_label = get_record_label(record, object_key)
    duration_ms = int((time.monotonic() - start) * 1000)

    run = UnattendedAgentRun.objects.create(
        workspace=workspace,
        automation_rule=rule,
        automation_execution=execution,
        rule_name=rule.name,
        object_key=object_key,
        record_id=record.id,
        record_label=trigger_label,
        acted_as_user=acting_user,
        acted_as_role_name=acted_role_name,
        instruction=instruction,
        allowed_objects=allowed_objects,
        allow_send_email=allow_send_email,
        status=final_status,
        result_summary=summary or (
            f'Applied {len(field_changes)} field change(s).' if field_changes else 'No edits required.'
        ),
        refusal_reason='',
        refusal_category='',
        field_changes=field_changes,
        affected_records=affected_records,
        email_sent=email_sent,
        provider=provider,
        model=model,
        error_message=' | '.join(errors)[:2000],
        duration_ms=duration_ms,
    )

    return {
        'action_type': 'run_agent',
        'status': 'failed' if final_status == UnattendedAgentRun.STATUS_FAILED else 'success',
        'summary': (
            f'{run.result_summary} ({len(field_changes)} edit(s)'
            f'{", 1 email sent" if email_sent else ""})'
        ),
        'error': ' | '.join(errors)[:500],
        'agent_run_id': run.id,
        'field_changes_count': len(field_changes),
        'duration_ms': duration_ms,
    }


def serialize_agent_run(run: UnattendedAgentRun, *, workspace: Workspace, viewer: User) -> dict[str, Any]:
    """Serialize an UnattendedAgentRun, redacting any field_changes hidden from viewer."""
    rights_cache: dict[str, dict[str, str]] = {}
    visible_changes: list[dict[str, Any]] = []
    for ch in (run.field_changes or []):
        if not isinstance(ch, dict):
            continue
        ch_obj = str(ch.get('object_key') or run.object_key or '')
        ch_field = str(ch.get('field') or '')
        if ch_obj and ch_field:
            if ch_obj not in rights_cache:
                rights_cache[ch_obj] = get_user_field_rights(viewer, workspace, ch_obj)
            if rights_cache[ch_obj].get(ch_field) == FIELD_RIGHT_HIDDEN:
                continue
        visible_changes.append(ch)

    return {
        'id': run.id,
        'rule_id': run.automation_rule_id,
        'rule_name': run.rule_name,
        'execution_id': run.automation_execution_id,
        'object_key': run.object_key,
        'record_id': run.record_id,
        'record_label': run.record_label,
        'acted_as_role_name': run.acted_as_role_name,
        'instruction': run.instruction,
        'allowed_objects': run.allowed_objects or [],
        'allow_send_email': bool(run.allow_send_email),
        'status': run.status,
        'result_summary': run.result_summary,
        'refusal_reason': run.refusal_reason,
        'refusal_category': run.refusal_category,
        'field_changes': visible_changes,
        'affected_records': run.affected_records or [],
        'email_sent': run.email_sent or {},
        'provider': run.provider,
        'model': run.model,
        'error_message': run.error_message,
        'duration_ms': int(run.duration_ms or 0),
        'created_at': run.created_at.isoformat() if run.created_at else None,
    }


def list_record_agent_runs(workspace: Workspace, user: User, object_key: str, record_id: int) -> dict[str, Any]:
    """Return unattended agent runs where the record was the trigger OR an affected record."""
    if not user_has_object_right(user, workspace, object_key, 'read'):
        raise CrmDomainError('You do not have permission to view this record.', status_code=403)

    if object_key in CRM_MODELS_BY_KEY:
        record = CRM_MODELS_BY_KEY[object_key].objects.filter(workspace=workspace, id=record_id).first()
    elif object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        record = (
            CustomRecord.objects.filter(workspace=workspace, table=table, id=record_id).first()
            if table
            else None
        )
    else:
        record = None

    if record is None or not user_can_see_record(user, workspace, record):
        raise CrmDomainError('Record not found.', status_code=404)

    runs = (
        UnattendedAgentRun.objects.filter(workspace=workspace)
        .filter(
            Q(object_key=object_key, record_id=record_id)
            | Q(affected_records__contains=[{'object_key': object_key, 'record_id': record_id}])
        )
        .order_by('-created_at', '-id')[:MAX_AGENT_RUNS_LIST]
    )
    visible_runs = []
    for r in runs:
        if r.object_key == object_key and r.record_id == record_id:
            visible_runs.append(r)
            continue
        if not user_has_object_right(user, workspace, r.object_key, 'read'):
            continue
        trigger_rec = None
        if r.object_key in CRM_MODELS_BY_KEY:
            trigger_rec = CRM_MODELS_BY_KEY[r.object_key].objects.filter(
                workspace=workspace, id=r.record_id
            ).first()
        elif r.object_key.startswith('custom_'):
            t = get_custom_table_by_key(workspace, r.object_key)
            if t is not None:
                trigger_rec = CustomRecord.objects.filter(
                    workspace=workspace, table=t, id=r.record_id
                ).first()
        if trigger_rec is not None and user_can_see_record(user, workspace, trigger_rec):
            visible_runs.append(r)
    serialized = [serialize_agent_run(r, workspace=workspace, viewer=user) for r in visible_runs]
    return {
        'runs': serialized,
        'total_count': len(serialized),
    }
