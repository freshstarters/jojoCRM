from django.db import transaction

from ..helpers.crm_errors import CrmDomainError
from ..models import AuditLog, RecordTag, Tag
from .audit_service import record_audit_event
from .role_service import (
    PRIMARY_LABEL_FIELD_BY_OBJECT,
    user_can_see_record,
)


def _get_crm_helpers():
    from .crm_service import (
        CRM_MODELS_BY_KEY,
        ensure_object_permission,
        resolve_object_key,
    )

    return CRM_MODELS_BY_KEY, ensure_object_permission, resolve_object_key


def _record_display_label(record, object_key: str) -> str:
    if hasattr(record, 'primary_label'):
        return str(record.primary_label or f'{object_key} #{record.id}')[:255]
    field_name = PRIMARY_LABEL_FIELD_BY_OBJECT.get(object_key, '')
    val = getattr(record, field_name, '') if field_name else ''
    return str(val or f'{object_key} #{record.id}')[:255]


def _resolve_target_record(workspace, user, raw_object_key: str, record_id: int, *, required_action: str):
    CRM_MODELS_BY_KEY, ensure_object_permission, resolve_object_key = _get_crm_helpers()
    object_key = resolve_object_key(raw_object_key, workspace=workspace)
    ensure_object_permission(user, workspace, object_key, required_action)
    model_cls = CRM_MODELS_BY_KEY.get(object_key)
    if model_cls is None:
        from ..models import CustomRecord, CustomTable

        table = CustomTable.objects.filter(workspace=workspace, object_key=object_key).first()
        if table is None:
            raise CrmDomainError('CRM object not found.', status_code=404)
        record = CustomRecord.objects.filter(workspace=workspace, table=table, id=record_id).first()
        if record is None or not user_can_see_record(user, workspace, record):
            raise CrmDomainError('Record not found.', status_code=404)
        return object_key, record
    record = model_cls.objects.filter(workspace=workspace, id=record_id).first()
    if record is None or not user_can_see_record(user, workspace, record):
        raise CrmDomainError('Record not found.', status_code=404)
    return object_key, record


def serialize_tag(tag: Tag) -> dict:
    return {
        'id': tag.id,
        'name': tag.name,
        'color': tag.color,
        'created_at': tag.created_at.isoformat() if tag.created_at else None,
    }


def _validate_tag_color(raw_color: str | None) -> str:
    cleaned = (raw_color or 'neutral').strip().lower()
    if cleaned not in Tag.VALID_COLORS:
        raise CrmDomainError(
            f'Invalid tag color. Choose one of: {", ".join(Tag.VALID_COLORS)}.',
            status_code=400,
        )
    return cleaned


def _validate_tag_name(raw_name: str | None) -> str:
    cleaned = ' '.join((raw_name or '').strip().split())
    if not cleaned:
        raise CrmDomainError('Tag name is required.', status_code=400)
    if len(cleaned) > 64:
        raise CrmDomainError('Tag name must be 64 characters or fewer.', status_code=400)
    return cleaned


