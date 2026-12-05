"""Campaign domain helpers, member-list management, and serialization (S4.2)."""

from __future__ import annotations

from datetime import datetime, time, timezone as dt_timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..integrations.arkesel import is_arkesel_configured
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxProviderError,
    MailboxReconnectRequiredError,
    is_mailbox_provider_configured,
    send_mailbox_email,
)
from ..models import (
    Activity,
    AuditLog,
    Campaign,
    CampaignMember,
    Contact,
    Lead,
    MailboxConnection,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import DOMAIN_RECORDS, invalidate_workspace_cache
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
        'delivery_status': member.delivery_status,
        'delivery_detail': member.delivery_detail or '',
        'delivered_at': member.delivered_at.isoformat() if member.delivered_at else None,
        'activity_id': member.activity_id,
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
        if campaign.sending_started_at is not None:
            raise CrmDomainError(
                'Cannot modify members while this campaign is currently sending.',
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
        if campaign.sending_started_at is not None:
            raise CrmDomainError(
                'Cannot remove members while this campaign is currently sending.',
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


def _ensure_campaign_send_permissions(user, workspace) -> None:
    _ensure_campaign_enabled_and_right(user, workspace, 'update')
    if not user_has_object_right(user, workspace, 'activity', 'create'):
        raise CrmDomainError(
            'Your role does not have create permission for Activity.',
            status_code=403,
        )


def _get_visible_campaign_members(campaign: Campaign, *, user, workspace) -> list[tuple[CampaignMember, str, object]]:
    """Return [(CampaignMember, object_type, Contact|Lead)] visible to caller, skipping hidden members silently."""
    contact_readable = _is_table_enabled(workspace, 'contact') and (
        user is None or user_has_object_right(user, workspace, 'contact', 'read')
    )
    lead_readable = _is_table_enabled(workspace, 'lead') and (
        user is None or user_has_object_right(user, workspace, 'lead', 'read')
    )
    rows = list(
        CampaignMember.objects.filter(workspace=workspace, campaign=campaign)
        .select_related('contact', 'lead')
        .order_by('added_at', 'id')
    )
    visible: list[tuple[CampaignMember, str, object]] = []
    for row in rows:
        if _can_caller_read_member(
            row,
            user=user,
            workspace=workspace,
            contact_readable=contact_readable,
            lead_readable=lead_readable,
        ):
            target = row.contact if row.member_type == CampaignMember.MEMBER_TYPE_CONTACT else row.lead
            if target is not None:
                visible.append((row, row.member_type, target))
    return visible


def _is_valid_email_address(raw_email: str | None) -> str:
    cleaned = (raw_email or '').strip().lower()
    if not cleaned:
        return ''
    try:
        validate_email(cleaned)
    except ValidationError:
        return ''
    return cleaned


def _classify_email_members(
    visible_members: list[tuple[CampaignMember, str, object]],
) -> tuple[list[tuple[CampaignMember, str, object, str]], list[tuple[CampaignMember, str]], dict[str, int]]:
    eligible: list[tuple[CampaignMember, str, object, str]] = []
    skipped: list[tuple[CampaignMember, str]] = []
    seen_emails: set[str] = set()
    missing_count = 0
    duplicate_count = 0

    for member, obj_type, target in visible_members:
        email_addr = _is_valid_email_address(getattr(target, 'email', ''))
        if not email_addr:
            missing_count += 1
            skipped.append((member, 'Missing or invalid email address.'))
            continue
        if email_addr in seen_emails:
            duplicate_count += 1
            skipped.append((member, f'Duplicate email in campaign ({email_addr}).'))
            continue
        seen_emails.add(email_addr)
        eligible.append((member, obj_type, target, email_addr))

    counts = {
        'eligible_count': len(eligible),
        'skipped_missing_email_count': missing_count,
        'skipped_duplicate_email_count': duplicate_count,
    }
    return eligible, skipped, counts


def _classify_sms_members(
    visible_members: list[tuple[CampaignMember, str, object]],
) -> tuple[
    list[tuple[CampaignMember, str, object, str]],
    list[tuple[CampaignMember, str, object]],
    list[tuple[CampaignMember, str]],
    dict[str, int],
]:
    """Classify visible SMS members into billable, non-duplicate (passed to S6.3), and duplicate-phone skips."""
    from .sms_wallet_service import normalize_phone_number

    billable: list[tuple[CampaignMember, str, object, str]] = []
    non_duplicate: list[tuple[CampaignMember, str, object]] = []
    duplicate_skips: list[tuple[CampaignMember, str]] = []
    seen_phones: set[str] = set()
    no_consent_count = 0
    invalid_phone_count = 0
    duplicate_phone_count = 0

    for member, obj_type, target in visible_members:
        if not bool(getattr(target, 'sms_consent', False)):
            no_consent_count += 1
            non_duplicate.append((member, obj_type, target))
            continue
        norm_phone = normalize_phone_number(getattr(target, 'phone', ''))
        if not norm_phone:
            invalid_phone_count += 1
            non_duplicate.append((member, obj_type, target))
            continue
        if norm_phone in seen_phones:
            duplicate_phone_count += 1
            duplicate_skips.append((member, f'Duplicate phone in campaign ({norm_phone}).'))
            continue
        seen_phones.add(norm_phone)
        non_duplicate.append((member, obj_type, target))
        billable.append((member, obj_type, target, norm_phone))

    counts = {
        'eligible_count': len(billable),
        'skipped_no_consent_count': no_consent_count,
        'skipped_invalid_phone_count': invalid_phone_count,
        'skipped_duplicate_phone_count': duplicate_phone_count,
    }
    return billable, non_duplicate, duplicate_skips, counts


def _compute_call_due_at(campaign: Campaign, user) -> datetime:
    """Compute 17:00 on campaign.end_date in caller's timezone, converted to UTC."""
    tz_name = getattr(user, 'timezone', 'Africa/Accra') or 'Africa/Accra'
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo('Africa/Accra')
    local_dt = datetime.combine(campaign.end_date, time(17, 0), tzinfo=tz)
    return local_dt.astimezone(dt_timezone.utc)


def _format_user_display(u) -> dict | None:
    if u is None:
        return None
    return {
        'id': u.id,
        'email': u.email,
        'full_name': getattr(u, 'full_name', '') or u.email,
    }


def get_campaign_send_preview(workspace, user, campaign_id: int) -> dict:
    """Return channel-specific readiness, recipient counts, and cost estimates before sending a Campaign."""
    _ensure_campaign_send_permissions(user, workspace)

    campaign = (
        Campaign.objects.select_related('owner')
        .filter(workspace=workspace, id=campaign_id)
        .filter(build_record_visibility_q(user, workspace))
        .first()
    )
    if campaign is None:
        raise CrmDomainError('Campaign not found.', status_code=404)

    visible_members = _get_visible_campaign_members(campaign, user=user, workspace=workspace)
    warnings: list[str] = []

    if campaign.status == Campaign.STATUS_SENT:
        warnings.append('This campaign has already been sent.')
    elif campaign.status == Campaign.STATUS_CANCELLED:
        warnings.append('Cancelled campaigns cannot be sent.')
    if campaign.sending_started_at is not None:
        warnings.append('This campaign is currently being sent.')
    if not visible_members:
        warnings.append('Add at least one visible Contact or Lead before sending.')

    base = {
        'campaign_id': campaign.id,
        'name': campaign.name,
        'channel': campaign.channel,
        'status': campaign.status,
        'is_sending': bool(campaign.sending_started_at),
        'visible_member_count': len(visible_members),
    }

    if campaign.channel == Campaign.CHANNEL_EMAIL:
        conn = MailboxConnection.objects.filter(user=user).first()
        subject = (campaign.subject or '').strip()
        body = (campaign.message_body or '').strip()
        eligible, _skipped, counts = _classify_email_members(visible_members)

        provider_configured = bool(conn and is_mailbox_provider_configured(conn.provider))
        mailbox_connected = bool(conn and conn.status == MailboxConnection.STATUS_CONNECTED)
        if conn is None:
            warnings.append('Connect a Google or Microsoft mailbox in Settings before sending.')
        elif conn.status != MailboxConnection.STATUS_CONNECTED:
            warnings.append('Your mailbox connection needs to be reconnected in Settings.')
        elif not provider_configured:
            warnings.append('Mailbox OAuth credentials are not configured on the server.')
        if not subject:
            warnings.append('Email subject is required before sending.')
        if not body:
            warnings.append('Email message body is required before sending.')
        if visible_members and counts['eligible_count'] == 0:
            warnings.append('None of the visible members have a valid email address.')

        can_send = (
            campaign.status not in (Campaign.STATUS_SENT, Campaign.STATUS_CANCELLED)
            and campaign.sending_started_at is None
            and mailbox_connected
            and provider_configured
            and bool(subject)
            and bool(body)
            and counts['eligible_count'] > 0
        )
        return {
            **base,
            **counts,
            'subject_present': bool(subject),
            'body_present': bool(body),
            'mailbox': (
                {
                    'email': conn.email,
                    'provider': conn.provider,
                    'status': conn.status,
                    'provider_configured': provider_configured,
                }
                if conn
                else None
            ),
            'can_send': can_send,
            'warnings': warnings,
        }

    if campaign.channel == Campaign.CHANNEL_SMS:
        from .sms_wallet_service import (
            append_opt_out_instructions,
            calculate_sms_segments,
            get_effective_opt_out_text,
            get_optional_sms_rate_ghs,
            get_or_create_wallet,
        )

        wallet = get_or_create_wallet(workspace)
        arkesel_configured = is_arkesel_configured()
        rate = get_optional_sms_rate_ghs()
        approved_sender_id = (wallet.approved_sender_id or '').strip()
        opt_out_text = get_effective_opt_out_text(wallet)
        clean_message = (campaign.message_body or '').strip()
        final_body = append_opt_out_instructions(clean_message, opt_out_text) if clean_message else ''
        segments = calculate_sms_segments(final_body) if final_body else 0
        cost_per_recipient = (
            (Decimal(segments) * rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if (rate is not None and segments > 0)
            else Decimal('0.00')
        )

        billable, _non_dup, _dup_skips, counts = _classify_sms_members(visible_members)
        estimated_total = (cost_per_recipient * len(billable)).quantize(Decimal('0.01'))
        sufficient_balance = rate is not None and wallet.balance_ghs >= estimated_total

        if not arkesel_configured:
            warnings.append('Arkesel SMS API credentials are not configured on the server.')
        if rate is None:
            warnings.append('SMS rate per segment (GHS) is not configured on the server.')
        if not approved_sender_id:
            warnings.append('An approved 11-character Sender ID is required before sending SMS.')
        if not clean_message:
            warnings.append('SMS message body is required before sending.')
        if visible_members and counts['eligible_count'] == 0:
            warnings.append('No visible members have SMS consent on and a valid phone number.')
        if rate is not None and len(billable) > 0 and not sufficient_balance:
            warnings.append(
                f'Insufficient SMS wallet balance: required GHS {estimated_total:.2f}, '
                f'available GHS {wallet.balance_ghs:.2f}.'
            )

        can_send = (
            campaign.status not in (Campaign.STATUS_SENT, Campaign.STATUS_CANCELLED)
            and campaign.sending_started_at is None
            and arkesel_configured
            and rate is not None
            and bool(approved_sender_id)
            and bool(clean_message)
            and counts['eligible_count'] > 0
            and sufficient_balance
        )
        return {
            **base,
            **counts,
            'body_present': bool(clean_message),
            'arkesel_configured': arkesel_configured,
            'rate_configured': rate is not None,
            'rate_per_segment_ghs': (f'{rate:.4f}'.rstrip('0').rstrip('.') if rate is not None else None),
            'approved_sender_id': approved_sender_id,
            'pending_sender_id': wallet.pending_sender_id or '',
            'wallet_balance_ghs': f'{wallet.balance_ghs:.2f}',
            'effective_opt_out_text': opt_out_text,
            'final_body_preview': final_body,
            'segment_count': segments,
            'cost_per_recipient_ghs': f'{cost_per_recipient:.2f}',
            'estimated_total_ghs': f'{estimated_total:.2f}',
            'sufficient_balance': sufficient_balance,
            'can_send': can_send,
            'warnings': warnings,
        }

    # Phone-call campaign preview
    assigned_owner = campaign.owner or user
    due_at = _compute_call_due_at(campaign, user)
    can_send = (
        campaign.status not in (Campaign.STATUS_SENT, Campaign.STATUS_CANCELLED)
        and campaign.sending_started_at is None
        and len(visible_members) > 0
    )
    return {
        **base,
        'eligible_count': len(visible_members),
        'assigned_owner': _format_user_display(assigned_owner),
        'due_at': due_at.isoformat(),
        'can_send': can_send,
        'warnings': warnings,
    }


def _release_campaign_sending_claim(campaign_id: int) -> None:
    Campaign.objects.filter(id=campaign_id).update(sending_started_at=None)


def _send_email_campaign(
    *,
    campaign: Campaign,
    workspace,
    user,
    conn: MailboxConnection,
    access_token: str,
    eligible: list[tuple[CampaignMember, str, object, str]],
    skipped: list[tuple[CampaignMember, str]],
) -> dict:
    from .crm_service import get_record_label
    from .mailbox_service import _mark_connection_needs_reconnect

    subject = (campaign.subject or '').strip()
    body = (campaign.message_body or '').strip()
    now_ts = timezone.now()

    for member, reason in skipped:
        member.delivery_status = CampaignMember.DELIVERY_SKIPPED
        member.delivery_detail = reason[:255]
        member.delivered_at = now_ts
        member.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at'])

    sent_count = 0
    failed_count = 0
    reconnect_error: str | None = None
    last_provider_error = ''

    for idx, (member, obj_type, target, email_addr) in enumerate(eligible):
        try:
            ext_id = send_mailbox_email(
                provider=conn.provider,
                access_token=access_token,
                from_email=conn.email,
                to_emails=[email_addr],
                cc_emails=[],
                bcc_emails=[],
                subject=subject,
                body=body,
            )
        except MailboxReconnectRequiredError as exc:
            reconnect_error = str(exc)
            _mark_connection_needs_reconnect(conn.id, user, reconnect_error)
            for rem_member, _rem_type, _rem_target, _rem_email in eligible[idx:]:
                failed_count += 1
                if sent_count > 0:
                    rem_member.delivery_status = CampaignMember.DELIVERY_FAILED
                    rem_member.delivery_detail = reconnect_error[:255]
                    rem_member.delivered_at = timezone.now()
                    rem_member.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at'])
            break
        except MailboxProviderError as exc:
            last_provider_error = str(exc)
            failed_count += 1
            member.delivery_status = CampaignMember.DELIVERY_FAILED
            member.delivery_detail = last_provider_error[:255]
            member.delivered_at = timezone.now()
            member.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at'])
            continue

        msg_ts = timezone.now()
        with transaction.atomic():
            act = Activity.objects.create(
                workspace=workspace,
                owner=getattr(target, 'owner', None) or user,
                created_by=user,
                visibility=getattr(target, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
                shared_role=getattr(target, 'shared_role', None),
                activity_type=Activity.TYPE_EMAIL,
                target_object_type=obj_type,
                target_object_id=target.id,
                summary=f'{subject}\nTo: {email_addr}',
                is_completed=True,
                assignee=user,
                email_subject=subject,
                email_from=conn.email,
                email_to=[email_addr],
                email_cc=[],
                email_bcc=[],
                email_body=body,
                email_provider=conn.provider,
                email_direction='outbound',
                external_message_id=ext_id,
                sent_at=msg_ts,
            )
            record_audit_event(
                workspace=workspace,
                object_type='activity',
                object_id=act.id,
                record_label=get_record_label(act, 'activity'),
                action=AuditLog.ACTION_CREATE,
                field_name='email_sent',
                previous_value=None,
                new_value=f'{conn.email} -> {email_addr}',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
                record_owner=act.owner,
                record_shared_role=act.shared_role,
            )
            member.delivery_status = CampaignMember.DELIVERY_SENT
            member.delivery_detail = f'Sent to {email_addr}'[:255]
            member.delivered_at = msg_ts
            member.activity = act
            member.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at', 'activity'])
        sent_count += 1

    if sent_count == 0:
        # Reset any failed member rows back to pending so the user can retry cleanly
        CampaignMember.objects.filter(campaign=campaign, id__in=[m.id for m, *_ in eligible] + [m.id for m, _ in skipped]).update(
            delivery_status=CampaignMember.DELIVERY_PENDING,
            delivery_detail='',
            delivered_at=None,
            activity=None,
        )
        if reconnect_error:
            raise CrmDomainError(reconnect_error, status_code=401)
        raise CrmDomainError(
            last_provider_error or 'Failed to send campaign emails via connected mailbox.',
            status_code=502,
        )

    MailboxConnection.objects.filter(pk=conn.pk).update(
        last_sent_at=timezone.now(),
        last_error='',
        updated_at=timezone.now(),
    )
    return {
        'channel': Campaign.CHANNEL_EMAIL,
        'sent_count': sent_count,
        'skipped_count': len(skipped),
        'failed_count': failed_count,
        'activity_count': sent_count,
        'from_email': conn.email,
        'provider': conn.provider,
    }


def _send_sms_campaign(
    *,
    campaign: Campaign,
    workspace,
    user,
    non_duplicate: list[tuple[CampaignMember, str, object]],
    duplicate_skips: list[tuple[CampaignMember, str]],
) -> dict:
    from .sms_wallet_service import send_sms_to_recipients

    raw_recipients = [
        {'object_type': obj_type, 'object_id': target.id}
        for _member, obj_type, target in non_duplicate
    ]
    sms_result = send_sms_to_recipients(
        workspace=workspace,
        user=user,
        raw_recipients=raw_recipients,
        raw_message=campaign.message_body,
        campaign=campaign,
    )

    if sms_result['sent_count'] == 0:
        first_err = ''
        if sms_result.get('failed'):
            first_err = sms_result['failed'][0].get('error') or ''
        raise CrmDomainError(
            first_err or 'Arkesel failed to dispatch SMS to all eligible recipients; wallet was refunded.',
            status_code=502,
        )

    now_ts = timezone.now()
    member_by_target = {
        (obj_type, target.id): member
        for member, obj_type, target in non_duplicate
    }

    for item in sms_result.get('sent', []):
        m = member_by_target.get((item['object_type'], item['object_id']))
        if m is not None:
            m.delivery_status = CampaignMember.DELIVERY_SENT
            m.delivery_detail = f"Sent to {item['phone']} (GHS {item['cost_ghs']})"[:255]
            m.delivered_at = now_ts
            m.activity_id = item.get('activity_id')
            m.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at', 'activity'])

    for item in sms_result.get('skipped', []):
        m = member_by_target.get((item['object_type'], item['object_id']))
        if m is not None:
            m.delivery_status = CampaignMember.DELIVERY_SKIPPED
            m.delivery_detail = (item.get('detail') or 'Skipped')[:255]
            m.delivered_at = now_ts
            m.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at'])

    for item in sms_result.get('failed', []):
        m = member_by_target.get((item['object_type'], item['object_id']))
        if m is not None:
            m.delivery_status = CampaignMember.DELIVERY_FAILED
            m.delivery_detail = (item.get('error') or 'SMS dispatch failed (refunded).')[:255]
            m.delivered_at = now_ts
            m.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at'])

    for m, reason in duplicate_skips:
        m.delivery_status = CampaignMember.DELIVERY_SKIPPED
        m.delivery_detail = reason[:255]
        m.delivered_at = now_ts
        m.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at'])

    return {
        'channel': Campaign.CHANNEL_SMS,
        'sent_count': sms_result['sent_count'],
        'skipped_count': sms_result['skipped_count'] + len(duplicate_skips),
        'failed_count': sms_result['failed_count'],
        'activity_count': sms_result['sent_count'],
        'sender_id': sms_result['sender_id'],
        'segment_count': sms_result['segment_count'],
        'reserved_ghs': sms_result['reserved_ghs'],
        'refunded_ghs': sms_result['refunded_ghs'],
        'net_charged_ghs': sms_result['net_charged_ghs'],
    }


def _send_call_campaign(
    *,
    campaign: Campaign,
    workspace,
    user,
    visible_members: list[tuple[CampaignMember, str, object]],
) -> dict:
    from .crm_service import get_record_label

    call_owner = campaign.owner or user
    due_at = _compute_call_due_at(campaign, user)
    script_body = (campaign.message_body or '').strip()
    summary_text = f'Campaign call: {campaign.name}'
    if script_body:
        summary_text = f'{summary_text}\n{script_body}'

    now_ts = timezone.now()
    owner_label = getattr(call_owner, 'full_name', '') or call_owner.email
    created_count = 0

    with transaction.atomic():
        for member, obj_type, target in visible_members:
            act = Activity.objects.create(
                workspace=workspace,
                owner=call_owner,
                created_by=user,
                visibility=getattr(target, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
                shared_role=getattr(target, 'shared_role', None),
                activity_type=Activity.TYPE_CALL,
                target_object_type=obj_type,
                target_object_id=target.id,
                summary=summary_text,
                due_at=due_at,
                is_completed=False,
                assignee=call_owner,
            )
            record_audit_event(
                workspace=workspace,
                object_type='activity',
                object_id=act.id,
                record_label=get_record_label(act, 'activity'),
                action=AuditLog.ACTION_CREATE,
                field_name='activity_type',
                previous_value=None,
                new_value=f'call (Campaign: {campaign.name})',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
                record_owner=act.owner,
                record_shared_role=act.shared_role,
            )
            member.delivery_status = CampaignMember.DELIVERY_ACTIVITY_CREATED
            member.delivery_detail = f'Call assigned to {owner_label}'[:255]
            member.delivered_at = now_ts
            member.activity = act
            member.save(update_fields=['delivery_status', 'delivery_detail', 'delivered_at', 'activity'])
            created_count += 1

    return {
        'channel': Campaign.CHANNEL_CALL,
        'sent_count': created_count,
        'skipped_count': 0,
        'failed_count': 0,
        'activity_count': created_count,
        'assigned_owner': _format_user_display(call_owner),
        'due_at': due_at.isoformat(),
    }


def send_campaign(workspace, user, campaign_id: int) -> dict:
    """Execute a saved Campaign (email via mailbox, SMS via S6.3 wallet/Arkesel, or phone-call tasks)."""
    from .crm_service import _build_base_queryset, serialize_crm_record
    from .mailbox_service import _ensure_valid_access_token, _mark_connection_needs_reconnect
    from .sms_wallet_service import get_configured_sms_rate_ghs, get_or_create_wallet

    _ensure_campaign_send_permissions(user, workspace)

    # Phase 1: Atomic validation & concurrency claim under select_for_update().
    with transaction.atomic():
        campaign = (
            Campaign.objects.select_for_update(of=('self',))
            .select_related('owner')
            .filter(workspace=workspace, id=campaign_id)
            .first()
        )
        if campaign is None or not user_can_see_record(user, workspace, campaign):
            raise CrmDomainError('Campaign not found.', status_code=404)
        if campaign.status == Campaign.STATUS_SENT:
            raise CrmDomainError('This campaign has already been sent.', status_code=409)
        if campaign.status == Campaign.STATUS_CANCELLED:
            raise CrmDomainError('Cancelled campaigns cannot be sent.', status_code=400)
        if campaign.sending_started_at is not None:
            raise CrmDomainError('This campaign is already being sent.', status_code=409)

        visible_members = _get_visible_campaign_members(campaign, user=user, workspace=workspace)
        if not visible_members:
            raise CrmDomainError(
                'Add at least one visible Contact or Lead before sending this campaign.',
                status_code=400,
            )

        prev_status = campaign.status
        email_plan = None
        sms_plan = None

        if campaign.channel == Campaign.CHANNEL_EMAIL:
            subject = (campaign.subject or '').strip()
            body = (campaign.message_body or '').strip()
            if not subject:
                raise CrmDomainError('Email subject is required before sending.', status_code=400)
            if not body:
                raise CrmDomainError('Email message body is required before sending.', status_code=400)
            conn = MailboxConnection.objects.filter(user=user).first()
            if conn is None:
                raise CrmDomainError(
                    'Connect a Google or Microsoft mailbox in Settings before sending email.',
                    status_code=400,
                )
            if conn.status != MailboxConnection.STATUS_CONNECTED:
                raise CrmDomainError(
                    'Your mailbox connection expired or was revoked. Reconnect it in Settings before sending email.',
                    status_code=400,
                )
            eligible, skipped, counts = _classify_email_members(visible_members)
            if not eligible:
                raise CrmDomainError(
                    'No eligible recipients: none of the visible members have a valid email address.',
                    status_code=400,
                )
            try:
                access_token = _ensure_valid_access_token(conn)
            except MailboxNotConfiguredError as exc:
                raise CrmDomainError(str(exc), status_code=503) from exc
            except MailboxReconnectRequiredError as exc:
                _mark_connection_needs_reconnect(conn.id, user, str(exc))
                raise CrmDomainError(str(exc), status_code=401) from exc
            except MailboxProviderError as exc:
                raise CrmDomainError(str(exc), status_code=502) from exc
            email_plan = (conn, access_token, eligible, skipped, counts)

        elif campaign.channel == Campaign.CHANNEL_SMS:
            if not (campaign.message_body or '').strip():
                raise CrmDomainError('SMS message body is required before sending.', status_code=400)
            if not is_arkesel_configured():
                raise CrmDomainError(
                    'Arkesel SMS API is not configured. Supply ARKESEL_API_KEY before sending SMS.',
                    status_code=503,
                )
            get_configured_sms_rate_ghs()
            wallet = get_or_create_wallet(workspace)
            if not (wallet.approved_sender_id or '').strip():
                raise CrmDomainError(
                    'An approved Sender ID is required before sending SMS. Submit one and wait for Arkesel approval.',
                    status_code=409,
                )
            billable, non_duplicate, duplicate_skips, counts = _classify_sms_members(visible_members)
            if not billable:
                raise CrmDomainError(
                    f'No eligible SMS recipients ({counts["skipped_no_consent_count"]} without consent, '
                    f'{counts["skipped_invalid_phone_count"]} invalid phone).',
                    status_code=400,
                )
            sms_plan = (non_duplicate, duplicate_skips)

        campaign.sending_started_at = timezone.now()
        campaign.save(update_fields=['sending_started_at', 'updated_at'])

    # Phase 2: Dispatch outside the campaign row lock; always release claim on error.
    try:
        if campaign.channel == Campaign.CHANNEL_EMAIL:
            conn, access_token, eligible, skipped, _counts = email_plan
            summary = _send_email_campaign(
                campaign=campaign,
                workspace=workspace,
                user=user,
                conn=conn,
                access_token=access_token,
                eligible=eligible,
                skipped=skipped,
            )
        elif campaign.channel == Campaign.CHANNEL_SMS:
            non_duplicate, duplicate_skips = sms_plan
            summary = _send_sms_campaign(
                campaign=campaign,
                workspace=workspace,
                user=user,
                non_duplicate=non_duplicate,
                duplicate_skips=duplicate_skips,
            )
        else:
            summary = _send_call_campaign(
                campaign=campaign,
                workspace=workspace,
                user=user,
                visible_members=visible_members,
            )
    except Exception:
        _release_campaign_sending_claim(campaign.id)
        raise

    # Phase 3: Finalize campaign as Sent.
    sent_ts = timezone.now()
    with transaction.atomic():
        locked = Campaign.objects.select_for_update().get(pk=campaign.id)
        locked.status = Campaign.STATUS_SENT
        locked.sent_at = sent_ts
        locked.sent_by = user
        locked.sending_started_at = None
        locked.send_summary = summary
        locked.save(
            update_fields=[
                'status',
                'sent_at',
                'sent_by',
                'sending_started_at',
                'send_summary',
                'updated_at',
            ]
        )
        record_audit_event(
            workspace=workspace,
            object_type='campaign',
            object_id=locked.id,
            record_label=locked.name or f'CMP-{locked.id}',
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=prev_status,
            new_value=Campaign.STATUS_SENT,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=locked,
        )

    invalidate_workspace_cache(workspace.id, domains=[DOMAIN_RECORDS])

    fresh = _build_base_queryset(workspace, 'campaign').get(pk=campaign.id)
    if campaign.channel == Campaign.CHANNEL_CALL:
        msg = f'Created {summary["activity_count"]} call activit{"ies" if summary["activity_count"] != 1 else "y"} for {campaign.name}.'
    elif campaign.channel == Campaign.CHANNEL_SMS:
        msg = (
            f'Sent {summary["sent_count"]} SMS'
            + (f', skipped {summary["skipped_count"]}' if summary['skipped_count'] else '')
            + (f', failed {summary["failed_count"]}' if summary['failed_count'] else '')
            + f' (Net GHS {summary["net_charged_ghs"]}).'
        )
    else:
        msg = (
            f'Sent {summary["sent_count"]} email{"s" if summary["sent_count"] != 1 else ""}'
            + (f', skipped {summary["skipped_count"]}' if summary['skipped_count'] else '')
            + (f', failed {summary["failed_count"]}' if summary['failed_count'] else '')
            + '.'
        )

    return {
        'record': serialize_crm_record(
            fresh,
            'campaign',
            include_detail=True,
            user=user,
            workspace=workspace,
        ),
        'summary': summary,
        'message': msg,
    }
