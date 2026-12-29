"""AI workspace setup advisor service (S7.4).

Supports plain-language, multi-turn business-type, catalog table, and Contact label
recommendations during onboarding (/signup) and inside a workspace (Dashboard banner,
Settings -> Packs, and Jojo workspace modal).

Strictly guarantees:
- Fail-closed behavior when AI_PROVIDER, AI_API_KEY, or AI_MODEL is missing (HTTP 503).
- No packs, tables, or labels are modified until a permitted user explicitly confirms.
- Non-Owners without pack-management permission can preview read-only (can_apply=False)
  and receive HTTP 403 if they attempt to apply recommendations.
- Primary business-type switches leave existing workspace roles completely untouched.
- Core tables cannot be turned off (HTTP 400); non-empty pack tables cannot be turned off (HTTP 409).
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from ..catalog import (
    ALL_OBJECTS,
    BUSINESS_TYPES,
    BUSINESS_TYPES_BY_KEY,
    CATALOG_OBJECTS,
    CONTACT_LABEL_PRESETS,
    CORE_OBJECT_KEYS,
    CORE_OBJECTS,
    OBJECTS_BY_KEY,
)
from ..helpers.crm_errors import CrmDomainError
from ..integrations.ai_provider import (
    AIProviderError,
    AIProviderNotConfiguredError,
    ensure_ai_provider_configured,
    generate_structured_json,
)
from ..models import AIAssistRun, AuditLog, Workspace, WorkspacePack, WorkspaceTable
from .audit_service import record_audit_event
from .catalog_service import (
    CatalogError,
    enable_pack_for_workspace,
    ensure_workspace_catalog,
    get_workspace_table_record_counts,
    pluralize_contact_label,
    serialize_workspace_catalog_summary,
    serialize_workspace_packs_detail,
    set_workspace_table_enabled,
    switch_primary_business_type,
)
from .role_service import user_can_manage_workspace_catalog

MAX_DESCRIPTION_LENGTH = 2000
MAX_HISTORY_TURNS = 8
MAX_HISTORY_TEXT_LENGTH = 800
MAX_CONTACT_LABEL_LENGTH = 80

SUGGESTED_CONTACT_LABELS: tuple[str, ...] = (
    'Contact',
    'Patient',
    'Student',
    'Student or Guardian',
    'Donor',
    'Donor or Member',
    'Member',
    'Client',
    'Guest',
    'Customer',
)

SETUP_ADVISOR_SYSTEM_PROMPT = (
    'You are Jojo, the AI workspace setup advisor for jojoCRM (built for businesses in Ghana). '
    'Based on the user\'s plain-language description of their business operations and any follow-up '
    'refinements in conversation_history, recommend the single best starter business_type from the '
    '20 business_types provided, the best Contact screen label (e.g., Contact, Patient, Student, '
    'Student or Guardian, Donor, Member, Donor or Member, Client), the catalog tables they should '
    'enable (with plain-language reasons), and optional catalog tables they can leave turned off '
    '(with plain-language reasons why they are not needed yet).\n'
    'Rules:\n'
    '- Use ONLY exact business_type keys from the provided business_types list.\n'
    '- Use ONLY exact table keys from the provided catalog_objects list for recommended_tables and optional_tables_off.\n'
    '- Never include core tables (account, contact, activity, file, tag) in optional_tables_off.\n'
    '- Explain clearly in plain language—no jargon and no emojis.\n'
    '- If existing workspace tables hold records (record_count > 0), note that they must stay turned on.\n'
    '- Respond ONLY with a valid JSON object matching:\n'
    '{\n'
    '  "summary": string,\n'
    '  "recommended_business_type": {"key": string, "reason": string},\n'
    '  "recommended_contact_label": {"label": string, "reason": string},\n'
    '  "recommended_tables": [{"key": string, "reason": string}],\n'
    '  "optional_tables_off": [{"key": string, "reason": string}],\n'
    '  "follow_up_questions": [string]\n'
    '}'
)


def _clean_text(value: Any, max_len: int = 500) -> str:
    return ' '.join(str(value or '').strip().split())[:max_len]


def _public_rate_limit_check(client_ip: str) -> None:
    limit = int(getattr(settings, 'AI_SETUP_ADVISOR_PUBLIC_RATE_LIMIT_PER_MINUTE', 10) or 10)
    ip_key = (client_ip or 'unknown').replace(':', '_')
    bucket_key = f'jojo:setup_advisor_rl:{ip_key}:{timezone.now().strftime("%Y%m%d%H%M")}'
    try:
        added = cache.add(bucket_key, 1, timeout=65)
        if not added:
            count = cache.incr(bucket_key)
            if count > limit:
                raise CrmDomainError(
                    f'Rate limit reached ({limit} setup advisor requests per minute). Please wait a moment and try again.',
                    status_code=429,
                )
    except CrmDomainError:
        raise
    except Exception:
        return


def _sanitize_conversation_history(raw_history: Any) -> list[dict[str, str]]:
    if not isinstance(raw_history, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw_history[-MAX_HISTORY_TURNS:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get('role') or '').strip().lower()
        if role not in ('user', 'assistant'):
            continue
        content = _clean_text(item.get('content'), MAX_HISTORY_TEXT_LENGTH)
        if not content:
            continue
        cleaned.append({'role': role, 'content': content})
    return cleaned


def _build_catalog_context() -> dict[str, Any]:
    return {
        'core_objects': [
            {'key': obj.key, 'label': obj.label, 'description': obj.description}
            for obj in CORE_OBJECTS
        ],
        'catalog_objects': [
            {'key': obj.key, 'label': obj.label, 'description': obj.description}
            for obj in CATALOG_OBJECTS
        ],
        'contact_label_presets': list(CONTACT_LABEL_PRESETS),
        'suggested_contact_labels': list(SUGGESTED_CONTACT_LABELS),
        'business_types': [
            {
                'key': bt.key,
                'label': bt.label,
                'description': bt.description,
                'default_contact_label': bt.default_contact_label,
                'pack_objects': list(bt.pack_objects),
            }
            for bt in BUSINESS_TYPES
        ],
    }


def _build_workspace_state_context(workspace: Workspace) -> tuple[dict[str, Any], dict[str, bool], dict[str, int]]:
    ensure_workspace_catalog(workspace)
    packs = list(WorkspacePack.objects.filter(workspace=workspace).order_by('-is_primary', 'id'))
    tables_by_key = {
        row.object_key: row
        for row in WorkspaceTable.objects.filter(workspace=workspace)
    }
    record_counts = get_workspace_table_record_counts(workspace)

    enabled_map: dict[str, bool] = {}
    for obj in ALL_OBJECTS:
        row = tables_by_key.get(obj.key)
        enabled_map[obj.key] = bool(obj.is_core or (row is not None and row.is_enabled))

    state = {
        'workspace_name': workspace.name,
        'current_business_type': workspace.business_type,
        'current_business_type_label': workspace.business_type_label,
        'current_contact_label': (workspace.contact_label or 'Contact').strip() or 'Contact',
        'enabled_packs': [p.pack_key for p in packs],
        'enabled_table_keys': [k for k, on in enabled_map.items() if on],
        'disabled_table_keys': [k for k, on in enabled_map.items() if not on],
        'tables_with_records': {
            k: cnt for k, cnt in record_counts.items() if cnt > 0 and k not in CORE_OBJECT_KEYS
        },
    }
    return state, enabled_map, record_counts


def _normalize_recommendation(
    raw_data: dict[str, Any],
    *,
    workspace: Workspace | None = None,
    enabled_map: dict[str, bool] | None = None,
    record_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    raw_bt = raw_data.get('recommended_business_type')
    bt_key = ''
    bt_reason = ''
    if isinstance(raw_bt, dict):
        bt_key = str(raw_bt.get('key') or '').strip().lower()
        bt_reason = _clean_text(raw_bt.get('reason'), 400)
    elif isinstance(raw_bt, str):
        bt_key = raw_bt.strip().lower()

    bt = BUSINESS_TYPES_BY_KEY.get(bt_key)
    if bt is None:
        fallback_key = workspace.business_type if workspace else 'general_services'
        bt = BUSINESS_TYPES_BY_KEY.get(fallback_key) or BUSINESS_TYPES[0]
        if not bt_reason:
            bt_reason = bt.description

    current_bt_key = workspace.business_type if workspace else ''
    current_contact_label = ((workspace.contact_label or 'Contact').strip() if workspace else 'Contact') or 'Contact'

    raw_label = raw_data.get('recommended_contact_label')
    contact_label = ''
    contact_reason = ''
    if isinstance(raw_label, dict):
        contact_label = _clean_text(raw_label.get('label'), MAX_CONTACT_LABEL_LENGTH)
        contact_reason = _clean_text(raw_label.get('reason'), 300)
    elif isinstance(raw_label, str):
        contact_label = _clean_text(raw_label, MAX_CONTACT_LABEL_LENGTH)
    if not contact_label:
        contact_label = bt.default_contact_label
    if not contact_reason:
        contact_reason = (
            f'Uses "{contact_label}" as the screen label for people across your workspace.'
            if contact_label != 'Contact'
            else 'Standard "Contact" label fits general customer and partner relationships.'
        )

    pack_set = set(bt.pack_objects)
    seen_rec: set[str] = set()
    recommended_tables: list[dict[str, Any]] = []
    raw_rec_tables = raw_data.get('recommended_tables')
    if isinstance(raw_rec_tables, list):
        for entry in raw_rec_tables:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get('key') or '').strip().lower()
            spec = OBJECTS_BY_KEY.get(key)
            if spec is None or spec.is_core or key in seen_rec:
                continue
            seen_rec.add(key)
            reason = _clean_text(entry.get('reason'), 300) or spec.description
            currently_enabled = bool(enabled_map.get(key, False)) if enabled_map is not None else (key in pack_set)
            recommended_tables.append({
                'key': key,
                'label': spec.label,
                'plural_label': spec.plural_label,
                'description': spec.description,
                'reason': reason,
                'is_core': False,
                'in_recommended_pack': key in pack_set,
                'currently_enabled': currently_enabled,
                'record_count': int((record_counts or {}).get(key, 0)),
            })

    # Ensure core recommended pack items aren't accidentally dropped if the model omitted them
    if not recommended_tables:
        for key in bt.pack_objects:
            spec = OBJECTS_BY_KEY[key]
            seen_rec.add(key)
            recommended_tables.append({
                'key': key,
                'label': spec.label,
                'plural_label': spec.plural_label,
                'description': spec.description,
                'reason': spec.description,
                'is_core': False,
                'in_recommended_pack': True,
                'currently_enabled': bool(enabled_map.get(key, False)) if enabled_map is not None else True,
                'record_count': int((record_counts or {}).get(key, 0)),
            })

    seen_off: set[str] = set()
    optional_tables_off: list[dict[str, Any]] = []
    raw_off_tables = raw_data.get('optional_tables_off')
    if isinstance(raw_off_tables, list):
        for entry in raw_off_tables:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get('key') or '').strip().lower()
            spec = OBJECTS_BY_KEY.get(key)
            if spec is None or spec.is_core or key in seen_rec or key in seen_off:
                continue
            seen_off.add(key)
            rec_count = int((record_counts or {}).get(key, 0))
            currently_enabled = bool(enabled_map.get(key, False)) if enabled_map is not None else (key in pack_set)
            reason = _clean_text(entry.get('reason'), 300) or f'{spec.label} is optional for this business right now.'
            optional_tables_off.append({
                'key': key,
                'label': spec.label,
                'plural_label': spec.plural_label,
                'description': spec.description,
                'reason': reason,
                'currently_enabled': currently_enabled,
                'in_recommended_pack': key in pack_set,
                'record_count': rec_count,
                'can_disable': bool(currently_enabled and rec_count == 0) if workspace else True,
            })

    follow_ups = []
    raw_follow_ups = raw_data.get('follow_up_questions')
    if isinstance(raw_follow_ups, list):
        for item in raw_follow_ups[:4]:
            cleaned_q = _clean_text(item, 220)
            if cleaned_q:
                follow_ups.append(cleaned_q)

    summary = _clean_text(raw_data.get('summary'), 700)
    if not summary:
        summary = (
            f'Recommended starter setup: {bt.label} with Contact labeled as "{contact_label}".'
        )

    return {
        'summary': summary,
        'recommended_business_type': {
            'key': bt.key,
            'label': bt.label,
            'description': bt.description,
            'reason': bt_reason,
            'default_contact_label': bt.default_contact_label,
            'pack_object_keys': list(bt.pack_objects),
            'is_current_primary': bool(workspace and bt.key == current_bt_key),
        },
        'recommended_contact_label': {
            'label': contact_label,
            'plural_label': pluralize_contact_label(contact_label),
            'reason': contact_reason,
            'is_current': bool(workspace and contact_label.lower() == current_contact_label.lower()),
        },
        'recommended_tables': recommended_tables,
        'optional_tables_off': optional_tables_off,
        'follow_up_questions': follow_ups,
    }


def _call_setup_advisor_llm(
    *,
    description: str,
    conversation_history: list[dict[str, str]],
    workspace: Workspace | None = None,
) -> tuple[dict[str, Any], str, str]:
    try:
        ensure_ai_provider_configured()
    except AIProviderNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc

    user_payload: dict[str, Any] = {
        'business_description': description,
        'conversation_history': conversation_history,
        'catalog': _build_catalog_context(),
    }
    if workspace is not None:
        ws_state, _, _ = _build_workspace_state_context(workspace)
        user_payload['current_workspace'] = ws_state

    try:
        ai_resp = generate_structured_json(
            system_instruction=SETUP_ADVISOR_SYSTEM_PROMPT,
            user_payload=user_payload,
            temperature=0.2,
            max_output_tokens=2048,
        )
    except AIProviderNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except AIProviderError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    return ai_resp['data'], ai_resp['provider'], ai_resp['model']


def run_public_setup_advisor(client_ip: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Run an unauthenticated onboarding setup advisor recommendation (rate-limited)."""
    _public_rate_limit_check(client_ip)
    description = _clean_text(payload.get('description'), MAX_DESCRIPTION_LENGTH)
    if not description:
        raise CrmDomainError('Describe your business operations so Jojo can recommend a setup.', status_code=400)

    history = _sanitize_conversation_history(payload.get('conversation_history'))
    raw_data, provider, model = _call_setup_advisor_llm(
        description=description,
        conversation_history=history,
        workspace=None,
    )
    recommendation = _normalize_recommendation(raw_data, workspace=None)
    return {
        'provider': provider,
        'model': model,
        'recommendation': recommendation,
    }


