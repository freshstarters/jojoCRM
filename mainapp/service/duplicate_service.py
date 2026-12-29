from __future__ import annotations

import difflib
import re
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    AIAssistRun,
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    Booking,
    CampaignMember,
    Contact,
    Contract,
    CustomRecord,
    CustomRecordRelation,
    CustomerSubscription,
    Deal,
    DuplicateSuggestion,
    Enrollment,
    FileAttachment,
    InAppNotification,
    Invoice,
    Job,
    Lead,
    Membership,
    Policy,
    Property,
    RecordTag,
    Shipment,
    SmsMessage,
    Ticket,
    UnattendedAgentRun,
    Vehicle,
    Visit,
    WorkspaceRecordBase,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_LOOKUP_RECORDS,
    DOMAIN_RECORDS,
    invalidate_workspace_cache,
)
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    build_record_visibility_q,
    get_field_right,
    is_workspace_owner,
    user_can_see_record,
    user_has_object_right,
)
from .sms_wallet_service import normalize_phone_number

DUPLICATE_OBJECT_KEYS = ('account', 'contact')
MAX_SCAN_RECORDS = 500
MAX_SUGGESTION_PAIRS_PER_RECORD = 25

GENERIC_EMAIL_DOMAINS = frozenset({
    'gmail.com',
    'yahoo.com',
    'outlook.com',
    'hotmail.com',
    'icloud.com',
    'live.com',
    'msn.com',
    'aol.com',
    'protonmail.com',
    'proton.me',
    'ymail.com',
    'mail.com',
    'zoho.com',
})

_NON_DIGIT_RE = re.compile(r'\D+')
_PHONE_PUNCTUATION_RE = re.compile(r'[\s().-]+')

_VISIBILITY_RANK = {
    WorkspaceRecordBase.VISIBILITY_OWNER: 1,
    WorkspaceRecordBase.VISIBILITY_ROLE: 2,
    WorkspaceRecordBase.VISIBILITY_WORKSPACE: 3,
}


def get_model_for_object(object_key: str):
    if object_key == 'account':
        return Account
    if object_key == 'contact':
        return Contact
    raise CrmDomainError('Duplicate management is supported for Account and Contact only.', status_code=400)


def normalize_email(raw: str | None) -> str:
    return str(raw or '').strip().lower()


def normalize_duplicate_phone(raw: str | None) -> str:
    """Normalize phone using Ghana-aware E.164 normalization with fallback cleanup."""
    if raw is None:
        return ''
    text = str(raw).strip()
    if not text:
        return ''
    normalized = normalize_phone_number(text)
    if normalized:
        return normalized
    cleaned = _PHONE_PUNCTUATION_RE.sub('', text)
    digits = _NON_DIGIT_RE.sub('', cleaned)
    if len(digits) >= 7:
        return cleaned.lower()
    return ''


def _canonical_pair(id_a: int, id_b: int) -> tuple[int, int]:
    a = int(id_a)
    b = int(id_b)
    return (a, b) if a <= b else (b, a)


def _record_code(object_key: str, record_id: int) -> str:
    prefix = 'ACC' if object_key == 'account' else 'CON'
    return f'{prefix}-{record_id}'


def _record_snapshot(record, object_key: str) -> dict[str, Any]:
    snap: dict[str, Any] = {
        'id': record.id,
        'record_code': _record_code(object_key, record.id),
        'name': record.name or '',
        'email': record.email or '',
        'phone': record.phone or '',
        'notes': record.notes or '',
        'visibility': record.visibility,
        'owner_id': record.owner_id,
        'shared_role_id': record.shared_role_id,
    }
    if object_key == 'account':
        snap['city'] = record.city or ''
    else:
        snap['title'] = record.title or ''
        snap['account_id'] = record.account_id
        snap['sms_consent'] = bool(record.sms_consent)
    return snap


def _incoming_snapshot(incoming_data: dict[str, Any], object_key: str) -> dict[str, Any]:
    snap: dict[str, Any] = {
        'id': None,
        'record_code': 'incoming',
        'name': str(incoming_data.get('name') or '').strip(),
        'email': str(incoming_data.get('email') or '').strip(),
        'phone': str(incoming_data.get('phone') or '').strip(),
        'notes': str(incoming_data.get('notes') or '').strip(),
        'visibility': str(incoming_data.get('visibility') or WorkspaceRecordBase.VISIBILITY_WORKSPACE),
    }
    if object_key == 'account':
        snap['city'] = str(incoming_data.get('city') or '').strip()
    else:
        snap['title'] = str(incoming_data.get('title') or '').strip()
        snap['account_id'] = incoming_data.get('account_id')
        snap['sms_consent'] = bool(incoming_data.get('sms_consent'))
    return snap


def _merge_notes(existing: str | None, incoming: str | None) -> str:
    base = (existing or '').strip()
    extra = (incoming or '').strip()
    if not extra:
        return base
    if not base:
        return extra
    if extra == base or extra in base:
        return base
    if base in extra:
        return extra
    return f'{base}\n\n{extra}'


def _widen_visibility(
    survivor_vis: str,
    survivor_owner_id: int | None,
    survivor_role_id: int | None,
    other_vis: str,
    other_owner_id: int | None,
    other_role_id: int | None,
) -> tuple[str, int | None]:
    """Return the broader (visibility, shared_role_id) when merging two records."""
    s_rank = _VISIBILITY_RANK.get(survivor_vis, 3)
    o_rank = _VISIBILITY_RANK.get(other_vis, 3)
    if s_rank == 3 or o_rank == 3:
        return WorkspaceRecordBase.VISIBILITY_WORKSPACE, None
    if s_rank == 2 and o_rank == 2:
        if survivor_role_id and other_role_id and survivor_role_id == other_role_id:
            return WorkspaceRecordBase.VISIBILITY_ROLE, survivor_role_id
        return WorkspaceRecordBase.VISIBILITY_WORKSPACE, None
    if s_rank == 2:
        return WorkspaceRecordBase.VISIBILITY_ROLE, survivor_role_id
    if o_rank == 2:
        return WorkspaceRecordBase.VISIBILITY_ROLE, other_role_id
    # Both owner-only
    if survivor_owner_id and other_owner_id and survivor_owner_id != other_owner_id:
        return WorkspaceRecordBase.VISIBILITY_WORKSPACE, None
    return WorkspaceRecordBase.VISIBILITY_OWNER, None


