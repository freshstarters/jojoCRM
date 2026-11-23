"""Campaign domain helpers, member-list management, and serialization (S4.2)."""

from __future__ import annotations

from django.db import transaction

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..models import (
    AuditLog,
    Campaign,
    CampaignMember,
    Contact,
    Lead,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    build_record_visibility_q,
    get_field_right,
    is_workspace_owner,
    user_can_see_record,
    user_has_object_right,
)

CAMPAIGN_CHANNEL_LABELS: dict[str, str] = {
    Campaign.CHANNEL_EMAIL: 'Email',
    Campaign.CHANNEL_SMS: 'SMS',
    Campaign.CHANNEL_CALL: 'Phone calls',
}

CAMPAIGN_CHANNEL_OPTIONS: list[dict[str, str]] = [
    {'value': Campaign.CHANNEL_EMAIL, 'label': 'Email'},
    {'value': Campaign.CHANNEL_SMS, 'label': 'SMS'},
    {'value': Campaign.CHANNEL_CALL, 'label': 'Phone calls'},
]

_CHANNEL_ALIASES: dict[str, str] = {
    'email': Campaign.CHANNEL_EMAIL,
    'e-mail': Campaign.CHANNEL_EMAIL,
    'mail': Campaign.CHANNEL_EMAIL,
    'sms': Campaign.CHANNEL_SMS,
    'text': Campaign.CHANNEL_SMS,
    'call': Campaign.CHANNEL_CALL,
    'calls': Campaign.CHANNEL_CALL,
    'phone': Campaign.CHANNEL_CALL,
    'phone call': Campaign.CHANNEL_CALL,
    'phone calls': Campaign.CHANNEL_CALL,
    'phone-call': Campaign.CHANNEL_CALL,
    'phone_call': Campaign.CHANNEL_CALL,
    'phone-call tasks': Campaign.CHANNEL_CALL,
    'phone call tasks': Campaign.CHANNEL_CALL,
}


def normalize_campaign_channel(raw_value) -> str:
    """Validate and normalize a Campaign channel into email, sms, or call."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise CrmDomainError('Channel is required.', status_code=400)
    cleaned = ' '.join(raw_value.strip().lower().split())
    canonical = _CHANNEL_ALIASES.get(cleaned)
    if canonical is None:
        raise CrmDomainError(
            'Channel must be one of: email, sms, call.',
            status_code=400,
        )
    return canonical


def normalize_campaign_status(raw_value, *, allow_sent: bool = False) -> str:
    """Validate and normalize a Campaign status (Sent is reserved for Sprint 6 execution)."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise CrmDomainError('Status is required.', status_code=400)
    cleaned = ' '.join(raw_value.strip().split())
    if not allow_sent and cleaned.lower() == Campaign.STATUS_SENT.lower():
        raise CrmDomainError(
            'Campaigns cannot be marked Sent in S4.2. Sending activates in Sprint 6; choose Draft, Planned, Paused, or Cancelled.',
            status_code=400,
        )
    allowed = Campaign.ALL_STATUSES if allow_sent else Campaign.EDITABLE_STATUSES
    by_lower = {choice.lower(): choice for choice in allowed}
    canonical = by_lower.get(cleaned.lower())
    if canonical is None:
        raise CrmDomainError(
            f'Status must be one of: {", ".join(allowed)}.',
            status_code=400,
        )
    return canonical


def validate_campaign_dates(start_date, end_date) -> None:
    """Require start_date and end_date with end_date >= start_date."""
    if start_date is None:
        raise CrmDomainError('Start date is required.', status_code=400)
    if end_date is None:
        raise CrmDomainError('End date is required.', status_code=400)
    if end_date < start_date:
        raise CrmDomainError('End date cannot be earlier than start date.', status_code=400)


def _is_table_enabled(workspace, object_key: str) -> bool:
    return WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key=object_key,
        is_enabled=True,
    ).exists()


