from django.db import transaction
from django.db.models import Q

from ..helpers.crm_errors import CrmDomainError
from ..models import SavedView
from .crm_service import (
    SORTABLE_FIELDS_BY_OBJECT,
    ensure_object_permission,
    resolve_object_key,
)
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    OBJECT_FIELD_SCHEMAS,
    get_user_field_rights,
    is_workspace_owner,
)


def _get_hidden_field_keys(user, workspace, object_key: str) -> set[str]:
    field_rights = get_user_field_rights(user, workspace, object_key)
    return {
        field_key
        for field_key, level in (field_rights or {}).items()
        if level == FIELD_RIGHT_HIDDEN
    }


def _sanitize_columns(raw_columns, *, hidden_fields: set[str]) -> list[str]:
    if not isinstance(raw_columns, list):
        raise CrmDomainError('columns must be a list of field keys.')
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_columns:
        key = str(item or '').strip()
        if not key or key in seen or key in hidden_fields:
            continue
        seen.add(key)
        cleaned.append(key)
    return cleaned


def _sanitize_filters(raw_filters, *, hidden_fields: set[str]) -> dict:
    if raw_filters is None:
        return {}
    if not isinstance(raw_filters, dict):
        raise CrmDomainError('filters must be an object.')
    cleaned: dict = {}
    for key, value in raw_filters.items():
        k = str(key or '').strip()
        if not k:
            continue
        # Strip filter keys that directly map to a hidden field
        base_key = k[:-3] if k.endswith('_id') else k
        if k in hidden_fields or base_key in hidden_fields:
            continue
        if value is None or value == '' or (isinstance(value, list) and len(value) == 0):
            continue
        cleaned[k] = value
    return cleaned


def _sanitize_sort(
    object_key: str,
    raw_sort_by: str,
    raw_sort_dir: str,
    *,
    hidden_fields: set[str],
    workspace=None,
) -> tuple[str, str]:
    sort_by = str(raw_sort_by or '').strip()
    sort_dir = str(raw_sort_dir or 'desc').strip().lower()
    if sort_dir not in (SavedView.SORT_ASC, SavedView.SORT_DESC):
        sort_dir = SavedView.SORT_DESC

    if not sort_by:
        return '', sort_dir

    sortable_map = SORTABLE_FIELDS_BY_OBJECT.get(object_key)
    if sortable_map is not None:
        if sort_by not in sortable_map:
            return '', sort_dir
        _, field_right_key = sortable_map[sort_by]
        if field_right_key and field_right_key in hidden_fields:
            return '', sort_dir
        return sort_by, sort_dir

    if workspace is not None:
        from ..models import CustomTable

        tbl = (
            CustomTable.objects.filter(workspace=workspace, object_key=object_key)
            .prefetch_related('fields')
            .first()
        )
        if tbl is not None:
            if sort_by in ('primary_label', 'created_at', 'updated_at'):
                return sort_by, sort_dir
            field_keys = {f.key for f in tbl.fields.all()}
            if sort_by in field_keys and sort_by not in hidden_fields:
                return sort_by, sort_dir
    return '', sort_dir


def serialize_saved_view(view: SavedView, *, user, workspace) -> dict:
    hidden_fields = _get_hidden_field_keys(user, workspace, view.object_key)
    columns = [
        col
        for col in (view.columns or [])
        if str(col) not in hidden_fields
    ]
    filters = _sanitize_filters(view.filters or {}, hidden_fields=hidden_fields)
    sort_by, sort_dir = _sanitize_sort(
        view.object_key,
        view.sort_by,
        view.sort_dir,
        hidden_fields=hidden_fields,
        workspace=workspace,
    )
    can_edit = bool(
        view.created_by_id == user.id or is_workspace_owner(user, workspace)
    )
    return {
        'id': view.id,
        'object_key': view.object_key,
        'name': view.name,
        'columns': columns,
        'filters': filters,
        'sort_by': sort_by,
        'sort_dir': sort_dir,
        'is_shared': bool(view.is_shared),
        'is_default': bool(view.is_default and view.created_by_id == user.id),
        'is_owner': view.created_by_id == user.id,
        'can_edit': can_edit,
        'created_by_id': view.created_by_id,
        'created_by_name': (
            view.created_by.email
            if view.created_by
            else ''
        ),
        'created_at': view.created_at.isoformat() if view.created_at else None,
        'updated_at': view.updated_at.isoformat() if view.updated_at else None,
    }


def _get_accessible_saved_view(workspace, user, object_key: str, view_id: int) -> SavedView:
    canonical_key = resolve_object_key(object_key, workspace=workspace)
    ensure_object_permission(user, workspace, canonical_key, 'read')
    view = (
        SavedView.objects.select_related('created_by')
        .filter(
            workspace=workspace,
            object_key=canonical_key,
            id=view_id,
        )
        .filter(Q(created_by=user) | Q(is_shared=True))
        .first()
    )
    if view is None:
        raise CrmDomainError('Saved view not found.', status_code=404)
    return view


def _assert_can_modify_saved_view(user, workspace, view: SavedView) -> None:
    if view.created_by_id != user.id and not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'You can only modify your own saved views.',
            status_code=403,
        )