def find_exact_duplicates(
    workspace,
    object_key: str,
    *,
    email: str | None = '',
    phone: str | None = '',
    exclude_id: int | None = None,
) -> list[tuple[Any, list[str]]]:
    """Find all records in the same workspace & object type matching exact email or phone.

    Returns [(record, [match_reasons])] ordered by record.id ascending (oldest first).
    """
    if object_key not in DUPLICATE_OBJECT_KEYS:
        return []
    email_norm = normalize_email(email)
    phone_norm = normalize_duplicate_phone(phone)
    if not email_norm and not phone_norm:
        return []

    model_cls = get_model_for_object(object_key)
    base_qs = model_cls.objects.filter(workspace=workspace)
    if exclude_id is not None:
        base_qs = base_qs.exclude(id=exclude_id)

    matches_by_id: dict[int, tuple[Any, list[str]]] = {}

    if email_norm:
        for rec in base_qs.filter(email__iexact=email_norm).order_by('id'):
            matches_by_id[rec.id] = (rec, ['Exact email'])

    if phone_norm:
        for rec in base_qs.exclude(phone='').order_by('id'):
            if normalize_duplicate_phone(rec.phone) == phone_norm:
                if rec.id in matches_by_id:
                    matches_by_id[rec.id][1].append('Exact phone')
                else:
                    matches_by_id[rec.id] = (rec, ['Exact phone'])

    return [matches_by_id[k] for k in sorted(matches_by_id.keys())]


def _repoint_activities(workspace, object_key: str, duplicate_id: int, survivor_id: int) -> int:
    qs = Activity.objects.filter(
        workspace=workspace,
        target_object_type=object_key,
        target_object_id=duplicate_id,
    )
    count = 0
    for act in list(qs):
        # Check partial unique constraints for synced external messages before updating target
        if act.external_message_id:
            conflict_qs = Activity.objects.filter(
                workspace=workspace,
                target_object_type=object_key,
                target_object_id=survivor_id,
                activity_type=act.activity_type,
                external_message_id=act.external_message_id,
            )
            if act.activity_type == Activity.TYPE_EMAIL:
                conflict_qs = conflict_qs.filter(email_provider=act.email_provider)
            elif act.activity_type == Activity.TYPE_CALL:
                conflict_qs = conflict_qs.filter(call_channel=act.call_channel)
            elif act.activity_type == Activity.TYPE_SMS:
                conflict_qs = conflict_qs.filter(sms_direction=act.sms_direction)
            if conflict_qs.exists():
                act.delete()
                continue
        act.target_object_id = survivor_id
        act.save(update_fields=['target_object_id', 'updated_at'])
        count += 1
    return count


def _repoint_tags(workspace, object_key: str, duplicate_id: int, survivor_id: int) -> int:
    existing_tag_ids = set(
        RecordTag.objects.filter(
            workspace=workspace,
            target_object_type=object_key,
            target_object_id=survivor_id,
        ).values_list('tag_id', flat=True)
    )
    dup_tags = list(
        RecordTag.objects.filter(
            workspace=workspace,
            target_object_type=object_key,
            target_object_id=duplicate_id,
        )
    )
    moved = 0
    for rt in dup_tags:
        if rt.tag_id in existing_tag_ids:
            rt.delete()
        else:
            rt.target_object_id = survivor_id
            rt.save(update_fields=['target_object_id'])
            existing_tag_ids.add(rt.tag_id)
            moved += 1
    return moved


def _repoint_custom_relations(workspace, object_key: str, duplicate_id: int, survivor_id: int) -> int:
    rels = list(
        CustomRecordRelation.objects.select_related('source_record', 'field').filter(
            workspace=workspace,
            target_object_type=object_key,
            target_object_id=duplicate_id,
        )
    )
    moved = 0
    for rel in rels:
        rel.target_object_id = survivor_id
        rel.save(update_fields=['target_object_id'])
        src = rel.source_record
        if src and isinstance(src.values, dict):
            field_key = rel.field.key
            if str(src.values.get(field_key)) == str(duplicate_id) or src.values.get(field_key) == duplicate_id:
                updated_vals = dict(src.values)
                updated_vals[field_key] = survivor_id
                src.values = updated_vals
                src.save(update_fields=['values', 'updated_at'])
        moved += 1
    return moved


def _repoint_campaign_members(workspace, duplicate_id: int, survivor_id: int) -> int:
    existing_campaign_ids = set(
        CampaignMember.objects.filter(
            workspace=workspace,
            member_type=CampaignMember.MEMBER_TYPE_CONTACT,
            contact_id=survivor_id,
        ).values_list('campaign_id', flat=True)
    )
    dup_members = list(
        CampaignMember.objects.filter(
            workspace=workspace,
            member_type=CampaignMember.MEMBER_TYPE_CONTACT,
            contact_id=duplicate_id,
        )
    )
    moved = 0
    for cm in dup_members:
        if cm.campaign_id in existing_campaign_ids:
            cm.delete()
        else:
            cm.contact_id = survivor_id
            cm.save(update_fields=['contact_id'])
            existing_campaign_ids.add(cm.campaign_id)
            moved += 1
    return moved


