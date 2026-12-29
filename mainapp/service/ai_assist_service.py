"""Jojo on-demand AI assist service (S7.1).

Strictly enforces:
- Enabled workspace table checks (missing objects are hidden & rejected).
- Object-, record-sharing-, and field-level permissions before prompt construction.
- Hidden fields are stripped before leaving Django so they never appear in prompts or results.
- Explicit user confirmation before any email send or record create/update.
- Declining leaves CRM records and the mailbox outbox completely unchanged.
- Caller-private AIAssistRun history.
- Fail-closed AI provider integration via mainapp.integrations.ai_provider.
"""

from __future__ import annotations

import difflib
import re
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..integrations.ai_provider import (
    AIProviderError,
    AIProviderNotConfiguredError,
    ensure_ai_provider_configured,
    generate_structured_json,
    get_ai_provider_metadata,
)
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxOAuthError,
    MailboxProviderError,
    MailboxReconnectRequiredError,
)
from ..models import (
    AIAssistRun,
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    Booking,
    Campaign,
    Contact,
    Contract,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    Enrollment,
    Invoice,
    Job,
    Lead,
    Membership,
    Product,
    Program,
    Property,
    Purchase,
    Shipment,
    Supplier,
    Ticket,
    Vehicle,
    Workspace,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .crm_service import (
    create_crm_record,
    get_crm_record_detail,
    get_record_label,
    list_crm_records,
    resolve_object_key,
    serialize_crm_record,
    update_crm_record,
)
from .custom_table_service import (
    create_custom_record,
    get_custom_record_detail,
    get_custom_table_by_key,
    list_custom_records,
    serialize_custom_record,
    update_custom_record,
)
from .mailbox_service import send_email_from_record, serialize_mailbox_connection
from .role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    OBJECT_FIELD_SCHEMAS,
    build_record_visibility_q,
    get_field_right,
    get_user_field_rights,
    is_workspace_owner,
    user_can_manage_workspace_catalog,
    user_has_object_right,
)
from .setup_advisor_service import (
    apply_workspace_setup_recommendations,
    build_workspace_setup_advisor_run,
)
from .subscription_service import (
    get_subscription,
    list_subscriptions,
    update_subscription,
)

MAX_PASTE_TEXT_LENGTH = 12000
MAX_QUESTION_LENGTH = 1000
MAX_INSTRUCTION_LENGTH = 2000
MAX_CHAT_HISTORY_TURNS = 10
MAX_CHAT_HISTORY_TEXT_LENGTH = 1000
MAX_QA_TABLES = 6
MAX_QA_ROWS_PER_TABLE = 25
MAX_DUPLICATE_CANDIDATES = 12
MAX_HISTORY_ITEMS = 40

PASTE_TARGET_STANDARD_OBJECTS: tuple[str, ...] = (
    'account',
    'contact',
    'lead',
    'deal',
    'ticket',
    'job',
    'appointment',
    'campaign',
    'contract',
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

RECORD_SUMMARY_OBJECTS: tuple[str, ...] = ('account', 'contact', 'deal', 'ticket')
FOLLOW_UP_OBJECTS: tuple[str, ...] = ('account', 'contact', 'lead', 'deal', 'ticket')
DUPLICATE_OBJECTS: tuple[str, ...] = ('account', 'contact')

# Keys that are safe metadata on serialized records (never user-entered sensitive fields)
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

_NON_LLM_PASTE_FIELDS = frozenset({
    'members',
    'account',
    'contact',
    'assignee',
    'source_deal',
    'ticket_status',
})

JOJO_SYSTEM_PREFIX = (
    'You are Jojo, the grounded AI assistant inside jojoCRM. '
    'You MUST strictly rely only on the visible workspace data provided in the user JSON payload. '
    'Never invent facts, hidden values, internal IDs, or email addresses that are not present in the payload. '
    'If a field is absent from the payload, assume it is unavailable or restricted—never guess it. '
    'Do not use emojis. Always respond with valid JSON matching the requested schema.'
)


def _rate_limit_check(workspace: Workspace, user) -> None:
    limit = int(getattr(settings, 'AI_ASSIST_RATE_LIMIT_PER_MINUTE', 30) or 30)
    bucket_key = f'jojo:ai_rl:{workspace.id}:{user.id}:{timezone.now().strftime("%Y%m%d%H%M")}'
    try:
        added = cache.add(bucket_key, 1, timeout=65)
        if not added:
            count = cache.incr(bucket_key)
            if count > limit:
                raise CrmDomainError(
                    f'Rate limit reached ({limit} Jojo requests per minute). Please wait a moment and try again.',
                    status_code=429,
                )
    except CrmDomainError:
        raise
    except Exception:
        # Never block on cache backend outage in dev
        return


def _get_enabled_table_keys(workspace: Workspace) -> set[str]:
    return set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True).values_list(
            'object_key', flat=True
        )
    )


def _is_standard_enabled(workspace: Workspace, object_key: str, enabled_keys: set[str] | None = None) -> bool:
    if object_key in ('account', 'contact', 'activity'):
        return True
    keys = enabled_keys if enabled_keys is not None else _get_enabled_table_keys(workspace)
    return object_key in keys


def _object_label(workspace: Workspace, object_key: str) -> str:
    if object_key == 'contact':
        return (workspace.contact_label or 'Contact').strip() or 'Contact'
    if object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        return table.name if table else object_key
    spec = OBJECTS_BY_KEY.get(object_key)
    return spec.label if spec else object_key.replace('_', ' ').title()


def _is_readable(user, workspace: Workspace, object_key: str, enabled_keys: set[str]) -> bool:
    if object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        if table is None:
            return False
        return user_has_object_right(user, workspace, object_key, 'read')
    if not _is_standard_enabled(workspace, object_key, enabled_keys):
        return False
    return user_has_object_right(user, workspace, object_key, 'read')


def _is_creatable(user, workspace: Workspace, object_key: str, enabled_keys: set[str]) -> bool:
    if object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        if table is None:
            return False
        return user_has_object_right(user, workspace, object_key, 'create')
    if not _is_standard_enabled(workspace, object_key, enabled_keys):
        return False
    return user_has_object_right(user, workspace, object_key, 'create')


def _is_updatable(user, workspace: Workspace, object_key: str, enabled_keys: set[str]) -> bool:
    if object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        if table is None:
            return False
        return user_has_object_right(user, workspace, object_key, 'update')
    if not _is_standard_enabled(workspace, object_key, enabled_keys):
        return False
    return user_has_object_right(user, workspace, object_key, 'update')


def _get_readable_custom_tables(workspace: Workspace, user) -> list[CustomTable]:
    tables = list(
        CustomTable.objects.filter(workspace=workspace)
        .prefetch_related('fields')
        .order_by('name', 'id')
    )
    return [t for t in tables if user_has_object_right(user, workspace, t.object_key, 'read')]


def _get_visible_field_schemas(workspace: Workspace, user, object_key: str) -> list[dict[str, Any]]:
    """Return non-hidden field definitions for a standard or custom object."""
    field_rights = get_user_field_rights(user, workspace, object_key)
    if object_key.startswith('custom_'):
        table = get_custom_table_by_key(workspace, object_key)
        if table is None:
            return []
        result = []
        for field in table.fields.all().order_by('position', 'id'):
            right = field_rights.get(field.key, FIELD_RIGHT_EDITABLE)
            if right == FIELD_RIGHT_HIDDEN:
                continue
            if field.field_type == 'script':
                continue
            result.append({
                'key': field.key,
                'label': field.label,
                'type': field.field_type,
                'options': list(field.options or []),
                'required': bool(field.is_required),
                'right': right,
            })
        return result

    schemas = OBJECT_FIELD_SCHEMAS.get(object_key, ())
    contact_label = _object_label(workspace, 'contact')
    result = []
    for schema in schemas:
        right = field_rights.get(schema.key, FIELD_RIGHT_EDITABLE)
        if right == FIELD_RIGHT_HIDDEN:
            continue
        label = contact_label if schema.uses_contact_label else schema.label
        result.append({
            'key': schema.key,
            'label': label,
            'type': 'text',
            'options': _field_choice_options(object_key, schema.key),
            'required': False,
            'right': right,
        })
    return result


def _field_choice_options(object_key: str, field_key: str) -> list[str]:
    if object_key == 'ticket' and field_key == 'priority':
        return list(Ticket.DEFAULT_PRIORITIES)
    if object_key == 'ticket' and field_key == 'sentiment':
        return list(Ticket.SENTIMENT_CHOICES)
    if object_key == 'customer_subscription' and field_key == 'cancellation_risk':
        return list(CustomerSubscription.CANCELLATION_RISK_CHOICES)
    if object_key == 'customer_subscription' and field_key == 'status':
        return list(CustomerSubscription.DEFAULT_STATUSES)
    if object_key == 'customer_subscription' and field_key == 'interval':
        return list(CustomerSubscription.VALID_INTERVALS)
    if object_key == 'campaign' and field_key == 'channel':
        return ['email', 'sms', 'phone']
    if object_key == 'campaign' and field_key == 'status':
        return list(Campaign.EDITABLE_STATUSES)
    if object_key == 'contract' and field_key == 'status':
        return list(Contract.DEFAULT_STATUSES)
    if object_key == 'job' and field_key == 'status':
        return list(Job.DEFAULT_STATUSES)
    if object_key == 'appointment' and field_key == 'status':
        return list(Appointment.DEFAULT_STATUSES)
    if object_key == 'supplier' and field_key == 'status':
        return list(Supplier.DEFAULT_STATUSES)
    if object_key == 'purchase' and field_key == 'status':
        return list(Purchase.DEFAULT_STATUSES)
    if object_key == 'shipment' and field_key == 'status':
        return list(Shipment.DEFAULT_STATUSES)
    if object_key == 'program' and field_key == 'status':
        return list(Program.DEFAULT_STATUSES)
    if object_key == 'enrollment' and field_key == 'status':
        return list(Enrollment.DEFAULT_STATUSES)
    if object_key == 'membership' and field_key == 'status':
        return list(Membership.DEFAULT_STATUSES)
    if object_key == 'booking' and field_key == 'status':
        return list(Booking.DEFAULT_STATUSES)
    if object_key == 'vehicle' and field_key == 'status':
        return list(Vehicle.DEFAULT_STATUSES)
    if object_key == 'property' and field_key == 'status':
        return list(Property.DEFAULT_STATUSES)
    if object_key == 'asset' and field_key == 'status':
        return list(Asset.DEFAULT_STATUSES)
    return []


