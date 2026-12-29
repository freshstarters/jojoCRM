from datetime import date, datetime, timedelta
from decimal import Decimal
import re
import threading
import time

from django.conf import settings
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..integrations.ai_provider import get_ai_provider_metadata
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxProviderError,
    MailboxReconnectRequiredError,
    refresh_mailbox_access_token,
    send_mailbox_email,
)
from ..integrations.script_http_client import is_url_private_or_local
from ..integrations.webhook_http_client import (
    WebhookDeliveryError,
    WebhookRefusedError,
    send_safe_webhook,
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
    Contract,
    CustomField,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    Enrollment,
    InventoryStock,
    Invoice,
    Job,
    Lead,
    MailboxConnection,
    Membership,
    Payment,
    Policy,
    Product,
    Program,
    Property,
    Purchase,
    Role,
    Shipment,
    Supplier,
    Ticket,
    User,
    Vehicle,
    Visit,
    Workspace,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import invalidate_workspace_cache
from .email_service import EmailDeliveryError, ensure_email_provider_configured
from .inventory_service import is_inventory_enabled
from .mailbox_service import (
    _mark_connection_needs_reconnect,
    decrypt_mailbox_token,
    encrypt_mailbox_token,
)
from .notification_service import create_in_app_notification
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    OBJECT_FIELD_SCHEMAS,
    build_record_visibility_q,
    get_user_field_rights,
    is_workspace_owner,
    resolve_effective_user_role,
    user_can_see_record,
    user_has_object_right,
    user_has_role_switch,
)

from .unattended_agent_service import (
    MAX_INSTRUCTION_LENGTH,
    classify_forbidden_object,
    detect_forbidden_instruction,
    execute_unattended_agent_action,
    get_agent_allowed_objects_metadata,
)

MAX_AUTOMATION_DEPTH = 1
MAX_ACTIONS_PER_BRANCH = 10
MAX_CONDITIONS = 20
_TEMPLATE_RE = re.compile(r'\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}')

FORBIDDEN_ACTION_TYPES = frozenset(
    {
        'loop',
        'for',
        'while',
        'foreach',
        'repeat',
        'iterate',
        'code',
        'custom_code',
        'script_code',
        'inline_code',
        'inline_script',
        'python',
        'javascript',
        'eval',
        'exec',
    }
)
FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        'loop',
        'loops',
        'loop_config',
        'repeat',
        'while',
        'for_each',
        'foreach',
        'code',
        'custom_code',
        'inline_code',
        'inline_script',
        'python_code',
        'js_code',
    }
)

ALLOWED_ACTION_TYPES = frozenset(
    {
        'create_record',
        'update_record',
        'send_email',
        'in_app_notification',
        'webhook',
        'run_script',
        'run_agent',
    }
)

ALLOWED_CONDITION_OPERATORS = frozenset(
    {
        'equals',
        'not_equals',
        'contains',
        'not_contains',
        'starts_with',
        'ends_with',
        'greater_than',
        'greater_or_equal',
        'less_than',
        'less_or_equal',
        'is_empty',
        'is_not_empty',
    }
)

STARTER_MODEL_BY_KEY = {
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
    'invoice': Invoice,
    'payment': Payment,
    'contract': Contract,
    'customer_subscription': CustomerSubscription,
    'policy': Policy,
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

_thread_state = threading.local()


def _get_depth() -> int:
    return getattr(_thread_state, 'automation_depth', 0)


def _set_depth(val: int) -> None:
    _thread_state.automation_depth = val


def require_automations_switch(user, workspace) -> None:
    if not user_has_role_switch(user, workspace, 'automations'):
        raise CrmDomainError(
            'Your role does not have the Automations switch enabled.',
            status_code=403,
        )


def require_unattended_agent_switch(user, workspace) -> None:
    if not user_has_role_switch(user, workspace, 'unattended_agent'):
        raise CrmDomainError(
            'Your role does not have the Unattended agent switch enabled.',
            status_code=403,
        )


def _actions_contain_agent_step(actions) -> bool:
    if not isinstance(actions, list):
        return False
    return any(
        isinstance(a, dict) and str(a.get('type') or '').strip().lower() == 'run_agent'
        for a in actions
    )


def _rule_contains_agent_action(rule: AutomationRule) -> bool:
    return _actions_contain_agent_step(rule.if_actions) or _actions_contain_agent_step(
        rule.else_actions
    )


def _contains_forbidden_keys(obj) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).strip().lower() in FORBIDDEN_PAYLOAD_KEYS:
                return str(k)
            found = _contains_forbidden_keys(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _contains_forbidden_keys(item)
            if found:
                return found
    return None


def _get_enabled_starter_objects(workspace) -> set[str]:
    return set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True).values_list(
            'object_key', flat=True
        )
    )


def _validate_object_key(workspace, object_key: str, *, allow_inventory_stock: bool = False) -> str:
    clean = str(object_key or '').strip()
    if not clean:
        raise CrmDomainError('Target object is required.', status_code=400)
    if allow_inventory_stock and clean == 'inventory_stock':
        if not is_inventory_enabled(workspace):
            raise CrmDomainError(
                'Inventory must be enabled to use low-stock automations.',
                status_code=400,
            )
        return clean
    if clean in STARTER_MODEL_BY_KEY:
        if clean not in _get_enabled_starter_objects(workspace):
            raise CrmDomainError(f'Object "{clean}" is not enabled in this workspace.', status_code=400)
        return clean
    if CustomTable.objects.filter(workspace=workspace, object_key=clean).exists():
        return clean
    raise CrmDomainError(f'Unknown object "{clean}".', status_code=400)


def _validate_conditions(raw_conditions) -> list[dict]:
    if raw_conditions is None:
        return []
    if not isinstance(raw_conditions, list):
        raise CrmDomainError('Conditions must be a list.', status_code=400)
    if len(raw_conditions) > MAX_CONDITIONS:
        raise CrmDomainError(f'At most {MAX_CONDITIONS} conditions are allowed.', status_code=400)
    cleaned: list[dict] = []
    for idx, cond in enumerate(raw_conditions):
        if not isinstance(cond, dict):
            raise CrmDomainError(f'Condition #{idx + 1} must be an object.', status_code=400)
        field = str(cond.get('field') or '').strip()
        operator = str(cond.get('operator') or 'equals').strip()
        if not field:
            raise CrmDomainError(f'Condition #{idx + 1} requires a field.', status_code=400)
        if operator not in ALLOWED_CONDITION_OPERATORS:
            raise CrmDomainError(
                f'Condition #{idx + 1} has unsupported operator "{operator}".',
                status_code=400,
            )
        cleaned.append(
            {
                'field': field,
                'operator': operator,
                'value': cond.get('value', ''),
            }
        )
    return cleaned