def _repoint_all_relations(workspace, object_key: str, duplicate_id: int, survivor_id: int) -> dict[str, int]:
    counts: dict[str, int] = {}

    if object_key == 'account':
        for label, model_cls, field_name in (
            ('contacts', Contact, 'account_id'),
            ('leads', Lead, 'converted_account_id'),
            ('deals', Deal, 'account_id'),
            ('jobs', Job, 'account_id'),
            ('tickets', Ticket, 'account_id'),
            ('invoices', Invoice, 'account_id'),
            ('subscriptions', CustomerSubscription, 'account_id'),
            ('contracts', Contract, 'account_id'),
            ('policies', Policy, 'account_id'),
            ('shipments', Shipment, 'account_id'),
            ('memberships', Membership, 'account_id'),
            ('bookings', Booking, 'account_id'),
            ('vehicles', Vehicle, 'account_id'),
            ('properties', Property, 'account_id'),
            ('assets', Asset, 'account_id'),
        ):
            updated = model_cls.objects.filter(
                workspace=workspace, **{field_name: duplicate_id}
            ).update(**{field_name: survivor_id})
            if updated:
                counts[label] = updated
    else:
        for label, model_cls, field_name in (
            ('leads', Lead, 'converted_contact_id'),
            ('deals', Deal, 'contact_id'),
            ('jobs', Job, 'contact_id'),
            ('appointments', Appointment, 'contact_id'),
            ('visits', Visit, 'contact_id'),
            ('tickets', Ticket, 'contact_id'),
            ('contracts', Contract, 'contact_id'),
            ('policies', Policy, 'contact_id'),
            ('invoices', Invoice, 'contact_id'),
            ('enrollments', Enrollment, 'contact_id'),
            ('memberships', Membership, 'contact_id'),
            ('bookings', Booking, 'contact_id'),
            ('vehicles', Vehicle, 'contact_id'),
            ('properties', Property, 'contact_id'),
            ('assets', Asset, 'contact_id'),
        ):
            updated = model_cls.objects.filter(
                workspace=workspace, **{field_name: duplicate_id}
            ).update(**{field_name: survivor_id})
            if updated:
                counts[label] = updated

        cm_moved = _repoint_campaign_members(workspace, duplicate_id, survivor_id)
        if cm_moved:
            counts['campaign_members'] = cm_moved

        sms_updated = SmsMessage.objects.filter(
            workspace=workspace,
            recipient_object_type=SmsMessage.RECIPIENT_CONTACT,
            recipient_object_id=duplicate_id,
        ).update(recipient_object_id=survivor_id)
        if sms_updated:
            counts['sms_messages'] = sms_updated

    act_moved = _repoint_activities(workspace, object_key, duplicate_id, survivor_id)
    if act_moved:
        counts['activities'] = act_moved

    tag_moved = _repoint_tags(workspace, object_key, duplicate_id, survivor_id)
    if tag_moved:
        counts['tags'] = tag_moved

    file_moved = FileAttachment.objects.filter(
        workspace=workspace,
        target_object_type=object_key,
        target_object_id=duplicate_id,
    ).update(target_object_id=survivor_id)
    if file_moved:
        counts['files'] = file_moved

    rel_moved = _repoint_custom_relations(workspace, object_key, duplicate_id, survivor_id)
    if rel_moved:
        counts['custom_relations'] = rel_moved

    notif_moved = InAppNotification.objects.filter(
        workspace=workspace,
        target_object_type=object_key,
        target_object_id=duplicate_id,
    ).update(target_object_id=survivor_id)
    if notif_moved:
        counts['notifications'] = notif_moved

    ai_moved = AIAssistRun.objects.filter(
        workspace=workspace,
        object_key=object_key,
        record_id=duplicate_id,
    ).update(record_id=survivor_id)
    if ai_moved:
        counts['ai_assists'] = ai_moved

    agent_moved = UnattendedAgentRun.objects.filter(
        workspace=workspace,
        object_key=object_key,
        record_id=duplicate_id,
    ).update(record_id=survivor_id)
    if agent_moved:
        counts['agent_runs'] = agent_moved

    return counts


def _resolve_suggestions_for_merge(
    workspace,
    object_key: str,
    survivor_id: int,
    duplicate_id: int,
    *,
    resolved_by=None,
) -> None:
    """Mark the merged pair as merged and cleanly re-point other suggestions referencing duplicate_id."""
    now = timezone.now()
    pair_a, pair_b = _canonical_pair(survivor_id, duplicate_id)
    DuplicateSuggestion.objects.filter(
        workspace=workspace,
        object_key=object_key,
        primary_record_id=pair_a,
        secondary_record_id=pair_b,
    ).update(
        status=DuplicateSuggestion.STATUS_MERGED,
        merged_into_record_id=survivor_id,
        resolved_by=resolved_by,
        resolved_at=now,
        updated_at=now,
    )

    # Re-point remaining suggestions referencing duplicate_id
    others = list(
        DuplicateSuggestion.objects.filter(
            workspace=workspace,
            object_key=object_key,
        ).filter(
            Q(primary_record_id=duplicate_id) | Q(secondary_record_id=duplicate_id)
        ).exclude(
            primary_record_id=pair_a,
            secondary_record_id=pair_b,
        )
    )
    for sug in others:
        other_id = sug.secondary_record_id if sug.primary_record_id == duplicate_id else sug.primary_record_id
        if other_id == survivor_id:
            sug.delete()
            continue
        new_a, new_b = _canonical_pair(survivor_id, other_id)
        existing = DuplicateSuggestion.objects.filter(
            workspace=workspace,
            object_key=object_key,
            primary_record_id=new_a,
            secondary_record_id=new_b,
        ).first()
        if existing is not None:
            if sug.status == DuplicateSuggestion.STATUS_MERGED:
                continue
            sug.delete()
        else:
            sug.primary_record_id = new_a
            sug.secondary_record_id = new_b
            sug.save(update_fields=['primary_record_id', 'secondary_record_id', 'updated_at'])