def _get_paste_target_objects(workspace: Workspace, user, enabled_keys: set[str]) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    for obj_key in PASTE_TARGET_STANDARD_OBJECTS:
        can_create = _is_creatable(user, workspace, obj_key, enabled_keys)
        can_update = _is_updatable(user, workspace, obj_key, enabled_keys)
        if not can_create and not can_update:
            continue
        fields = [
            f for f in _get_visible_field_schemas(workspace, user, obj_key)
            if f['right'] == FIELD_RIGHT_EDITABLE and f['key'] not in _NON_LLM_PASTE_FIELDS
        ]
        if not fields:
            continue
        targets.append({
            'object_key': obj_key,
            'label': _object_label(workspace, obj_key),
            'is_custom': False,
            'can_create': can_create,
            'can_update': can_update,
            'editable_fields': fields,
        })

    for table in CustomTable.objects.filter(workspace=workspace).prefetch_related('fields').order_by('name', 'id'):
        can_create = user_has_object_right(user, workspace, table.object_key, 'create')
        can_update = user_has_object_right(user, workspace, table.object_key, 'update')
        if not can_create and not can_update:
            continue
        fields = [
            f for f in _get_visible_field_schemas(workspace, user, table.object_key)
            if f['right'] == FIELD_RIGHT_EDITABLE and f['type'] != 'relation'
        ]
        if not fields:
            continue
        targets.append({
            'object_key': table.object_key,
            'label': table.name,
            'is_custom': True,
            'can_create': can_create,
            'can_update': can_update,
            'editable_fields': fields,
        })
    return targets


def _strip_record_for_llm(
    record_data: dict[str, Any],
    *,
    object_key: str,
    user,
    workspace: Workspace,
) -> dict[str, Any]:
    """Double-guarantee that no hidden field (or raw hidden key) ever enters an LLM prompt."""
    field_rights = get_user_field_rights(user, workspace, object_key)
    cleaned: dict[str, Any] = {}
    if object_key.startswith('custom_'):
        cleaned['id'] = record_data.get('id')
        cleaned['record_code'] = record_data.get('record_code')
        cleaned['display_label'] = record_data.get('display_label')
        vals = record_data.get('values') or {}
        visible_vals = {}
        for k, v in vals.items():
            if field_rights.get(k) == FIELD_RIGHT_HIDDEN:
                continue
            visible_vals[k] = v
        cleaned['values'] = visible_vals
        return cleaned

    hidden_serialized_keys: set[str] = set()
    for schema in OBJECT_FIELD_SCHEMAS.get(object_key, ()):
        if field_rights.get(schema.key) == FIELD_RIGHT_HIDDEN:
            hidden_serialized_keys.add(schema.key)
            hidden_serialized_keys.update(schema.serialized_keys)

    for k, v in record_data.items():
        if k in hidden_serialized_keys:
            continue
        if k in ('linked_records', 'files', 'tags', 'members', 'activities', 'audit_logs', 'script_meta'):
            continue
        if isinstance(v, dict):
            # Compact relation references to visible label/code only
            ref_label = v.get('display_label') or v.get('name') or v.get('title') or v.get('email')
            if ref_label:
                cleaned[k] = ref_label
        else:
            cleaned[k] = v

    # Include recent visible activities if caller can read them (already filtered in detail)
    activities = record_data.get('activities')
    if isinstance(activities, list) and activities:
        cleaned['recent_activities'] = [
            {
                'type': a.get('activity_type'),
                'summary': str(a.get('summary') or '')[:400],
                'subject': str(a.get('email_subject') or '')[:160],
                'completed': bool(a.get('is_completed')),
                'created_at': a.get('created_at'),
            }
            for a in activities[:10]
            if isinstance(a, dict)
        ]

    # Include linked record summaries (already visibility/permission filtered by serializer)
    linked = record_data.get('linked_records')
    if isinstance(linked, dict):
        compact_linked = {}
        for lk, items in linked.items():
            if isinstance(items, list) and items:
                compact_linked[lk] = [
                    {
                        'code': it.get('record_code') or '',
                        'label': it.get('display_label') or it.get('title') or it.get('name') or '',
                        'status': it.get('status') or it.get('stage') or '',
                        **({'priority': it.get('priority')} if it.get('priority') else {}),
                    }
                    for it in items[:8]
                    if isinstance(it, dict)
                ]
        if compact_linked:
            cleaned['linked_records'] = compact_linked

    return cleaned


def _fetch_visible_record_detail(workspace: Workspace, user, object_key: str, record_id: int) -> tuple[str, dict[str, Any]]:
    canonical = resolve_object_key(object_key, workspace=workspace)
    if canonical.startswith('custom_'):
        detail = get_custom_record_detail(workspace, user, canonical, record_id)
        rec = detail.get('record') or {}
        return canonical, rec
    if canonical == 'customer_subscription':
        detail = get_subscription(workspace, user, record_id)
        rec = detail.get('record') or {}
        return canonical, rec
    detail = get_crm_record_detail(workspace, user, canonical, record_id)
    rec = detail.get('record') or {}
    return canonical, rec


def _extract_recipient_email(record_data: dict[str, Any], object_key: str, user, workspace: Workspace) -> str:
    """Return a visible email address on the record or linked Contact/Account, if readable."""
    if get_field_right(user, workspace, object_key, 'email') != FIELD_RIGHT_HIDDEN:
        direct = str(record_data.get('email') or '').strip()
        if direct and '@' in direct:
            return direct
    for rel_key in ('contact', 'account'):
        if get_field_right(user, workspace, object_key, rel_key) == FIELD_RIGHT_HIDDEN:
            continue
        rel = record_data.get(rel_key)
        if isinstance(rel, dict):
            rel_email = str(rel.get('email') or '').strip()
            if rel_email and '@' in rel_email:
                return rel_email
    return ''


def _serialize_run(run: AIAssistRun) -> dict[str, Any]:
    return {
        'id': run.id,
        'assist_type': run.assist_type,
        'object_key': run.object_key,
        'record_id': run.record_id,
        'record_label': run.record_label,
        'provider': run.provider,
        'model': run.model,
        'status': run.status,
        'input_summary': run.input_summary or {},
        'result': run.result or {},
        'proposed_action': run.proposed_action or {},
        'execution_result': run.execution_result or {},
        'error_message': run.error_message or '',
        'created_at': run.created_at.isoformat() if run.created_at else None,
        'decided_at': run.decided_at.isoformat() if run.decided_at else None,
    }