def _ensure_campaign_enabled_and_right(user, workspace, right: str) -> None:
    from .catalog_service import ensure_workspace_catalog

    ensure_workspace_catalog(workspace)
    if not _is_table_enabled(workspace, 'campaign'):
        raise CrmDomainError('Campaign table is not enabled in this workspace.', status_code=404)
    if not user_has_object_right(user, workspace, 'campaign', right):
        raise CrmDomainError(
            f'Your role does not have {right} permission for Campaign.',
            status_code=403,
        )


def _ensure_members_field_access(user, workspace, *, require_editable: bool) -> None:
    if is_workspace_owner(user, workspace):
        return
    level = get_field_right(user, workspace, 'campaign', 'members')
    if require_editable and level != FIELD_RIGHT_EDITABLE:
        level_label = 'hidden' if level == FIELD_RIGHT_HIDDEN else 'read-only'
        raise CrmDomainError(
            f'Your role cannot modify Members because this field is {level_label}.',
            status_code=403,
        )
    if not require_editable and level == FIELD_RIGHT_HIDDEN:
        raise CrmDomainError(
            'Your role cannot view Campaign members because this field is hidden.',
            status_code=403,
        )


def _visible_target_label(record, object_key: str, *, user, workspace) -> str:
    if user is None or workspace is None or is_workspace_owner(user, workspace):
        return record.name
    primary = 'name'
    if get_field_right(user, workspace, object_key, primary) == FIELD_RIGHT_HIDDEN:
        prefix = 'CON' if object_key == 'contact' else 'LD'
        return f'{prefix}-{record.id}'
    return record.name


def _can_caller_read_member(member: CampaignMember, *, user, workspace, contact_readable: bool, lead_readable: bool) -> bool:
    if member.member_type == CampaignMember.MEMBER_TYPE_CONTACT:
        if not contact_readable or member.contact is None:
            return False
        return user is None or user_can_see_record(user, workspace, member.contact)
    if member.member_type == CampaignMember.MEMBER_TYPE_LEAD:
        if not lead_readable or member.lead is None:
            return False
        return user is None or user_can_see_record(user, workspace, member.lead)
    return False


def serialize_campaign_member(member: CampaignMember, *, user=None, workspace=None) -> dict:
    """Serialize one CampaignMember row, enforcing S2.4 Contact/Lead field rights."""
    ws = workspace or member.workspace
    if member.member_type == CampaignMember.MEMBER_TYPE_CONTACT and member.contact is not None:
        target = member.contact
        obj_key = 'contact'
        prefix = 'CON'
        company = ''
        if (
            target.account_id
            and target.account is not None
            and (user is None or (
                _is_table_enabled(ws, 'account')
                and user_has_object_right(user, ws, 'account', 'read')
                and user_can_see_record(user, ws, target.account)
                and get_field_right(user, ws, 'contact', 'account') != FIELD_RIGHT_HIDDEN
                and get_field_right(user, ws, 'account', 'name') != FIELD_RIGHT_HIDDEN
            ))
        ):
            company = target.account.name
        lead_status = None
    else:
        target = member.lead
        obj_key = 'lead'
        prefix = 'LD'
        company = (
            target.company
            if user is None or get_field_right(user, ws, 'lead', 'company') != FIELD_RIGHT_HIDDEN
            else ''
        )
        lead_status = (
            target.status
            if user is None or get_field_right(user, ws, 'lead', 'status') != FIELD_RIGHT_HIDDEN
            else None
        )

    email_vis = user is None or get_field_right(user, ws, obj_key, 'email') != FIELD_RIGHT_HIDDEN
    phone_vis = user is None or get_field_right(user, ws, obj_key, 'phone') != FIELD_RIGHT_HIDDEN
    sms_vis = user is None or get_field_right(user, ws, obj_key, 'sms_consent') != FIELD_RIGHT_HIDDEN

    return {
        'id': member.id,
        'campaign_id': member.campaign_id,
        'member_type': member.member_type,
        'target_id': target.id,
        'contact_id': member.contact_id,
        'lead_id': member.lead_id,
        'record_code': f'{prefix}-{target.id}',
        'name': _visible_target_label(target, obj_key, user=user, workspace=ws),
        'email': target.email if email_vis else '',
        'phone': target.phone if phone_vis else '',
        'sms_consent': bool(target.sms_consent) if sms_vis else None,
        'company': company,
        'lead_status': lead_status,
        'added_at': member.added_at.isoformat() if member.added_at else None,
        'added_by': (
            {'id': member.added_by_id, 'email': member.added_by.email}
            if member.added_by_id and member.added_by
            else None
        ),
    }


