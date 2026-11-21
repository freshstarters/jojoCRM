from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    AuditLog,
    PipelineStage,
    Ticket,
    TicketStatus,
    Workspace,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_CATALOG,
    DOMAIN_LOOKUP_RECORDS,
    DOMAIN_RECORDS,
    DOMAIN_ROLES,
    build_caller_cache_scope,
    get_or_set_workspace_cache_bundle,
    invalidate_workspace_cache,
)
from .catalog_service import ensure_workspace_catalog
from .role_service import user_can_manage_sales_settings, user_has_object_right

MAX_TICKET_STATUSES = 30
VALID_STATUS_TONES = tuple(choice[0] for choice in PipelineStage.TONE_CHOICES)


def _collapse_spaces(value: str) -> str:
    return ' '.join(value.strip().split())


def _parse_status_name(raw_name) -> str:
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise CrmDomainError('Ticket status name is required.', status_code=400)
    cleaned = _collapse_spaces(raw_name)
    if len(cleaned) > 100:
        raise CrmDomainError('Ticket status name must be 100 characters or fewer.', status_code=400)
    return cleaned


def _parse_status_tone(raw_tone, *, default: str = PipelineStage.TONE_INFO) -> str:
    if raw_tone is None or raw_tone == '':
        return default
    if not isinstance(raw_tone, str):
        raise CrmDomainError(
            f'Status tone must be one of: {", ".join(VALID_STATUS_TONES)}.',
            status_code=400,
        )
    cleaned = raw_tone.strip().lower()
    if cleaned not in VALID_STATUS_TONES:
        raise CrmDomainError(
            f'Status tone must be one of: {", ".join(VALID_STATUS_TONES)}.',
            status_code=400,
        )
    return cleaned


def _parse_is_closed(raw_val, *, default: bool = False) -> bool:
    if raw_val is None or raw_val == '':
        return default
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, (int, float)) and raw_val in (0, 1):
        return bool(raw_val)
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if cleaned in ('true', '1', 'yes', 'closed'):
            return True
        if cleaned in ('false', '0', 'no', 'open'):
            return False
    raise CrmDomainError('Status state (is_closed) must be a boolean.', status_code=400)


def _parse_positive_id(raw_id, *, field_name: str) -> int | None:
    if raw_id is None or raw_id == '':
        return None
    if isinstance(raw_id, bool):
        raise CrmDomainError(f'{field_name} must be a valid ID.', status_code=400)
    try:
        parsed = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError(f'{field_name} must be a valid ID.', status_code=400) from exc
    if parsed < 1:
        raise CrmDomainError(f'{field_name} must be a valid ID.', status_code=400)
    return parsed


def _require_ticket_status_settings_permission(user, workspace) -> None:
    if not user_can_manage_sales_settings(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner or a role with Theme & layouts or Users & roles access can edit ticket statuses.',
            status_code=403,
        )


def is_ticket_table_enabled(workspace) -> bool:
    if workspace is None:
        return False
    ensure_workspace_catalog(workspace)
    return WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key='ticket',
        is_enabled=True,
    ).exists()


def ensure_workspace_ticket_statuses(workspace, *, require_enabled: bool = True) -> list[TicketStatus]:
    """Return ordered TicketStatus rows for the workspace, seeding starter statuses when Ticket is enabled."""
    if not is_ticket_table_enabled(workspace):
        if require_enabled:
            raise CrmDomainError('Ticket table is not enabled in this workspace.', status_code=404)
        return []

    existing = list(TicketStatus.objects.filter(workspace=workspace).order_by('position', 'id'))
    if existing:
        return existing

    with transaction.atomic():
        Workspace.objects.select_for_update().filter(pk=workspace.pk).exists()
        existing = list(
            TicketStatus.objects.select_for_update()
            .filter(workspace=workspace)
            .order_by('position', 'id')
        )
        if existing:
            return existing

        created: list[TicketStatus] = []
        for position, (name, tone, is_closed) in enumerate(
            TicketStatus.STARTER_STATUS_SPECS,
            start=1,
        ):
            try:
                created.append(
                    TicketStatus.objects.create(
                        workspace=workspace,
                        name=name,
                        position=position,
                        tone=tone,
                        is_closed=is_closed,
                    )
                )
            except IntegrityError:
                return list(
                    TicketStatus.objects.filter(workspace=workspace).order_by('position', 'id')
                )
        return created