def _sanitize_chat_history(raw_history: Any) -> list[dict[str, str]]:
    if not isinstance(raw_history, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw_history[-MAX_CHAT_HISTORY_TURNS:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get('role') or '').strip().lower()
        if role not in ('user', 'assistant'):
            continue
        content = str(item.get('content') or '').strip()
        if not content:
            continue
        cleaned.append({'role': role, 'content': content[:MAX_CHAT_HISTORY_TEXT_LENGTH]})
    return cleaned


def _build_quick_prompts(
    workspace: Workspace,
    user,
    enabled_keys: set[str],
    readable_custom: list[CustomTable],
) -> list[dict[str, str]]:
    prompts: list[dict[str, str]] = []
    if _is_readable(user, workspace, 'deal', enabled_keys):
        prompts.append({
            'id': 'open_deals',
            'label': 'Summarize open deals',
            'prompt': 'Summarize my open deals and highlight the highest-value opportunities.',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'deals',
        })
    if _is_readable(user, workspace, 'invoice', enabled_keys):
        prompts.append({
            'id': 'overdue_invoices',
            'label': 'Overdue invoices',
            'prompt': 'Which invoices are overdue or still waiting for payment?',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'invoicing',
        })
    if _is_readable(user, workspace, 'ticket', enabled_keys):
        prompts.append({
            'id': 'urgent_tickets',
            'label': 'Open support tickets',
            'prompt': 'Summarize open support tickets and flag any urgent or frustrated customers.',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'tickets',
        })
    if _is_readable(user, workspace, 'lead', enabled_keys):
        prompts.append({
            'id': 'top_leads',
            'label': 'Top leads to follow up',
            'prompt': 'Which leads look strongest and need a follow-up next?',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'leads',
        })
    if _is_readable(user, workspace, 'account', enabled_keys):
        prompts.append({
            'id': 'recent_accounts',
            'label': 'Recent accounts',
            'prompt': 'Give me a quick overview of our recently updated accounts.',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'accounts',
        })
    if _is_readable(user, workspace, 'contact', enabled_keys):
        contact_label = _object_label(workspace, 'contact')
        prompts.append({
            'id': 'recent_contacts',
            'label': f'Recent {contact_label.lower()}s',
            'prompt': f'Summarize our most recently added {contact_label.lower()} records.',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'contacts',
        })
    if _is_readable(user, workspace, 'contract', enabled_keys):
        prompts.append({
            'id': 'contracts_renewal',
            'label': 'Contracts to review',
            'prompt': 'Which contracts are active or coming up for renewal?',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'contracts',
        })
    if _is_readable(user, workspace, 'customer_subscription', enabled_keys):
        prompts.append({
            'id': 'sub_risk',
            'label': 'Subscription risk',
            'prompt': 'Which customer subscriptions may be at risk of cancellation?',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'invoicing',
        })
    if _is_readable(user, workspace, 'campaign', enabled_keys):
        prompts.append({
            'id': 'campaign_overview',
            'label': 'Active campaigns',
            'prompt': 'Summarize our recent and active campaigns.',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': 'campaigns',
        })
    if readable_custom:
        first_ct = readable_custom[0]
        prompts.append({
            'id': f'custom_{first_ct.object_key}',
            'label': f'Summarize {first_ct.name}',
            'prompt': f'Summarize recent records in {first_ct.name}.',
            'assist_type': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'pane_hint': first_ct.object_key,
        })
    return prompts[:10]


def get_ai_assists_overview(workspace: Workspace, user) -> dict[str, Any]:
    """Return Jojo provider status, permitted assists, paste targets, mailbox status, and caller-private history."""
    enabled_keys = _get_enabled_table_keys(workspace)
    readable_custom = _get_readable_custom_tables(workspace, user)
    paste_targets = _get_paste_target_objects(workspace, user, enabled_keys)

    readable_standard = [
        k for k in (
            'account', 'contact', 'lead', 'deal', 'ticket', 'job',
            'appointment', 'campaign', 'contract', 'customer_subscription',
            'invoice', 'payment', 'product', 'policy', 'visit',
            'supplier', 'purchase', 'shipment',
            'program', 'enrollment', 'membership', 'booking',
            'vehicle', 'property', 'asset',
        )
        if _is_readable(user, workspace, k, enabled_keys)
    ]
    can_ask_workspace = bool(readable_standard or readable_custom)

    summary_objects = [k for k in RECORD_SUMMARY_OBJECTS if _is_readable(user, workspace, k, enabled_keys)]
    followup_objects = [k for k in FOLLOW_UP_OBJECTS if _is_readable(user, workspace, k, enabled_keys)]
    duplicate_objects = [k for k in DUPLICATE_OBJECTS if _is_readable(user, workspace, k, enabled_keys)]

    assists: list[dict[str, Any]] = []

    if summary_objects or readable_custom:
        assists.append({
            'key': AIAssistRun.ASSIST_RECORD_SUMMARY,
            'label': 'Summarize record',
            'description': 'Concise summary of visible details and recent activity.',
            'scope': 'record',
            'object_keys': summary_objects + [t.object_key for t in readable_custom],
            'requires_confirmation': False,
        })
    if followup_objects:
        assists.append({
            'key': AIAssistRun.ASSIST_FOLLOW_UP_DRAFT,
            'label': 'Draft follow-up',
            'description': 'Draft a follow-up email or note for confirmation before sending or saving.',
            'scope': 'record',
            'object_keys': followup_objects,
            'requires_confirmation': True,
        })
    if _is_readable(user, workspace, 'deal', enabled_keys):
        assists.append({
            'key': AIAssistRun.ASSIST_DEAL_NEXT_STEP,
            'label': 'Suggest next step',
            'description': 'Recommend the highest-leverage next step on this deal.',
            'scope': 'record',
            'object_keys': ['deal'],
            'requires_confirmation': True,
        })
        assists.append({
            'key': AIAssistRun.ASSIST_DEAL_WIN_PROBABILITY,
            'label': 'Win probability',
            'description': 'Estimate deal win probability from visible signals.',
            'scope': 'record',
            'object_keys': ['deal'],
            'requires_confirmation': True,
        })
    if _is_readable(user, workspace, 'ticket', enabled_keys):
        assists.append({
            'key': AIAssistRun.ASSIST_TICKET_REPLY_DRAFT,
            'label': 'Draft ticket reply',
            'description': 'Draft a reply email or note for confirmation before sending or saving.',
            'scope': 'record',
            'object_keys': ['ticket'],
            'requires_confirmation': True,
        })
        assists.append({
            'key': AIAssistRun.ASSIST_TICKET_PRIORITY_SENTIMENT,
            'label': 'Priority & sentiment',
            'description': 'Assess ticket urgency priority and customer sentiment.',
            'scope': 'record',
            'object_keys': ['ticket'],
            'requires_confirmation': True,
        })
    if _is_readable(user, workspace, 'lead', enabled_keys):
        assists.append({
            'key': AIAssistRun.ASSIST_LEAD_SCORE,
            'label': 'Lead score',
            'description': 'Score lead readiness (0-100) from visible data.',
            'scope': 'record',
            'object_keys': ['lead'],
            'requires_confirmation': True,
        })
    if _is_readable(user, workspace, 'customer_subscription', enabled_keys):
        assists.append({
            'key': AIAssistRun.ASSIST_SUBSCRIPTION_CANCELLATION_RISK,
            'label': 'Cancellation risk',
            'description': 'Assess renewal and churn risk on this subscription.',
            'scope': 'record',
            'object_keys': ['customer_subscription'],
            'requires_confirmation': True,
        })
    if _is_readable(user, workspace, 'campaign', enabled_keys):
        assists.append({
            'key': AIAssistRun.ASSIST_CAMPAIGN_MESSAGE_DRAFT,
            'label': 'Draft campaign message',
            'description': 'Draft subject and message body for this campaign.',
            'scope': 'record',
            'object_keys': ['campaign'],
            'requires_confirmation': True,
        })
    if _is_readable(user, workspace, 'contract', enabled_keys):
        assists.append({
            'key': AIAssistRun.ASSIST_CONTRACT_SUMMARY,
            'label': 'Summarize contract',
            'description': 'Key dates, value (if visible), and obligations summary.',
            'scope': 'record',
            'object_keys': ['contract'],
            'requires_confirmation': False,
        })
    if duplicate_objects:
        assists.append({
            'key': AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS,
            'label': 'Duplicate suggestions',
            'description': 'Find likely duplicate Accounts or Contacts visible to you.',
            'scope': 'both',
            'object_keys': duplicate_objects,
            'requires_confirmation': False,
        })
    if can_ask_workspace:
        assists.append({
            'key': AIAssistRun.ASSIST_WORKSPACE_QUESTION,
            'label': 'Ask Jojo',
            'description': 'Ask a plain-language question over readable workspace data.',
            'scope': 'workspace',
            'object_keys': readable_standard + [t.object_key for t in readable_custom],
            'requires_confirmation': False,
        })
    if paste_targets:
        assists.append({
            'key': AIAssistRun.ASSIST_PASTE_TO_RECORD,
            'label': 'Paste to record',
            'description': 'Create or update a record from pasted text after your confirmation.',
            'scope': 'both',
            'object_keys': [t['object_key'] for t in paste_targets],
            'requires_confirmation': True,
        })

    can_manage_packs = user_can_manage_workspace_catalog(user, workspace)
    assists.append({
        'key': AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
        'label': 'Workspace setup advisor',
        'description': 'Recommend starter business type, catalog tables, and Contact label from your operations.',
        'scope': 'workspace',
        'object_keys': ['workspace'],
        'requires_confirmation': can_manage_packs,
        'can_apply': can_manage_packs,
    })

    history = [
        _serialize_run(r)
        for r in AIAssistRun.objects.filter(workspace=workspace, user=user).order_by('-created_at', '-id')[:MAX_HISTORY_ITEMS]
    ]

    return {
        'assistant_name': 'Jojo',
        'provider': get_ai_provider_metadata(),
        'assists': assists,
        'quick_prompts': _build_quick_prompts(workspace, user, enabled_keys, readable_custom),
        'follow_up_objects': [
            {'object_key': k, 'label': _object_label(workspace, k)} for k in followup_objects
        ],
        'pinnable_objects': [
            {'object_key': k, 'label': _object_label(workspace, k)}
            for k in (readable_standard + [t.object_key for t in readable_custom])
        ],
        'paste_targets': paste_targets,
        'duplicate_objects': [
            {'object_key': k, 'label': _object_label(workspace, k)} for k in duplicate_objects
        ],
        'readable_custom_tables': [
            {'object_key': t.object_key, 'name': t.name} for t in readable_custom
        ],
        'mailbox': serialize_mailbox_connection(user),
        'can_create_activity': user_has_object_right(user, workspace, 'activity', 'create'),
        'can_manage_packs': can_manage_packs,
        'history': history,
    }


def _call_jojo(system_prompt: str, payload: dict[str, Any], *, temperature: float = 0.2, max_output_tokens: int = 2048) -> dict[str, Any]:
    try:
        return generate_structured_json(
            system_instruction=f'{JOJO_SYSTEM_PREFIX}\n\n{system_prompt}',
            user_payload=payload,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
    except AIProviderNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except AIProviderError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc


def _coerce_int_0_100(raw) -> int | None:
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, val))


def _coerce_choice(raw, choices: tuple[str, ...], fallback: str = '') -> str:
    cleaned = str(raw or '').strip().lower()
    for ch in choices:
        if ch.lower() == cleaned:
            return ch
    return fallback