def get_campaign_members_snapshot(campaign: Campaign, *, user, workspace) -> dict:
    """Return visible CampaignMember rows plus hidden/total counts for a Campaign."""
    contact_readable = _is_table_enabled(workspace, 'contact') and (
        user is None or user_has_object_right(user, workspace, 'contact', 'read')
    )
    lead_readable = _is_table_enabled(workspace, 'lead') and (
        user is None or user_has_object_right(user, workspace, 'lead', 'read')
    )
    prefetched = getattr(campaign, '_prefetched_objects_cache', None) or {}
    if 'members' in prefetched:
        rows = sorted(
            list(campaign.members.all()),
            key=lambda m: (m.added_at, m.id),
        )
    else:
        rows = list(
            CampaignMember.objects.filter(workspace=workspace, campaign=campaign)
            .select_related('contact', 'contact__account', 'lead', 'added_by')
            .order_by('added_at', 'id')
        )
    visible_items: list[dict] = []
    hidden_count = 0
    for row in rows:
        if _can_caller_read_member(
            row,
            user=user,
            workspace=workspace,
            contact_readable=contact_readable,
            lead_readable=lead_readable,
        ):
            visible_items.append(serialize_campaign_member(row, user=user, workspace=workspace))
        else:
            hidden_count += 1
    return {
        'members': visible_items,
        'member_count': len(visible_items),
        'visible_member_count': len(visible_items),
        'hidden_member_count': hidden_count,
        'total_member_count': len(rows),
    }


def _parse_member_spec(item) -> tuple[str, int]:
    """Normalize a single member input dict into (member_type, target_id)."""
    if not isinstance(item, dict):
        raise CrmDomainError('Each campaign member must be an object.', status_code=400)

    raw_type = item.get('member_type') or item.get('type') or item.get('kind')
    contact_id = item.get('contact_id')
    lead_id = item.get('lead_id')
    generic_id = item.get('target_id') if item.get('target_id') is not None else item.get('id')

    if contact_id not in (None, ''):
        member_type = CampaignMember.MEMBER_TYPE_CONTACT
        raw_pk = contact_id
    elif lead_id not in (None, ''):
        member_type = CampaignMember.MEMBER_TYPE_LEAD
        raw_pk = lead_id
    else:
        if not isinstance(raw_type, str) or not raw_type.strip():
            raise CrmDomainError(
                'Specify member_type ("contact" or "lead") and target_id, or contact_id / lead_id.',
                status_code=400,
            )
        norm_type = raw_type.strip().lower()
        if norm_type in ('contact', 'contacts'):
            member_type = CampaignMember.MEMBER_TYPE_CONTACT
        elif norm_type in ('lead', 'leads'):
            member_type = CampaignMember.MEMBER_TYPE_LEAD
        else:
            raise CrmDomainError('member_type must be contact or lead.', status_code=400)
        raw_pk = generic_id

    if raw_pk in (None, '') or isinstance(raw_pk, bool):
        raise CrmDomainError('Member record ID is required.', status_code=400)
    try:
        target_id = int(raw_pk)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError('Member record ID must be a positive integer.', status_code=400) from exc
    if target_id <= 0:
        raise CrmDomainError('Member record ID must be a positive integer.', status_code=400)
    return member_type, target_id