def _validate_branch_actions(
    workspace,
    raw_actions,
    *,
    branch_name: str,
    warnings: list[str],
) -> list[dict]:
    if raw_actions is None:
        return []
    if not isinstance(raw_actions, list):
        raise CrmDomainError(f'{branch_name} actions must be a list.', status_code=400)
    if len(raw_actions) > MAX_ACTIONS_PER_BRANCH:
        raise CrmDomainError(
            f'{branch_name} branch cannot have more than {MAX_ACTIONS_PER_BRANCH} actions.',
            status_code=400,
        )

    cleaned: list[dict] = []
    script_count = 0
    agent_count = 0

    for idx, action in enumerate(raw_actions):
        if not isinstance(action, dict):
            raise CrmDomainError(
                f'{branch_name} action #{idx + 1} must be an object.',
                status_code=400,
            )
        forbidden_key = _contains_forbidden_keys(action)
        if forbidden_key:
            raise CrmDomainError(
                f'Loops and custom code steps are not allowed in automations (forbidden key "{forbidden_key}").',
                status_code=400,
            )

        action_type = str(action.get('type') or '').strip().lower()
        if action_type in FORBIDDEN_ACTION_TYPES:
            raise CrmDomainError(
                f'Action type "{action_type}" is not allowed: automations cannot contain loops or custom code steps.',
                status_code=400,
            )
        if action_type not in ALLOWED_ACTION_TYPES:
            raise CrmDomainError(
                f'Unsupported action type "{action_type}" in {branch_name} branch.',
                status_code=400,
            )

        config = action.get('config') if isinstance(action.get('config'), dict) else {}

        if action_type == 'run_script':
            script_count += 1
            if script_count > 1:
                raise CrmDomainError(
                    f'At most one script action is allowed per branch ({branch_name}).',
                    status_code=400,
                )
            table_key = str(config.get('table_key') or '').strip()
            script_field_key = str(config.get('script_field_key') or '').strip()
            if not table_key or not script_field_key:
                raise CrmDomainError(
                    'run_script action requires table_key and script_field_key.',
                    status_code=400,
                )
            table = CustomTable.objects.filter(workspace=workspace, object_key=table_key).first()
            if table is None:
                raise CrmDomainError(f'Custom table "{table_key}" not found.', status_code=400)
            script_field = CustomField.objects.filter(
                workspace=workspace,
                table=table,
                key=script_field_key,
                field_type=CustomField.TYPE_SCRIPT,
            ).first()
            if script_field is None:
                raise CrmDomainError(
                    f'Script field "{script_field_key}" not found on "{table_key}".',
                    status_code=400,
                )
            cleaned.append(
                {
                    'type': 'run_script',
                    'config': {
                        'table_key': table_key,
                        'script_field_key': script_field_key,
                        'record_id': str(config.get('record_id') or '').strip(),
                    },
                }
            )
        elif action_type == 'create_record':
            obj_key = _validate_object_key(workspace, str(config.get('object_key') or ''))
            fields = config.get('fields')
            if not isinstance(fields, dict) or not fields:
                raise CrmDomainError(
                    'create_record action requires a non-empty fields object.',
                    status_code=400,
                )
            cleaned.append(
                {
                    'type': 'create_record',
                    'config': {'object_key': obj_key, 'fields': dict(fields)},
                }
            )
        elif action_type == 'update_record':
            raw_obj = str(config.get('object_key') or '').strip()
            if raw_obj:
                _validate_object_key(workspace, raw_obj)
            fields = config.get('fields')
            if not isinstance(fields, dict) or not fields:
                raise CrmDomainError(
                    'update_record action requires a non-empty fields object.',
                    status_code=400,
                )
            cleaned.append(
                {
                    'type': 'update_record',
                    'config': {
                        'object_key': raw_obj,
                        'record_id': str(config.get('record_id') or '').strip(),
                        'fields': dict(fields),
                    },
                }
            )
        elif action_type == 'send_email':
            sender_mode = str(config.get('sender_mode') or 'transactional').strip()
            if sender_mode not in ('connected_mailbox', 'transactional'):
                raise CrmDomainError(
                    'send_email sender_mode must be "connected_mailbox" or "transactional".',
                    status_code=400,
                )
            to_val = str(config.get('to') or '').strip()
            subject = str(config.get('subject') or '').strip()
            body = str(config.get('body') or '').strip()
            if not to_val or not subject or not body:
                raise CrmDomainError(
                    'send_email action requires to, subject, and body.',
                    status_code=400,
                )
            cleaned.append(
                {
                    'type': 'send_email',
                    'config': {
                        'sender_mode': sender_mode,
                        'to': to_val,
                        'subject': subject,
                        'body': body,
                    },
                }
            )
        elif action_type == 'in_app_notification':
            recipient_mode = str(config.get('recipient_mode') or 'record_owner').strip()
            if recipient_mode not in (
                'record_owner',
                'rule_owner',
                'specific_user',
                'role',
                'workspace_all',
            ):
                raise CrmDomainError(
                    'Invalid in_app_notification recipient_mode.',
                    status_code=400,
                )
            title = str(config.get('title') or '').strip()
            message = str(config.get('message') or '').strip()
            if not title:
                raise CrmDomainError(
                    'in_app_notification action requires a title.',
                    status_code=400,
                )
            cleaned.append(
                {
                    'type': 'in_app_notification',
                    'config': {
                        'recipient_mode': recipient_mode,
                        'recipient_user_id': config.get('recipient_user_id'),
                        'recipient_role_id': config.get('recipient_role_id'),
                        'title': title,
                        'message': message,
                    },
                }
            )
        elif action_type == 'webhook':
            url = str(config.get('url') or '').strip()
            if not url:
                raise CrmDomainError('webhook action requires a url.', status_code=400)
            method = str(config.get('method') or 'POST').strip().upper()
            if method not in ('POST', 'PUT', 'PATCH', 'GET', 'DELETE'):
                raise CrmDomainError(f'Unsupported webhook method "{method}".', status_code=400)
            if is_url_private_or_local(url) or not url.lower().startswith('https://'):
                warnings.append(
                    f'{branch_name} webhook URL "{url}" will be refused at runtime by outbound network safety checks.'
                )
            cleaned.append(
                {
                    'type': 'webhook',
                    'config': {
                        'url': url,
                        'method': method,
                        'headers': config.get('headers') if isinstance(config.get('headers'), dict) else {},
                        'payload': config.get('payload') if isinstance(config.get('payload'), dict) else {},
                    },
                }
            )
        elif action_type == 'run_agent':
            agent_count += 1
            if agent_count > 1:
                warnings.append(
                    f'{branch_name} branch has multiple unattended agent steps: only the first agent step runs per automation run.'
                )
            instruction = str(config.get('instruction') or '').strip()
            if not instruction:
                raise CrmDomainError(
                    'run_agent action requires an instruction.',
                    status_code=400,
                )
            if len(instruction) > MAX_INSTRUCTION_LENGTH:
                raise CrmDomainError(
                    f'run_agent instruction cannot exceed {MAX_INSTRUCTION_LENGTH} characters.',
                    status_code=400,
                )
            raw_allowed = config.get('allowed_objects')
            if not isinstance(raw_allowed, list):
                raw_allowed = []
            allowed_objects: list[str] = []
            for obj in raw_allowed:
                obj_key = str(obj or '').strip()
                if not obj_key:
                    continue
                forb_cat = classify_forbidden_object(obj_key)
                if forb_cat:
                    warnings.append(
                        f'{branch_name} agent step lists restricted {forb_cat} object "{obj_key}" and will be refused at runtime.'
                    )
                    allowed_objects.append(obj_key)
                else:
                    _validate_object_key(workspace, obj_key)
                    if obj_key not in allowed_objects:
                        allowed_objects.append(obj_key)
            allow_send_email = bool(config.get('allow_send_email', False))
            email_sender_mode = str(config.get('email_sender_mode') or 'connected_mailbox').strip()
            if email_sender_mode not in ('connected_mailbox', 'transactional'):
                raise CrmDomainError(
                    'run_agent email_sender_mode must be "connected_mailbox" or "transactional".',
                    status_code=400,
                )
            intent_cat, _ = detect_forbidden_instruction(instruction)
            if intent_cat:
                warnings.append(
                    f'{branch_name} agent instruction appears to target a restricted area ({intent_cat}) and will be refused at runtime.'
                )
            cleaned.append(
                {
                    'type': 'run_agent',
                    'config': {
                        'instruction': instruction,
                        'allowed_objects': allowed_objects,
                        'allow_send_email': allow_send_email,
                        'email_sender_mode': email_sender_mode,
                    },
                }
            )

    return cleaned


def _resolve_rule_sharing_and_run_as(workspace, user, payload: dict, *, existing: AutomationRule | None = None):
    visibility = str(
        payload.get('visibility', existing.visibility if existing else AutomationRule.VISIBILITY_WORKSPACE)
    ).strip()
    if visibility not in (
        AutomationRule.VISIBILITY_WORKSPACE,
        AutomationRule.VISIBILITY_ROLE,
        AutomationRule.VISIBILITY_OWNER,
    ):
        raise CrmDomainError('Invalid visibility value.', status_code=400)

    shared_role = existing.shared_role if existing else None
    if visibility == AutomationRule.VISIBILITY_ROLE:
        raw_role_id = payload.get('shared_role_id', shared_role.id if shared_role else None)
        if not raw_role_id:
            raise CrmDomainError('shared_role_id is required when visibility is "role".', status_code=400)
        shared_role = Role.objects.filter(id=raw_role_id, workspace=workspace).first()
        if shared_role is None:
            raise CrmDomainError('Shared role not found in workspace.', status_code=400)
    else:
        shared_role = None

    owner_is_user = is_workspace_owner(user, workspace)
    if existing is None:
        if owner_is_user:
            run_as_is_owner = bool(payload.get('run_as_is_owner', True))
            if run_as_is_owner:
                run_as_role = None
            else:
                raw_run_role_id = payload.get('run_as_role_id')
                run_as_role = (
                    Role.objects.filter(id=raw_run_role_id, workspace=workspace).first()
                    if raw_run_role_id
                    else resolve_effective_user_role(user, workspace)
                )
                if run_as_role is None:
                    raise CrmDomainError('Run-as role not found in workspace.', status_code=400)
        else:
            run_as_is_owner = False
            run_as_role = resolve_effective_user_role(user, workspace)
    else:
        if existing.run_as_is_owner and not owner_is_user:
            raise CrmDomainError(
                'Only the workspace Owner can edit an Owner-executed automation rule.',
                status_code=403,
            )
        if owner_is_user and ('run_as_is_owner' in payload or 'run_as_role_id' in payload):
            run_as_is_owner = bool(payload.get('run_as_is_owner', existing.run_as_is_owner))
            if run_as_is_owner:
                run_as_role = None
            else:
                raw_run_role_id = payload.get('run_as_role_id', existing.run_as_role_id)
                run_as_role = Role.objects.filter(id=raw_run_role_id, workspace=workspace).first()
                if run_as_role is None:
                    raise CrmDomainError('Run-as role not found in workspace.', status_code=400)
        else:
            run_as_is_owner = existing.run_as_is_owner
            run_as_role = existing.run_as_role

    return visibility, shared_role, run_as_is_owner, run_as_role