def serialize_ticket_status(status_obj: TicketStatus) -> dict:
    """Serialize compact ordered TicketStatus metadata."""
    return {
        'id': status_obj.id,
        'name': status_obj.name,
        'position': status_obj.position,
        'tone': status_obj.tone,
        'is_closed': bool(status_obj.is_closed),
    }


def resolve_ticket_status(
    workspace,
    raw_status=None,
    *,
    status_id=None,
    allow_default: bool = False,
) -> TicketStatus:
    """Resolve a TicketStatus by ID or name against the workspace's active statuses."""
    statuses = ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    if not statuses:
        raise CrmDomainError('Workspace has no configured ticket statuses.', status_code=400)

    if status_id is not None and status_id != '':
        parsed_id = _parse_positive_id(status_id, field_name='Ticket status')
        for status_obj in statuses:
            if status_obj.id == parsed_id:
                return status_obj
        raise CrmDomainError(
            'Selected ticket status was not found in this workspace.',
            status_code=400,
        )

    if raw_status is None or (isinstance(raw_status, str) and not raw_status.strip()):
        if not allow_default:
            raise CrmDomainError('Ticket status is required.', status_code=400)
        return statuses[0]

    if not isinstance(raw_status, str):
        raise CrmDomainError('Ticket status must be text.', status_code=400)

    cleaned = _collapse_spaces(raw_status).lower()
    for status_obj in statuses:
        if status_obj.name.lower() == cleaned:
            return status_obj

    available = ', '.join(s.name for s in statuses)
    raise CrmDomainError(f'Ticket status must be one of: {available}.', status_code=400)


def _tickets_for_status_filter(
    workspace,
    status_obj: TicketStatus,
    *,
    status_name: str | None = None,
):
    match_name = status_name if status_name is not None else status_obj.name
    return Ticket.objects.filter(workspace=workspace).filter(
        Q(ticket_status=status_obj)
        | Q(ticket_status__isnull=True, status__iexact=match_name)
    )


def _build_ticket_status_audit_rows(
    workspace,
    user,
    tickets: list[Ticket],
    *,
    old_status_name: str,
    new_status_name: str,
    now,
) -> list[AuditLog]:
    if not tickets or old_status_name == new_status_name:
        return []
    actor_label = (getattr(user, 'email', '') or str(user))[:255]
    return [
        AuditLog(
            workspace=workspace,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            actor_label=actor_label,
            object_type='ticket',
            object_id=str(ticket.id)[:64],
            record_label=(ticket.title or f'Ticket #{ticket.id}')[:255],
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=old_status_name,
            new_value=new_status_name,
            record_visibility=ticket.visibility or '',
            record_owner_id=ticket.owner_id,
            record_shared_role_id=ticket.shared_role_id,
            created_at=now,
        )
        for ticket in tickets
    ]


def _resequence_statuses(statuses: list[TicketStatus], now) -> None:
    to_update = []
    for index, status_obj in enumerate(statuses, start=1):
        if status_obj.position != index:
            status_obj.position = index
            status_obj.updated_at = now
            to_update.append(status_obj)
    if to_update:
        TicketStatus.objects.bulk_update(to_update, ['position', 'updated_at'])
        invalidate_workspace_cache(
            to_update[0].workspace_id,
            domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS),
        )