def _resolve_member_target(workspace, user, member_type: str, target_id: int):
    """Validate table availability, S2.4 read rights, and record visibility for a Contact or Lead."""
    if member_type == CampaignMember.MEMBER_TYPE_CONTACT:
        if not _is_table_enabled(workspace, 'contact'):
            raise CrmDomainError('Contact table is not enabled in this workspace.', status_code=400)
        if not user_has_object_right(user, workspace, 'contact', 'read'):
            raise CrmDomainError('Your role does not have read permission for Contact.', status_code=403)
        contact = (
            Contact.objects.select_related('account')
            .filter(workspace=workspace, id=target_id)
            .filter(build_record_visibility_q(user, workspace))
            .first()
        )
        if contact is None:
            raise CrmDomainError('Selected Contact was not found in this workspace.', status_code=404)
        return contact, None

    if not _is_table_enabled(workspace, 'lead'):
        raise CrmDomainError('Lead table is not enabled in this workspace.', status_code=400)
    if not user_has_object_right(user, workspace, 'lead', 'read'):
        raise CrmDomainError('Your role does not have read permission for Lead.', status_code=403)
    lead = (
        Lead.objects.filter(workspace=workspace, id=target_id)
        .filter(build_record_visibility_q(user, workspace))
        .first()
    )
    if lead is None:
        raise CrmDomainError('Selected Lead was not found in this workspace.', status_code=404)
    return None, lead


def attach_members_to_campaign(
    *,
    campaign: Campaign,
    workspace,
    user,
    specs: list[dict],
    raise_on_duplicate: bool,
    audit_members: bool,
) -> list[CampaignMember]:
    """Attach one or more Contact/Lead rows to a Campaign without sending or creating activities."""
    created_members: list[CampaignMember] = []
    seen_keys: set[tuple[str, int]] = set()
    campaign_label = campaign.name or f'CMP-{campaign.id}'

    for raw_item in specs:
        member_type, target_id = _parse_member_spec(raw_item)
        dedupe_key = (member_type, target_id)
        if dedupe_key in seen_keys:
            if raise_on_duplicate:
                raise CrmDomainError('Duplicate member in request.', status_code=409)
            continue
        seen_keys.add(dedupe_key)

        contact, lead = _resolve_member_target(workspace, user, member_type, target_id)
        existing_qs = CampaignMember.objects.filter(campaign=campaign, workspace=workspace)
        if member_type == CampaignMember.MEMBER_TYPE_CONTACT:
            exists = existing_qs.filter(contact=contact).exists()
        else:
            exists = existing_qs.filter(lead=lead).exists()

        if exists:
            if raise_on_duplicate:
                label = OBJECTS_BY_KEY[member_type].label
                raise CrmDomainError(
                    f'That {label} is already on this campaign.',
                    status_code=409,
                )
            continue

        member = CampaignMember.objects.create(
            workspace=workspace,
            campaign=campaign,
            member_type=member_type,
            contact=contact,
            lead=lead,
            added_by=user,
        )
        created_members.append(member)

        if audit_members:
            target_obj = contact if contact is not None else lead
            type_label = OBJECTS_BY_KEY[member_type].label
            record_audit_event(
                workspace=workspace,
                object_type='campaign',
                object_id=campaign.id,
                record_label=campaign_label,
                action=AuditLog.ACTION_UPDATE,
                field_name='member',
                previous_value=None,
                new_value=f'{target_obj.name} ({type_label})',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
                record=campaign,
            )

    return created_members


def list_campaign_members(workspace, user, campaign_id: int) -> dict:
    """List visible members for one Campaign."""
    _ensure_campaign_enabled_and_right(user, workspace, 'read')
    _ensure_members_field_access(user, workspace, require_editable=False)

    campaign = (
        Campaign.objects.filter(workspace=workspace, id=campaign_id)
        .filter(build_record_visibility_q(user, workspace))
        .first()
    )
    if campaign is None:
        raise CrmDomainError('Campaign not found.', status_code=404)

    snapshot = get_campaign_members_snapshot(campaign, user=user, workspace=workspace)
    return {
        'campaign_id': campaign.id,
        **snapshot,
    }