def serialize_automation_rule(rule: AutomationRule) -> dict:
    return {
        'id': rule.id,
        'name': rule.name,
        'description': rule.description,
        'is_active': bool(rule.is_active),
        'trigger_type': rule.trigger_type,
        'trigger_object_key': rule.trigger_object_key,
        'trigger_config': rule.trigger_config or {},
        'condition_match': rule.condition_match,
        'conditions': rule.conditions or [],
        'if_actions': rule.if_actions or [],
        'else_actions': rule.else_actions or [],
        'has_agent_action': _rule_contains_agent_action(rule),
        'visibility': rule.visibility,
        'shared_role_id': rule.shared_role_id,
        'shared_role_name': rule.shared_role.name if rule.shared_role else None,
        'run_as_is_owner': bool(rule.run_as_is_owner),
        'run_as_role_id': rule.run_as_role_id,
        'run_as_role_name': (
            'Owner' if rule.run_as_is_owner else (rule.run_as_role.name if rule.run_as_role else None)
        ),
        'owner_id': rule.owner_id,
        'owner_name': rule.owner.email if rule.owner else None,
        'last_run_at': rule.last_run_at.isoformat() if rule.last_run_at else None,
        'last_run_status': rule.last_run_status,
        'run_count': int(rule.run_count or 0),
        'created_at': rule.created_at.isoformat() if rule.created_at else None,
        'updated_at': rule.updated_at.isoformat() if rule.updated_at else None,
    }


def serialize_automation_execution(ex: AutomationExecution) -> dict:
    return {
        'id': ex.id,
        'rule_id': ex.rule_id,
        'triggered_at': ex.triggered_at.isoformat() if ex.triggered_at else None,
        'trigger_type': ex.trigger_type,
        'trigger_object_type': ex.trigger_object_type,
        'trigger_object_id': ex.trigger_object_id,
        'trigger_record_label': ex.trigger_record_label,
        'matched_branch': ex.matched_branch,
        'status': ex.status,
        'action_results': ex.action_results or [],
        'error_message': ex.error_message,
        'agent_refusal': ex.agent_refusal,
        'duration_ms': int(ex.duration_ms or 0),
    }


def get_automation_metadata(workspace, user) -> dict:
    enabled_keys = _get_enabled_starter_objects(workspace)
    objects: list[dict] = []

    for obj_key, model_cls in STARTER_MODEL_BY_KEY.items():
        if obj_key not in enabled_keys:
            continue
        if not user_has_object_right(user, workspace, obj_key, 'read'):
            continue
        spec = OBJECTS_BY_KEY.get(obj_key)
        field_rights = get_user_field_rights(user, workspace, obj_key)
        schemas = OBJECT_FIELD_SCHEMAS.get(obj_key, ())
        fields = [
            {'key': s.key, 'label': s.label}
            for s in schemas
            if field_rights.get(s.key) != FIELD_RIGHT_HIDDEN
        ]
        objects.append(
            {
                'object_key': obj_key,
                'label': spec.label if spec else obj_key.replace('_', ' ').title(),
                'is_custom': False,
                'fields': fields,
            }
        )

    custom_tables = CustomTable.objects.filter(workspace=workspace).prefetch_related('fields').order_by('name')
    script_fields: list[dict] = []
    for table in custom_tables:
        if not user_has_object_right(user, workspace, table.object_key, 'read'):
            continue
        t_fields = []
        for f in table.fields.all().order_by('position', 'id'):
            t_fields.append(
                {
                    'key': f.key,
                    'label': f.label,
                    'field_type': f.field_type,
                }
            )
            if f.field_type == CustomField.TYPE_SCRIPT:
                script_fields.append(
                    {
                        'table_key': table.object_key,
                        'table_name': table.name,
                        'script_field_key': f.key,
                        'label': f'{table.name}: {f.label}',
                    }
                )
        objects.append(
            {
                'object_key': table.object_key,
                'label': table.name,
                'is_custom': True,
                'fields': t_fields,
            }
        )

    inventory_enabled = is_inventory_enabled(workspace)
    if inventory_enabled:
        objects.append(
            {
                'object_key': 'inventory_stock',
                'label': 'Inventory Stock',
                'is_custom': False,
                'fields': [
                    {'key': 'quantity_on_hand', 'label': 'Quantity on hand'},
                    {'key': 'reorder_level', 'label': 'Reorder level'},
                ],
            }
        )

    roles = [
        {'id': r.id, 'name': r.name, 'is_owner': r.is_owner, 'automations': r.automations}
        for r in Role.objects.filter(workspace=workspace).order_by('name')
    ]
    users = [
        {'id': u.id, 'name': u.email, 'email': u.email}
        for u in User.objects.filter(workspace=workspace, is_active=True).order_by('email')
    ]

    return {
        'can_manage': user_has_role_switch(user, workspace, 'automations'),
        'can_manage_unattended_agent': user_has_role_switch(user, workspace, 'unattended_agent'),
        'ai_configured': bool(get_ai_provider_metadata().get('configured')),
        'agent_allowed_objects': get_agent_allowed_objects_metadata(workspace, user),
        'is_owner': is_workspace_owner(user, workspace),
        'inventory_enabled': inventory_enabled,
        'objects': objects,
        'script_fields': script_fields,
        'roles': roles,
        'users': users,
    }


def list_automations(workspace, user) -> dict:
    vis_q = build_record_visibility_q(user, workspace)
    rules = (
        AutomationRule.objects.select_related('shared_role', 'run_as_role', 'owner')
        .filter(vis_q, workspace=workspace)
        .order_by('-updated_at', '-id')
    )
    serialized = [serialize_automation_rule(r) for r in rules]
    return {
        'rules': serialized,
        'metadata': get_automation_metadata(workspace, user),
    }


def get_automation_detail(workspace, user, rule_id: int) -> dict:
    rule = (
        AutomationRule.objects.select_related('shared_role', 'run_as_role', 'owner')
        .filter(id=rule_id, workspace=workspace)
        .first()
    )
    if rule is None or not user_can_see_record(user, workspace, rule):
        raise CrmDomainError('Automation rule not found.', status_code=404)
    executions = AutomationExecution.objects.filter(workspace=workspace, rule=rule).order_by(
        '-triggered_at', '-id'
    )[:30]
    return {
        'rule': serialize_automation_rule(rule),
        'executions': [serialize_automation_execution(e) for e in executions],
    }


def list_automation_executions(workspace, user, rule_id: int) -> dict:
    rule = AutomationRule.objects.filter(id=rule_id, workspace=workspace).first()
    if rule is None or not user_can_see_record(user, workspace, rule):
        raise CrmDomainError('Automation rule not found.', status_code=404)
    executions = AutomationExecution.objects.filter(workspace=workspace, rule=rule).order_by(
        '-triggered_at', '-id'
    )[:50]
    return {'executions': [serialize_automation_execution(e) for e in executions]}