def _apply_merge_fields_to_survivor(
    survivor,
    source_data: dict[str, Any],
    object_key: str,
    *,
    preserve_existing_contact_account: bool = True,
) -> list[str]:
    """Backfill blank fields and merge notes / sms_consent / visibility onto survivor."""
    changed_fields: list[str] = []

    def _backfill_str(field_name: str, raw_val: Any):
        incoming = str(raw_val or '').strip()
        current = str(getattr(survivor, field_name) or '').strip()
        if not current and incoming:
            setattr(survivor, field_name, incoming)
            changed_fields.append(field_name)

    _backfill_str('name', source_data.get('name'))
    _backfill_str('email', source_data.get('email'))
    _backfill_str('phone', source_data.get('phone'))

    merged_notes = _merge_notes(survivor.notes, source_data.get('notes'))
    if merged_notes != (survivor.notes or ''):
        survivor.notes = merged_notes
        changed_fields.append('notes')

    if object_key == 'account':
        _backfill_str('city', source_data.get('city'))
    else:
        _backfill_str('title', source_data.get('title'))
        incoming_sms = bool(source_data.get('sms_consent'))
        if incoming_sms and not survivor.sms_consent:
            survivor.sms_consent = True
            changed_fields.append('sms_consent')
        incoming_account_id = source_data.get('account_id')
        if incoming_account_id and survivor.account_id is None:
            survivor.account_id = incoming_account_id
            changed_fields.append('account')
        elif incoming_account_id and not preserve_existing_contact_account and survivor.account_id != incoming_account_id:
            survivor.account_id = incoming_account_id
            changed_fields.append('account')

    if not survivor.source_lead_id and source_data.get('source_lead_id'):
        survivor.source_lead_id = source_data['source_lead_id']
        changed_fields.append('source_lead')

    new_vis, new_role_id = _widen_visibility(
        survivor.visibility,
        survivor.owner_id,
        survivor.shared_role_id,
        source_data.get('visibility') or WorkspaceRecordBase.VISIBILITY_WORKSPACE,
        source_data.get('owner_id'),
        source_data.get('shared_role_id'),
    )
    if new_vis != survivor.visibility or new_role_id != survivor.shared_role_id:
        survivor.visibility = new_vis
        survivor.shared_role_id = new_role_id
        changed_fields.append('visibility')

    return changed_fields


def _write_merge_audit(
    workspace,
    user,
    object_key: str,
    survivor,
    *,
    survivor_before: dict[str, Any],
    merged_snapshots: list[dict[str, Any]],
    match_reasons: list[str],
    mode: str,
    repointed_counts: dict[str, int],
    actor_kind: str = AuditLog.ACTOR_KIND_PERSON,
) -> None:
    record_label = f'{survivor.name} ({_record_code(object_key, survivor.id)})'
    record_audit_event(
        workspace=workspace,
        object_type=object_key,
        object_id=survivor.id,
        record_label=record_label,
        action=AuditLog.ACTION_UPDATE,
        field_name='duplicate_merge',
        previous_value={
            'mode': mode,
            'match_reasons': match_reasons,
            'survivor': survivor_before,
            'merged': merged_snapshots,
        },
        new_value={
            'mode': mode,
            'match_reasons': match_reasons,
            'survivor': _record_snapshot(survivor, object_key),
            'merged_ids': [s['id'] for s in merged_snapshots if s.get('id') is not None],
            'repointed_counts': repointed_counts,
        },
        actor_kind=actor_kind,
        actor_user=user,
        record=survivor,
    )


def merge_crm_records(
    workspace,
    user,
    object_key: str,
    survivor,
    duplicates: list[Any],
    *,
    match_reasons: list[str],
    mode: str,
    actor_kind: str = AuditLog.ACTOR_KIND_PERSON,
    override_payload: dict[str, Any] | None = None,
) -> tuple[Any, list[str], dict[str, Any]]:
    """Atomically merge one or more duplicate records into survivor (same workspace & object_key)."""
    model_cls = get_model_for_object(object_key)
    all_ids = [survivor.id] + [d.id for d in duplicates if d.id != survivor.id]

    with transaction.atomic():
        locked_map = {
            r.id: r
            for r in model_cls.objects.select_for_update().filter(workspace=workspace, id__in=all_ids)
        }
        if survivor.id not in locked_map:
            raise CrmDomainError('Surviving record was not found in this workspace.', status_code=404)
        locked_survivor = locked_map[survivor.id]
        locked_dups = [locked_map[d_id] for d_id in all_ids[1:] if d_id in locked_map]

        if not locked_dups and not override_payload:
            return locked_survivor, [], {'merged_ids': [], 'repointed_counts': {}}

        survivor_before = _record_snapshot(locked_survivor, object_key)
        merged_snapshots: list[dict[str, Any]] = []
        changed_fields: list[str] = []
        total_repointed: dict[str, int] = {}

        if override_payload:
            for field_name, val in override_payload.items():
                if field_name in ('name', 'email', 'phone', 'notes') or (
                    object_key == 'account' and field_name == 'city'
                ) or (
                    object_key == 'contact' and field_name in ('title', 'sms_consent', 'account_id')
                ):
                    if getattr(locked_survivor, field_name) != val:
                        setattr(locked_survivor, field_name, val)
                        changed_fields.append(field_name)

        for dup in locked_dups:
            dup_snap = _record_snapshot(dup, object_key)
            merged_snapshots.append(dup_snap)
            dup_data = dict(dup_snap)
            dup_data['source_lead_id'] = dup.source_lead_id
            changed_fields.extend(
                _apply_merge_fields_to_survivor(locked_survivor, dup_data, object_key)
            )
            repointed = _repoint_all_relations(workspace, object_key, dup.id, locked_survivor.id)
            for k, v in repointed.items():
                total_repointed[k] = total_repointed.get(k, 0) + v
            _resolve_suggestions_for_merge(
                workspace,
                object_key,
                locked_survivor.id,
                dup.id,
                resolved_by=user,
            )

        if changed_fields:
            locked_survivor.save()

        for dup in locked_dups:
            dup.delete()

        unique_changed = list(dict.fromkeys(changed_fields))
        _write_merge_audit(
            workspace,
            user,
            object_key,
            locked_survivor,
            survivor_before=survivor_before,
            merged_snapshots=merged_snapshots,
            match_reasons=match_reasons,
            mode=mode,
            repointed_counts=total_repointed,
            actor_kind=actor_kind,
        )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    return (
        locked_survivor,
        unique_changed,
        {
            'survivor_id': locked_survivor.id,
            'survivor_code': _record_code(object_key, locked_survivor.id),
            'merged_ids': [s['id'] for s in merged_snapshots if s.get('id') is not None],
            'merged_codes': [s['record_code'] for s in merged_snapshots if s.get('id') is not None],
            'match_reasons': match_reasons,
            'repointed_counts': total_repointed,
        },
    )