def add_campaign_members(workspace, user, campaign_id: int, payload: dict) -> dict:
    """Add one or more Leads/Contacts to a Campaign's member list."""
    _ensure_campaign_enabled_and_right(user, workspace, 'update')
    _ensure_members_field_access(user, workspace, require_editable=True)

    with transaction.atomic():
        campaign = (
            Campaign.objects.select_for_update()
            .filter(workspace=workspace, id=campaign_id)
            .first()
        )
        if campaign is None or not user_can_see_record(user, workspace, campaign):
            raise CrmDomainError('Campaign not found.', status_code=404)
        if campaign.status == Campaign.STATUS_SENT:
            raise CrmDomainError(
                'Cannot modify members because this campaign has already been sent.',
                status_code=409,
            )

        if isinstance(payload.get('members'), list):
            specs = payload['members']
            if not specs:
                raise CrmDomainError('Provide at least one Contact or Lead to add.', status_code=400)
            is_batch = True
        else:
            specs = [payload]
            is_batch = False

        created = attach_members_to_campaign(
            campaign=campaign,
            workspace=workspace,
            user=user,
            specs=specs,
            raise_on_duplicate=not is_batch,
            audit_members=True,
        )

    snapshot = get_campaign_members_snapshot(campaign, user=user, workspace=workspace)
    serialized_added = [
        serialize_campaign_member(m, user=user, workspace=workspace)
        for m in created
    ]
    return {
        'campaign_id': campaign.id,
        'added_count': len(serialized_added),
        'added': serialized_added,
        **snapshot,
        'message': (
            f'Added {len(serialized_added)} member{"s" if len(serialized_added) != 1 else ""} to {campaign.name}.'
            if serialized_added
            else 'All selected people are already on this campaign.'
        ),
    }


def remove_campaign_member(workspace, user, campaign_id: int, member_id: int) -> dict:
    """Remove a Contact or Lead from a Campaign's member list."""
    _ensure_campaign_enabled_and_right(user, workspace, 'update')
    _ensure_members_field_access(user, workspace, require_editable=True)

    with transaction.atomic():
        campaign = (
            Campaign.objects.select_for_update()
            .filter(workspace=workspace, id=campaign_id)
            .first()
        )
        if campaign is None or not user_can_see_record(user, workspace, campaign):
            raise CrmDomainError('Campaign not found.', status_code=404)
        if campaign.status == Campaign.STATUS_SENT:
            raise CrmDomainError(
                'Cannot remove members because this campaign has already been sent.',
                status_code=409,
            )

        member = (
            CampaignMember.objects.select_related('contact', 'lead')
            .filter(workspace=workspace, campaign=campaign, id=member_id)
            .first()
        )
        if member is None:
            raise CrmDomainError('Campaign member not found.', status_code=404)

        target_obj = member.contact if member.contact is not None else member.lead
        type_label = OBJECTS_BY_KEY[member.member_type].label
        target_name = target_obj.name if target_obj is not None else f'{type_label} #{member.id}'
        member.delete()

        record_audit_event(
            workspace=workspace,
            object_type='campaign',
            object_id=campaign.id,
            record_label=campaign.name or f'CMP-{campaign.id}',
            action=AuditLog.ACTION_UPDATE,
            field_name='member',
            previous_value=f'{target_name} ({type_label})',
            new_value=None,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=campaign,
        )

    snapshot = get_campaign_members_snapshot(campaign, user=user, workspace=workspace)
    return {
        'campaign_id': campaign.id,
        'removed_member_id': member_id,
        **snapshot,
        'message': f'Removed {target_name} from {campaign.name}.',
    }