def _validate_and_prepare_rule_fields(workspace, user, payload: dict, *, existing: AutomationRule | None = None):
    forbidden_key = _contains_forbidden_keys(payload)
    if forbidden_key:
        raise CrmDomainError(
            f'Loops and custom code steps are not allowed in automations (forbidden key "{forbidden_key}").',
            status_code=400,
        )

    name = str(payload.get('name', existing.name if existing else '') or '').strip()
    if not name:
        raise CrmDomainError('Rule name is required.', status_code=400)
    if len(name) > 160:
        raise CrmDomainError('Rule name cannot exceed 160 characters.', status_code=400)

    description = str(payload.get('description', existing.description if existing else '') or '').strip()
    is_active = bool(payload.get('is_active', existing.is_active if existing else True))

    trigger_type = str(
        payload.get('trigger_type', existing.trigger_type if existing else '')
    ).strip()
    valid_triggers = {choice[0] for choice in AutomationRule.TRIGGER_CHOICES}
    if trigger_type not in valid_triggers:
        raise CrmDomainError('Invalid trigger_type.', status_code=400)

    trigger_config = payload.get(
        'trigger_config',
        existing.trigger_config if existing else {},
    )
    if not isinstance(trigger_config, dict):
        raise CrmDomainError('trigger_config must be a JSON object.', status_code=400)

    raw_object_key = str(
        payload.get('trigger_object_key', existing.trigger_object_key if existing else '')
        or ''
    ).strip()

    if trigger_type == AutomationRule.TRIGGER_LOW_STOCK:
        if not is_inventory_enabled(workspace):
            raise CrmDomainError(
                'Inventory must be enabled to create a low-stock automation.',
                status_code=400,
            )
        trigger_object_key = 'inventory_stock'
    elif trigger_type == AutomationRule.TRIGGER_DAILY_SCHEDULE:
        trigger_object_key = (
            _validate_object_key(workspace, raw_object_key) if raw_object_key else ''
        )
    else:
        trigger_object_key = _validate_object_key(workspace, raw_object_key)
        if trigger_type == AutomationRule.TRIGGER_FIELD_CHANGED:
            if not str(trigger_config.get('field_key') or '').strip():
                raise CrmDomainError(
                    'field_changed trigger requires trigger_config.field_key.',
                    status_code=400,
                )
        elif trigger_type == AutomationRule.TRIGGER_DATE_OFFSET:
            if not str(trigger_config.get('field_key') or '').strip():
                raise CrmDomainError(
                    'date_offset trigger requires trigger_config.field_key.',
                    status_code=400,
                )
            try:
                int(trigger_config.get('offset_days', 0))
            except (TypeError, ValueError) as exc:
                raise CrmDomainError(
                    'date_offset trigger_config.offset_days must be an integer.',
                    status_code=400,
                ) from exc

    condition_match = str(
        payload.get('condition_match', existing.condition_match if existing else AutomationRule.MATCH_ALL)
    ).strip()
    if condition_match not in (AutomationRule.MATCH_ALL, AutomationRule.MATCH_ANY):
        raise CrmDomainError('condition_match must be "all" or "any".', status_code=400)

    conditions = _validate_conditions(
        payload.get('conditions', existing.conditions if existing else [])
    )

    warnings: list[str] = []
    if_actions = _validate_branch_actions(
        workspace,
        payload.get('if_actions', existing.if_actions if existing else []),
        branch_name='If',
        warnings=warnings,
    )
    else_actions = _validate_branch_actions(
        workspace,
        payload.get('else_actions', existing.else_actions if existing else []),
        branch_name='Else',
        warnings=warnings,
    )

    visibility, shared_role, run_as_is_owner, run_as_role = _resolve_rule_sharing_and_run_as(
        workspace, user, payload, existing=existing
    )

    return {
        'name': name,
        'description': description,
        'is_active': is_active,
        'trigger_type': trigger_type,
        'trigger_object_key': trigger_object_key,
        'trigger_config': trigger_config,
        'condition_match': condition_match,
        'conditions': conditions,
        'if_actions': if_actions,
        'else_actions': else_actions,
        'visibility': visibility,
        'shared_role': shared_role,
        'run_as_is_owner': run_as_is_owner,
        'run_as_role': run_as_role,
        'warnings': warnings,
    }


def create_automation_rule(workspace, user, payload: dict) -> dict:
    require_automations_switch(user, workspace)
    if not isinstance(payload, dict):
        raise CrmDomainError('Request payload must be a JSON object.', status_code=400)
    if _actions_contain_agent_step(payload.get('if_actions')) or _actions_contain_agent_step(
        payload.get('else_actions')
    ):
        require_unattended_agent_switch(user, workspace)
    cleaned = _validate_and_prepare_rule_fields(workspace, user, payload)
    warnings = cleaned.pop('warnings')

    with transaction.atomic():
        rule = AutomationRule.objects.create(
            workspace=workspace,
            owner=user,
            created_by=user,
            updated_by=user,
            **cleaned,
        )
        record_audit_event(
            workspace=workspace,
            object_type='automation',
            object_id=rule.id,
            record_label=rule.name,
            action=AuditLog.ACTION_CREATE,
            field_name='rule',
            previous_value=None,
            new_value=f'{rule.name} ({rule.trigger_type})',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record_owner=rule.owner,
            record_shared_role=rule.shared_role,
        )
    return {'rule': serialize_automation_rule(rule), 'warnings': warnings}


def update_automation_rule(workspace, user, rule_id: int, payload: dict) -> dict:
    require_automations_switch(user, workspace)
    if not isinstance(payload, dict):
        raise CrmDomainError('Request payload must be a JSON object.', status_code=400)
    rule = AutomationRule.objects.filter(id=rule_id, workspace=workspace).first()
    if rule is None or not user_can_see_record(user, workspace, rule):
        raise CrmDomainError('Automation rule not found.', status_code=404)

    incoming_has_agent = _actions_contain_agent_step(payload.get('if_actions')) or _actions_contain_agent_step(
        payload.get('else_actions')
    )
    if _rule_contains_agent_action(rule) or incoming_has_agent:
        require_unattended_agent_switch(user, workspace)

    cleaned = _validate_and_prepare_rule_fields(workspace, user, payload, existing=rule)
    warnings = cleaned.pop('warnings')
    prev_name = rule.name
    prev_active = rule.is_active

    with transaction.atomic():
        for k, v in cleaned.items():
            setattr(rule, k, v)
        rule.updated_by = user
        rule.save()
        record_audit_event(
            workspace=workspace,
            object_type='automation',
            object_id=rule.id,
            record_label=rule.name,
            action=AuditLog.ACTION_UPDATE,
            field_name='is_active' if prev_active != rule.is_active and prev_name == rule.name else 'rule',
            previous_value=str(prev_active) if prev_active != rule.is_active and prev_name == rule.name else prev_name,
            new_value=str(rule.is_active) if prev_active != rule.is_active and prev_name == rule.name else rule.name,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record_owner=rule.owner,
            record_shared_role=rule.shared_role,
        )
    return {'rule': serialize_automation_rule(rule), 'warnings': warnings}


def delete_automation_rule(workspace, user, rule_id: int) -> dict:
    require_automations_switch(user, workspace)
    rule = AutomationRule.objects.filter(id=rule_id, workspace=workspace).first()
    if rule is None or not user_can_see_record(user, workspace, rule):
        raise CrmDomainError('Automation rule not found.', status_code=404)
    if _rule_contains_agent_action(rule):
        require_unattended_agent_switch(user, workspace)
    rule_name = rule.name
    with transaction.atomic():
        record_audit_event(
            workspace=workspace,
            object_type='automation',
            object_id=rule.id,
            record_label=rule_name,
            action=AuditLog.ACTION_DELETE,
            field_name='rule',
            previous_value=rule_name,
            new_value=None,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record_owner=rule.owner,
            record_shared_role=rule.shared_role,
        )
        rule.delete()
    return {'deleted': True, 'id': rule_id}


def _resolve_acting_user(rule: AutomationRule) -> tuple[User | None, str]:
    workspace = rule.workspace
    if rule.run_as_is_owner:
        if (
            rule.owner
            and rule.owner.is_active
            and rule.owner.email_verified
            and rule.owner.workspace_id == workspace.id
            and is_workspace_owner(rule.owner, workspace)
        ):
            return rule.owner, ''
        owner_user = (
            User.objects.select_related('role')
            .filter(workspace=workspace, is_active=True, email_verified=True, role__is_owner=True)
            .first()
        )
        if owner_user is None and workspace.created_by and workspace.created_by.is_active:
            owner_user = workspace.created_by
        if owner_user is None:
            return None, 'Rule refused: no active workspace Owner available for execution.'
        return owner_user, ''

    role = rule.run_as_role
    if role is None or role.workspace_id != workspace.id:
        return None, 'Rule refused: bound role no longer exists in this workspace.'
    if not role.automations and not role.is_owner:
        return None, f'Rule refused: role "{role.name}" no longer has the Automations switch.'

    if (
        rule.owner
        and rule.owner.is_active
        and rule.owner.email_verified
        and rule.owner.workspace_id == workspace.id
        and rule.owner.role_id == role.id
    ):
        return rule.owner, ''

    fallback_user = (
        User.objects.filter(workspace=workspace, is_active=True, email_verified=True, role=role)
        .order_by('id')
        .first()
    )
    if fallback_user is None:
        return None, f'Rule refused: no active verified user holds role "{role.name}".'
    return fallback_user, ''


def _get_record_field_value(record, object_key: str, field_key: str, *, acting_user=None, workspace=None):
    if record is None:
        return None
    if acting_user is not None and workspace is not None and object_key:
        if object_key in STARTER_MODEL_BY_KEY or str(object_key).startswith('custom_'):
            rights = get_user_field_rights(acting_user, workspace, object_key)
            if rights.get(field_key) == FIELD_RIGHT_HIDDEN:
                return None

    if isinstance(record, CustomRecord):
        if field_key == 'id':
            return record.id
        if field_key == 'primary_label':
            return record.primary_label
        return (record.values or {}).get(field_key)

    if field_key == 'id':
        return record.id
    if not hasattr(record, field_key):
        return None
    val = getattr(record, field_key)
    if hasattr(val, 'pk'):
        return val.pk
    return val