def merge_incoming_into_survivors(
    workspace,
    user,
    object_key: str,
    matches: list[tuple[Any, list[str]]],
    incoming_data: dict[str, Any],
    *,
    mode: str,
    actor_kind: str = AuditLog.ACTOR_KIND_PERSON,
) -> tuple[Any, list[str], dict[str, Any]]:
    """Auto-merge incoming create/lead-conversion payload (and any multi-matches) into oldest survivor."""
    model_cls = get_model_for_object(object_key)
    ordered = sorted(matches, key=lambda pair: pair[0].id)
    all_ids = [rec.id for rec, _ in ordered]
    combined_reasons: list[str] = []
    for _, reasons in ordered:
        for r in reasons:
            if r not in combined_reasons:
                combined_reasons.append(r)

    with transaction.atomic():
        locked_map = {
            r.id: r
            for r in model_cls.objects.select_for_update().filter(workspace=workspace, id__in=all_ids)
        }
        locked_ordered = [locked_map[rid] for rid in all_ids if rid in locked_map]
        if not locked_ordered:
            raise CrmDomainError('Matched duplicate records no longer exist.', status_code=409)
        survivor = locked_ordered[0]
        extra_dups = locked_ordered[1:]

        survivor_before = _record_snapshot(survivor, object_key)
        merged_snapshots: list[dict[str, Any]] = []
        changed_fields: list[str] = []
        total_repointed: dict[str, int] = {}

        # Merge any additional exact-match existing records into the oldest survivor first
        for dup in extra_dups:
            dup_snap = _record_snapshot(dup, object_key)
            merged_snapshots.append(dup_snap)
            dup_data = dict(dup_snap)
            dup_data['source_lead_id'] = dup.source_lead_id
            changed_fields.extend(_apply_merge_fields_to_survivor(survivor, dup_data, object_key))
            repointed = _repoint_all_relations(workspace, object_key, dup.id, survivor.id)
            for k, v in repointed.items():
                total_repointed[k] = total_repointed.get(k, 0) + v
            _resolve_suggestions_for_merge(
                workspace,
                object_key,
                survivor.id,
                dup.id,
                resolved_by=user,
            )

        # Merge incoming payload into survivor
        merged_snapshots.append(_incoming_snapshot(incoming_data, object_key))
        changed_fields.extend(
            _apply_merge_fields_to_survivor(survivor, incoming_data, object_key)
        )

        if changed_fields:
            survivor.save()

        for dup in extra_dups:
            dup.delete()

        unique_changed = list(dict.fromkeys(changed_fields))
        _write_merge_audit(
            workspace,
            user,
            object_key,
            survivor,
            survivor_before=survivor_before,
            merged_snapshots=merged_snapshots,
            match_reasons=combined_reasons,
            mode=mode,
            repointed_counts=total_repointed,
            actor_kind=actor_kind,
        )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    return (
        survivor,
        unique_changed,
        {
            'survivor_id': survivor.id,
            'survivor_code': _record_code(object_key, survivor.id),
            'merged_ids': [s['id'] for s in merged_snapshots if s.get('id') is not None],
            'merged_codes': [s['record_code'] for s in merged_snapshots if s.get('id') is not None],
            'match_reasons': combined_reasons,
            'repointed_counts': total_repointed,
        },
    )


def compute_fuzzy_pair_score(
    object_key: str,
    rec_a,
    rec_b,
) -> tuple[float, list[str], str]:
    """Compute deterministic fuzzy similarity between two distinct records of the same object_key.

    Returns (score, reasons, likelihood). Exact email/phone pairs are excluded here because they
    auto-merge instead of waiting as suggestions.
    """
    score = 0.0
    reasons: list[str] = []

    na = ' '.join(str(rec_a.name or '').strip().lower().split())
    nb = ' '.join(str(rec_b.name or '').strip().lower().split())
    if na and nb:
        if na == nb:
            score = max(score, 0.9)
            reasons.append('Exact name match')
        else:
            ratio = difflib.SequenceMatcher(None, na, nb).ratio()
            if ratio >= 0.72:
                score += ratio * 0.78
                reasons.append('Similar name')
            else:
                ta = {w for w in re.split(r'\W+', na) if len(w) >= 3}
                tb = {w for w in re.split(r'\W+', nb) if len(w) >= 3}
                if ta and tb and len(ta & tb) >= 1:
                    overlap = len(ta & tb) / max(len(ta), len(tb))
                    if overlap >= 0.5:
                        score += 0.58 * overlap
                        reasons.append('Shared name terms')

    if object_key == 'account':
        ea = normalize_email(rec_a.email)
        eb = normalize_email(rec_b.email)
        if ea and eb and ea != eb and '@' in ea and '@' in eb:
            da = ea.split('@', 1)[1]
            db = eb.split('@', 1)[1]
            if da == db and da not in GENERIC_EMAIL_DOMAINS:
                score += 0.25
                reasons.append('Same email domain')

    likelihood = (
        DuplicateSuggestion.LIKELIHOOD_HIGH
        if score >= 0.75
        else DuplicateSuggestion.LIKELIHOOD_MEDIUM
        if score >= 0.45
        else DuplicateSuggestion.LIKELIHOOD_LOW
    )
    return round(min(score, 0.99), 4), reasons, likelihood


