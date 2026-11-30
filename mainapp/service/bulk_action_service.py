from ..helpers.crm_errors import CrmDomainError
from .crm_service import (
    delete_crm_record,
    ensure_object_permission,
    resolve_object_key,
    update_crm_record,
)
from .tag_service import apply_tag_to_record, remove_tag_from_record

MAX_BULK_RECORDS = 100

VALID_BULK_ACTIONS = (
    'set_stage',
    'set_status',
    'set_owner',
    'set_assignee',
    'add_tags',
    'remove_tags',
    'delete',
)

STATUS_OBJECTS = (
    'lead',
    'job',
    'appointment',
    'ticket',
    'campaign',
    'contract',
    'policy',
    'customer_subscription',
)

ASSIGNEE_OBJECTS = ('job', 'appointment', 'visit', 'ticket', 'activity')


def _parse_record_ids(raw_ids) -> list[int]:
    if not isinstance(raw_ids, list) or not raw_ids:
        raise CrmDomainError('Select at least one record.')
    if len(raw_ids) > MAX_BULK_RECORDS:
        raise CrmDomainError(
            f'Bulk actions support at most {MAX_BULK_RECORDS} records per request.'
        )
    parsed: list[int] = []
    seen: set[int] = set()
    for item in raw_ids:
        try:
            val = int(item)
        except (TypeError, ValueError) as exc:
            raise CrmDomainError('record_ids must contain positive integers.') from exc
        if val <= 0:
            raise CrmDomainError('record_ids must contain positive integers.')
        if val not in seen:
            seen.add(val)
            parsed.append(val)
    return parsed


def execute_bulk_action(
    workspace,
    user,
    raw_object_key: str,
    *,
    action: str,
    raw_record_ids,
    payload: dict | None = None,
) -> dict:
    """Execute a permission-checked, audited bulk action across selected CRM records."""
    object_key = resolve_object_key(raw_object_key, workspace=workspace)
    action_clean = str(action or '').strip().lower()
    if action_clean not in VALID_BULK_ACTIONS:
        raise CrmDomainError(f'Unsupported bulk action "{action}".')

    record_ids = _parse_record_ids(raw_record_ids)
    action_payload = payload if isinstance(payload, dict) else {}

    required_right = 'delete' if action_clean == 'delete' else 'update'
    ensure_object_permission(user, workspace, object_key, required_right)

    if action_clean == 'set_stage' and object_key != 'deal':
        raise CrmDomainError('Stage bulk update is only supported on Deals.')
    if action_clean == 'set_status' and object_key not in STATUS_OBJECTS:
        raise CrmDomainError(f'Status bulk update is not supported on {object_key}.')
    if action_clean == 'set_assignee' and object_key not in ASSIGNEE_OBJECTS:
        raise CrmDomainError(f'Assignee bulk update is not supported on {object_key}.')
    if action_clean in ('add_tags', 'remove_tags'):
        if object_key == 'activity':
            raise CrmDomainError('Tags are not supported on activities.')
        ensure_object_permission(user, workspace, 'tag', 'read')

    update_body: dict = {}
    tag_ids: list[int] = []

    if action_clean == 'set_stage':
        if action_payload.get('pipeline_stage_id'):
            update_body['pipeline_stage_id'] = action_payload['pipeline_stage_id']
        elif action_payload.get('stage'):
            update_body['stage'] = action_payload['stage']
        else:
            raise CrmDomainError('Select a stage for bulk stage update.')
    elif action_clean == 'set_status':
        if action_payload.get('ticket_status_id') and object_key == 'ticket':
            update_body['ticket_status_id'] = action_payload['ticket_status_id']
        elif action_payload.get('status'):
            update_body['status'] = action_payload['status']
        else:
            raise CrmDomainError('Select a status for bulk status update.')
    elif action_clean == 'set_owner':
        if 'owner_id' not in action_payload:
            raise CrmDomainError('owner_id is required.')
        update_body['owner_id'] = action_payload.get('owner_id')
    elif action_clean == 'set_assignee':
        if 'assignee_id' not in action_payload:
            raise CrmDomainError('assignee_id is required.')
        update_body['assignee_id'] = action_payload.get('assignee_id')
    elif action_clean in ('add_tags', 'remove_tags'):
        raw_tags = action_payload.get('tag_ids')
        if not isinstance(raw_tags, list) or not raw_tags:
            raise CrmDomainError('Select at least one tag.')
        for t in raw_tags:
            try:
                tid = int(t)
            except (TypeError, ValueError) as exc:
                raise CrmDomainError('tag_ids must contain positive integers.') from exc
            if tid <= 0:
                raise CrmDomainError('tag_ids must contain positive integers.')
            if tid not in tag_ids:
                tag_ids.append(tid)

    updated_ids: list[int] = []
    errors: list[dict] = []

    from .custom_table_service import (
        delete_custom_record,
        get_custom_table_by_key,
        update_custom_record,
    )

    is_custom_table = get_custom_table_by_key(workspace, object_key) is not None

    for rec_id in record_ids:
        try:
            if action_clean == 'delete':
                if is_custom_table:
                    delete_custom_record(workspace, user, object_key, rec_id)
                else:
                    delete_crm_record(workspace, user, object_key, rec_id)
            elif action_clean == 'add_tags':
                for tid in tag_ids:
                    apply_tag_to_record(workspace, user, object_key, rec_id, tag_id=tid)
            elif action_clean == 'remove_tags':
                for tid in tag_ids:
                    remove_tag_from_record(workspace, user, object_key, rec_id, tid)
            else:
                if is_custom_table:
                    update_custom_record(workspace, user, object_key, rec_id, update_body)
                else:
                    update_crm_record(workspace, user, object_key, rec_id, update_body)
            updated_ids.append(rec_id)
        except CrmDomainError as exc:
            errors.append(
                {
                    'record_id': rec_id,
                    'error': exc.message,
                    'status_code': exc.status_code,
                }
            )

    updated_count = len(updated_ids)
    skipped_count = len(errors)
    if updated_count == 0 and errors:
        message = errors[0]['error']
    elif skipped_count > 0:
        message = f'Updated {updated_count} record(s); skipped {skipped_count}.'
    else:
        verb = 'Deleted' if action_clean == 'delete' else 'Updated'
        message = f'{verb} {updated_count} record(s).'

    return {
        'action': action_clean,
        'object_key': object_key,
        'updated_count': updated_count,
        'skipped_count': skipped_count,
        'updated_ids': updated_ids,
        'errors': errors,
        'message': message,
    }