def _get_record_display_label(record, object_key: str) -> str:
    if record is None:
        return ''
    if isinstance(record, CustomRecord):
        return record.primary_label or f'Record #{record.id}'
    if isinstance(record, InventoryStock):
        prod = record.product.name if record.product else 'Product'
        wh = record.warehouse.name if record.warehouse else 'Warehouse'
        return f'{prod} ({wh})'
    from .crm_service import get_record_label

    return get_record_label(record, object_key)


def _render_template(
    raw_val,
    *,
    record=None,
    object_key: str = '',
    workspace=None,
    trigger_type: str = '',
    acting_user=None,
):
    if not isinstance(raw_val, str):
        return raw_val

    def _replace(match):
        path = match.group(1)
        if path == 'workspace.name' and workspace is not None:
            return workspace.name
        if path == 'trigger.type':
            return trigger_type
        if path == 'record.id' and record is not None:
            return str(record.id)
        if path == 'record.label' and record is not None:
            return _get_record_display_label(record, object_key)
        if path.startswith('record.') and record is not None:
            field_name = path[len('record.'):]
            val = _get_record_field_value(
                record,
                object_key,
                field_name,
                acting_user=acting_user,
                workspace=workspace,
            )
            return '' if val is None else str(val)
        return match.group(0)

    return _TEMPLATE_RE.sub(_replace, raw_val)


def _render_dict_templates(data: dict, **ctx) -> dict:
    rendered = {}
    for k, v in (data or {}).items():
        if isinstance(v, str):
            rendered[k] = _render_template(v, **ctx)
        elif isinstance(v, dict):
            rendered[k] = _render_dict_templates(v, **ctx)
        else:
            rendered[k] = v
    return rendered


def _coerce_compare_number(val) -> Decimal | None:
    if isinstance(val, Decimal):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return Decimal(str(val))
    if isinstance(val, str) and val.strip():
        try:
            return Decimal(val.strip())
        except Exception:
            return None
    return None


def _evaluate_single_condition(actual, operator: str, expected) -> bool:
    is_empty = actual is None or str(actual).strip() == ''
    if operator == 'is_empty':
        return is_empty
    if operator == 'is_not_empty':
        return not is_empty

    if operator in ('greater_than', 'greater_or_equal', 'less_than', 'less_or_equal'):
        num_a = _coerce_compare_number(actual)
        num_b = _coerce_compare_number(expected)
        if num_a is not None and num_b is not None:
            if operator == 'greater_than':
                return num_a > num_b
            if operator == 'greater_or_equal':
                return num_a >= num_b
            if operator == 'less_than':
                return num_a < num_b
            return num_a <= num_b
        str_a = '' if actual is None else str(actual)
        str_b = '' if expected is None else str(expected)
        if operator == 'greater_than':
            return str_a > str_b
        if operator == 'greater_or_equal':
            return str_a >= str_b
        if operator == 'less_than':
            return str_a < str_b
        return str_a <= str_b

    str_a = '' if actual is None else str(actual).strip().lower()
    str_b = '' if expected is None else str(expected).strip().lower()
    if operator == 'equals':
        return str_a == str_b
    if operator == 'not_equals':
        return str_a != str_b
    if operator == 'contains':
        return str_b in str_a
    if operator == 'not_contains':
        return str_b not in str_a
    if operator == 'starts_with':
        return str_a.startswith(str_b)
    if operator == 'ends_with':
        return str_a.endswith(str_b)
    return False


def _evaluate_conditions(rule: AutomationRule, record, object_key: str, acting_user) -> bool:
    conditions = rule.conditions or []
    if not conditions:
        return True
    results = []
    for cond in conditions:
        actual = _get_record_field_value(
            record,
            object_key,
            cond.get('field', ''),
            acting_user=acting_user,
            workspace=rule.workspace,
        )
        results.append(
            _evaluate_single_condition(actual, cond.get('operator', 'equals'), cond.get('value', ''))
        )
    if rule.condition_match == AutomationRule.MATCH_ANY:
        return any(results)
    return all(results)