def get_workspace_ticket_statuses_detail(workspace, user) -> dict:
    """Return ordered TicketStatus rows, ticket counts, tone choices, and caller permissions."""
    statuses = ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    can_manage_sales = user_can_manage_sales_settings(user, workspace)
    can_read_tickets = user_has_object_right(user, workspace, 'ticket', 'read')
    can_update_tickets = user_has_object_right(user, workspace, 'ticket', 'update')

    counts_by_id: dict[int, int] = {s.id: 0 for s in statuses}
    if can_read_tickets or can_manage_sales:
        by_lower = {s.name.lower(): s for s in statuses}
        rows = (
            Ticket.objects.filter(workspace=workspace)
            .values('ticket_status_id', 'status')
            .annotate(cnt=Count('id'))
        )
        for row in rows:
            sid = row['ticket_status_id']
            if sid not in counts_by_id:
                matched = by_lower.get((row['status'] or '').strip().lower())
                sid = matched.id if matched else None
            if sid is not None:
                counts_by_id[sid] += int(row['cnt'] or 0)

    serialized = []
    for s in statuses:
        item = serialize_ticket_status(s)
        item['ticket_count'] = counts_by_id[s.id]
        serialized.append(item)

    return {
        'statuses': serialized,
        'total_tickets': sum(counts_by_id.values()),
        'tone_choices': [
            {'value': value, 'label': label}
            for value, label in PipelineStage.TONE_CHOICES
        ],
        'permissions': {
            'can_manage_sales_settings': can_manage_sales,
            'can_read_tickets': can_read_tickets,
            'can_update_tickets': can_update_tickets,
        },
    }


def get_cached_workspace_ticket_statuses_bundle(workspace, user) -> dict:
    """Return cached ticket statuses detail with serialized JSON text and ETag."""
    ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    caller_scope = build_caller_cache_scope(user, workspace)
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS, DOMAIN_ROLES),
        key_suffix=f'ticket_statuses_detail:{caller_scope}',
        scope=f'ticket_statuses_detail:{caller_scope}',
        loader=lambda: get_workspace_ticket_statuses_detail(workspace, user),
    )