def upsert_duplicate_suggestion(
    workspace,
    object_key: str,
    id_a: int,
    id_b: int,
    *,
    score: float,
    reasons: list[str],
    likelihood: str,
    summary: str = '',
    source: str = DuplicateSuggestion.SOURCE_AUTO_SCAN,
    created_by=None,
) -> DuplicateSuggestion | None:
    """Create or refresh a pending DuplicateSuggestion; never overwrites dismissed or merged rows."""
    if id_a == id_b:
        return None
    pair_a, pair_b = _canonical_pair(id_a, id_b)
    existing = DuplicateSuggestion.objects.filter(
        workspace=workspace,
        object_key=object_key,
        primary_record_id=pair_a,
        secondary_record_id=pair_b,
    ).first()
    if existing is not None:
        if existing.status in (
            DuplicateSuggestion.STATUS_DISMISSED,
            DuplicateSuggestion.STATUS_MERGED,
        ):
            return existing
        changed = False
        if score > existing.similarity_score:
            existing.similarity_score = score
            changed = True
        merged_reasons = list(dict.fromkeys(list(existing.match_reasons or []) + list(reasons or [])))
        if merged_reasons != (existing.match_reasons or []):
            existing.match_reasons = merged_reasons
            changed = True
        if summary and (source == DuplicateSuggestion.SOURCE_AI_ASSIST or not existing.summary):
            existing.summary = summary[:500]
            changed = True
        if source == DuplicateSuggestion.SOURCE_AI_ASSIST and existing.source != DuplicateSuggestion.SOURCE_AI_ASSIST:
            existing.source = source
            existing.likelihood = likelihood
            changed = True
        if changed:
            existing.save()
        return existing

    return DuplicateSuggestion.objects.create(
        workspace=workspace,
        object_key=object_key,
        primary_record_id=pair_a,
        secondary_record_id=pair_b,
        status=DuplicateSuggestion.STATUS_PENDING,
        likelihood=likelihood,
        similarity_score=score,
        match_reasons=list(dict.fromkeys(reasons or [])),
        summary=(summary or f'Possible duplicate based on {", ".join(reasons)}.')[:500],
        source=source,
        created_by=created_by,
    )


def scan_fuzzy_duplicates_for_record(
    workspace,
    object_key: str,
    record,
    *,
    actor_user=None,
) -> list[DuplicateSuggestion]:
    """Deterministically find and upsert fuzzy duplicate suggestions for a single saved record."""
    if object_key not in DUPLICATE_OBJECT_KEYS or record is None:
        return []
    model_cls = get_model_for_object(object_key)
    candidates = list(
        model_cls.objects.filter(workspace=workspace)
        .exclude(id=record.id)
        .order_by('-updated_at', '-id')[:MAX_SCAN_RECORDS]
    )
    created: list[DuplicateSuggestion] = []
    rec_email = normalize_email(record.email)
    rec_phone = normalize_duplicate_phone(record.phone)
    for other in candidates:
        other_email = normalize_email(other.email)
        other_phone = normalize_duplicate_phone(other.phone)
        if (rec_email and other_email and rec_email == other_email) or (
            rec_phone and other_phone and rec_phone == other_phone
        ):
            continue
        score, reasons, likelihood = compute_fuzzy_pair_score(object_key, record, other)
        if score >= 0.35 and reasons:
            sug = upsert_duplicate_suggestion(
                workspace,
                object_key,
                record.id,
                other.id,
                score=score,
                reasons=reasons,
                likelihood=likelihood,
                summary=f'{record.name} and {other.name} share: {", ".join(reasons).lower()}.',
                source=DuplicateSuggestion.SOURCE_AUTO_SCAN,
                created_by=actor_user,
            )
            if sug and sug.status == DuplicateSuggestion.STATUS_PENDING:
                created.append(sug)
            if len(created) >= MAX_SUGGESTION_PAIRS_PER_RECORD:
                break
    return created


def scan_workspace_duplicates(
    workspace,
    user,
    object_key: str | None = None,
) -> dict[str, Any]:
    """Run deterministic fuzzy duplicate scan for Account, Contact, or both."""
    keys = [object_key] if object_key in DUPLICATE_OBJECT_KEYS else list(DUPLICATE_OBJECT_KEYS)
    if object_key is not None and object_key not in DUPLICATE_OBJECT_KEYS:
        raise CrmDomainError('object_key must be account or contact.', status_code=400)

    scanned_pairs = 0
    new_or_pending = 0
    for key in keys:
        if not user_has_object_right(user, workspace, key, 'read'):
            if object_key is not None:
                raise CrmDomainError(f'You do not have permission to read {key} records.', status_code=403)
            continue
        model_cls = get_model_for_object(key)
        vis_q = build_record_visibility_q(user, workspace)
        records = list(
            model_cls.objects.filter(workspace=workspace)
            .filter(vis_q)
            .order_by('id')[:MAX_SCAN_RECORDS]
        )
        for i in range(len(records)):
            a = records[i]
            ea = normalize_email(a.email)
            pa = normalize_duplicate_phone(a.phone)
            for j in range(i + 1, len(records)):
                b = records[j]
                eb = normalize_email(b.email)
                pb = normalize_duplicate_phone(b.phone)
                if (ea and eb and ea == eb) or (pa and pb and pa == pb):
                    continue
                scanned_pairs += 1
                score, reasons, likelihood = compute_fuzzy_pair_score(key, a, b)
                if score >= 0.35 and reasons:
                    sug = upsert_duplicate_suggestion(
                        workspace,
                        key,
                        a.id,
                        b.id,
                        score=score,
                        reasons=reasons,
                        likelihood=likelihood,
                        summary=f'{a.name} and {b.name} share: {", ".join(reasons).lower()}.',
                        source=DuplicateSuggestion.SOURCE_AUTO_SCAN,
                        created_by=user,
                    )
                    if sug and sug.status == DuplicateSuggestion.STATUS_PENDING:
                        new_or_pending += 1

    return {
        'scanned_objects': keys,
        'scanned_pairs': scanned_pairs,
        'pending_matches_found': new_or_pending,
        'suggestions': list_duplicate_suggestions(
            workspace, user, object_key=object_key, status=DuplicateSuggestion.STATUS_PENDING
        ),
    }