def list_saved_views(workspace, user, object_key: str) -> dict:
    canonical_key = resolve_object_key(object_key, workspace=workspace)
    ensure_object_permission(user, workspace, canonical_key, 'read')
    views = (
        SavedView.objects.select_related('created_by')
        .filter(workspace=workspace, object_key=canonical_key)
        .filter(Q(created_by=user) | Q(is_shared=True))
        .order_by('-is_default', 'name', 'id')
    )
    if canonical_key in OBJECT_FIELD_SCHEMAS:
        available_fields = [f.key for f in OBJECT_FIELD_SCHEMAS[canonical_key]]
    else:
        from ..models import CustomTable

        tbl = CustomTable.objects.filter(workspace=workspace, object_key=canonical_key).prefetch_related('fields').first()
        available_fields = [f.key for f in tbl.fields.all()] if tbl is not None else []
    return {
        'object_key': canonical_key,
        'views': [serialize_saved_view(v, user=user, workspace=workspace) for v in views],
        'hidden_fields': sorted(_get_hidden_field_keys(user, workspace, canonical_key)),
        'available_schema_fields': available_fields,
    }


def get_saved_view_detail(workspace, user, object_key: str, view_id: int) -> dict:
    view = _get_accessible_saved_view(workspace, user, object_key, view_id)
    return {'view': serialize_saved_view(view, user=user, workspace=workspace)}


@transaction.atomic
def create_saved_view(workspace, user, object_key: str, payload: dict) -> dict:
    canonical_key = resolve_object_key(object_key, workspace=workspace)
    ensure_object_permission(user, workspace, canonical_key, 'read')

    name = str(payload.get('name') or '').strip()
    if not name:
        raise CrmDomainError('View name is required.')
    if len(name) > 120:
        raise CrmDomainError('View name must be 120 characters or fewer.')

    hidden_fields = _get_hidden_field_keys(user, workspace, canonical_key)
    columns = _sanitize_columns(payload.get('columns', []), hidden_fields=hidden_fields)
    filters = _sanitize_filters(payload.get('filters') or {}, hidden_fields=hidden_fields)
    sort_by, sort_dir = _sanitize_sort(
        canonical_key,
        payload.get('sort_by') or '',
        payload.get('sort_dir') or SavedView.SORT_DESC,
        hidden_fields=hidden_fields,
        workspace=workspace,
    )
    is_shared = bool(payload.get('is_shared', False))
    is_default = bool(payload.get('is_default', False))

    if is_default:
        SavedView.objects.filter(
            workspace=workspace,
            object_key=canonical_key,
            created_by=user,
            is_default=True,
        ).update(is_default=False)

    view = SavedView.objects.create(
        workspace=workspace,
        created_by=user,
        object_key=canonical_key,
        name=name,
        columns=columns,
        filters=filters,
        sort_by=sort_by,
        sort_dir=sort_dir,
        is_shared=is_shared,
        is_default=is_default,
    )
    return {
        'view': serialize_saved_view(view, user=user, workspace=workspace),
        'message': f'Saved view "{view.name}" created.',
    }


@transaction.atomic
def update_saved_view(
    workspace,
    user,
    object_key: str,
    view_id: int,
    payload: dict,
) -> dict:
    view = _get_accessible_saved_view(workspace, user, object_key, view_id)
    _assert_can_modify_saved_view(user, workspace, view)
    hidden_fields = _get_hidden_field_keys(user, workspace, view.object_key)

    if 'name' in payload:
        name = str(payload.get('name') or '').strip()
        if not name:
            raise CrmDomainError('View name is required.')
        if len(name) > 120:
            raise CrmDomainError('View name must be 120 characters or fewer.')
        view.name = name

    if 'columns' in payload:
        view.columns = _sanitize_columns(
            payload.get('columns'), hidden_fields=hidden_fields
        )

    if 'filters' in payload:
        view.filters = _sanitize_filters(
            payload.get('filters'), hidden_fields=hidden_fields
        )

    if 'sort_by' in payload or 'sort_dir' in payload:
        raw_sort_by = payload.get('sort_by', view.sort_by)
        raw_sort_dir = payload.get('sort_dir', view.sort_dir)
        view.sort_by, view.sort_dir = _sanitize_sort(
            view.object_key,
            raw_sort_by,
            raw_sort_dir,
            hidden_fields=hidden_fields,
        )

    if 'is_shared' in payload:
        view.is_shared = bool(payload.get('is_shared'))

    if 'is_default' in payload:
        want_default = bool(payload.get('is_default'))
        if want_default:
            if view.created_by_id != user.id:
                raise CrmDomainError(
                    'Only your own saved view can be set as your default.',
                    status_code=400,
                )
            SavedView.objects.filter(
                workspace=workspace,
                object_key=view.object_key,
                created_by=user,
                is_default=True,
            ).exclude(id=view.id).update(is_default=False)
        view.is_default = want_default

    view.save()
    return {
        'view': serialize_saved_view(view, user=user, workspace=workspace),
        'message': f'Saved view "{view.name}" updated.',
    }


@transaction.atomic
def delete_saved_view(workspace, user, object_key: str, view_id: int) -> dict:
    view = _get_accessible_saved_view(workspace, user, object_key, view_id)
    _assert_can_modify_saved_view(user, workspace, view)
    view_name = view.name
    view.delete()
    return {'message': f'Saved view "{view_name}" deleted.'}


@transaction.atomic
def set_default_saved_view(workspace, user, object_key: str, view_id: int) -> dict:
    view = _get_accessible_saved_view(workspace, user, object_key, view_id)
    if view.created_by_id != user.id:
        raise CrmDomainError(
            'Only your own saved view can be set as your default.',
            status_code=400,
        )
    SavedView.objects.filter(
        workspace=workspace,
        object_key=view.object_key,
        created_by=user,
        is_default=True,
    ).exclude(id=view.id).update(is_default=False)
    view.is_default = True
    view.save(update_fields=['is_default', 'updated_at'])
    return {
        'view': serialize_saved_view(view, user=user, workspace=workspace),
        'message': f'"{view.name}" set as default view.',
    }