def get_record_tags_map(workspace, object_key: str, record_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-fetch serialized tags keyed by target_object_id for list/detail serialization."""
    if not record_ids or workspace is None:
        return {}
    links = (
        RecordTag.objects.filter(
            workspace=workspace,
            target_object_type=object_key,
            target_object_id__in=record_ids,
        )
        .select_related('tag')
        .order_by('tag__name', 'id')
    )
    grouped: dict[int, list[dict]] = {}
    for link in links:
        grouped.setdefault(link.target_object_id, []).append(serialize_tag(link.tag))
    return grouped


def list_workspace_tags(workspace, user, *, q: str | None = None) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    ensure_object_permission(user, workspace, 'tag', 'read')
    qs = Tag.objects.filter(workspace=workspace).order_by('name', 'id')
    search = (q or '').strip()
    if search:
        qs = qs.filter(name__icontains=search)
    tags = [serialize_tag(tag) for tag in qs[:200]]
    return {'tags': tags}


@transaction.atomic
def create_workspace_tag(workspace, user, *, name: str, color: str | None = 'neutral') -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    ensure_object_permission(user, workspace, 'tag', 'create')
    cleaned_name = _validate_tag_name(name)
    cleaned_color = _validate_tag_color(color)

    existing = Tag.objects.filter(workspace=workspace, name__iexact=cleaned_name).first()
    if existing is not None:
        raise CrmDomainError(f'Tag "{existing.name}" already exists in this workspace.', status_code=400)

    tag = Tag.objects.create(
        workspace=workspace,
        name=cleaned_name,
        color=cleaned_color,
        created_by=user,
    )
    record_audit_event(
        workspace=workspace,
        object_type='tag',
        object_id=tag.id,
        record_label=tag.name,
        action=AuditLog.ACTION_CREATE,
        field_name='name',
        previous_value=None,
        new_value=tag.name,
        actor_user=user,
    )
    return {'tag': serialize_tag(tag)}


@transaction.atomic
def delete_workspace_tag(workspace, user, tag_id: int) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    ensure_object_permission(user, workspace, 'tag', 'delete')
    tag = Tag.objects.filter(workspace=workspace, id=tag_id).first()
    if tag is None:
        raise CrmDomainError('Tag not found.', status_code=404)
    tag_name = tag.name
    tag_pk = tag.id
    tag.delete()
    record_audit_event(
        workspace=workspace,
        object_type='tag',
        object_id=tag_pk,
        record_label=tag_name,
        action=AuditLog.ACTION_DELETE,
        field_name='name',
        previous_value=tag_name,
        new_value=None,
        actor_user=user,
    )
    return {'deleted': True, 'tag_id': tag_pk}


def get_record_tags(workspace, user, raw_object_key: str, record_id: int) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='read'
    )
    ensure_object_permission(user, workspace, 'tag', 'read')
    tags = get_record_tags_map(workspace, object_key, [record.id]).get(record.id, [])
    return {'tags': tags}


@transaction.atomic
def apply_tag_to_record(
    workspace,
    user,
    raw_object_key: str,
    record_id: int,
    *,
    tag_id: int | None = None,
    name: str | None = None,
    color: str | None = None,
) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='update'
    )
    ensure_object_permission(user, workspace, 'tag', 'read')

    tag = None
    if tag_id is not None:
        try:
            parsed_id = int(tag_id)
        except (TypeError, ValueError):
            raise CrmDomainError('Invalid tag_id.', status_code=400)
        tag = Tag.objects.filter(workspace=workspace, id=parsed_id).first()
        if tag is None:
            raise CrmDomainError('Tag not found in this workspace.', status_code=404)
    else:
        cleaned_name = _validate_tag_name(name)
        tag = Tag.objects.filter(workspace=workspace, name__iexact=cleaned_name).first()
        if tag is None:
            ensure_object_permission(user, workspace, 'tag', 'create')
            cleaned_color = _validate_tag_color(color)
            tag = Tag.objects.create(
                workspace=workspace,
                name=cleaned_name,
                color=cleaned_color,
                created_by=user,
            )

    _, created = RecordTag.objects.get_or_create(
        workspace=workspace,
        tag=tag,
        target_object_type=object_key,
        target_object_id=record.id,
        defaults={'created_by': user},
    )
    if created:
        record_audit_event(
            workspace=workspace,
            object_type=object_key,
            object_id=record.id,
            record_label=_record_display_label(record, object_key),
            action=AuditLog.ACTION_UPDATE,
            field_name='tags',
            previous_value=None,
            new_value=tag.name,
            actor_user=user,
            record=record,
        )

    tags = get_record_tags_map(workspace, object_key, [record.id]).get(record.id, [])
    return {'tag': serialize_tag(tag), 'tags': tags}


@transaction.atomic
def remove_tag_from_record(
    workspace,
    user,
    raw_object_key: str,
    record_id: int,
    tag_id: int,
) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='update'
    )
    ensure_object_permission(user, workspace, 'tag', 'read')

    link = (
        RecordTag.objects.select_related('tag')
        .filter(
            workspace=workspace,
            tag_id=tag_id,
            target_object_type=object_key,
            target_object_id=record.id,
        )
        .first()
    )
    if link is None:
        raise CrmDomainError('Tag is not applied to this record.', status_code=404)

    tag_name = link.tag.name
    link.delete()
    record_audit_event(
        workspace=workspace,
        object_type=object_key,
        object_id=record.id,
        record_label=_record_display_label(record, object_key),
        action=AuditLog.ACTION_UPDATE,
        field_name='tags',
        previous_value=tag_name,
        new_value=None,
        actor_user=user,
        record=record,
    )
    tags = get_record_tags_map(workspace, object_key, [record.id]).get(record.id, [])
    return {'removed': True, 'tag_id': tag_id, 'tags': tags}