def _filter_visible_reasons(user, workspace, object_key: str, reasons: list[str]) -> list[str]:
    if is_workspace_owner(user, workspace):
        return list(reasons or [])
    can_see_email = get_field_right(user, workspace, object_key, 'email') != FIELD_RIGHT_HIDDEN
    can_see_phone = get_field_right(user, workspace, object_key, 'phone') != FIELD_RIGHT_HIDDEN
    can_see_name = get_field_right(user, workspace, object_key, 'name') != FIELD_RIGHT_HIDDEN
    out: list[str] = []
    for r in reasons or []:
        rl = str(r).lower()
        if 'email' in rl and not can_see_email:
            continue
        if 'phone' in rl and not can_see_phone:
            continue
        if 'name' in rl and not can_see_name:
            continue
        out.append(r)
    return out


def _serialize_suggestion(suggestion: DuplicateSuggestion, rec_a, rec_b, *, user, workspace) -> dict[str, Any]:
    from .crm_service import serialize_crm_record

    key = suggestion.object_key
    can_update = user_has_object_right(user, workspace, key, 'update')
    can_delete = user_has_object_right(user, workspace, key, 'delete')
    return {
        'id': suggestion.id,
        'object_key': key,
        'primary_record_id': suggestion.primary_record_id,
        'secondary_record_id': suggestion.secondary_record_id,
        'status': suggestion.status,
        'likelihood': suggestion.likelihood,
        'similarity_score': suggestion.similarity_score,
        'match_reasons': _filter_visible_reasons(user, workspace, key, suggestion.match_reasons),
        'summary': suggestion.summary,
        'source': suggestion.source,
        'merged_into_record_id': suggestion.merged_into_record_id,
        'resolved_at': suggestion.resolved_at.isoformat() if suggestion.resolved_at else None,
        'created_at': suggestion.created_at.isoformat() if suggestion.created_at else None,
        'updated_at': suggestion.updated_at.isoformat() if suggestion.updated_at else None,
        'record_a': serialize_crm_record(rec_a, key, user=user, workspace=workspace) if rec_a else None,
        'record_b': serialize_crm_record(rec_b, key, user=user, workspace=workspace) if rec_b else None,
        'can_merge': bool(can_update and can_delete and rec_a and rec_b and suggestion.status == DuplicateSuggestion.STATUS_PENDING),
        'can_dismiss': bool(can_update and rec_a and rec_b and suggestion.status == DuplicateSuggestion.STATUS_PENDING),
        'can_reopen': bool(can_update and rec_a and rec_b and suggestion.status == DuplicateSuggestion.STATUS_DISMISSED),
    }


def list_duplicate_suggestions(
    workspace,
    user,
    *,
    object_key: str | None = None,
    status: str = DuplicateSuggestion.STATUS_PENDING,
) -> dict[str, Any]:
    if object_key is not None and object_key not in DUPLICATE_OBJECT_KEYS:
        raise CrmDomainError('object_key must be account or contact.', status_code=400)
    keys = [object_key] if object_key else list(DUPLICATE_OBJECT_KEYS)
    readable_keys = [k for k in keys if user_has_object_right(user, workspace, k, 'read')]
    if not readable_keys:
        return {'results': [], 'counts': {'pending': 0, 'dismissed': 0, 'merged': 0}}

    base_qs = DuplicateSuggestion.objects.filter(workspace=workspace, object_key__in=readable_keys)
    records_by_key_id: dict[tuple[str, int], Any] = {}
    for key in readable_keys:
        model_cls = get_model_for_object(key)
        needed_ids = set()
        for p_id, s_id in base_qs.filter(object_key=key).values_list('primary_record_id', 'secondary_record_id'):
            needed_ids.add(p_id)
            needed_ids.add(s_id)
        if needed_ids:
            for rec in model_cls.objects.filter(workspace=workspace, id__in=needed_ids):
                if user_can_see_record(user, workspace, rec):
                    records_by_key_id[(key, rec.id)] = rec

    counts = {'pending': 0, 'dismissed': 0, 'merged': 0}
    results: list[dict[str, Any]] = []
    valid_statuses = {
        DuplicateSuggestion.STATUS_PENDING,
        DuplicateSuggestion.STATUS_DISMISSED,
        DuplicateSuggestion.STATUS_MERGED,
        'all',
    }
    target_status = status if status in valid_statuses else DuplicateSuggestion.STATUS_PENDING

    for sug in base_qs:
        rec_a = records_by_key_id.get((sug.object_key, sug.primary_record_id))
        rec_b = records_by_key_id.get((sug.object_key, sug.secondary_record_id))
        if sug.status == DuplicateSuggestion.STATUS_MERGED:
            survivor_rec = records_by_key_id.get((sug.object_key, sug.merged_into_record_id))
            if survivor_rec is None:
                continue
        elif rec_a is None or rec_b is None:
            continue
        if sug.status in counts:
            counts[sug.status] += 1
        if target_status == 'all' or sug.status == target_status:
            results.append(_serialize_suggestion(sug, rec_a, rec_b, user=user, workspace=workspace))

    return {'results': results, 'counts': counts}


def get_pending_duplicate_count(workspace, user, object_key: str | None = None) -> int:
    data = list_duplicate_suggestions(
        workspace, user, object_key=object_key, status=DuplicateSuggestion.STATUS_PENDING
    )
    return int(data['counts']['pending'])