def _execute_action(
    rule: AutomationRule,
    action: dict,
    *,
    acting_user: User,
    record,
    object_key: str,
    execution: AutomationExecution,
) -> dict:
    start = time.monotonic()
    action_type = action.get('type')
    config = action.get('config') or {}
    ctx = {
        'record': record,
        'object_key': object_key,
        'workspace': rule.workspace,
        'trigger_type': rule.trigger_type,
        'acting_user': acting_user,
    }

    try:
        if action_type == 'create_record':
            target_obj = str(config.get('object_key') or '').strip()
            fields_payload = _render_dict_templates(config.get('fields') or {}, **ctx)
            if CustomTable.objects.filter(workspace=rule.workspace, object_key=target_obj).exists():
                from .custom_table_service import create_custom_record

                res = create_custom_record(
                    rule.workspace,
                    acting_user,
                    target_obj,
                    {'values': fields_payload},
                )
                created_id = res['record']['id']
                label = res['record'].get('primary_label') or f'#{created_id}'
            else:
                from .crm_service import create_crm_record

                res = create_crm_record(rule.workspace, acting_user, target_obj, fields_payload)
                created_id = res['id']
                label = res.get('name') or res.get('title') or f'#{created_id}'

            record_audit_event(
                workspace=rule.workspace,
                object_type=target_obj,
                object_id=created_id,
                record_label=label,
                action=AuditLog.ACTION_CREATE,
                field_name='automation_create',
                previous_value=None,
                new_value=label,
                actor_kind=AuditLog.ACTOR_KIND_AUTOMATION,
                actor_label=rule.name,
                record_owner=acting_user,
            )
            return {
                'action_type': action_type,
                'status': 'success',
                'summary': f'Created {target_obj} {label}',
                'error': '',
                'duration_ms': int((time.monotonic() - start) * 1000),
            }

        if action_type == 'update_record':
            target_obj = str(config.get('object_key') or '').strip() or object_key
            raw_target_id = _render_template(str(config.get('record_id') or '').strip(), **ctx)
            target_id = int(raw_target_id) if raw_target_id else (record.id if record else None)
            if not target_obj or not target_id:
                raise CrmDomainError('update_record requires a target record.', status_code=400)
            fields_payload = _render_dict_templates(config.get('fields') or {}, **ctx)

            if CustomTable.objects.filter(workspace=rule.workspace, object_key=target_obj).exists():
                from .custom_table_service import update_custom_record

                res = update_custom_record(
                    rule.workspace,
                    acting_user,
                    target_obj,
                    target_id,
                    {'values': fields_payload},
                )
                label = res['record'].get('primary_label') or f'#{target_id}'
            else:
                from .crm_service import update_crm_record

                res = update_crm_record(
                    rule.workspace,
                    acting_user,
                    target_obj,
                    target_id,
                    fields_payload,
                )
                label = res.get('name') or res.get('title') or f'#{target_id}'

            record_audit_event(
                workspace=rule.workspace,
                object_type=target_obj,
                object_id=target_id,
                record_label=label,
                action=AuditLog.ACTION_UPDATE,
                field_name='automation_update',
                previous_value=None,
                new_value=', '.join(sorted(fields_payload.keys())),
                actor_kind=AuditLog.ACTOR_KIND_AUTOMATION,
                actor_label=rule.name,
                record_owner=acting_user,
            )
            return {
                'action_type': action_type,
                'status': 'success',
                'summary': f'Updated {target_obj} {label}',
                'error': '',
                'duration_ms': int((time.monotonic() - start) * 1000),
            }

        if action_type == 'send_email':
            sender_mode = str(config.get('sender_mode') or 'transactional')
            to_raw = str(_render_template(config.get('to') or '', **ctx)).strip()
            to_list = [addr.strip() for addr in to_raw.split(',') if addr.strip()]
            if not to_list:
                raise CrmDomainError('No email recipient resolved.', status_code=400)
            for addr in to_list:
                try:
                    validate_email(addr)
                except DjangoValidationError as exc:
                    raise CrmDomainError(f'Invalid email address "{addr}".', status_code=400) from exc
            subject = str(_render_template(config.get('subject') or '', **ctx)).strip()
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in subject):
                raise CrmDomainError('Email subject cannot contain control characters.', status_code=400)
            body = str(_render_template(config.get('body') or '', **ctx)).strip()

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
                        to_emails=to_list,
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

                if record is not None and object_key in Activity.VALID_TARGET_OBJECTS:
                    Activity.objects.create(
                        workspace=rule.workspace,
                        owner=getattr(record, 'owner', None) or acting_user,
                        created_by=acting_user,
                        visibility=getattr(record, 'visibility', Activity.VISIBILITY_WORKSPACE),
                        shared_role=getattr(record, 'shared_role', None),
                        activity_type=Activity.TYPE_EMAIL,
                        target_object_type=object_key,
                        target_object_id=record.id,
                        summary=f"{subject}\nTo: {', '.join(to_list)}",
                        is_completed=True,
                        assignee=acting_user,
                        email_subject=subject,
                        email_from=conn.email,
                        email_to=to_list,
                        email_body=body,
                        email_provider=conn.provider,
                        email_direction='outbound',
                        external_message_id=ext_id,
                        sent_at=timezone.now(),
                    )
                return {
                    'action_type': action_type,
                    'status': 'success',
                    'summary': f"Sent mailbox email to {', '.join(to_list)}",
                    'error': '',
                    'duration_ms': int((time.monotonic() - start) * 1000),
                }

            # Transactional SMTP delivery
            ensure_email_provider_configured()
            from_email = (
                getattr(settings, 'DEFAULT_FROM_EMAIL', '')
                or getattr(settings, 'EMAIL_HOST_USER', '')
                or ''
            ).strip()
            send_mail(subject, body, from_email, to_list, fail_silently=False)
            return {
                'action_type': action_type,
                'status': 'success',
                'summary': f"Sent transactional email to {', '.join(to_list)}",
                'error': '',
                'duration_ms': int((time.monotonic() - start) * 1000),
            }

        if action_type == 'in_app_notification':
            mode = str(config.get('recipient_mode') or 'record_owner')
            title = str(_render_template(config.get('title') or rule.name, **ctx)).strip()
            message = str(_render_template(config.get('message') or '', **ctx)).strip()
            recipients: list[User] = []

            if mode == 'record_owner':
                rec_owner = getattr(record, 'owner', None)
                if rec_owner and rec_owner.is_active and rec_owner.workspace_id == rule.workspace_id:
                    recipients = [rec_owner]
                elif rule.owner and rule.owner.is_active:
                    recipients = [rule.owner]
            elif mode == 'rule_owner':
                if rule.owner and rule.owner.is_active and rule.owner.workspace_id == rule.workspace_id:
                    recipients = [rule.owner]
            elif mode == 'specific_user':
                uid = config.get('recipient_user_id')
                u = User.objects.filter(id=uid, workspace=rule.workspace, is_active=True).first()
                if u:
                    recipients = [u]
            elif mode == 'role':
                rid = config.get('recipient_role_id')
                recipients = list(
                    User.objects.filter(workspace=rule.workspace, role_id=rid, is_active=True)
                )
            elif mode == 'workspace_all':
                recipients = list(
                    User.objects.filter(workspace=rule.workspace, is_active=True)
                )

            target_label = _get_record_display_label(record, object_key) if record else ''
            for recipient in recipients:
                create_in_app_notification(
                    workspace=rule.workspace,
                    recipient=recipient,
                    title=title,
                    message=message,
                    automation_rule=rule,
                    automation_execution=execution,
                    target_object_type=object_key if record else '',
                    target_object_id=record.id if record else None,
                    target_label=target_label,
                )
            return {
                'action_type': action_type,
                'status': 'success',
                'summary': f'Notified {len(recipients)} user(s)',
                'error': '',
                'duration_ms': int((time.monotonic() - start) * 1000),
            }

        if action_type == 'webhook':
            url = str(_render_template(config.get('url') or '', **ctx)).strip()
            method = str(config.get('method') or 'POST').upper()
            payload = _render_dict_templates(config.get('payload') or {}, **ctx)
            if not payload:
                payload = {
                    'event': rule.trigger_type,
                    'rule_id': rule.id,
                    'rule_name': rule.name,
                    'object_type': object_key,
                    'record_id': record.id if record else None,
                    'record_label': _get_record_display_label(record, object_key) if record else '',
                }
            res = send_safe_webhook(
                url,
                method=method,
                payload=payload,
                headers=config.get('headers'),
            )
            return {
                'action_type': action_type,
                'status': 'success',
                'summary': f"Webhook HTTP {res['status_code']} ({res['response_bytes']} bytes)",
                'error': '',
                'duration_ms': int((time.monotonic() - start) * 1000),
            }

        if action_type == 'run_script':
            from .script_sandbox_service import evaluate_script_expression

            table_key = str(config.get('table_key') or '').strip()
            script_field_key = str(config.get('script_field_key') or '').strip()
            table = CustomTable.objects.filter(workspace=rule.workspace, object_key=table_key).first()
            if table is None:
                raise CrmDomainError(f'Custom table "{table_key}" not found.', status_code=404)
            script_field = CustomField.objects.filter(
                workspace=rule.workspace,
                table=table,
                key=script_field_key,
                field_type=CustomField.TYPE_SCRIPT,
            ).first()
            if script_field is None:
                raise CrmDomainError(f'Script field "{script_field_key}" not found.', status_code=404)

            raw_rec_id = _render_template(str(config.get('record_id') or '').strip(), **ctx)
            if raw_rec_id:
                target_rec = CustomRecord.objects.filter(
                    id=int(raw_rec_id), workspace=rule.workspace, table=table
                ).first()
            elif isinstance(record, CustomRecord) and record.table_id == table.id:
                target_rec = record
            else:
                target_rec = None

            if target_rec is None:
                raise CrmDomainError(
                    f'No target CustomRecord found for script "{script_field_key}".',
                    status_code=400,
                )
            if not user_has_object_right(acting_user, rule.workspace, table.object_key, 'read'):
                raise CrmDomainError(
                    f'Automation role lacks read access to "{table.object_key}".',
                    status_code=403,
                )
            if not user_can_see_record(acting_user, rule.workspace, target_rec):
                raise CrmDomainError(
                    f'Automation role cannot see target record #{target_rec.id}.',
                    status_code=403,
                )
            if not user_has_object_right(acting_user, rule.workspace, table.object_key, 'update'):
                raise CrmDomainError(
                    f'Automation role lacks update access to "{table.object_key}".',
                    status_code=403,
                )

            fields = list(table.fields.all().order_by('position', 'id'))
            result = evaluate_script_expression(
                rule.workspace,
                table,
                target_rec,
                script_field.script_expression,
                fields=fields,
                persist_writes=True,
                user=acting_user,
            )
            now_iso = timezone.now().isoformat()
            values = dict(target_rec.values or {})
            meta = dict(target_rec.script_meta or {})
            if result['ok']:
                prev_val = values.get(script_field.key)
                values[script_field.key] = result['value']
                for k, v in (result.get('self_writes') or {}).items():
                    values[k] = v
                meta[script_field.key] = {
                    'ok': True,
                    'error': '',
                    'duration_ms': result['duration_ms'],
                    'ran_at': now_iso,
                }
                target_rec.values = values
                target_rec.script_meta = meta
                target_rec.save(update_fields=['values', 'script_meta', 'updated_at'])
                record_audit_event(
                    workspace=rule.workspace,
                    object_type=table.object_key,
                    object_id=target_rec.id,
                    record_label=target_rec.primary_label or f'#{target_rec.id}',
                    action=AuditLog.ACTION_UPDATE,
                    field_name=script_field.key,
                    previous_value=prev_val,
                    new_value=result['value'],
                    actor_kind=AuditLog.ACTOR_KIND_SCRIPT,
                    actor_label=f'Automation:{rule.name}',
                    record_owner=target_rec.owner,
                    record_shared_role=target_rec.shared_role,
                )
                return {
                    'action_type': action_type,
                    'status': 'success',
                    'summary': f'Ran script "{script_field.key}" on #{target_rec.id}',
                    'error': '',
                    'duration_ms': int((time.monotonic() - start) * 1000),
                }
            meta[script_field.key] = {
                'ok': False,
                'error': result['error'],
                'duration_ms': result['duration_ms'],
                'ran_at': now_iso,
            }
            target_rec.script_meta = meta
            target_rec.save(update_fields=['script_meta', 'updated_at'])
            return {
                'action_type': action_type,
                'status': 'failed',
                'summary': f'Script "{script_field.key}" failed',
                'error': result['error'],
                'duration_ms': int((time.monotonic() - start) * 1000),
            }

        if action_type == 'run_agent':
            rendered_instruction = str(
                _render_template(config.get('instruction') or '', **ctx)
            ).strip()
            return execute_unattended_agent_action(
                rule=rule,
                config=config,
                acting_user=acting_user,
                record=record,
                object_key=object_key,
                execution=execution,
                rendered_instruction=rendered_instruction,
            )

        raise CrmDomainError(f'Unsupported action type "{action_type}".', status_code=400)

    except WebhookRefusedError as exc:
        return {
            'action_type': action_type,
            'status': 'refused',
            'summary': 'Webhook refused by SSRF policy',
            'error': str(exc),
            'duration_ms': int((time.monotonic() - start) * 1000),
        }
    except (WebhookDeliveryError, EmailDeliveryError, CrmDomainError, ValueError, TypeError) as exc:
        return {
            'action_type': action_type,
            'status': 'failed',
            'summary': f'{action_type} failed',
            'error': str(exc),
            'duration_ms': int((time.monotonic() - start) * 1000),
        }
    except Exception as exc:
        return {
            'action_type': action_type,
            'status': 'failed',
            'summary': f'{action_type} error',
            'error': str(exc),
            'duration_ms': int((time.monotonic() - start) * 1000),
        }