def add_ticket_status(workspace, user, payload: dict) -> dict:
    """Create a new TicketStatus in the workspace."""
    ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    _require_ticket_status_settings_permission(user, workspace)

    name = _parse_status_name(payload.get('name'))
    tone = _parse_status_tone(payload.get('tone'), default=PipelineStage.TONE_INFO)
    is_closed = _parse_is_closed(payload.get('is_closed'), default=False)

    with transaction.atomic():
        Workspace.objects.select_for_update().filter(pk=workspace.pk).exists()
        existing = list(
            TicketStatus.objects.select_for_update()
            .filter(workspace=workspace)
            .order_by('position', 'id')
        )
        if len(existing) >= MAX_TICKET_STATUSES:
            raise CrmDomainError(
                f'A ticket status list can hold at most {MAX_TICKET_STATUSES} statuses.',
                status_code=400,
            )
        if any(s.name.lower() == name.lower() for s in existing):
            raise CrmDomainError(
                f'A ticket status named "{name}" already exists.',
                status_code=400,
            )

        now = timezone.now()
        _resequence_statuses(existing, now)
        status_obj = TicketStatus.objects.create(
            workspace=workspace,
            name=name,
            position=len(existing) + 1,
            tone=tone,
            is_closed=is_closed,
        )

        record_audit_event(
            workspace=workspace,
            object_type='ticket_status',
            object_id=status_obj.id,
            record_label=status_obj.name,
            action=AuditLog.ACTION_CREATE,
            field_name='status',
            previous_value=None,
            new_value=status_obj.name,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    detail = get_workspace_ticket_statuses_detail(workspace, user)
    detail['status'] = serialize_ticket_status(status_obj)
    detail['message'] = f'Ticket status "{status_obj.name}" added.'
    return detail


def update_ticket_status(workspace, user, status_id: int, payload: dict) -> dict:
    """Rename, recolor, or toggle Open/Closed on a TicketStatus and sync existing tickets."""
    ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    _require_ticket_status_settings_permission(user, workspace)

    has_name = 'name' in payload
    has_tone = 'tone' in payload
    has_is_closed = 'is_closed' in payload
    if not has_name and not has_tone and not has_is_closed:
        raise CrmDomainError('Provide a status name, tone, or state to update.', status_code=400)

    next_name = _parse_status_name(payload.get('name')) if has_name else None
    next_tone = _parse_status_tone(payload.get('tone')) if has_tone else None
    next_is_closed = _parse_is_closed(payload.get('is_closed')) if has_is_closed else None

    with transaction.atomic():
        locked = (
            TicketStatus.objects.select_for_update()
            .filter(workspace=workspace, id=status_id)
            .first()
        )
        if locked is None:
            raise CrmDomainError('Ticket status not found.', status_code=404)

        old_name = locked.name
        old_tone = locked.tone
        old_is_closed = bool(locked.is_closed)
        updated_fields: list[str] = []
        synced_tickets = 0

        if next_name is not None and next_name != old_name:
            if (
                TicketStatus.objects.filter(workspace=workspace, name__iexact=next_name)
                .exclude(pk=locked.pk)
                .exists()
            ):
                raise CrmDomainError(
                    f'A ticket status named "{next_name}" already exists.',
                    status_code=400,
                )
            locked.name = next_name
            updated_fields.append('name')

        if next_tone is not None and next_tone != old_tone:
            locked.tone = next_tone
            updated_fields.append('tone')

        if next_is_closed is not None and next_is_closed != old_is_closed:
            locked.is_closed = next_is_closed
            updated_fields.append('is_closed')

        if updated_fields:
            now = timezone.now()
            locked.updated_at = now
            locked.save(update_fields=[*updated_fields, 'updated_at'])

            if 'name' in updated_fields:
                affected = list(
                    _tickets_for_status_filter(
                        workspace,
                        locked,
                        status_name=old_name,
                    ).select_for_update()
                )
                if affected:
                    for ticket in affected:
                        ticket.ticket_status = locked
                        ticket.status = locked.name
                        ticket.updated_at = now
                    Ticket.objects.bulk_update(
                        affected,
                        ['ticket_status', 'status', 'updated_at'],
                    )
                    audit_rows = _build_ticket_status_audit_rows(
                        workspace,
                        user,
                        affected,
                        old_status_name=old_name,
                        new_status_name=locked.name,
                        now=now,
                    )
                    if audit_rows:
                        AuditLog.objects.bulk_create(audit_rows)
                    synced_tickets = len(affected)

                record_audit_event(
                    workspace=workspace,
                    object_type='ticket_status',
                    object_id=locked.id,
                    record_label=locked.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='name',
                    previous_value=old_name,
                    new_value=locked.name,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                    created_at=now,
                )

            if 'tone' in updated_fields:
                record_audit_event(
                    workspace=workspace,
                    object_type='ticket_status',
                    object_id=locked.id,
                    record_label=locked.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='tone',
                    previous_value=old_tone,
                    new_value=locked.tone,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                    created_at=now,
                )

            if 'is_closed' in updated_fields:
                record_audit_event(
                    workspace=workspace,
                    object_type='ticket_status',
                    object_id=locked.id,
                    record_label=locked.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='is_closed',
                    previous_value='Closed' if old_is_closed else 'Open',
                    new_value='Closed' if locked.is_closed else 'Open',
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                    created_at=now,
                )

            invalidate_workspace_cache(
                workspace.id,
                domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS),
            )

    detail = get_workspace_ticket_statuses_detail(workspace, user)
    detail['status'] = serialize_ticket_status(locked)
    detail['synced_tickets'] = synced_tickets
    detail['message'] = (
        f'Updated "{locked.name}"'
        + (f' and synced {synced_tickets} ticket(s).' if synced_tickets else '.')
        if updated_fields
        else f'No changes made to "{locked.name}".'
    )
    return detail


def reorder_ticket_statuses(workspace, user, payload: dict) -> dict:
    """Reorder all workspace TicketStatus rows in a single atomic transaction."""
    ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    _require_ticket_status_settings_permission(user, workspace)

    raw_ids = payload.get('status_ids') or payload.get('order')
    if not isinstance(raw_ids, list) or not raw_ids:
        raise CrmDomainError('Provide an ordered list of status_ids.', status_code=400)

    parsed_ids: list[int] = []
    for raw_id in raw_ids:
        parsed_id = _parse_positive_id(raw_id, field_name='Status ID')
        if parsed_id in parsed_ids:
            raise CrmDomainError('Duplicate status ID in reorder payload.', status_code=400)
        parsed_ids.append(parsed_id)

    with transaction.atomic():
        statuses = list(
            TicketStatus.objects.select_for_update()
            .filter(workspace=workspace)
            .order_by('position', 'id')
        )
        by_id = {s.id: s for s in statuses}
        if set(parsed_ids) != set(by_id.keys()):
            raise CrmDomainError(
                'Reorder payload must include every status in the workspace exactly once.',
                status_code=400,
            )

        old_order = [s.name for s in statuses]
        reordered = [by_id[sid] for sid in parsed_ids]
        new_order = [s.name for s in reordered]
        if old_order != new_order:
            now = timezone.now()
            _resequence_statuses(reordered, now)
            record_audit_event(
                workspace=workspace,
                object_type='ticket_status',
                object_id=workspace.id,
                record_label='Ticket statuses',
                action=AuditLog.ACTION_UPDATE,
                field_name='status_order',
                previous_value=', '.join(old_order),
                new_value=', '.join(new_order),
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
                created_at=now,
            )

    detail = get_workspace_ticket_statuses_detail(workspace, user)
    detail['message'] = 'Ticket status order updated.'
    return detail