def build_workspace_setup_advisor_run(
    workspace: Workspace,
    user,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build a workspace AIAssistRun payload for workspace_setup_advisor without mutating workspace state."""
    description = _clean_text(payload.get('description'), MAX_DESCRIPTION_LENGTH)
    if not description:
        raise CrmDomainError('Describe your business operations so Jojo can recommend a setup.', status_code=400)

    history = _sanitize_conversation_history(payload.get('conversation_history'))
    raw_data, provider, model = _call_setup_advisor_llm(
        description=description,
        conversation_history=history,
        workspace=workspace,
    )
    _ws_state, enabled_map, record_counts = _build_workspace_state_context(workspace)
    recommendation = _normalize_recommendation(
        raw_data,
        workspace=workspace,
        enabled_map=enabled_map,
        record_counts=record_counts,
    )

    can_apply = user_can_manage_workspace_catalog(user, workspace)
    rec_bt = recommendation['recommended_business_type']
    rec_label = recommendation['recommended_contact_label']

    default_enable_keys = [
        tbl['key']
        for tbl in recommendation['recommended_tables']
        if not tbl['currently_enabled']
    ]
    default_disable_keys = [
        tbl['key']
        for tbl in recommendation['optional_tables_off']
        if tbl['currently_enabled'] and tbl['can_disable']
    ]

    result = {
        **recommendation,
        'can_apply': can_apply,
        'current_business_type': workspace.business_type,
        'current_business_type_label': workspace.business_type_label,
        'current_contact_label': (workspace.contact_label or 'Contact').strip() or 'Contact',
    }

    proposed_action: dict[str, Any] = {}
    status = AIAssistRun.STATUS_COMPLETED
    if can_apply:
        proposed_action = {
            'kind': 'apply_workspace_setup',
            'recommended_business_type_key': rec_bt['key'],
            'recommended_business_type_label': rec_bt['label'],
            'switch_primary_default': not rec_bt['is_current_primary'],
            'recommended_contact_label': rec_label['label'],
            'apply_contact_label_default': not rec_label['is_current'],
            'recommended_table_keys': [t['key'] for t in recommendation['recommended_tables']],
            'default_enable_table_keys': default_enable_keys,
            'optional_off_table_keys': [t['key'] for t in recommendation['optional_tables_off']],
            'default_disable_table_keys': default_disable_keys,
        }
        status = AIAssistRun.STATUS_PENDING_CONFIRMATION

    input_summary = {
        'description': description,
        'history_turns': len(history),
        'can_apply': can_apply,
    }
    meta = {
        'provider': provider,
        'model': model,
        'object_key': 'workspace',
        'record_id': workspace.id,
        'record_label': workspace.name,
    }
    return status, input_summary, result, proposed_action, meta


def apply_workspace_setup_recommendations(
    workspace: Workspace,
    user,
    proposed_action: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply ONLY the explicitly confirmed setup advisor selections inside transaction.atomic()."""
    if not user_can_manage_workspace_catalog(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner or a role permitted to manage packs and tables can apply setup recommendations.',
            status_code=403,
        )

    ov = overrides or {}
    should_switch_primary = bool(ov.get('switch_primary_business_type', False))
    target_bt_key = str(
        ov.get('business_type_key')
        or proposed_action.get('recommended_business_type_key')
        or ''
    ).strip().lower()
    enable_pack_key = str(ov.get('enable_pack_key') or '').strip().lower()

    raw_enable_keys = ov.get('enable_table_keys')
    if raw_enable_keys is None:
        enable_table_keys = list(proposed_action.get('default_enable_table_keys') or [])
    elif isinstance(raw_enable_keys, list):
        enable_table_keys = [str(k).strip().lower() for k in raw_enable_keys if str(k).strip()]
    else:
        raise CrmDomainError('enable_table_keys must be a list of table keys.', status_code=400)

    raw_disable_keys = ov.get('disable_table_keys')
    if raw_disable_keys is None:
        disable_table_keys = list(proposed_action.get('default_disable_table_keys') or [])
    elif isinstance(raw_disable_keys, list):
        disable_table_keys = [str(k).strip().lower() for k in raw_disable_keys if str(k).strip()]
    else:
        raise CrmDomainError('disable_table_keys must be a list of table keys.', status_code=400)

    # Deduplicate and avoid conflicting enable/disable of the same table
    enable_set = {k for k in enable_table_keys if k in OBJECTS_BY_KEY}
    disable_list = [k for k in dict.fromkeys(disable_table_keys) if k not in enable_set]

    for key in enable_table_keys:
        if key not in OBJECTS_BY_KEY:
            raise CrmDomainError(f'Unknown catalog table "{key}".', status_code=400)
    for key in disable_list:
        spec = OBJECTS_BY_KEY.get(key)
        if spec is None:
            raise CrmDomainError(f'Unknown catalog table "{key}".', status_code=400)
        if spec.is_core:
            raise CrmDomainError(
                f'{spec.label} is a core table and cannot be turned off.',
                status_code=400,
            )

    apply_contact_label = bool(ov.get('apply_contact_label', False))
    next_contact_label = None
    if apply_contact_label or (
        'apply_contact_label' not in ov
        and 'contact_label' in ov
        and ov.get('contact_label') is not None
    ):
        raw_cl = ov.get('contact_label')
        if raw_cl is None:
            raw_cl = proposed_action.get('recommended_contact_label')
        cleaned_cl = _clean_text(raw_cl, MAX_CONTACT_LABEL_LENGTH)
        if not cleaned_cl:
            raise CrmDomainError('Contact label cannot be empty.', status_code=400)
        next_contact_label = cleaned_cl

    applied_changes: list[str] = []
    enabled_tables: list[str] = []
    disabled_tables: list[str] = []
    switched_primary_to = ''
    updated_contact_label = ''

    try:
        with transaction.atomic():
            if should_switch_primary and target_bt_key:
                # Only enable the full pack if caller explicitly asked; otherwise apply checked tables cleanly
                enable_full_pack = bool(ov.get('enable_full_recommended_pack', False))
                sw_res = switch_primary_business_type(
                    workspace,
                    target_bt_key,
                    enable_pack_tables=enable_full_pack,
                    actor_user=user,
                )
                if sw_res['changed_primary']:
                    switched_primary_to = sw_res['business_type'].label
                    applied_changes.append(f"Primary business type set to {sw_res['business_type'].label}")
                enabled_tables.extend(sw_res['newly_enabled_keys'])
            elif enable_pack_key:
                pack_res = enable_pack_for_workspace(workspace, enable_pack_key, actor_user=user)
                if pack_res['newly_enabled_keys']:
                    enabled_tables.extend(pack_res['newly_enabled_keys'])
                    applied_changes.append(f"Enabled {pack_res['business_type'].label} pack")

            for key in sorted(enable_set):
                res = set_workspace_table_enabled(workspace, key, enabled=True, actor_user=user)
                if res['changed'] and key not in enabled_tables:
                    enabled_tables.append(key)

            for key in disable_list:
                res = set_workspace_table_enabled(workspace, key, enabled=False, actor_user=user)
                if res['changed']:
                    disabled_tables.append(key)

            if enabled_tables:
                applied_changes.append(f'Turned on {len(enabled_tables)} table(s)')
            if disabled_tables:
                applied_changes.append(f'Turned off {len(disabled_tables)} empty table(s)')

            locked_ws = Workspace.objects.select_for_update().get(pk=workspace.pk)
            ws_updates: list[str] = []
            if next_contact_label and next_contact_label != locked_ws.contact_label:
                prev_cl = locked_ws.contact_label
                locked_ws.contact_label = next_contact_label
                ws_updates.append('contact_label')
                updated_contact_label = next_contact_label
                applied_changes.append(f'Contact label updated to "{next_contact_label}"')
                record_audit_event(
                    workspace=locked_ws,
                    object_type='workspace',
                    object_id=locked_ws.id,
                    record_label=locked_ws.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='contact_label',
                    previous_value=prev_cl,
                    new_value=next_contact_label,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                )

            if locked_ws.setup_advisor_dismissed_at is None:
                locked_ws.setup_advisor_dismissed_at = timezone.now()
                ws_updates.append('setup_advisor_dismissed_at')

            if ws_updates:
                locked_ws.save(update_fields=ws_updates)
                workspace.contact_label = locked_ws.contact_label
                workspace.setup_advisor_dismissed_at = locked_ws.setup_advisor_dismissed_at
    except CatalogError as exc:
        raise CrmDomainError(exc.message, status_code=exc.status_code) from exc

    packs_detail = serialize_workspace_packs_detail(workspace)
    workspace_summary = serialize_workspace_catalog_summary(workspace)
    message = (
        'Applied setup recommendations: ' + '; '.join(applied_changes) + '.'
        if applied_changes
        else 'No pack, table, or label changes were needed.'
    )

    return {
        'action': 'workspace_setup_applied',
        'message': message,
        'switched_primary_to': switched_primary_to,
        'updated_contact_label': updated_contact_label,
        'enabled_tables': enabled_tables,
        'disabled_tables': disabled_tables,
        'workspace': {
            'name': workspace.name,
            'slug': workspace.slug,
            **workspace_summary,
        },
        'packs_detail': packs_detail,
    }


def validate_signup_advisor_overrides(payload: dict[str, Any], business_type_def) -> dict[str, Any]:
    """Validate optional setup-advisor overrides passed to POST /api/v1/signup/."""
    contact_label = business_type_def.default_contact_label
    raw_cl = payload.get('contact_label')
    if raw_cl is not None:
        if not isinstance(raw_cl, str) or not raw_cl.strip():
            raise CatalogError('Contact label cannot be empty.', status_code=400)
        contact_label = _clean_text(raw_cl, MAX_CONTACT_LABEL_LENGTH)

    enable_keys: list[str] = []
    raw_enable = payload.get('enable_table_keys')
    if raw_enable is not None:
        if not isinstance(raw_enable, list):
            raise CatalogError('enable_table_keys must be a list of table keys.', status_code=400)
        for raw_k in raw_enable:
            key = str(raw_k or '').strip().lower()
            spec = OBJECTS_BY_KEY.get(key)
            if spec is None:
                raise CatalogError(f'Unknown catalog table "{key}".', status_code=400)
            if not spec.is_core and key not in enable_keys:
                enable_keys.append(key)

    disable_keys: list[str] = []
    raw_disable = payload.get('disable_table_keys')
    if raw_disable is not None:
        if not isinstance(raw_disable, list):
            raise CatalogError('disable_table_keys must be a list of table keys.', status_code=400)
        for raw_k in raw_disable:
            key = str(raw_k or '').strip().lower()
            spec = OBJECTS_BY_KEY.get(key)
            if spec is None:
                raise CatalogError(f'Unknown catalog table "{key}".', status_code=400)
            if spec.is_core:
                raise CatalogError(
                    f'{spec.label} is a core table and cannot be turned off.',
                    status_code=400,
                )
            if key not in enable_keys and key not in disable_keys:
                disable_keys.append(key)

    setup_advisor_applied = bool(payload.get('setup_advisor_applied') is True)
    return {
        'contact_label': contact_label,
        'enable_table_keys': enable_keys,
        'disable_table_keys': disable_keys,
        'setup_advisor_applied': setup_advisor_applied,
    }