def execute_automation_rule(
    rule: AutomationRule,
    *,
    record=None,
    object_key: str = '',
    schedule_dedupe_key: str = '',
) -> AutomationExecution:
    from .seat_billing_service import WORKSPACE_UNPAID_MESSAGE, is_workspace_unpaid

    start = time.monotonic()
    now = timezone.now()
    record_label = _get_record_display_label(record, object_key) if record else ''

    if is_workspace_unpaid(rule.workspace):
        ex = AutomationExecution.objects.create(
            workspace=rule.workspace,
            rule=rule,
            triggered_at=now,
            trigger_type=rule.trigger_type,
            trigger_object_type=object_key,
            trigger_object_id=record.id if record else None,
            trigger_record_label=record_label,
            schedule_dedupe_key=schedule_dedupe_key,
            matched_branch=AutomationExecution.BRANCH_NONE,
            status=AutomationExecution.STATUS_REFUSED,
            action_results=[],
            error_message=WORKSPACE_UNPAID_MESSAGE,
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        AutomationRule.objects.filter(pk=rule.pk).update(
            last_run_at=now,
            last_run_status=ex.status,
            run_count=F('run_count') + 1,
        )
        return ex

    acting_user, refusal_reason = _resolve_acting_user(rule)
    if acting_user is None:
        ex = AutomationExecution.objects.create(
            workspace=rule.workspace,
            rule=rule,
            triggered_at=now,
            trigger_type=rule.trigger_type,
            trigger_object_type=object_key,
            trigger_object_id=record.id if record else None,
            trigger_record_label=record_label,
            schedule_dedupe_key=schedule_dedupe_key,
            matched_branch=AutomationExecution.BRANCH_NONE,
            status=AutomationExecution.STATUS_REFUSED,
            action_results=[],
            error_message=refusal_reason,
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        AutomationRule.objects.filter(pk=rule.pk).update(
            last_run_at=now,
            last_run_status=ex.status,
            run_count=F('run_count') + 1,
        )
        return ex

    # Enforce S2.4 visibility & object read right on triggering record if present.
    if record is not None and object_key and object_key != 'inventory_stock':
        if not user_has_object_right(acting_user, rule.workspace, object_key, 'read') or not user_can_see_record(
            acting_user, rule.workspace, record
        ):
            ex = AutomationExecution.objects.create(
                workspace=rule.workspace,
                rule=rule,
                triggered_at=now,
                trigger_type=rule.trigger_type,
                trigger_object_type=object_key,
                trigger_object_id=record.id,
                trigger_record_label=record_label,
                schedule_dedupe_key=schedule_dedupe_key,
                matched_branch=AutomationExecution.BRANCH_NONE,
                status=AutomationExecution.STATUS_REFUSED,
                action_results=[],
                error_message='Rule refused: bound role lacks visibility or read permission for the triggering record.',
                duration_ms=int((time.monotonic() - start) * 1000),
            )
            AutomationRule.objects.filter(pk=rule.pk).update(
                last_run_at=now,
                last_run_status=ex.status,
                run_count=F('run_count') + 1,
            )
            return ex

    matched = _evaluate_conditions(rule, record, object_key, acting_user)
    branch = AutomationExecution.BRANCH_IF if matched else AutomationExecution.BRANCH_ELSE
    actions = list(rule.if_actions if matched else rule.else_actions)

    ex = AutomationExecution.objects.create(
        workspace=rule.workspace,
        rule=rule,
        triggered_at=now,
        trigger_type=rule.trigger_type,
        trigger_object_type=object_key,
        trigger_object_id=record.id if record else None,
        trigger_record_label=record_label,
        schedule_dedupe_key=schedule_dedupe_key,
        matched_branch=branch,
        status=AutomationExecution.STATUS_SUCCESS,
    )

    action_results: list[dict] = []
    errors: list[str] = []
    agent_refusals: list[str] = []
    has_refusal = False
    has_failure = False
    has_success = False
    agent_step_consumed = False

    prev_depth = _get_depth()
    _set_depth(prev_depth + 1)
    try:
        for idx, action in enumerate(actions):
            if str(action.get('type') or '').strip().lower() == 'run_agent' and agent_step_consumed:
                res = {
                    'action_type': 'run_agent',
                    'status': 'skipped',
                    'summary': 'Skipped: only one unattended agent step may run per automation run.',
                    'error': '',
                    'duration_ms': 0,
                    'index': idx,
                }
                action_results.append(res)
                continue
            if str(action.get('type') or '').strip().lower() == 'run_agent':
                agent_step_consumed = True
            res = _execute_action(
                rule,
                action,
                acting_user=acting_user,
                record=record,
                object_key=object_key,
                execution=ex,
            )
            res['index'] = idx
            action_results.append(res)
            if res['status'] == 'refused':
                has_refusal = True
                if res.get('error'):
                    errors.append(res['error'])
                if res.get('refusal_reason'):
                    agent_refusals.append(res['refusal_reason'])
            elif res['status'] == 'failed':
                has_failure = True
                if res.get('error'):
                    errors.append(res['error'])
            elif res['status'] == 'skipped':
                continue
            else:
                has_success = True
    finally:
        _set_depth(prev_depth)

    if has_refusal and not has_success and not has_failure:
        final_status = AutomationExecution.STATUS_REFUSED
    elif (has_refusal or has_failure) and has_success:
        final_status = AutomationExecution.STATUS_PARTIAL_ERROR
    elif has_refusal:
        final_status = AutomationExecution.STATUS_REFUSED
    elif has_failure:
        final_status = AutomationExecution.STATUS_FAILED
    else:
        final_status = AutomationExecution.STATUS_SUCCESS

    ex.status = final_status
    ex.action_results = action_results
    ex.error_message = ' | '.join(errors)[:2000]
    ex.agent_refusal = ' | '.join(agent_refusals)[:2000]
    ex.duration_ms = int((time.monotonic() - start) * 1000)
    ex.save(update_fields=['status', 'action_results', 'error_message', 'agent_refusal', 'duration_ms'])

    AutomationRule.objects.filter(pk=rule.pk).update(
        last_run_at=now,
        last_run_status=final_status,
        run_count=F('run_count') + 1,
    )
    invalidate_workspace_cache(rule.workspace_id)
    return ex


def _field_changed_matches(rule: AutomationRule, changed_fields: set[str], previous_values: dict, record, object_key: str) -> bool:
    cfg = rule.trigger_config or {}
    field_key = str(cfg.get('field_key') or '').strip()
    if not field_key or field_key not in changed_fields:
        return False
    from_val = cfg.get('from_value')
    to_val = cfg.get('to_value')
    if from_val not in (None, ''):
        prev_actual = previous_values.get(field_key)
        if str(prev_actual if prev_actual is not None else '').strip().lower() != str(from_val).strip().lower():
            return False
    if to_val not in (None, ''):
        curr_actual = _get_record_field_value(record, object_key, field_key)
        if str(curr_actual if curr_actual is not None else '').strip().lower() != str(to_val).strip().lower():
            return False
    return True


def trigger_record_automations(
    workspace: Workspace,
    object_key: str,
    record,
    event: str,
    *,
    changed_fields: set[str] | None = None,
    previous_values: dict | None = None,
) -> None:
    """Synchronously evaluate matching record-triggered automations (never raises to caller)."""
    from .seat_billing_service import is_workspace_unpaid

    if _get_depth() >= MAX_AUTOMATION_DEPTH:
        return
    if workspace is None or record is None or not object_key:
        return
    if is_workspace_unpaid(workspace):
        return

    try:
        if event == 'created':
            trigger_types = [AutomationRule.TRIGGER_RECORD_CREATED]
        elif event == 'updated':
            trigger_types = [
                AutomationRule.TRIGGER_RECORD_UPDATED,
                AutomationRule.TRIGGER_FIELD_CHANGED,
            ]
        else:
            return

        rules = list(
            AutomationRule.objects.select_related('workspace', 'owner', 'run_as_role', 'shared_role')
            .filter(
                workspace=workspace,
                is_active=True,
                trigger_type__in=trigger_types,
                trigger_object_key=object_key,
            )
            .order_by('id')
        )
        changed = changed_fields or set()
        prev_vals = previous_values or {}
        for rule in rules:
            if rule.trigger_type == AutomationRule.TRIGGER_FIELD_CHANGED:
                if not _field_changed_matches(rule, changed, prev_vals, record, object_key):
                    continue
            execute_automation_rule(rule, record=record, object_key=object_key)
    except Exception:
        pass


def trigger_low_stock_automations(
    workspace: Workspace,
    stock: InventoryStock,
    *,
    prev_qty: Decimal,
    new_qty: Decimal,
) -> None:
    """Fire low_stock automations when stock crosses at or below reorder_level (or <= 0)."""
    from .seat_billing_service import is_workspace_unpaid

    if _get_depth() >= MAX_AUTOMATION_DEPTH:
        return
    if workspace is None or stock is None or not is_inventory_enabled(workspace):
        return
    if is_workspace_unpaid(workspace):
        return

    try:
        reorder = stock.reorder_level or Decimal('0')
        crossed_reorder = reorder > 0 and prev_qty > reorder and new_qty <= reorder
        crossed_zero = prev_qty > 0 and new_qty <= 0
        if not (crossed_reorder or crossed_zero):
            return

        rules = list(
            AutomationRule.objects.select_related('workspace', 'owner', 'run_as_role', 'shared_role')
            .filter(
                workspace=workspace,
                is_active=True,
                trigger_type=AutomationRule.TRIGGER_LOW_STOCK,
            )
            .order_by('id')
        )
        for rule in rules:
            cfg = rule.trigger_config or {}
            wh_id = cfg.get('warehouse_id')
            prod_id = cfg.get('product_id')
            if wh_id and int(wh_id) != stock.warehouse_id:
                continue
            if prod_id and int(prod_id) != stock.product_id:
                continue
            execute_automation_rule(rule, record=stock, object_key='inventory_stock')
    except Exception:
        pass


def _extract_date_from_value(val) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str) and val.strip():
        text = val.strip()[:10]
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    return None


def run_scheduled_automations(
    *,
    workspace: Workspace | None = None,
    as_of_date: date | None = None,
) -> dict:
    """Run all due date_offset and daily_schedule automations with daily deduplication."""
    target_date = as_of_date or timezone.localdate()
    rules_qs = AutomationRule.objects.select_related(
        'workspace', 'owner', 'run_as_role', 'shared_role'
    ).filter(
        is_active=True,
        trigger_type__in=[
            AutomationRule.TRIGGER_DATE_OFFSET,
            AutomationRule.TRIGGER_DAILY_SCHEDULE,
        ],
    )
    if workspace is not None:
        rules_qs = rules_qs.filter(workspace=workspace)

    executed = 0
    skipped = 0
    unpaid_workspaces_cache: dict[int, bool] = {}

    from .seat_billing_service import is_workspace_unpaid

    for rule in rules_qs.order_by('id'):
        ws_id = rule.workspace_id
        if ws_id not in unpaid_workspaces_cache:
            unpaid_workspaces_cache[ws_id] = is_workspace_unpaid(rule.workspace)
        if unpaid_workspaces_cache[ws_id]:
            skipped += 1
            continue
        if rule.trigger_type == AutomationRule.TRIGGER_DAILY_SCHEDULE:
            dedupe_key = f'daily:{target_date.isoformat()}'
            if AutomationExecution.objects.filter(rule=rule, schedule_dedupe_key=dedupe_key).exists():
                skipped += 1
                continue
            execute_automation_rule(
                rule,
                record=None,
                object_key=rule.trigger_object_key or '',
                schedule_dedupe_key=dedupe_key,
            )
            executed += 1
            continue

        # date_offset trigger
        cfg = rule.trigger_config or {}
        field_key = str(cfg.get('field_key') or '').strip()
        try:
            offset_days = int(cfg.get('offset_days', 0))
        except (TypeError, ValueError):
            continue
        # record_date + offset_days == target_date  <=>  record_date == target_date - offset_days
        match_date = target_date - timedelta(days=offset_days)
        obj_key = rule.trigger_object_key

        if obj_key in STARTER_MODEL_BY_KEY:
            model_cls = STARTER_MODEL_BY_KEY[obj_key]
            records = list(model_cls.objects.filter(workspace=rule.workspace))
        else:
            table = CustomTable.objects.filter(workspace=rule.workspace, object_key=obj_key).first()
            if table is None:
                continue
            records = list(CustomRecord.objects.filter(workspace=rule.workspace, table=table))

        for rec in records:
            raw_val = _get_record_field_value(rec, obj_key, field_key)
            rec_date = _extract_date_from_value(raw_val)
            if rec_date != match_date:
                continue
            dedupe_key = f'date_offset:{target_date.isoformat()}:{obj_key}:{rec.id}'
            if AutomationExecution.objects.filter(rule=rule, schedule_dedupe_key=dedupe_key).exists():
                skipped += 1
                continue
            execute_automation_rule(
                rule,
                record=rec,
                object_key=obj_key,
                schedule_dedupe_key=dedupe_key,
            )
            executed += 1

    return {
        'as_of': target_date.isoformat(),
        'executed': executed,
        'skipped': skipped,
    }


def list_automation_target_records(workspace: Workspace, user, rule_id: int, limit: int = 40) -> dict:
    """Return recent visible records matching a rule's trigger_object_key for manual 'Run once'."""
    rule = AutomationRule.objects.filter(id=rule_id, workspace=workspace).first()
    if rule is None or not user_can_see_record(user, workspace, rule):
        raise CrmDomainError('Automation rule not found.', status_code=404)

    obj_key = (rule.trigger_object_key or '').strip()
    if not obj_key:
        return {'object_key': '', 'records': []}

    records_out: list[dict] = []
    if obj_key in STARTER_MODEL_BY_KEY:
        if user_has_object_right(user, workspace, obj_key, 'read'):
            vis_q = build_record_visibility_q(user, workspace)
            qs = STARTER_MODEL_BY_KEY[obj_key].objects.filter(vis_q, workspace=workspace).order_by('-id')[:limit]
            for rec in qs:
                records_out.append({
                    'id': rec.id,
                    'label': _get_record_display_label(rec, obj_key),
                })
    elif obj_key == 'inventory_stock':
        qs = InventoryStock.objects.select_related('product', 'warehouse').filter(workspace=workspace).order_by('-id')[:limit]
        for rec in qs:
            records_out.append({
                'id': rec.id,
                'label': _get_record_display_label(rec, obj_key),
            })
    else:
        table = CustomTable.objects.filter(workspace=workspace, object_key=obj_key).first()
        if table and user_has_object_right(user, workspace, obj_key, 'read'):
            vis_q = build_record_visibility_q(user, workspace)
            qs = CustomRecord.objects.filter(vis_q, workspace=workspace, table=table).order_by('-id')[:limit]
            for rec in qs:
                records_out.append({
                    'id': rec.id,
                    'label': _get_record_display_label(rec, obj_key),
                })

    return {'object_key': obj_key, 'records': records_out}


def run_rule_manually(workspace: Workspace, user, rule_id: int, payload: dict | None = None) -> dict:
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    require_automations_switch(user, workspace)
    rule = AutomationRule.objects.select_related(
        'workspace', 'owner', 'run_as_role', 'shared_role'
    ).filter(id=rule_id, workspace=workspace).first()
    if rule is None or not user_can_see_record(user, workspace, rule):
        raise CrmDomainError('Automation rule not found.', status_code=404)
    if _rule_contains_agent_action(rule):
        require_unattended_agent_switch(user, workspace)
    if not rule.is_active:
        raise CrmDomainError('Switched-off rules cannot be run.', status_code=400)

    payload = payload or {}
    record = None
    obj_key = rule.trigger_object_key or ''
    raw_record_id = payload.get('record_id')

    if raw_record_id:
        try:
            rec_id = int(raw_record_id)
        except (TypeError, ValueError) as exc:
            raise CrmDomainError('record_id must be an integer.', status_code=400) from exc
        if obj_key in STARTER_MODEL_BY_KEY:
            record = STARTER_MODEL_BY_KEY[obj_key].objects.filter(id=rec_id, workspace=workspace).first()
        elif obj_key == 'inventory_stock':
            record = InventoryStock.objects.filter(id=rec_id, workspace=workspace).first()
        elif obj_key:
            table = CustomTable.objects.filter(workspace=workspace, object_key=obj_key).first()
            if table:
                record = CustomRecord.objects.filter(id=rec_id, workspace=workspace, table=table).first()
        if record is None or not user_can_see_record(user, workspace, record):
            raise CrmDomainError('Target record not found.', status_code=404)
    elif obj_key and rule.trigger_type != AutomationRule.TRIGGER_DAILY_SCHEDULE:
        if obj_key in STARTER_MODEL_BY_KEY:
            qs = STARTER_MODEL_BY_KEY[obj_key].objects.filter(workspace=workspace).order_by('-id')
            record = next((r for r in qs[:25] if user_can_see_record(user, workspace, r)), None)
        elif obj_key == 'inventory_stock':
            record = InventoryStock.objects.filter(workspace=workspace).order_by('-id').first()
        else:
            table = CustomTable.objects.filter(workspace=workspace, object_key=obj_key).first()
            if table:
                qs = CustomRecord.objects.filter(workspace=workspace, table=table).order_by('-id')
                record = next((r for r in qs[:25] if user_can_see_record(user, workspace, r)), None)

    execution = execute_automation_rule(rule, record=record, object_key=obj_key)
    return {'execution': serialize_automation_execution(execution)}