def remove_ticket_status(
    workspace,
    user,
    status_id: int,
    *,
    replacement_status_id=None,
) -> dict:
    """Delete a TicketStatus, requiring a replacement status whenever tickets hold it."""
    ensure_workspace_ticket_statuses(workspace, require_enabled=True)
    _require_ticket_status_settings_permission(user, workspace)

    parsed_target_id = _parse_positive_id(
        replacement_status_id,
        field_name='Replacement status',
    )

    with transaction.atomic():
        statuses = list(
            TicketStatus.objects.select_for_update()
            .filter(workspace=workspace)
            .order_by('position', 'id')
        )
        by_id = {s.id: s for s in statuses}
        target = by_id.get(status_id)
        if target is None:
            raise CrmDomainError('Ticket status not found.', status_code=404)

        if len(statuses) <= 1:
            raise CrmDomainError(
                'A workspace must keep at least one ticket status.',
                status_code=400,
            )

        affected_tickets = list(
            _tickets_for_status_filter(workspace, target).select_for_update()
        )
        moved_count = 0

        if affected_tickets:
            if parsed_target_id is None:
                raise CrmDomainError(
                    f'"{target.name}" currently has {len(affected_tickets)} ticket(s). '
                    'Select a replacement status before removing it.',
                    status_code=409,
                )
            if parsed_target_id == target.id:
                raise CrmDomainError(
                    'Replacement status must be different from the removed status.',
                    status_code=400,
                )
            destination = by_id.get(parsed_target_id)
            if destination is None:
                raise CrmDomainError(
                    'Replacement status was not found in this workspace.',
                    status_code=404,
                )

            now = timezone.now()
            for ticket in affected_tickets:
                ticket.ticket_status = destination
                ticket.status = destination.name
                ticket.updated_at = now
            Ticket.objects.bulk_update(
                affected_tickets,
                ['ticket_status', 'status', 'updated_at'],
            )
            audit_rows = _build_ticket_status_audit_rows(
                workspace,
                user,
                affected_tickets,
                old_status_name=target.name,
                new_status_name=destination.name,
                now=now,
            )
            if audit_rows:
                AuditLog.objects.bulk_create(audit_rows)
            moved_count = len(affected_tickets)
        elif parsed_target_id is not None and parsed_target_id not in by_id:
            raise CrmDomainError(
                'Replacement status was not found in this workspace.',
                status_code=404,
            )

        removed_name = target.name
        removed_id = target.id
        target.delete()
        invalidate_workspace_cache(
            workspace.id,
            domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS),
        )

        remaining = [s for s in statuses if s is not target and s.id is not None]
        now = timezone.now()
        _resequence_statuses(remaining, now)

        record_audit_event(
            workspace=workspace,
            object_type='ticket_status',
            object_id=removed_id,
            record_label=removed_name,
            action=AuditLog.ACTION_DELETE,
            field_name='status',
            previous_value=removed_name,
            new_value=None,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            created_at=now,
        )

    detail = get_workspace_ticket_statuses_detail(workspace, user)
    detail['moved_tickets'] = moved_count
    detail['message'] = (
        f'Removed "{removed_name}" and reassigned {moved_count} ticket(s).'
        if moved_count
        else f'Removed ticket status "{removed_name}".'
    )
    return detail
