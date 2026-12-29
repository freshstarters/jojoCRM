"""Jojo conversational chat thread & hybrid intent routing service (S7.8).

Strictly guarantees:
- Caller-private AIConversation / AIConversationMessage threads scoped to (workspace, user).
- Strict server-side S2.4 permission re-validation on every follow-up turn: prior turns
  referencing tables or records the caller can no longer read are redacted/dropped from
  LLM context (and redacted on read), and pinned context is validated fresh against S2.4.
- Full hybrid intent routing (natural-language routing across workspace Q&A, Paste to
  record, Duplicates, Setup advisor, and record-level assists with interactive candidate
  disambiguation on ambiguous matches) alongside explicit composer modes.
- Zero autonomous edits or sends: mutating/sending assists always create an
  AIAssistRun(status='pending_confirmation') requiring explicit Confirm/Decline.
- Earlier pending confirmation cards stay pending while users ask follow-up questions.
- Fail-closed HTTP 503 when AI_PROVIDER, AI_API_KEY, or AI_MODEL is missing.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Count, Q
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.ai_provider import (
    AIProviderNotConfiguredError,
    ensure_ai_provider_configured,
)
from ..models import AIAssistRun, AIConversation, AIConversationMessage, Workspace
from .ai_assist_service import (
    MAX_CHAT_HISTORY_TEXT_LENGTH,
    MAX_CHAT_HISTORY_TURNS,
    MAX_PASTE_TEXT_LENGTH,
    _call_jojo,
    _fetch_visible_record_detail,
    _get_enabled_table_keys,
    _get_paste_target_objects,
    _is_readable,
    _object_label,
    _rate_limit_check,
    _serialize_run,
    get_ai_assists_overview,
    run_ai_assist,
)
from .crm_service import list_crm_records, resolve_object_key
from .custom_table_service import list_custom_records
from .subscription_service import list_subscriptions

MAX_CONVERSATIONS_LIST = 40
MAX_CANDIDATES = 6
MAX_TITLE_LENGTH = 120
REDACTED_MESSAGE_TEXT = '[Previous message omitted because your current permissions no longer grant access to those records.]'

RECORD_LEVEL_ASSISTS: frozenset[str] = frozenset({
    AIAssistRun.ASSIST_RECORD_SUMMARY,
    AIAssistRun.ASSIST_CONTRACT_SUMMARY,
    AIAssistRun.ASSIST_FOLLOW_UP_DRAFT,
    AIAssistRun.ASSIST_TICKET_REPLY_DRAFT,
    AIAssistRun.ASSIST_DEAL_NEXT_STEP,
    AIAssistRun.ASSIST_DEAL_WIN_PROBABILITY,
    AIAssistRun.ASSIST_LEAD_SCORE,
    AIAssistRun.ASSIST_TICKET_PRIORITY_SENTIMENT,
    AIAssistRun.ASSIST_SUBSCRIPTION_CANCELLATION_RISK,
    AIAssistRun.ASSIST_CAMPAIGN_MESSAGE_DRAFT,
})

ALL_CHAT_ASSISTS: frozenset[str] = RECORD_LEVEL_ASSISTS | frozenset({
    AIAssistRun.ASSIST_WORKSPACE_QUESTION,
    AIAssistRun.ASSIST_PASTE_TO_RECORD,
    AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS,
    AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
})


def _make_title(text: str) -> str:
    cleaned = ' '.join(str(text or '').strip().split())
    if not cleaned:
        return 'New chat'
    if len(cleaned) <= MAX_TITLE_LENGTH:
        return cleaned
    return cleaned[: MAX_TITLE_LENGTH - 3].rstrip() + '...'


def _validate_pinned_record(
    workspace: Workspace,
    user,
    object_key: str,
    record_id: int | None,
) -> tuple[str, int | None, str]:
    obj = str(object_key or '').strip()
    if not obj or not record_id:
        return '', None, ''
    canonical = resolve_object_key(obj, workspace=workspace)
    enabled_keys = _get_enabled_table_keys(workspace)
    if not _is_readable(user, workspace, canonical, enabled_keys):
        raise CrmDomainError('You do not have permission to attach that record.', status_code=403)
    _, detail = _fetch_visible_record_detail(workspace, user, canonical, int(record_id))
    label = str(detail.get('display_label') or detail.get('record_code') or f'{canonical} #{record_id}')[:255]
    return canonical, int(record_id), label


def _get_live_pinned_context(workspace: Workspace, user, conversation: AIConversation) -> dict[str, Any] | None:
    if not conversation.pinned_object_key or not conversation.pinned_record_id:
        return None
    enabled_keys = _get_enabled_table_keys(workspace)
    if not _is_readable(user, workspace, conversation.pinned_object_key, enabled_keys):
        return None
    try:
        _, detail = _fetch_visible_record_detail(
            workspace, user, conversation.pinned_object_key, int(conversation.pinned_record_id)
        )
    except CrmDomainError:
        return None
    return {
        'object_key': conversation.pinned_object_key,
        'object_label': _object_label(workspace, conversation.pinned_object_key),
        'record_id': int(conversation.pinned_record_id),
        'record_code': str(detail.get('record_code') or ''),
        'label': str(detail.get('display_label') or conversation.pinned_record_label or ''),
    }


def _is_message_accessible(
    workspace: Workspace,
    user,
    msg: AIConversationMessage,
    enabled_keys: set[str],
    record_access_cache: dict[tuple[str, int], bool],
) -> bool:
    meta = msg.metadata or {}
    ref_objects = meta.get('referenced_object_keys') if isinstance(meta.get('referenced_object_keys'), list) else []
    for obj in ref_objects:
        obj_key = str(obj or '').strip()
        if not obj_key or obj_key == 'workspace':
            continue
        if not _is_readable(user, workspace, obj_key, enabled_keys):
            return False

    ref_records = meta.get('referenced_records') if isinstance(meta.get('referenced_records'), list) else []
    for ref in ref_records:
        if not isinstance(ref, dict):
            continue
        obj_key = str(ref.get('object_key') or '').strip()
        rec_id = ref.get('record_id')
        if not obj_key or obj_key == 'workspace' or not rec_id:
            continue
        cache_key = (obj_key, int(rec_id))
        if cache_key not in record_access_cache:
            if not _is_readable(user, workspace, obj_key, enabled_keys):
                record_access_cache[cache_key] = False
            else:
                try:
                    _fetch_visible_record_detail(workspace, user, obj_key, int(rec_id))
                    record_access_cache[cache_key] = True
                except CrmDomainError:
                    record_access_cache[cache_key] = False
        if not record_access_cache[cache_key]:
            return False
    return True


def _extract_run_references(run: AIAssistRun) -> tuple[list[str], list[dict[str, Any]]]:
    obj_keys: set[str] = set()
    records: list[dict[str, Any]] = []
    seen_recs: set[tuple[str, int]] = set()

    if run.object_key and run.object_key != 'workspace':
        obj_keys.add(run.object_key)
        if run.record_id:
            seen_recs.add((run.object_key, int(run.record_id)))
            records.append({'object_key': run.object_key, 'record_id': int(run.record_id)})

    input_summary = run.input_summary or {}
    if isinstance(input_summary.get('tables_queried'), list):
        for k in input_summary['tables_queried']:
            if k:
                obj_keys.add(str(k))

    result = run.result or {}
    if isinstance(result.get('citations'), list):
        for cite in result['citations']:
            if not isinstance(cite, dict):
                continue
            ck = str(cite.get('object_key') or '').strip()
            cid = cite.get('record_id')
            if ck and ck != 'workspace':
                obj_keys.add(ck)
                if cid and (ck, int(cid)) not in seen_recs:
                    seen_recs.add((ck, int(cid)))
                    records.append({'object_key': ck, 'record_id': int(cid)})

    if isinstance(result.get('suggestions'), list) and result.get('object_key'):
        ok = str(result['object_key'])
        obj_keys.add(ok)
        for item in result['suggestions']:
            if not isinstance(item, dict):
                continue
            for part in ('record_a', 'record_b'):
                rec = item.get(part)
                if isinstance(rec, dict) and rec.get('id'):
                    rid = int(rec['id'])
                    if (ok, rid) not in seen_recs:
                        seen_recs.add((ok, rid))
                        records.append({'object_key': ok, 'record_id': rid})

    return sorted(obj_keys), records


def _serialize_message(
    workspace: Workspace,
    user,
    msg: AIConversationMessage,
    enabled_keys: set[str],
    record_access_cache: dict[tuple[str, int], bool],
) -> dict[str, Any]:
    accessible = _is_message_accessible(workspace, user, msg, enabled_keys, record_access_cache)
    if not accessible:
        return {
            'id': msg.id,
            'role': msg.role,
            'content': REDACTED_MESSAGE_TEXT,
            'redacted': True,
            'assist_run': None,
            'metadata': {},
            'created_at': msg.created_at.isoformat() if msg.created_at else None,
        }
    return {
        'id': msg.id,
        'role': msg.role,
        'content': msg.content,
        'redacted': False,
        'assist_run': _serialize_run(msg.assist_run) if msg.assist_run_id and msg.assist_run else None,
        'metadata': msg.metadata or {},
        'created_at': msg.created_at.isoformat() if msg.created_at else None,
    }


def _serialize_conversation_summary(
    workspace: Workspace,
    user,
    conversation: AIConversation,
    enabled_keys: set[str],
    *,
    last_message_preview: str = '',
) -> dict[str, Any]:
    pinned_ctx = _get_live_pinned_context(workspace, user, conversation)
    return {
        'id': conversation.id,
        'title': conversation.title or 'New chat',
        'pinned_context': pinned_ctx,
        'message_count': int(getattr(conversation, 'message_count', 0) or 0),
        'pending_confirmations_count': int(getattr(conversation, 'pending_confirmations_count', 0) or 0),
        'last_message_preview': last_message_preview[:140],
        'created_at': conversation.created_at.isoformat() if conversation.created_at else None,
        'updated_at': conversation.updated_at.isoformat() if conversation.updated_at else None,
    }


def _build_server_chat_history(
    workspace: Workspace,
    user,
    conversation: AIConversation,
    enabled_keys: set[str],
) -> list[dict[str, str]]:
    """Rebuild conversation_history strictly server-side, dropping any turn failing S2.4 checks."""
    msgs = list(
        AIConversationMessage.objects.filter(conversation=conversation)
        .select_related('assist_run')
        .order_by('-created_at', '-id')[: MAX_CHAT_HISTORY_TURNS * 2]
    )
    msgs.reverse()
    record_access_cache: dict[tuple[str, int], bool] = {}
    history: list[dict[str, str]] = []

    for msg in msgs:
        if not _is_message_accessible(workspace, user, msg, enabled_keys, record_access_cache):
            continue
        text = str(msg.content or '').strip()
        if not text and msg.assist_run_id and msg.assist_run:
            r = msg.assist_run.result or {}
            text = str(r.get('answer') or r.get('summary') or r.get('next_step') or r.get('explanation') or '').strip()
        if not text:
            continue
        history.append({'role': msg.role, 'content': text[:MAX_CHAT_HISTORY_TEXT_LENGTH]})

    return history[-MAX_CHAT_HISTORY_TURNS:]


def list_conversations(workspace: Workspace, user) -> dict[str, Any]:
    enabled_keys = _get_enabled_table_keys(workspace)
    convs = list(
        AIConversation.objects.filter(workspace=workspace, user=user)
        .annotate(
            message_count=Count('messages', distinct=True),
            pending_confirmations_count=Count(
                'assist_runs',
                filter=Q(assist_runs__status=AIAssistRun.STATUS_PENDING_CONFIRMATION),
                distinct=True,
            ),
        )
        .order_by('-updated_at', '-id')[:MAX_CONVERSATIONS_LIST]
    )
    conv_ids = [c.id for c in convs]
    last_previews: dict[int, str] = {}
    if conv_ids:
        recent_msgs = (
            AIConversationMessage.objects.filter(conversation_id__in=conv_ids)
            .select_related('assist_run')
            .order_by('conversation_id', '-created_at', '-id')
        )
        record_access_cache: dict[tuple[str, int], bool] = {}
        for msg in recent_msgs:
            if msg.conversation_id in last_previews:
                continue
            if not _is_message_accessible(workspace, user, msg, enabled_keys, record_access_cache):
                last_previews[msg.conversation_id] = 'Restricted message'
                continue
            snippet = str(msg.content or '').strip()
            if not snippet and msg.assist_run_id and msg.assist_run:
                r = msg.assist_run.result or {}
                snippet = str(r.get('answer') or r.get('summary') or msg.assist_run.record_label or '').strip()
            last_previews[msg.conversation_id] = ' '.join(snippet.split())

    return {
        'conversations': [
            _serialize_conversation_summary(
                workspace,
                user,
                c,
                enabled_keys,
                last_message_preview=last_previews.get(c.id, ''),
            )
            for c in convs
        ]
    }


def _get_caller_conversation(workspace: Workspace, user, conversation_id: int) -> AIConversation:
    conv = AIConversation.objects.filter(workspace=workspace, user=user, id=conversation_id).first()
    if conv is None:
        raise CrmDomainError('Conversation not found.', status_code=404)
    return conv


def create_conversation(workspace: Workspace, user, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    data = payload or {}
    pinned_obj, pinned_id, pinned_label = _validate_pinned_record(
        workspace,
        user,
        str(data.get('pinned_object_key') or ''),
        int(data.get('pinned_record_id') or 0) or None,
    )
    conv = AIConversation.objects.create(
        workspace=workspace,
        user=user,
        title=_make_title(data.get('title') or 'New chat'),
        pinned_object_key=pinned_obj,
        pinned_record_id=pinned_id,
        pinned_record_label=pinned_label,
    )
    enabled_keys = _get_enabled_table_keys(workspace)
    return {
        'conversation': _serialize_conversation_summary(workspace, user, conv, enabled_keys),
        'messages': [],
    }


def get_conversation_detail(workspace: Workspace, user, conversation_id: int) -> dict[str, Any]:
    conv = (
        AIConversation.objects.filter(workspace=workspace, user=user, id=conversation_id)
        .annotate(
            message_count=Count('messages', distinct=True),
            pending_confirmations_count=Count(
                'assist_runs',
                filter=Q(assist_runs__status=AIAssistRun.STATUS_PENDING_CONFIRMATION),
                distinct=True,
            ),
        )
        .first()
    )
    if conv is None:
        raise CrmDomainError('Conversation not found.', status_code=404)
    enabled_keys = _get_enabled_table_keys(workspace)
    record_access_cache: dict[tuple[str, int], bool] = {}
    msgs = list(
        AIConversationMessage.objects.filter(conversation=conv)
        .select_related('assist_run')
        .order_by('created_at', 'id')
    )
    return {
        'conversation': _serialize_conversation_summary(workspace, user, conv, enabled_keys),
        'messages': [
            _serialize_message(workspace, user, m, enabled_keys, record_access_cache)
            for m in msgs
        ],
    }


def delete_conversation(workspace: Workspace, user, conversation_id: int) -> dict[str, Any]:
    conv = _get_caller_conversation(workspace, user, conversation_id)
    conv.delete()
    return {'deleted': True, 'id': int(conversation_id)}


def update_conversation_context(
    workspace: Workspace,
    user,
    conversation_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    conv = _get_caller_conversation(workspace, user, conversation_id)
    pinned_obj, pinned_id, pinned_label = _validate_pinned_record(
        workspace,
        user,
        str(payload.get('pinned_object_key') or ''),
        int(payload.get('pinned_record_id') or 0) or None,
    )
    conv.pinned_object_key = pinned_obj
    conv.pinned_record_id = pinned_id
    conv.pinned_record_label = pinned_label
    conv.save(update_fields=['pinned_object_key', 'pinned_record_id', 'pinned_record_label', 'updated_at'])
    enabled_keys = _get_enabled_table_keys(workspace)
    return {
        'conversation': _serialize_conversation_summary(workspace, user, conv, enabled_keys),
    }


def _search_visible_records(
    workspace: Workspace,
    user,
    object_key: str,
    query: str,
    enabled_keys: set[str],
) -> list[dict[str, Any]]:
    if not _is_readable(user, workspace, object_key, enabled_keys):
        return []
    q = str(query or '').strip()
    if not q:
        return []
    if object_key.startswith('custom_'):
        res = list_custom_records(
            workspace, user, object_key, query_params={'q': q}, page=1, page_size=MAX_CANDIDATES
        )
        items = res.get('records') or []
    elif object_key == 'customer_subscription':
        res = list_subscriptions(workspace, user, {'page': 1, 'page_size': MAX_CANDIDATES, 'q': q})
        items = res.get('results') or res.get('records') or []
    else:
        res = list_crm_records(
            workspace, user, object_key, query_params={'q': q}, page=1, page_size=MAX_CANDIDATES
        )
        items = res.get('results') or res.get('records') or []
    obj_label = _object_label(workspace, object_key)
    out = []
    for item in items[:MAX_CANDIDATES]:
        rec_id = item.get('id')
        if not rec_id:
            continue
        out.append({
            'object_key': object_key,
            'object_label': obj_label,
            'record_id': int(rec_id),
            'record_code': str(item.get('record_code') or ''),
            'label': str(item.get('display_label') or item.get('record_code') or f'{obj_label} #{rec_id}'),
        })
    return out


def _classify_intent(
    workspace: Workspace,
    user,
    message_text: str,
    permitted_assists: list[dict[str, Any]],
    pinned_context: dict[str, Any] | None,
    conversation_history: list[dict[str, str]],
) -> dict[str, Any]:
    assist_catalog = [
        {
            'key': a['key'],
            'scope': a.get('scope'),
            'object_keys': a.get('object_keys') or [],
            'description': a.get('description') or '',
        }
        for a in permitted_assists
    ]
    router_payload: dict[str, Any] = {
        'message': message_text,
        'permitted_assists': assist_catalog,
        'pinned_record': pinned_context,
    }
    if conversation_history:
        router_payload['conversation_history'] = conversation_history[-6:]

    resp = _call_jojo(
        (
            'You are Jojo\'s intent router inside jojoCRM. Classify the user\'s message into the single best '
            'assist_type from permitted_assists.\n'
            'Guidelines:\n'
            '- Default to "workspace_question" for questions, follow-ups, summaries across multiple records, or comparisons.\n'
            '- Choose "paste_to_record" ONLY when the user is pasting raw text (email signature, inquiry note, call transcript) to create or update a record.\n'
            '- Choose "duplicate_suggestions" when the user asks to scan/find duplicate Accounts or Contacts.\n'
            '- Choose "workspace_setup_advisor" when the user asks for workspace setup, business type, or table recommendations.\n'
            '- Choose a record-level assist (e.g., "follow_up_draft", "ticket_reply_draft", "record_summary", '
            '"deal_next_step", "deal_win_probability", "lead_score", "ticket_priority_sentiment", '
            '"subscription_cancellation_risk", "campaign_message_draft", "contract_summary") when the user asks '
            'for that action on a specific record (or the pinned_record).\n'
            '- If a record-level assist is chosen and pinned_record does not match or is null, extract object_key '
            '(only from that assist\'s object_keys) and a short record_query string (name/code/subject).\n'
            '- Never invent object_keys or assist_types outside permitted_assists.\n'
            'Return JSON: {"assist_type": string, "object_key": string, "record_query": string, '
            '"instruction": string, "paste_mode": "create"|"update"}.'
        ),
        router_payload,
        temperature=0.0,
        max_output_tokens=384,
    )
    data = resp.get('data') or {}
    return {
        'assist_type': str(data.get('assist_type') or AIAssistRun.ASSIST_WORKSPACE_QUESTION).strip(),
        'object_key': str(data.get('object_key') or '').strip(),
        'record_query': str(data.get('record_query') or '').strip()[:120],
        'instruction': str(data.get('instruction') or '').strip()[:500],
        'paste_mode': 'update' if str(data.get('paste_mode') or '').lower() == 'update' else 'create',
    }


def _build_assistant_reply_text(run: AIAssistRun) -> str:
    r = run.result or {}
    if run.assist_type == AIAssistRun.ASSIST_WORKSPACE_QUESTION:
        return str(r.get('answer') or '').strip()
    if run.assist_type == AIAssistRun.ASSIST_PASTE_TO_RECORD:
        return str(r.get('summary') or 'Review the extracted fields below before confirming.').strip()
    if run.assist_type in (AIAssistRun.ASSIST_FOLLOW_UP_DRAFT, AIAssistRun.ASSIST_TICKET_REPLY_DRAFT):
        return 'Draft ready. Review and confirm below before sending or saving.'
    if run.assist_type == AIAssistRun.ASSIST_CAMPAIGN_MESSAGE_DRAFT:
        return 'Campaign draft ready. Review and confirm below before applying.'
    if run.assist_type == AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS:
        return str(r.get('summary') or 'Duplicate scan complete.').strip()
    if run.assist_type == AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR:
        return str(r.get('summary') or 'Workspace setup recommendations ready.').strip()
    return str(r.get('summary') or r.get('explanation') or r.get('next_step') or '').strip()


def send_chat_message(
    workspace: Workspace,
    user,
    conversation_id: int | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Send a multi-turn message (or explicit assist mode) inside a caller-private Jojo conversation."""
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    _rate_limit_check(workspace, user)
    try:
        ensure_ai_provider_configured()
    except AIProviderNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc

    mode = str(payload.get('mode') or 'chat').strip()
    raw_message = str(payload.get('message') or payload.get('question') or '').strip()
    pasted_text = str(payload.get('pasted_text') or '').strip()

    if mode == 'paste_to_record':
        user_text = raw_message or (pasted_text[:400] + ('...' if len(pasted_text) > 400 else ''))
        if not pasted_text and not raw_message:
            raise CrmDomainError('Paste some text to extract fields from.', status_code=400)
        if len(pasted_text) > MAX_PASTE_TEXT_LENGTH:
            raise CrmDomainError(f'Pasted text must be {MAX_PASTE_TEXT_LENGTH} characters or fewer.', status_code=400)
    elif mode == 'duplicate_suggestions':
        target_dup_obj = str(payload.get('object_key') or 'account').strip()
        user_text = raw_message or f'Scan for duplicate {_object_label(workspace, target_dup_obj)} records.'
    elif not raw_message and mode == 'chat':
        raise CrmDomainError('Enter a message for Jojo.', status_code=400)
    else:
        user_text = raw_message or mode.replace('_', ' ').capitalize()

    enabled_keys = _get_enabled_table_keys(workspace)

    # Resolve or create caller-private conversation
    if conversation_id:
        conv = _get_caller_conversation(workspace, user, conversation_id)
    else:
        pinned_obj, pinned_id, pinned_label = _validate_pinned_record(
            workspace,
            user,
            str(payload.get('pinned_object_key') or ''),
            int(payload.get('pinned_record_id') or 0) or None,
        )
        conv = AIConversation.objects.create(
            workspace=workspace,
            user=user,
            title=_make_title(user_text),
            pinned_object_key=pinned_obj,
            pinned_record_id=pinned_id,
            pinned_record_label=pinned_label,
        )

    # Optional inline pin update when continuing an existing conversation
    if payload.get('set_pinned_context'):
        pinned_obj, pinned_id, pinned_label = _validate_pinned_record(
            workspace,
            user,
            str(payload.get('pinned_object_key') or ''),
            int(payload.get('pinned_record_id') or 0) or None,
        )
        conv.pinned_object_key = pinned_obj
        conv.pinned_record_id = pinned_id
        conv.pinned_record_label = pinned_label
        conv.save(update_fields=['pinned_object_key', 'pinned_record_id', 'pinned_record_label', 'updated_at'])

    pinned_context = _get_live_pinned_context(workspace, user, conv)
    server_history = _build_server_chat_history(workspace, user, conv, enabled_keys)

    user_meta: dict[str, Any] = {'mode': mode}
    if pinned_context:
        user_meta['pinned_context'] = pinned_context

    # Persist user message first (only after validation passes)
    user_msg = AIConversationMessage.objects.create(
        conversation=conv,
        role=AIConversationMessage.ROLE_USER,
        content=user_text[:MAX_PASTE_TEXT_LENGTH],
        metadata=user_meta,
    )

    if conv.title == 'New chat' and user_text:
        conv.title = _make_title(user_text)
        conv.save(update_fields=['title', 'updated_at'])

    overview = get_ai_assists_overview(workspace, user)
    permitted_assists = overview.get('assists') or []
    assists_by_key = {a['key']: a for a in permitted_assists}

    assist_payload: dict[str, Any] | None = None
    assistant_content = ''
    assistant_meta: dict[str, Any] = {}

    if mode != 'chat' and mode in ALL_CHAT_ASSISTS:
        # Explicit composer mode / record-level quick chip
        if mode == AIAssistRun.ASSIST_WORKSPACE_QUESTION:
            assist_payload = {
                'assist_type': mode,
                'question': raw_message,
                'conversation_history': server_history,
            }
        elif mode == AIAssistRun.ASSIST_PASTE_TO_RECORD:
            assist_payload = {
                'assist_type': mode,
                'mode': str(payload.get('paste_mode') or 'create'),
                'object_key': str(payload.get('object_key') or 'auto'),
                'record_id': payload.get('record_id'),
                'pasted_text': pasted_text or raw_message,
            }
        elif mode == AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS:
            assist_payload = {
                'assist_type': mode,
                'object_key': str(payload.get('object_key') or 'account'),
            }
        elif mode == AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR:
            assist_payload = {
                'assist_type': mode,
                'description': raw_message,
                'conversation_history': server_history,
            }
        else:
            # Record-level explicit assist (uses explicit target or pinned record)
            obj_key = str(payload.get('object_key') or (pinned_context or {}).get('object_key') or '').strip()
            rec_id = payload.get('record_id') or (pinned_context or {}).get('record_id')
            if not obj_key or not rec_id:
                assistant_content = 'Pin or select a record first so I can run that assist on it.'
            else:
                assist_payload = {
                    'assist_type': mode,
                    'object_key': obj_key,
                    'record_id': int(rec_id),
                    **({'instruction': str(payload.get('instruction') or raw_message)} if raw_message else {}),
                }
    else:
        # Hybrid natural-language intent routing
        route = _classify_intent(
            workspace,
            user,
            raw_message,
            permitted_assists,
            pinned_context,
            server_history,
        )
        chosen = route['assist_type']
        if chosen not in assists_by_key:
            chosen = (
                AIAssistRun.ASSIST_WORKSPACE_QUESTION
                if AIAssistRun.ASSIST_WORKSPACE_QUESTION in assists_by_key
                else ''
            )

        if not chosen:
            assistant_content = 'You do not have permission to run Jojo assists on any enabled tables.'
        elif chosen == AIAssistRun.ASSIST_WORKSPACE_QUESTION:
            assist_payload = {
                'assist_type': chosen,
                'question': raw_message,
                'conversation_history': server_history,
            }
        elif chosen == AIAssistRun.ASSIST_PASTE_TO_RECORD:
            paste_targets = _get_paste_target_objects(workspace, user, enabled_keys)
            if not paste_targets:
                assistant_content = 'You do not have permission to create or update records from pasted text.'
            else:
                target_obj = route['object_key'] or 'auto'
                paste_mode = route['paste_mode']
                rec_id = None
                if paste_mode == 'update' and pinned_context and (
                    target_obj in ('auto', pinned_context['object_key'])
                ):
                    target_obj = pinned_context['object_key']
                    rec_id = pinned_context['record_id']
                else:
                    paste_mode = 'create'
                assist_payload = {
                    'assist_type': chosen,
                    'mode': paste_mode,
                    'object_key': target_obj,
                    'record_id': rec_id,
                    'pasted_text': raw_message,
                }
        elif chosen == AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS:
            dup_objs = assists_by_key[chosen].get('object_keys') or []
            target_obj = route['object_key'] if route['object_key'] in dup_objs else (dup_objs[0] if dup_objs else 'account')
            assist_payload = {
                'assist_type': chosen,
                'object_key': target_obj,
            }
        elif chosen == AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR:
            assist_payload = {
                'assist_type': chosen,
                'description': raw_message,
                'conversation_history': server_history,
            }
        elif chosen in RECORD_LEVEL_ASSISTS:
            allowed_objs = assists_by_key[chosen].get('object_keys') or []
            if pinned_context and pinned_context['object_key'] in allowed_objs and not route['record_query']:
                assist_payload = {
                    'assist_type': chosen,
                    'object_key': pinned_context['object_key'],
                    'record_id': pinned_context['record_id'],
                    **({'instruction': route['instruction'] or raw_message}),
                }
            elif route['record_query']:
                search_objs = (
                    [route['object_key']]
                    if route['object_key'] in allowed_objs
                    else allowed_objs[:4]
                )
                candidates: list[dict[str, Any]] = []
                for ok in search_objs:
                    candidates.extend(_search_visible_records(workspace, user, ok, route['record_query'], enabled_keys))
                    if len(candidates) >= MAX_CANDIDATES:
                        candidates = candidates[:MAX_CANDIDATES]
                        break
                if len(candidates) == 1:
                    match = candidates[0]
                    assist_payload = {
                        'assist_type': chosen,
                        'object_key': match['object_key'],
                        'record_id': match['record_id'],
                        **({'instruction': route['instruction'] or raw_message}),
                    }
                elif len(candidates) > 1:
                    assistant_content = (
                        f'I found {len(candidates)} visible records matching "{route["record_query"]}". '
                        'Pick the one you mean:'
                    )
                    assistant_meta = {
                        'disambiguation': {
                            'assist_type': chosen,
                            'instruction': route['instruction'] or raw_message,
                            'candidates': candidates,
                        },
                        'referenced_object_keys': sorted({c['object_key'] for c in candidates}),
                        'referenced_records': [
                            {'object_key': c['object_key'], 'record_id': c['record_id']}
                            for c in candidates
                        ],
                    }
                else:
                    assistant_content = (
                        f'I could not find any visible record matching "{route["record_query"]}". '
                        'Try attaching a record using the context picker above or ask with a more specific name.'
                    )
            elif pinned_context and pinned_context['object_key'] in allowed_objs:
                assist_payload = {
                    'assist_type': chosen,
                    'object_key': pinned_context['object_key'],
                    'record_id': pinned_context['record_id'],
                    **({'instruction': route['instruction'] or raw_message}),
                }
            else:
                assistant_content = 'Which record would you like me to use? Attach a record above or name it in your message.'

    run_obj: AIAssistRun | None = None
    if assist_payload is not None:
        run_res = run_ai_assist(workspace, user, assist_payload, conversation=conv)
        run_data = run_res.get('run') or {}
        run_obj = AIAssistRun.objects.filter(id=run_data.get('id')).first()
        if run_obj is not None:
            ref_objs, ref_recs = _extract_run_references(run_obj)
            assistant_meta['referenced_object_keys'] = ref_objs
            assistant_meta['referenced_records'] = ref_recs
            assistant_content = _build_assistant_reply_text(run_obj)
            # Tag the user message with the same references so revoked permissions redact both sides
            if ref_objs or ref_recs:
                user_msg.metadata = {
                    **(user_msg.metadata or {}),
                    'referenced_object_keys': ref_objs,
                    'referenced_records': ref_recs,
                }
                user_msg.save(update_fields=['metadata'])

    assistant_msg = AIConversationMessage.objects.create(
        conversation=conv,
        role=AIConversationMessage.ROLE_ASSISTANT,
        content=assistant_content,
        assist_run=run_obj,
        metadata=assistant_meta,
    )
    conv.updated_at = timezone.now()
    conv.save(update_fields=['updated_at'])

    # Re-fetch annotated summary for accurate counts
    conv_annotated = (
        AIConversation.objects.filter(id=conv.id)
        .annotate(
            message_count=Count('messages', distinct=True),
            pending_confirmations_count=Count(
                'assist_runs',
                filter=Q(assist_runs__status=AIAssistRun.STATUS_PENDING_CONFIRMATION),
                distinct=True,
            ),
        )
        .first()
        or conv
    )
    record_access_cache: dict[tuple[str, int], bool] = {}
    return {
        'conversation': _serialize_conversation_summary(
            workspace,
            user,
            conv_annotated,
            enabled_keys,
            last_message_preview=assistant_content,
        ),
        'user_message': _serialize_message(workspace, user, user_msg, enabled_keys, record_access_cache),
        'assistant_message': _serialize_message(workspace, user, assistant_msg, enabled_keys, record_access_cache),
    }