def _run_record_summary(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    object_key = resolve_object_key(payload.get('object_key') or '', workspace=workspace)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    if object_key not in RECORD_SUMMARY_OBJECTS and not object_key.startswith('custom_'):
        raise CrmDomainError('Summarize record supports Account, Contact, Deal, Ticket, and custom tables.', status_code=400)
    if not _is_readable(user, workspace, object_key, enabled_keys):
        raise CrmDomainError('You do not have permission to summarize this object.', status_code=403)

    canonical, detail = _fetch_visible_record_detail(workspace, user, object_key, record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)
    instruction = str(payload.get('instruction') or '').strip()[:MAX_INSTRUCTION_LENGTH]

    ai_resp = _call_jojo(
        (
            'Summarize the CRM record concisely for a busy team member. '
            'Mention only fields actually present in the record object. '
            'Return JSON: {"summary": string, "highlights": string[], "risks_or_gaps": string[]}.'
        ),
        {
            'object_type': _object_label(workspace, canonical),
            'record': llm_record,
            **({'user_focus': instruction} if instruction else {}),
        },
    )
    data = ai_resp['data']
    result = {
        'summary': str(data.get('summary') or '').strip(),
        'highlights': [str(x).strip() for x in (data.get('highlights') or []) if str(x).strip()][:8],
        'risks_or_gaps': [str(x).strip() for x in (data.get('risks_or_gaps') or []) if str(x).strip()][:6],
    }
    return (
        AIAssistRun.STATUS_COMPLETED,
        {'object_key': canonical, 'record_id': record_id},
        result,
        {},
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': canonical, 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_contract_summary(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'contract', enabled_keys):
        raise CrmDomainError('Contract is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'contract', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)

    ai_resp = _call_jojo(
        (
            'Summarize this CRM Contract clearly: scope/terms, dates/renewal, value if provided, and key follow-ups. '
            'Never fabricate missing figures or hidden fields. '
            'Return JSON: {"summary": string, "key_terms": string[], "renewal_attention": string, "open_items": string[]}.'
        ),
        {'contract': llm_record},
    )
    data = ai_resp['data']
    result = {
        'summary': str(data.get('summary') or '').strip(),
        'key_terms': [str(x).strip() for x in (data.get('key_terms') or []) if str(x).strip()][:8],
        'renewal_attention': str(data.get('renewal_attention') or '').strip(),
        'open_items': [str(x).strip() for x in (data.get('open_items') or []) if str(x).strip()][:6],
    }
    return (
        AIAssistRun.STATUS_COMPLETED,
        {'object_key': canonical, 'record_id': record_id},
        result,
        {},
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': canonical, 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_follow_up_or_reply_draft(workspace, user, payload, enabled_keys, *, is_ticket_reply: bool) -> tuple[str, dict, dict, dict, dict]:
    object_key = 'ticket' if is_ticket_reply else resolve_object_key(payload.get('object_key') or '', workspace=workspace)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    allowed_objs = ('ticket',) if is_ticket_reply else FOLLOW_UP_OBJECTS
    if object_key not in allowed_objs:
        raise CrmDomainError('This draft assist is not available for that object.', status_code=400)
    if not _is_readable(user, workspace, object_key, enabled_keys):
        raise CrmDomainError('You do not have permission to access this object.', status_code=403)

    canonical, detail = _fetch_visible_record_detail(workspace, user, object_key, record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)
    instruction = str(payload.get('instruction') or '').strip()[:MAX_INSTRUCTION_LENGTH]
    recipient_email = _extract_recipient_email(detail, canonical, user, workspace)
    preferred_mode = str(payload.get('mode') or '').strip().lower()
    if preferred_mode not in ('email', 'note'):
        preferred_mode = 'email'

    prompt = (
        'Draft a clear, courteous, grounded customer support reply for this Ticket. '
        if is_ticket_reply
        else 'Draft a clear, concise, grounded follow-up email (and note summary) for this CRM record. '
    ) + (
        'Use only facts present in the record JSON. Do not invent promises, pricing, or hidden fields. '
        'Return JSON: {"subject": string, "body": string, "note_summary": string, "tone": string}.'
    )
    ai_resp = _call_jojo(
        prompt,
        {
            'object_type': _object_label(workspace, canonical),
            'record': llm_record,
            **({'user_instruction': instruction} if instruction else {}),
        },
        temperature=0.35,
    )
    data = ai_resp['data']
    subject = str(data.get('subject') or '').strip()[:255]
    body = str(data.get('body') or '').strip()
    note_summary = str(data.get('note_summary') or body[:400]).strip()
    mailbox = serialize_mailbox_connection(user)
    can_create_activity = user_has_object_right(user, workspace, 'activity', 'create')

    result = {
        'subject': subject,
        'body': body,
        'note_summary': note_summary,
        'tone': str(data.get('tone') or 'Professional').strip(),
        'recipient_email': recipient_email,
    }
    proposed_action = {
        'kind': 'send_or_note',
        'default_mode': 'email' if (preferred_mode == 'email' and mailbox.get('connected')) else ('note' if can_create_activity else 'email'),
        'object_key': canonical,
        'record_id': record_id,
        'record_label': str(detail.get('display_label') or ''),
        'to': recipient_email,
        'subject': subject,
        'body': body,
        'note_summary': note_summary,
        'can_send_email': bool(mailbox.get('connected') and can_create_activity),
        'mailbox_connected': bool(mailbox.get('connected')),
        'can_save_note': can_create_activity,
    }
    return (
        AIAssistRun.STATUS_PENDING_CONFIRMATION,
        {'object_key': canonical, 'record_id': record_id, 'mode': preferred_mode},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': canonical, 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_deal_next_step(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'deal', enabled_keys):
        raise CrmDomainError('Deal is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'deal', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)

    ai_resp = _call_jojo(
        (
            'Suggest the single most impactful next step to advance this Deal, plus 2-4 concise rationale bullets '
            'and a short action-oriented task summary. Use only visible fields. '
            'Return JSON: {"next_step": string, "task_summary": string, "rationale": string[], "suggested_due_days": integer}.'
        ),
        {'deal': llm_record},
    )
    data = ai_resp['data']
    due_days = max(1, min(60, int(data.get('suggested_due_days') or 3))) if str(data.get('suggested_due_days') or '').strip().lstrip('-').isdigit() else 3
    task_summary = str(data.get('task_summary') or data.get('next_step') or '').strip()[:400]
    can_create_task = user_has_object_right(user, workspace, 'activity', 'create')

    result = {
        'next_step': str(data.get('next_step') or '').strip(),
        'task_summary': task_summary,
        'rationale': [str(x).strip() for x in (data.get('rationale') or []) if str(x).strip()][:5],
        'suggested_due_days': due_days,
    }
    proposed_action = (
        {
            'kind': 'create_task',
            'object_key': 'deal',
            'record_id': record_id,
            'record_label': str(detail.get('display_label') or ''),
            'summary': task_summary,
            'due_days': due_days,
        }
        if can_create_task and task_summary
        else {}
    )
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if proposed_action else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': 'deal', 'record_id': record_id},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': 'deal', 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_deal_win_probability(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'deal', enabled_keys):
        raise CrmDomainError('Deal is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'deal', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)

    ai_resp = _call_jojo(
        (
            'Estimate the win probability (integer 0-100) for this Deal based strictly on visible fields and activity. '
            'Return JSON: {"win_probability": integer, "confidence": "Low"|"Medium"|"High", "positive_signals": string[], "risk_factors": string[], "explanation": string}.'
        ),
        {'deal': llm_record},
    )
    data = ai_resp['data']
    prob = _coerce_int_0_100(data.get('win_probability'))
    result = {
        'win_probability': prob,
        'confidence': _coerce_choice(data.get('confidence'), ('Low', 'Medium', 'High'), 'Medium'),
        'positive_signals': [str(x).strip() for x in (data.get('positive_signals') or []) if str(x).strip()][:5],
        'risk_factors': [str(x).strip() for x in (data.get('risk_factors') or []) if str(x).strip()][:5],
        'explanation': str(data.get('explanation') or '').strip(),
    }
    can_apply = (
        prob is not None
        and _is_updatable(user, workspace, 'deal', enabled_keys)
        and get_field_right(user, workspace, 'deal', 'win_probability') == FIELD_RIGHT_EDITABLE
    )
    proposed_action = (
        {
            'kind': 'update_record',
            'object_key': 'deal',
            'record_id': record_id,
            'record_label': str(detail.get('display_label') or ''),
            'fields': [{'key': 'win_probability', 'label': 'Win probability (%)', 'current': detail.get('win_probability'), 'proposed': prob, 'type': 'number'}],
        }
        if can_apply
        else {}
    )
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if proposed_action else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': 'deal', 'record_id': record_id},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': 'deal', 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_lead_score(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'lead', enabled_keys):
        raise CrmDomainError('Lead is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'lead', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)

    ai_resp = _call_jojo(
        (
            'Score this CRM Lead from 0 to 100 based strictly on visible contact completeness, company signals, and engagement notes. '
            'Return JSON: {"lead_score": integer, "tier": "Cold"|"Warm"|"Hot", "factors": string[], "explanation": string}.'
        ),
        {'lead': llm_record},
    )
    data = ai_resp['data']
    score = _coerce_int_0_100(data.get('lead_score'))
    result = {
        'lead_score': score,
        'tier': _coerce_choice(data.get('tier'), ('Cold', 'Warm', 'Hot'), 'Warm'),
        'factors': [str(x).strip() for x in (data.get('factors') or []) if str(x).strip()][:5],
        'explanation': str(data.get('explanation') or '').strip(),
    }
    can_apply = (
        score is not None
        and _is_updatable(user, workspace, 'lead', enabled_keys)
        and get_field_right(user, workspace, 'lead', 'lead_score') == FIELD_RIGHT_EDITABLE
    )
    proposed_action = (
        {
            'kind': 'update_record',
            'object_key': 'lead',
            'record_id': record_id,
            'record_label': str(detail.get('display_label') or ''),
            'fields': [{'key': 'lead_score', 'label': 'Lead score', 'current': detail.get('lead_score'), 'proposed': score, 'type': 'number'}],
        }
        if can_apply
        else {}
    )
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if proposed_action else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': 'lead', 'record_id': record_id},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': 'lead', 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_ticket_priority_sentiment(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'ticket', enabled_keys):
        raise CrmDomainError('Ticket is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'ticket', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)

    ai_resp = _call_jojo(
        (
            'Assess the appropriate priority ("High", "Normal", or "Low") and customer sentiment '
            '("Positive", "Neutral", "Frustrated", or "Negative") for this Ticket using only visible fields and activity. '
            'Return JSON: {"priority": "High"|"Normal"|"Low", "sentiment": "Positive"|"Neutral"|"Frustrated"|"Negative", "explanation": string, "signals": string[]}.'
        ),
        {'ticket': llm_record},
    )
    data = ai_resp['data']
    priority = _coerce_choice(data.get('priority'), Ticket.DEFAULT_PRIORITIES, 'Normal')
    sentiment = _coerce_choice(data.get('sentiment'), Ticket.SENTIMENT_CHOICES, 'Neutral')
    result = {
        'priority': priority,
        'sentiment': sentiment,
        'explanation': str(data.get('explanation') or '').strip(),
        'signals': [str(x).strip() for x in (data.get('signals') or []) if str(x).strip()][:5],
    }

    fields = []
    if _is_updatable(user, workspace, 'ticket', enabled_keys):
        if get_field_right(user, workspace, 'ticket', 'priority') == FIELD_RIGHT_EDITABLE:
            fields.append({
                'key': 'priority',
                'label': 'Priority',
                'current': detail.get('priority'),
                'proposed': priority,
                'type': 'select',
                'options': list(Ticket.DEFAULT_PRIORITIES),
            })
        if get_field_right(user, workspace, 'ticket', 'sentiment') == FIELD_RIGHT_EDITABLE:
            fields.append({
                'key': 'sentiment',
                'label': 'Sentiment',
                'current': detail.get('sentiment') or '',
                'proposed': sentiment,
                'type': 'select',
                'options': list(Ticket.SENTIMENT_CHOICES),
            })
    proposed_action = (
        {
            'kind': 'update_record',
            'object_key': 'ticket',
            'record_id': record_id,
            'record_label': str(detail.get('display_label') or ''),
            'fields': fields,
        }
        if fields
        else {}
    )
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if proposed_action else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': 'ticket', 'record_id': record_id},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': 'ticket', 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_subscription_cancellation_risk(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'customer_subscription', enabled_keys):
        raise CrmDomainError('Customer subscription is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'customer_subscription', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)

    # Optionally include visible open tickets for the same account
    open_tickets_context = []
    if (
        _is_readable(user, workspace, 'ticket', enabled_keys)
        and get_field_right(user, workspace, 'customer_subscription', 'account') != FIELD_RIGHT_HIDDEN
        and detail.get('account_id')
    ):
        vis_q = build_record_visibility_q(user, workspace)
        tickets = (
            Ticket.objects.filter(workspace=workspace, account_id=detail['account_id'])
            .filter(vis_q)
            .order_by('-updated_at')[:6]
        )
        for t in tickets:
            ser = serialize_crm_record(t, 'ticket', user=user, workspace=workspace)
            open_tickets_context.append(_strip_record_for_llm(ser, object_key='ticket', user=user, workspace=workspace))

    ai_resp = _call_jojo(
        (
            'Evaluate cancellation/churn risk ("Low", "Medium", or "High") for this Customer subscription. '
            'Consider only visible subscription fields and any provided visible account tickets. '
            'Return JSON: {"cancellation_risk": "Low"|"Medium"|"High", "explanation": string, "risk_factors": string[], "recommended_actions": string[]}.'
        ),
        {
            'subscription': llm_record,
            **({'account_tickets': open_tickets_context} if open_tickets_context else {}),
        },
    )
    data = ai_resp['data']
    risk = _coerce_choice(data.get('cancellation_risk'), CustomerSubscription.CANCELLATION_RISK_CHOICES, 'Medium')
    result = {
        'cancellation_risk': risk,
        'explanation': str(data.get('explanation') or '').strip(),
        'risk_factors': [str(x).strip() for x in (data.get('risk_factors') or []) if str(x).strip()][:5],
        'recommended_actions': [str(x).strip() for x in (data.get('recommended_actions') or []) if str(x).strip()][:5],
    }
    can_apply = (
        _is_updatable(user, workspace, 'customer_subscription', enabled_keys)
        and get_field_right(user, workspace, 'customer_subscription', 'cancellation_risk') == FIELD_RIGHT_EDITABLE
    )
    proposed_action = (
        {
            'kind': 'update_record',
            'object_key': 'customer_subscription',
            'record_id': record_id,
            'record_label': str(detail.get('display_label') or ''),
            'fields': [{
                'key': 'cancellation_risk',
                'label': 'Cancellation risk',
                'current': detail.get('cancellation_risk') or '',
                'proposed': risk,
                'type': 'select',
                'options': list(CustomerSubscription.CANCELLATION_RISK_CHOICES),
            }],
        }
        if can_apply
        else {}
    )
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if proposed_action else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': 'customer_subscription', 'record_id': record_id},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': 'customer_subscription', 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _run_campaign_message_draft(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    if not _is_readable(user, workspace, 'campaign', enabled_keys):
        raise CrmDomainError('Campaign is not enabled or readable in this workspace.', status_code=403)
    record_id = int(payload.get('record_id') or 0)
    if not record_id:
        raise CrmDomainError('A valid record_id is required.', status_code=400)
    canonical, detail = _fetch_visible_record_detail(workspace, user, 'campaign', record_id)
    llm_record = _strip_record_for_llm(detail, object_key=canonical, user=user, workspace=workspace)
    instruction = str(payload.get('instruction') or '').strip()[:MAX_INSTRUCTION_LENGTH]
    channel = str(detail.get('channel') or 'email').lower()

    ai_resp = _call_jojo(
        (
            'Draft outreach copy tailored for this CRM Campaign channel (keep SMS concise under 160 chars when channel is sms). '
            'Use only visible campaign details. '
            'Return JSON: {"subject": string, "message_body": string, "rationale": string}.'
        ),
        {
            'campaign': llm_record,
            **({'user_instruction': instruction} if instruction else {}),
        },
        temperature=0.45,
    )
    data = ai_resp['data']
    subject = str(data.get('subject') or '').strip()[:255] if channel == 'email' else ''
    message_body = str(data.get('message_body') or '').strip()
    result = {
        'subject': subject,
        'message_body': message_body,
        'channel': channel,
        'rationale': str(data.get('rationale') or '').strip(),
    }

    fields = []
    if _is_updatable(user, workspace, 'campaign', enabled_keys) and detail.get('status') != Campaign.STATUS_SENT:
        if channel == 'email' and get_field_right(user, workspace, 'campaign', 'subject') == FIELD_RIGHT_EDITABLE:
            fields.append({
                'key': 'subject',
                'label': 'Subject',
                'current': detail.get('subject') or '',
                'proposed': subject,
                'type': 'text',
            })
        if get_field_right(user, workspace, 'campaign', 'message_body') == FIELD_RIGHT_EDITABLE:
            fields.append({
                'key': 'message_body',
                'label': 'Message body',
                'current': detail.get('message_body') or '',
                'proposed': message_body,
                'type': 'textarea',
            })
    proposed_action = (
        {
            'kind': 'update_record',
            'object_key': 'campaign',
            'record_id': record_id,
            'record_label': str(detail.get('display_label') or ''),
            'fields': fields,
        }
        if fields
        else {}
    )
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if proposed_action else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': 'campaign', 'record_id': record_id},
        result,
        proposed_action,
        {'provider': ai_resp['provider'], 'model': ai_resp['model'], 'object_key': 'campaign', 'record_id': record_id, 'record_label': str(detail.get('display_label') or '')},
    )


def _normalize_phone(raw: str) -> str:
    return re.sub(r'\D+', '', str(raw or ''))


def _run_duplicate_suggestions(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    object_key = resolve_object_key(payload.get('object_key') or 'account', workspace=workspace)
    if object_key not in DUPLICATE_OBJECTS:
        raise CrmDomainError('Duplicate suggestions are supported for Account and Contact only.', status_code=400)
    if not _is_readable(user, workspace, object_key, enabled_keys):
        raise CrmDomainError(f'{_object_label(workspace, object_key)} is not readable.', status_code=403)

    target_record_id = int(payload.get('record_id') or 0) or None
    model_cls = Account if object_key == 'account' else Contact
    vis_q = build_record_visibility_q(user, workspace)
    records = list(model_cls.objects.filter(workspace=workspace).filter(vis_q).order_by('-updated_at')[:200])

    # Serialize strictly through permission-aware serializer so hidden fields are stripped before comparison
    serialized_map: dict[int, dict[str, Any]] = {}
    for rec in records:
        ser = serialize_crm_record(rec, object_key, user=user, workspace=workspace)
        serialized_map[rec.id] = _strip_record_for_llm(ser, object_key=object_key, user=user, workspace=workspace)

    # Deterministic pre-filter using ONLY visible fields
    can_see_email = get_field_right(user, workspace, object_key, 'email') != FIELD_RIGHT_HIDDEN
    can_see_phone = get_field_right(user, workspace, object_key, 'phone') != FIELD_RIGHT_HIDDEN
    can_see_name = get_field_right(user, workspace, object_key, 'name') != FIELD_RIGHT_HIDDEN

    def _pair_score(a: dict[str, Any], b: dict[str, Any]) -> tuple[float, list[str]]:
        score = 0.0
        reasons: list[str] = []
        if can_see_email:
            ea = str(a.get('email') or '').strip().lower()
            eb = str(b.get('email') or '').strip().lower()
            if ea and eb:
                if ea == eb:
                    score += 1.0
                    reasons.append('Exact email match')
                elif ea.split('@')[-1] == eb.split('@')[-1] and object_key == 'account':
                    score += 0.25
                    reasons.append('Same email domain')
        if can_see_phone:
            pa = _normalize_phone(a.get('phone') or '')
            pb = _normalize_phone(b.get('phone') or '')
            if len(pa) >= 7 and len(pb) >= 7:
                if pa == pb or pa[-9:] == pb[-9:]:
                    score += 0.95
                    reasons.append('Matching phone number')
        if can_see_name:
            na = str(a.get('name') or '').strip().lower()
            nb = str(b.get('name') or '').strip().lower()
            if na and nb:
                ratio = difflib.SequenceMatcher(None, na, nb).ratio()
                if ratio >= 0.72:
                    score += ratio * 0.75
                    reasons.append('Similar name')
                else:
                    ta = {w for w in re.split(r'\W+', na) if len(w) >= 3}
                    tb = {w for w in re.split(r'\W+', nb) if len(w) >= 3}
                    if ta and tb and len(ta & tb) >= 1:
                        overlap = len(ta & tb) / max(len(ta), len(tb))
                        if overlap >= 0.5:
                            score += 0.55 * overlap
                            reasons.append('Shared name terms')
        return score, reasons

    candidate_pairs: list[tuple[float, int, int, list[str]]] = []
    ids = list(serialized_map.keys())
    if target_record_id is not None:
        if target_record_id not in serialized_map:
            raise CrmDomainError('Record not found or not accessible.', status_code=404)
        a = serialized_map[target_record_id]
        for other_id in ids:
            if other_id == target_record_id:
                continue
            sc, reasons = _pair_score(a, serialized_map[other_id])
            if sc >= 0.35:
                candidate_pairs.append((sc, target_record_id, other_id, reasons))
    else:
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                sc, reasons = _pair_score(serialized_map[ids[i]], serialized_map[ids[j]])
                if sc >= 0.35:
                    candidate_pairs.append((sc, ids[i], ids[j], reasons))

    candidate_pairs.sort(key=lambda item: item[0], reverse=True)
    top_pairs = candidate_pairs[:MAX_DUPLICATE_CANDIDATES]

    provider_meta = get_ai_provider_metadata()
    if not top_pairs:
        return (
            AIAssistRun.STATUS_COMPLETED,
            {'object_key': object_key, 'record_id': target_record_id},
            {
                'object_key': object_key,
                'object_label': _object_label(workspace, object_key),
                'suggestions': [],
                'summary': 'No likely duplicates found among the records visible to you.',
            },
            {},
            {
                'provider': provider_meta.get('provider', 'gemini'),
                'model': provider_meta.get('model', ''),
                'object_key': object_key,
                'record_id': target_record_id,
                'record_label': str(serialized_map[target_record_id].get('display_label') or '') if target_record_id else '',
            },
        )

    llm_candidates = [
        {
            'pair_id': idx,
            'match_signals': reasons,
            'record_a': serialized_map[id_a],
            'record_b': serialized_map[id_b],
        }
        for idx, (_, id_a, id_b, reasons) in enumerate(top_pairs)
    ]

    ai_resp = _call_jojo(
        (
            'Review these candidate duplicate CRM record pairs (same workspace, same object type). '
            'Rank each pair that appears to be a plausible duplicate and explain why concisely using only visible fields. '
            'Do NOT merge anything—suggestions only. '
            'Return JSON: {"summary": string, "ranked": [{"pair_id": integer, "likelihood": "High"|"Medium"|"Low", "reason": string}]}.'
        ),
        {
            'object_type': _object_label(workspace, object_key),
            'candidates': llm_candidates,
        },
    )
    from ..models import DuplicateSuggestion
    from .duplicate_service import upsert_duplicate_suggestion

    data = ai_resp['data']
    ranked_raw = data.get('ranked') if isinstance(data.get('ranked'), list) else []
    suggestions = []
    seen_pair_ids: set[int] = set()
    for item in ranked_raw:
        if not isinstance(item, dict):
            continue
        pid = item.get('pair_id')
        if not isinstance(pid, int) or pid < 0 or pid >= len(top_pairs) or pid in seen_pair_ids:
            continue
        seen_pair_ids.add(pid)
        score, id_a, id_b, signals = top_pairs[pid]
        likelihood = _coerce_choice(item.get('likelihood'), ('High', 'Medium', 'Low'), 'Medium')
        reason_text = str(item.get('reason') or ', '.join(signals)).strip()
        persisted = upsert_duplicate_suggestion(
            workspace,
            object_key,
            id_a,
            id_b,
            score=float(score),
            reasons=signals,
            likelihood=likelihood,
            summary=reason_text,
            source=DuplicateSuggestion.SOURCE_AI_ASSIST,
            created_by=user,
        )
        # Skip pairs that a user already dismissed or merged
        if persisted is not None and persisted.status in (
            DuplicateSuggestion.STATUS_DISMISSED,
            DuplicateSuggestion.STATUS_MERGED,
        ):
            continue
        suggestions.append({
            'suggestion_id': persisted.id if persisted else None,
            'status': persisted.status if persisted else DuplicateSuggestion.STATUS_PENDING,
            'likelihood': likelihood,
            'reason': reason_text,
            'signals': signals,
            'record_a': serialized_map[id_a],
            'record_b': serialized_map[id_b],
        })

    return (
        AIAssistRun.STATUS_COMPLETED,
        {'object_key': object_key, 'record_id': target_record_id},
        {
            'object_key': object_key,
            'object_label': _object_label(workspace, object_key),
            'summary': str(data.get('summary') or f'Found {len(suggestions)} potential duplicate pair(s).').strip(),
            'suggestions': suggestions,
        },
        {},
        {
            'provider': ai_resp['provider'],
            'model': ai_resp['model'],
            'object_key': object_key,
            'record_id': target_record_id,
            'record_label': str(serialized_map[target_record_id].get('display_label') or '') if target_record_id else '',
        },
    )


def _run_workspace_question(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    question = str(payload.get('question') or '').strip()
    if not question:
        raise CrmDomainError('Enter a question for Jojo.', status_code=400)
    if len(question) > MAX_QUESTION_LENGTH:
        raise CrmDomainError(f'Question must be {MAX_QUESTION_LENGTH} characters or fewer.', status_code=400)

    conversation_history = _sanitize_chat_history(payload.get('conversation_history'))

    # Collect readable schemas (standard + custom tables)
    candidate_objects: list[str] = [
        k for k in (
            'account', 'contact', 'lead', 'deal', 'ticket', 'job',
            'appointment', 'campaign', 'contract', 'customer_subscription',
            'invoice', 'payment', 'product', 'policy', 'visit',
            'supplier', 'purchase', 'shipment',
            'program', 'enrollment', 'membership', 'booking',
            'vehicle', 'property', 'asset',
        )
        if _is_readable(user, workspace, k, enabled_keys)
    ]
    custom_tables = _get_readable_custom_tables(workspace, user)
    candidate_objects.extend([t.object_key for t in custom_tables])

    if not candidate_objects:
        raise CrmDomainError('You do not have read access to any tables in this workspace.', status_code=403)

    schema_catalog = [
        {
            'object_key': k,
            'label': _object_label(workspace, k),
            'visible_fields': [f['label'] for f in _get_visible_field_schemas(workspace, user, k)],
        }
        for k in candidate_objects
    ]

    # Step 1: Select relevant readable objects and optional search terms
    step1_payload: dict[str, Any] = {
        'question': question,
        'tables': schema_catalog,
    }
    if conversation_history:
        step1_payload['conversation_history'] = conversation_history

    step1 = _call_jojo(
        (
            'Step 1 of Workspace Q&A: Given the user question, optional prior conversation_history, '
            'and the list of readable tables (with visible field labels), select up to 6 most relevant '
            'object_key values and optional short search keywords to query. Use conversation_history only '
            'to resolve follow-up references like "they", "those deals", or "that account". '
            'Return JSON: {"selected_objects": string[], "search_terms": string[]}.'
        ),
        step1_payload,
        temperature=0.0,
        max_output_tokens=512,
    )
    step1_data = step1['data']
    raw_selected = step1_data.get('selected_objects') if isinstance(step1_data.get('selected_objects'), list) else []
    selected_objects = [k for k in raw_selected if k in candidate_objects][:MAX_QA_TABLES]
    if not selected_objects:
        selected_objects = candidate_objects[:MAX_QA_TABLES]
    raw_terms = step1_data.get('search_terms') if isinstance(step1_data.get('search_terms'), list) else []
    search_terms = [str(t).strip()[:60] for t in raw_terms if str(t).strip()][:5]
    primary_search = search_terms[0] if search_terms else ''

    # Step 2: Query permission-filtered visible rows (capped) + workspace aggregates
    context_tables: dict[str, Any] = {}
    citation_index: dict[str, dict[str, Any]] = {}

    for obj_key in selected_objects:
        rows_for_llm: list[dict[str, Any]] = []
        total_visible = 0
        if obj_key.startswith('custom_'):
            res = list_custom_records(
                workspace,
                user,
                obj_key,
                query_params={'q': primary_search} if primary_search else {},
                page=1,
                page_size=MAX_QA_ROWS_PER_TABLE,
            )
            items = res.get('records') or []
            if not items and primary_search:
                res = list_custom_records(
                    workspace,
                    user,
                    obj_key,
                    query_params={},
                    page=1,
                    page_size=MAX_QA_ROWS_PER_TABLE,
                )
                items = res.get('records') or []
            total_visible = int(res.get('total_count') or (res.get('pagination') or {}).get('total_count') or len(items))
            for item in items[:MAX_QA_ROWS_PER_TABLE]:
                stripped = _strip_record_for_llm(item, object_key=obj_key, user=user, workspace=workspace)
                rows_for_llm.append(stripped)
                ckey = f'{obj_key}:{item.get("id")}'
                citation_index[ckey] = {
                    'object_key': obj_key,
                    'object_label': _object_label(workspace, obj_key),
                    'record_id': item.get('id'),
                    'record_code': item.get('record_code') or '',
                    'label': str(item.get('display_label') or item.get('record_code') or ckey),
                }
        elif obj_key == 'customer_subscription':
            res = list_subscriptions(
                workspace, user, {'page': 1, 'page_size': MAX_QA_ROWS_PER_TABLE, **({'q': primary_search} if primary_search else {})}
            )
            items = res.get('results') or res.get('records') or []
            if not items and primary_search:
                res = list_subscriptions(workspace, user, {'page': 1, 'page_size': MAX_QA_ROWS_PER_TABLE})
                items = res.get('results') or res.get('records') or []
            total_visible = int((res.get('summary') or {}).get('total_count') or len(items))
            for item in items[:MAX_QA_ROWS_PER_TABLE]:
                stripped = _strip_record_for_llm(item, object_key=obj_key, user=user, workspace=workspace)
                rows_for_llm.append(stripped)
                ckey = f'{obj_key}:{item.get("id")}'
                citation_index[ckey] = {
                    'object_key': obj_key,
                    'object_label': _object_label(workspace, obj_key),
                    'record_id': item.get('id'),
                    'record_code': item.get('record_code') or '',
                    'label': str(item.get('display_label') or item.get('record_code') or ckey),
                }
        else:
            res = list_crm_records(
                workspace,
                user,
                obj_key,
                query_params={'q': primary_search} if primary_search else {},
                page=1,
                page_size=MAX_QA_ROWS_PER_TABLE,
            )
            items = res.get('results') or res.get('records') or []
            if not items and primary_search:
                res = list_crm_records(
                    workspace,
                    user,
                    obj_key,
                    query_params={},
                    page=1,
                    page_size=MAX_QA_ROWS_PER_TABLE,
                )
                items = res.get('results') or res.get('records') or []
            total_visible = int((res.get('pagination') or {}).get('total_count') or res.get('total_count') or len(items))
            for item in items[:MAX_QA_ROWS_PER_TABLE]:
                stripped = _strip_record_for_llm(item, object_key=obj_key, user=user, workspace=workspace)
                rows_for_llm.append(stripped)
                ckey = f'{obj_key}:{item.get("id")}'
                citation_index[ckey] = {
                    'object_key': obj_key,
                    'object_label': _object_label(workspace, obj_key),
                    'record_id': item.get('id'),
                    'record_code': item.get('record_code') or '',
                    'label': str(item.get('display_label') or item.get('record_code') or ckey),
                }

        context_tables[obj_key] = {
            'label': _object_label(workspace, obj_key),
            'total_visible_records': total_visible,
            'sample_count': len(rows_for_llm),
            'rows': rows_for_llm,
        }

    step2_payload: dict[str, Any] = {
        'question': question,
        'workspace_data': context_tables,
    }
    if conversation_history:
        step2_payload['conversation_history'] = conversation_history

    step2 = _call_jojo(
        (
            'Answer the user question strictly using the provided visible workspace records and counts. '
            'Use conversation_history only to resolve follow-up references; never invent or repeat hidden fields '
            'or records not present in workspace_data. '
            'Mention clearly if you are summarizing a sample subset (when total_visible_records > sample_count). '
            'For citations, include only valid "object_key:id" strings that exist in the provided rows. '
            'Return JSON: {"answer": string, "key_findings": string[], "citation_keys": string[]}.'
        ),
        step2_payload,
    )
    s2 = step2['data']
    raw_cites = s2.get('citation_keys') if isinstance(s2.get('citation_keys'), list) else []
    citations = []
    seen_c: set[str] = set()
    for ck in raw_cites:
        cks = str(ck or '').strip()
        if cks in citation_index and cks not in seen_c:
            seen_c.add(cks)
            citations.append(citation_index[cks])

    result = {
        'question': question,
        'answer': str(s2.get('answer') or '').strip(),
        'key_findings': [str(x).strip() for x in (s2.get('key_findings') or []) if str(x).strip()][:6],
        'citations': citations[:12],
        'tables_queried': [
            {'object_key': k, 'label': context_tables[k]['label'], 'total_visible': context_tables[k]['total_visible_records']}
            for k in selected_objects
        ],
    }
    return (
        AIAssistRun.STATUS_COMPLETED,
        {
            'question': question,
            'tables_queried': selected_objects,
            'history_turns': len(conversation_history),
        },
        result,
        {},
        {'provider': step2['provider'], 'model': step2['model'], 'object_key': '', 'record_id': None, 'record_label': question[:120]},
    )


def _run_paste_to_record(workspace, user, payload, enabled_keys) -> tuple[str, dict, dict, dict, dict]:
    pasted_text = str(payload.get('pasted_text') or '').strip()
    if not pasted_text:
        raise CrmDomainError('Paste some text to extract fields from.', status_code=400)
    if len(pasted_text) > MAX_PASTE_TEXT_LENGTH:
        raise CrmDomainError(f'Pasted text must be {MAX_PASTE_TEXT_LENGTH} characters or fewer.', status_code=400)

    mode = str(payload.get('mode') or 'create').strip().lower()
    if mode not in ('create', 'update'):
        raise CrmDomainError('Mode must be "create" or "update".', status_code=400)

    targets = _get_paste_target_objects(workspace, user, enabled_keys)
    targets_by_key = {t['object_key']: t for t in targets}
    if not targets:
        raise CrmDomainError('You do not have permission to create or update any objects from pasted text.', status_code=403)

    requested_object = str(payload.get('object_key') or '').strip()
    record_id = int(payload.get('record_id') or 0) or None

    if mode == 'update' and (not requested_object or requested_object == 'auto'):
        raise CrmDomainError('Select a target object when updating an existing record.', status_code=400)
    if mode == 'update' and not record_id:
        raise CrmDomainError('Select the existing record to update.', status_code=400)

    target_object = ''
    existing_detail: dict[str, Any] = {}

    if requested_object and requested_object != 'auto':
        canonical = resolve_object_key(requested_object, workspace=workspace)
        if canonical not in targets_by_key:
            raise CrmDomainError('That object is not enabled or editable for your role.', status_code=403)
        target_info = targets_by_key[canonical]
        if mode == 'create' and not target_info['can_create']:
            raise CrmDomainError(f'You do not have permission to create {target_info["label"]} records.', status_code=403)
        if mode == 'update' and not target_info['can_update']:
            raise CrmDomainError(f'You do not have permission to update {target_info["label"]} records.', status_code=403)
        target_object = canonical
        if mode == 'update' and record_id:
            _, existing_detail = _fetch_visible_record_detail(workspace, user, canonical, record_id)
    else:
        # Auto-detect across creatable objects
        creatable = [t for t in targets if t['can_create']]
        if not creatable:
            raise CrmDomainError('You do not have permission to create any objects.', status_code=403)
        detect = _call_jojo(
            (
                'Choose the single best CRM object_key for creating a record from the pasted text. '
                'Return JSON: {"object_key": string, "reason": string}.'
            ),
            {
                'pasted_text': pasted_text[:4000],
                'available_objects': [
                    {'object_key': t['object_key'], 'label': t['label'], 'fields': [f['label'] for f in t['editable_fields']]}
                    for t in creatable
                ],
            },
            temperature=0.0,
            max_output_tokens=256,
        )
        chosen = str(detect['data'].get('object_key') or '').strip()
        creatable_keys = {t['object_key'] for t in creatable}
        target_object = chosen if chosen in creatable_keys else creatable[0]['object_key']

    target_info = targets_by_key[target_object]
    editable_fields = target_info['editable_fields']
    editable_by_key = {f['key']: f for f in editable_fields}

    prompt_payload: dict[str, Any] = {
        'mode': mode,
        'target_object': {'object_key': target_object, 'label': target_info['label']},
        'editable_fields': editable_fields,
        'pasted_text': pasted_text,
    }
    if mode == 'update' and existing_detail:
        prompt_payload['existing_record'] = _strip_record_for_llm(
            existing_detail, object_key=target_object, user=user, workspace=workspace
        )

    ai_resp = _call_jojo(
        (
            'Extract structured CRM field values from pasted_text for the target_object. '
            'Populate ONLY keys listed in editable_fields. Omit any field not clearly present in the text. '
            'For date fields use YYYY-MM-DD; for datetime fields use ISO-8601; for checkbox use boolean; for numbers use plain numeric values. '
            'Return JSON: {"extracted_fields": object, "summary": string, "notes": string}.'
        ),
        prompt_payload,
        temperature=0.1,
    )
    data = ai_resp['data']
    raw_extracted = data.get('extracted_fields') if isinstance(data.get('extracted_fields'), dict) else {}

    existing_vals = (existing_detail.get('values') if target_info['is_custom'] else existing_detail) or {}
    field_proposals = []
    for k, v in raw_extracted.items():
        if k not in editable_by_key:
            continue
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        fmeta = editable_by_key[k]
        current_val = existing_vals.get(k) if mode == 'update' else None
        if isinstance(current_val, dict):
            current_val = current_val.get('display_label') or current_val.get('name') or ''
        field_proposals.append({
            'key': k,
            'label': fmeta['label'],
            'type': fmeta['type'],
            'options': fmeta.get('options') or [],
            'current': current_val,
            'proposed': v,
        })

    result = {
        'object_key': target_object,
        'object_label': target_info['label'],
        'mode': mode,
        'summary': str(data.get('summary') or f'Extracted {len(field_proposals)} field(s) for {target_info["label"]}.').strip(),
        'extracted_count': len(field_proposals),
    }
    proposed_action = {
        'kind': 'create_record' if mode == 'create' else 'update_record',
        'object_key': target_object,
        'object_label': target_info['label'],
        'is_custom': bool(target_info['is_custom']),
        'record_id': record_id if mode == 'update' else None,
        'record_label': str(existing_detail.get('display_label') or '') if mode == 'update' else '',
        'fields': field_proposals,
    }
    status = AIAssistRun.STATUS_PENDING_CONFIRMATION if field_proposals else AIAssistRun.STATUS_COMPLETED
    return (
        status,
        {'object_key': target_object, 'mode': mode, 'record_id': record_id, 'text_length': len(pasted_text)},
        result,
        proposed_action,
        {
            'provider': ai_resp['provider'],
            'model': ai_resp['model'],
            'object_key': target_object,
            'record_id': record_id,
            'record_label': str(existing_detail.get('display_label') or target_info['label']),
        },
    )


def run_ai_assist(workspace: Workspace, user, payload: dict[str, Any], *, conversation=None) -> dict[str, Any]:
    """Execute one of the Jojo on-demand assists and persist a caller-private AIAssistRun."""
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    _rate_limit_check(workspace, user)
    try:
        ensure_ai_provider_configured()
    except AIProviderNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc

    assist_type = str(payload.get('assist_type') or '').strip()
    enabled_keys = _get_enabled_table_keys(workspace)

    handlers = {
        AIAssistRun.ASSIST_RECORD_SUMMARY: lambda: _run_record_summary(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_CONTRACT_SUMMARY: lambda: _run_contract_summary(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_FOLLOW_UP_DRAFT: lambda: _run_follow_up_or_reply_draft(workspace, user, payload, enabled_keys, is_ticket_reply=False),
        AIAssistRun.ASSIST_TICKET_REPLY_DRAFT: lambda: _run_follow_up_or_reply_draft(workspace, user, payload, enabled_keys, is_ticket_reply=True),
        AIAssistRun.ASSIST_DEAL_NEXT_STEP: lambda: _run_deal_next_step(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_DEAL_WIN_PROBABILITY: lambda: _run_deal_win_probability(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_LEAD_SCORE: lambda: _run_lead_score(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_TICKET_PRIORITY_SENTIMENT: lambda: _run_ticket_priority_sentiment(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_SUBSCRIPTION_CANCELLATION_RISK: lambda: _run_subscription_cancellation_risk(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_CAMPAIGN_MESSAGE_DRAFT: lambda: _run_campaign_message_draft(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS: lambda: _run_duplicate_suggestions(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_WORKSPACE_QUESTION: lambda: _run_workspace_question(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_PASTE_TO_RECORD: lambda: _run_paste_to_record(workspace, user, payload, enabled_keys),
        AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR: lambda: build_workspace_setup_advisor_run(workspace, user, payload),
    }

    handler = handlers.get(assist_type)
    if handler is None:
        raise CrmDomainError(f'Unknown assist type "{assist_type}".', status_code=400)

    status, input_summary, result, proposed_action, meta = handler()
    run = AIAssistRun.objects.create(
        workspace=workspace,
        user=user,
        conversation=conversation,
        assist_type=assist_type,
        object_key=meta.get('object_key') or '',
        record_id=meta.get('record_id'),
        record_label=str(meta.get('record_label') or '')[:255],
        provider=meta.get('provider') or '',
        model=meta.get('model') or '',
        status=status,
        input_summary=input_summary,
        result=result,
        proposed_action=proposed_action,
    )
    return {'run': _serialize_run(run)}


def _get_caller_pending_run(workspace: Workspace, user, run_id: int) -> AIAssistRun:
    run = AIAssistRun.objects.select_for_update().filter(workspace=workspace, user=user, id=run_id).first()
    if run is None:
        raise CrmDomainError('AI assist run not found.', status_code=404)
    if run.status != AIAssistRun.STATUS_PENDING_CONFIRMATION:
        raise CrmDomainError('This AI assist proposal has already been decided.', status_code=409)
    return run


def confirm_ai_assist_run(workspace: Workspace, user, run_id: int, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute a pending Jojo assist proposal only after explicit user confirmation."""
    from django.db import transaction
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    with transaction.atomic():
        # Check pack-management permission up front for setup advisor runs (even if status differs)
        candidate = AIAssistRun.objects.filter(workspace=workspace, user=user, id=run_id).first()
        if candidate is not None and (
            candidate.assist_type == AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR
            or (candidate.proposed_action or {}).get('kind') == 'apply_workspace_setup'
        ):
            if not user_can_manage_workspace_catalog(user, workspace):
                raise CrmDomainError(
                    'Only the workspace Owner or a role permitted to manage packs and tables can apply setup recommendations.',
                    status_code=403,
                )
        run = _get_caller_pending_run(workspace, user, run_id)
        # Re-read proposed action while row lock is held to prevent duplicate confirm races.
        proposed = dict(run.proposed_action or {})
    kind = str(proposed.get('kind') or '').strip()
    ov = overrides or {}
    execution_result: dict[str, Any] = {}

    if kind == 'apply_workspace_setup':
        execution_result = apply_workspace_setup_recommendations(workspace, user, proposed, ov)
    elif kind == 'send_or_note':
        action_mode = str(ov.get('action_mode') or proposed.get('default_mode') or 'note').strip().lower()
        obj_key = proposed['object_key']
        rec_id = int(proposed['record_id'])

        if action_mode == 'email':
            to_val = str(ov.get('to') if 'to' in ov else proposed.get('to') or '').strip()
            subject_val = str(ov.get('subject') if 'subject' in ov else proposed.get('subject') or '').strip()
            body_val = str(ov.get('body') if 'body' in ov else proposed.get('body') or '').strip()
            if not to_val:
                raise CrmDomainError('Recipient email address is required to send.', status_code=400)
            try:
                sent = send_email_from_record(
                    workspace,
                    user,
                    obj_key,
                    rec_id,
                    {'to': [to_val], 'subject': subject_val, 'body': body_val},
                )
            except (
                MailboxNotConfiguredError,
                MailboxOAuthError,
                MailboxReconnectRequiredError,
                MailboxProviderError,
            ) as exc:
                status_code = 503 if isinstance(exc, MailboxNotConfiguredError) else (409 if isinstance(exc, MailboxReconnectRequiredError) else 502)
                raise CrmDomainError(str(exc), status_code=status_code) from exc
            execution_result = {
                'action': 'email_sent',
                'object_key': obj_key,
                'record_id': rec_id,
                'to': to_val,
                'subject': subject_val,
                'activity_id': (sent.get('activity') or {}).get('id'),
                'message': f'Email sent to {to_val}.',
            }
        elif action_mode == 'note':
            note_text = str(ov.get('note_summary') if 'note_summary' in ov else proposed.get('note_summary') or proposed.get('body') or '').strip()
            if not note_text:
                raise CrmDomainError('Note text is required.', status_code=400)
            created = create_crm_record(
                workspace,
                user,
                'activity',
                {
                    'activity_type': Activity.TYPE_NOTE,
                    'target_object_type': obj_key,
                    'target_object_id': rec_id,
                    'summary': note_text,
                },
            )
            execution_result = {
                'action': 'note_saved',
                'object_key': obj_key,
                'record_id': rec_id,
                'activity_id': (created.get('record') or {}).get('id'),
                'message': 'Saved as note on record timeline.',
            }
        else:
            raise CrmDomainError('action_mode must be "email" or "note".', status_code=400)

    elif kind == 'create_task':
        obj_key = proposed['object_key']
        rec_id = int(proposed['record_id'])
        summary = str(ov.get('summary') if 'summary' in ov else proposed.get('summary') or '').strip()
        if not summary:
            raise CrmDomainError('Task summary is required.', status_code=400)
        due_at_raw = ov.get('due_at')
        act_payload: dict[str, Any] = {
            'activity_type': Activity.TYPE_TASK,
            'target_object_type': obj_key,
            'target_object_id': rec_id,
            'summary': summary,
        }
        if due_at_raw:
            act_payload['due_at'] = due_at_raw
        created = create_crm_record(workspace, user, 'activity', act_payload)
        execution_result = {
            'action': 'task_created',
            'object_key': obj_key,
            'record_id': rec_id,
            'activity_id': (created.get('record') or {}).get('id'),
            'message': 'Task added to record timeline.',
        }

    elif kind in ('create_record', 'update_record'):
        obj_key = proposed['object_key']
        is_custom = bool(proposed.get('is_custom') or obj_key.startswith('custom_'))
        allowed_keys = {f['key'] for f in (proposed.get('fields') or []) if isinstance(f, dict) and f.get('key')}
        raw_values = ov.get('fields') if isinstance(ov.get('fields'), dict) else None
        if raw_values is not None:
            filtered_values = {k: v for k, v in raw_values.items() if k in allowed_keys}
        else:
            filtered_values = {
                f['key']: f['proposed']
                for f in (proposed.get('fields') or [])
                if isinstance(f, dict) and f.get('key') in allowed_keys
            }
        if not filtered_values:
            raise CrmDomainError('No editable fields selected to apply.', status_code=400)

        # Re-verify field editability strictly
        for fk in list(filtered_values.keys()):
            if get_field_right(user, workspace, obj_key, fk) != FIELD_RIGHT_EDITABLE:
                raise CrmDomainError(f'You do not have permission to edit "{fk}".', status_code=403)

        if kind == 'create_record':
            if is_custom:
                created = create_custom_record(workspace, user, obj_key, {'values': filtered_values})
            else:
                created = create_crm_record(workspace, user, obj_key, filtered_values)
            rec = created.get('record') or {}
            execution_result = {
                'action': 'record_created',
                'object_key': obj_key,
                'record_id': rec.get('id'),
                'record_code': rec.get('record_code') or '',
                'record_label': rec.get('display_label') or '',
                'message': f'Created {rec.get("display_label") or _object_label(workspace, obj_key)}.',
            }
        else:
            rec_id = int(proposed['record_id'])
            if is_custom:
                updated = update_custom_record(workspace, user, obj_key, rec_id, {'values': filtered_values})
            elif obj_key == 'customer_subscription':
                updated = update_subscription(workspace, user, rec_id, filtered_values)
            else:
                updated = update_crm_record(workspace, user, obj_key, rec_id, filtered_values)
            rec = updated.get('record') or {}
            execution_result = {
                'action': 'record_updated',
                'object_key': obj_key,
                'record_id': rec.get('id') or rec_id,
                'record_code': rec.get('record_code') or '',
                'record_label': rec.get('display_label') or '',
                'updated_fields': list(filtered_values.keys()),
                'message': f'Updated {len(filtered_values)} field(s).',
            }
    else:
        raise CrmDomainError('This proposal cannot be executed.', status_code=400)

    run.status = AIAssistRun.STATUS_CONFIRMED
    run.execution_result = execution_result
    run.decided_at = timezone.now()
    run.save(update_fields=['status', 'execution_result', 'decided_at'])

    record_audit_event(
        workspace=workspace,
        actor_user=user,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        object_type=run.object_key or 'ai_assist',
        object_id=str(execution_result.get('record_id') or run.record_id or run.id),
        record_label=run.record_label or execution_result.get('record_label') or run.assist_type,
        action='ai_assist.confirmed',
        field_name=run.assist_type,
        previous_value='pending_confirmation',
        new_value=execution_result.get('action') or 'confirmed',
    )

    return {'run': _serialize_run(run)}


def decline_ai_assist_run(workspace: Workspace, user, run_id: int) -> dict[str, Any]:
    """Decline a pending Jojo proposal. Leaves CRM records and mailbox outbox completely untouched."""
    run = _get_caller_pending_run(workspace, user, run_id)
    run.status = AIAssistRun.STATUS_DECLINED
    run.decided_at = timezone.now()
    run.save(update_fields=['status', 'decided_at'])

    record_audit_event(
        workspace=workspace,
        actor_user=user,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        object_type=run.object_key or 'ai_assist',
        object_id=str(run.record_id or run.id),
        record_label=run.record_label or run.assist_type,
        action='ai_assist.declined',
        field_name=run.assist_type,
        previous_value='pending_confirmation',
        new_value='declined',
    )

    return {
        'run': _serialize_run(run),
        'message': 'Declined. No records were changed and nothing was sent.',
    }