def confirm_duplicate_suggestion(
    workspace,
    user,
    suggestion_id: int,
    *,
    primary_record_id: int | None = None,
) -> dict[str, Any]:
    sug = DuplicateSuggestion.objects.filter(workspace=workspace, id=suggestion_id).first()
    if sug is None:
        raise CrmDomainError('Duplicate suggestion not found.', status_code=404)
    key = sug.object_key
    if not (
        user_has_object_right(user, workspace, key, 'update')
        and user_has_object_right(user, workspace, key, 'delete')
    ):
        raise CrmDomainError(
            f'You need update and delete permissions on {key} to merge duplicate records.',
            status_code=403,
        )
    if sug.status != DuplicateSuggestion.STATUS_PENDING:
        raise CrmDomainError('Only pending duplicate suggestions can be merged.', status_code=409)

    model_cls = get_model_for_object(key)
    rec_a = model_cls.objects.filter(workspace=workspace, id=sug.primary_record_id).first()
    rec_b = model_cls.objects.filter(workspace=workspace, id=sug.secondary_record_id).first()
    if rec_a is None or rec_b is None:
        sug.status = DuplicateSuggestion.STATUS_MERGED
        sug.resolved_by = user
        sug.resolved_at = timezone.now()
        sug.save(update_fields=['status', 'resolved_by', 'resolved_at', 'updated_at'])
        raise CrmDomainError('One or both records no longer exist.', status_code=404)
    if not (user_can_see_record(user, workspace, rec_a) and user_can_see_record(user, workspace, rec_b)):
        raise CrmDomainError('You do not have access to both records in this suggestion.', status_code=403)

    if primary_record_id is not None:
        pid = int(primary_record_id)
        if pid == rec_a.id:
            survivor, duplicate = rec_a, rec_b
        elif pid == rec_b.id:
            survivor, duplicate = rec_b, rec_a
        else:
            raise CrmDomainError('primary_record_id must be one of the two suggested records.', status_code=400)
    else:
        survivor, duplicate = (rec_a, rec_b) if rec_a.id <= rec_b.id else (rec_b, rec_a)

    merged_survivor, _, merge_info = merge_crm_records(
        workspace,
        user,
        key,
        survivor,
        [duplicate],
        match_reasons=list(sug.match_reasons or ['Confirmed fuzzy duplicate']),
        mode='manual_confirm',
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
    )
    from .crm_service import serialize_crm_record

    return {
        'message': (
            f'Merged {_record_code(key, duplicate.id)} into '
            f'{_record_code(key, merged_survivor.id)} ({merged_survivor.name}).'
        ),
        'suggestion_id': sug.id,
        'status': DuplicateSuggestion.STATUS_MERGED,
        'merge_info': merge_info,
        'record': serialize_crm_record(merged_survivor, key, include_detail=True, user=user, workspace=workspace),
    }


def dismiss_duplicate_suggestion(workspace, user, suggestion_id: int) -> dict[str, Any]:
    sug = DuplicateSuggestion.objects.filter(workspace=workspace, id=suggestion_id).first()
    if sug is None:
        raise CrmDomainError('Duplicate suggestion not found.', status_code=404)
    key = sug.object_key
    if not user_has_object_right(user, workspace, key, 'update'):
        raise CrmDomainError(f'You do not have permission to dismiss {key} duplicate suggestions.', status_code=403)
    if sug.status != DuplicateSuggestion.STATUS_PENDING:
        raise CrmDomainError('Only pending duplicate suggestions can be dismissed.', status_code=409)

    model_cls = get_model_for_object(key)
    rec_a = model_cls.objects.filter(workspace=workspace, id=sug.primary_record_id).first()
    rec_b = model_cls.objects.filter(workspace=workspace, id=sug.secondary_record_id).first()
    if rec_a is None or rec_b is None:
        raise CrmDomainError('One or both records no longer exist.', status_code=404)
    if not (user_can_see_record(user, workspace, rec_a) and user_can_see_record(user, workspace, rec_b)):
        raise CrmDomainError('You do not have access to both records in this suggestion.', status_code=403)

    sug.status = DuplicateSuggestion.STATUS_DISMISSED
    sug.resolved_by = user
    sug.resolved_at = timezone.now()
    sug.save(update_fields=['status', 'resolved_by', 'resolved_at', 'updated_at'])

    record_audit_event(
        workspace=workspace,
        object_type=key,
        object_id=rec_a.id,
        record_label=f'{rec_a.name} ({_record_code(key, rec_a.id)})',
        action=AuditLog.ACTION_UPDATE,
        field_name='duplicate_suggestion_dismissed',
        previous_value={'status': 'pending', 'other_id': rec_b.id, 'other_code': _record_code(key, rec_b.id)},
        new_value={'status': 'dismissed', 'suggestion_id': sug.id},
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
        record=rec_a,
    )
    return {
        'message': 'Duplicate suggestion dismissed. Both records were kept separate.',
        'suggestion_id': sug.id,
        'status': DuplicateSuggestion.STATUS_DISMISSED,
    }


def reopen_duplicate_suggestion(workspace, user, suggestion_id: int) -> dict[str, Any]:
    sug = DuplicateSuggestion.objects.filter(workspace=workspace, id=suggestion_id).first()
    if sug is None:
        raise CrmDomainError('Duplicate suggestion not found.', status_code=404)
    key = sug.object_key
    if not user_has_object_right(user, workspace, key, 'update'):
        raise CrmDomainError(f'You do not have permission to reopen {key} duplicate suggestions.', status_code=403)
    if sug.status != DuplicateSuggestion.STATUS_DISMISSED:
        raise CrmDomainError('Only dismissed duplicate suggestions can be reopened.', status_code=409)

    model_cls = get_model_for_object(key)
    rec_a = model_cls.objects.filter(workspace=workspace, id=sug.primary_record_id).first()
    rec_b = model_cls.objects.filter(workspace=workspace, id=sug.secondary_record_id).first()
    if rec_a is None or rec_b is None:
        raise CrmDomainError('One or both records no longer exist.', status_code=404)
    if not (user_can_see_record(user, workspace, rec_a) and user_can_see_record(user, workspace, rec_b)):
        raise CrmDomainError('You do not have access to both records in this suggestion.', status_code=403)

    sug.status = DuplicateSuggestion.STATUS_PENDING
    sug.resolved_by = None
    sug.resolved_at = None
    sug.save(update_fields=['status', 'resolved_by', 'resolved_at', 'updated_at'])
    return {
        'message': 'Duplicate suggestion reopened.',
        'suggestion_id': sug.id,
        'status': DuplicateSuggestion.STATUS_PENDING,
    }
