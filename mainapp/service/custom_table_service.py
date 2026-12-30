from datetime import date
from decimal import Decimal, InvalidOperation
import math
import re

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils.dateparse import parse_date

from ..catalog import ALL_OBJECTS, OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..models import (
    AuditLog,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    CustomTable,
    Role,
    User,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_CATALOG,
    DOMAIN_LOOKUP_RECORDS,
    DOMAIN_MEMBERS,
    DOMAIN_RECORDS,
    DOMAIN_ROLES,
    build_caller_cache_scope,
    compute_etag,
    get_or_set_workspace_cache_bundle,
    invalidate_workspace_cache,
    serialize_json_bytes,
)
from .file_service import get_record_files_list
from .role_service import (
    CUSTOM_TABLE_OBJECT_KEY,
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    build_record_visibility_q,
    get_user_field_rights,
    is_workspace_owner,
    normalize_role_object_rights,
    user_can_manage_record_sharing,
    user_can_see_record,
    user_has_object_right,
    user_has_role_switch,
)
from .script_sandbox_service import (
    ScriptSandboxError,
    evaluate_script_expression,
    run_record_script_fields,
    validate_script_expression,
)
from .tag_service import get_record_tags_map

VALID_CUSTOM_FIELD_TYPES: tuple[str, ...] = (
    CustomField.TYPE_TEXT,
    CustomField.TYPE_LONG_TEXT,
    CustomField.TYPE_NUMBER,
    CustomField.TYPE_DATE,
    CustomField.TYPE_SINGLE_SELECT,
    CustomField.TYPE_CHECKBOX,
    CustomField.TYPE_RELATION,
    CustomField.TYPE_SCRIPT,
)

RESERVED_FIELD_KEYS = frozenset({
    'id',
    'code',
    'object_key',
    'table_id',
    'values',
    'primary_label',
    'owner',
    'owner_id',
    'owner_name',
    'created_by',
    'created_by_id',
    'visibility',
    'shared_role',
    'shared_role_id',
    'shared_role_name',
    'can_manage_sharing',
    'tags',
    'files',
    'created_at',
    'updated_at',
})

NON_RELATION_STARTER_OBJECTS = frozenset({'file', 'tag', 'line_item', 'inventory', 'activity'})

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100

VALID_CUSTOM_TABLE_ICON_KEYS = (
    'table',
    'box',
    'truck',
    'wrench',
    'clipboard',
    'file-text',
    'briefcase',
    'building',
    'calendar',
    'check-square',
    'compass',
    'cpu',
    'credit-card',
    'database',
    'flag',
    'folder',
    'globe',
    'heart',
    'layers',
    'shield',
)


def _validate_icon_key(raw_icon) -> str:
    cleaned = str(raw_icon or 'table').strip().lower() or 'table'
    if cleaned not in VALID_CUSTOM_TABLE_ICON_KEYS:
        raise CrmDomainError(
            f'icon_key must be one of: {", ".join(VALID_CUSTOM_TABLE_ICON_KEYS)}.'
        )
    return cleaned


def _slugify_key(raw: str, *, prefix: str = '') -> str:
    cleaned = re.sub(r'[^a-z0-9]+', '_', (raw or '').strip().lower()).strip('_')
    cleaned = re.sub(r'_+', '_', cleaned)
    if prefix and not cleaned.startswith(prefix):
        cleaned = f'{prefix}{cleaned}' if cleaned else ''
    return cleaned[:60]


def _make_code_prefix(name: str) -> str:
    letters = re.sub(r'[^A-Za-z]', '', name or '').upper()
    if len(letters) >= 2:
        return letters[:3]
    return 'CT'


def _ensure_custom_table_schema_right(user, workspace, action: str) -> None:
    if not user_has_object_right(user, workspace, CUSTOM_TABLE_OBJECT_KEY, action):
        raise CrmDomainError(
            f'Your role does not have permission to {action} custom tables.',
            status_code=403,
        )


def _ensure_script_switch(user, workspace) -> None:
    if not user_has_role_switch(user, workspace, 'scripts'):
        raise CrmDomainError(
            'Your role does not have the Scripts switch enabled to manage script fields.',
            status_code=403,
        )


def _ensure_record_right(user, workspace, table: CustomTable, action: str) -> None:
    if not user_has_object_right(user, workspace, table.object_key, action):
        raise CrmDomainError(
            f'Your role does not have permission to {action} {table.plural_name}.',
            status_code=403,
        )


def get_custom_table_by_key(workspace, raw_key: str) -> CustomTable | None:
    key = (raw_key or '').strip().lower()
    if not key or workspace is None:
        return None
    return (
        CustomTable.objects.filter(workspace=workspace, object_key=key)
        .prefetch_related('fields')
        .first()
    )


def _get_table_or_404(workspace, raw_key: str) -> CustomTable:
    table = get_custom_table_by_key(workspace, raw_key)
    if table is None:
        raise CrmDomainError('Custom table not found.', status_code=404)
    return table


def _serialize_field(field: CustomField) -> dict:
    return {
        'id': field.id,
        'key': field.key,
        'label': field.label,
        'field_type': field.field_type,
        'is_required': bool(field.is_required),
        'is_primary': bool(field.is_primary),
        'position': field.position,
        'options': list(field.options or []) if field.field_type == CustomField.TYPE_SINGLE_SELECT else [],
        'relation_target_object_key': field.relation_target_object_key or '',
        'relation_on_delete': field.relation_on_delete or CustomField.ON_DELETE_RESTRICT,
        'script_expression': field.script_expression or '' if field.field_type == CustomField.TYPE_SCRIPT else '',
        'created_at': field.created_at.isoformat() if field.created_at else None,
        'updated_at': field.updated_at.isoformat() if field.updated_at else None,
    }


def serialize_custom_table(table: CustomTable, *, record_count: int | None = None) -> dict:
    fields = list(table.fields.all())
    payload = {
        'id': table.id,
        'object_key': table.object_key,
        'name': table.name,
        'plural_name': table.plural_name,
        'description': table.description or '',
        'code_prefix': table.code_prefix or 'CT',
        'icon_key': table.icon_key or 'table',
        'show_in_sidebar': bool(table.show_in_sidebar),
        'default_staff_access': table.default_staff_access,
        'fields': [_serialize_field(f) for f in fields],
        'created_at': table.created_at.isoformat() if table.created_at else None,
        'updated_at': table.updated_at.isoformat() if table.updated_at else None,
    }
    if record_count is not None:
        payload['record_count'] = int(record_count)
    return payload


def _get_relation_target_choices(workspace) -> list[dict]:
    from .catalog_service import serialize_workspace_catalog_summary

    summary = serialize_workspace_catalog_summary(workspace)
    enabled = set(summary.get('enabled_object_keys', []))
    contact_label = summary.get('contact_label', 'Contact')
    choices: list[dict] = []
    for obj in ALL_OBJECTS:
        if obj.key in NON_RELATION_STARTER_OBJECTS:
            continue
        if obj.key not in enabled and not obj.is_core:
            continue
        choices.append({
            'object_key': obj.key,
            'label': contact_label if obj.key == 'contact' else obj.label,
            'is_custom': False,
        })
    for tbl in CustomTable.objects.filter(workspace=workspace).order_by('name', 'id'):
        choices.append({
            'object_key': tbl.object_key,
            'label': tbl.name,
            'is_custom': True,
        })
    return choices


def _validate_relation_target(workspace, target_key: str, *, source_table_key: str = '') -> str:
    cleaned = (target_key or '').strip().lower()
    if not cleaned:
        raise CrmDomainError('Select a target object for a many-to-one relation field.')
    if cleaned == source_table_key:
        raise CrmDomainError('A relation field cannot point to the same custom table.')
    valid_keys = {item['object_key'] for item in _get_relation_target_choices(workspace)}
    if cleaned not in valid_keys:
        raise CrmDomainError(f'Invalid relation target "{target_key}".')
    return cleaned


def _validate_select_options(raw_options) -> list[str]:
    if not isinstance(raw_options, list):
        raise CrmDomainError('Single-select options must be a list of strings.')
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_options:
        text = str(item or '').strip()
        if not text:
            continue
        if len(text) > 100:
            raise CrmDomainError('Each select option must be 100 characters or fewer.')
        lowered = text.lower()
        if lowered not in seen:
            seen.add(lowered)
            cleaned.append(text)
    if not cleaned:
        raise CrmDomainError('Single-select fields require at least one option.')
    return cleaned


def _validate_field_type(raw_type: str) -> str:
    cleaned = (raw_type or '').strip().lower()
    if cleaned in ('many_to_many', 'm2m', 'many-to-many'):
        raise CrmDomainError(
            'Many-to-many field type is not supported. Use a third custom table with two many-to-one relation fields instead.'
        )
    if cleaned not in VALID_CUSTOM_FIELD_TYPES:
        raise CrmDomainError(
            f'Field type must be one of: {", ".join(VALID_CUSTOM_FIELD_TYPES)}.'
        )
    return cleaned


def _generate_unique_field_key(table: CustomTable, label: str, explicit_key: str = '') -> str:
    base = _slugify_key(explicit_key or label)
    if not base or not base[0].isalpha():
        base = f'f_{base}' if base else 'field'
    if base in RESERVED_FIELD_KEYS:
        base = f'{base}_value'
    existing = set(table.fields.values_list('key', flat=True))
    candidate = base[:60]
    counter = 2
    while candidate in existing or candidate in RESERVED_FIELD_KEYS:
        suffix = f'_{counter}'
        candidate = f'{base[: 60 - len(suffix)]}{suffix}'
        counter += 1
    return candidate


def _generate_unique_table_key(workspace, name: str) -> str:
    base = _slugify_key(name, prefix='custom_')
    if not base or base == 'custom_':
        base = 'custom_table'
    existing = set(CustomTable.objects.filter(workspace=workspace).values_list('object_key', flat=True))
    candidate = base[:60]
    counter = 2
    while candidate in existing:
        suffix = f'_{counter}'
        candidate = f'{base[: 60 - len(suffix)]}{suffix}'
        counter += 1
    return candidate


def list_custom_tables(workspace, user) -> dict:
    has_schema_read = user_has_object_right(user, workspace, CUSTOM_TABLE_OBJECT_KEY, 'read')
    tables = list(
        CustomTable.objects.filter(workspace=workspace)
        .prefetch_related('fields')
        .order_by('name', 'id')
    )
    visible_tables = []
    for tbl in tables:
        if has_schema_read or user_has_object_right(user, workspace, tbl.object_key, 'read'):
            count = CustomRecord.objects.filter(workspace=workspace, table=tbl).filter(
                build_record_visibility_q(user, workspace)
            ).count()
            visible_tables.append(serialize_custom_table(tbl, record_count=count))
    return {
        'custom_tables': visible_tables,
        'relation_targets': _get_relation_target_choices(workspace),
        'field_types': list(VALID_CUSTOM_FIELD_TYPES),
        'can_manage_scripts': user_has_role_switch(user, workspace, 'scripts'),
    }


def get_custom_table_detail(workspace, user, table_key: str) -> dict:
    table = _get_table_or_404(workspace, table_key)
    if not (
        user_has_object_right(user, workspace, CUSTOM_TABLE_OBJECT_KEY, 'read')
        or user_has_object_right(user, workspace, table.object_key, 'read')
    ):
        raise CrmDomainError('Your role does not have permission to view this custom table.', status_code=403)
    count = CustomRecord.objects.filter(workspace=workspace, table=table).filter(
        build_record_visibility_q(user, workspace)
    ).count()
    return {
        'custom_table': serialize_custom_table(table, record_count=count),
        'relation_targets': _get_relation_target_choices(workspace),
    }


@transaction.atomic
def create_custom_table(workspace, user, payload: dict) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'create')
    name = ' '.join(str(payload.get('name') or '').strip().split())
    if not name:
        raise CrmDomainError('Table name is required.')
    if len(name) > 80:
        raise CrmDomainError('Table name must be 80 characters or fewer.')

    plural_name = ' '.join(str(payload.get('plural_name') or '').strip().split())
    if not plural_name:
        plural_name = name if name.endswith('s') else f'{name}s'
    if len(plural_name) > 100:
        raise CrmDomainError('Plural name must be 100 characters or fewer.')

    description = str(payload.get('description') or '').strip()[:255]
    primary_label = ' '.join(str(payload.get('primary_field_label') or 'Name').strip().split()) or 'Name'
    if len(primary_label) > 100:
        raise CrmDomainError('Primary field label must be 100 characters or fewer.')

    show_in_sidebar = bool(payload.get('show_in_sidebar', False))
    icon_key = _validate_icon_key(payload.get('icon_key'))
    default_access = str(payload.get('default_staff_access') or CustomTable.ACCESS_CRUD).strip().lower()
    if default_access not in (CustomTable.ACCESS_CRUD, CustomTable.ACCESS_READ_ONLY, CustomTable.ACCESS_NONE):
        raise CrmDomainError('default_staff_access must be crud, read_only, or none.')

    object_key = _generate_unique_table_key(workspace, name)
    code_prefix = _make_code_prefix(name)

    try:
        table = CustomTable.objects.create(
            workspace=workspace,
            object_key=object_key,
            name=name,
            plural_name=plural_name,
            description=description,
            code_prefix=code_prefix,
            icon_key=icon_key,
            show_in_sidebar=show_in_sidebar,
            default_staff_access=default_access,
            created_by=user,
        )
    except IntegrityError as exc:
        raise CrmDomainError(f'A custom table named "{name}" already exists in this workspace.') from exc

    CustomField.objects.create(
        workspace=workspace,
        table=table,
        key=_generate_unique_field_key(table, primary_label, explicit_key='name'),
        label=primary_label,
        field_type=CustomField.TYPE_TEXT,
        is_required=True,
        is_primary=True,
        position=0,
    )

    initial_fields = payload.get('fields')
    if isinstance(initial_fields, list):
        for idx, raw_field in enumerate(initial_fields, start=1):
            if isinstance(raw_field, dict):
                _create_field_internal(workspace, user, table, raw_field, position=idx)

    # Seed non-Owner roles with chosen default access
    if default_access == CustomTable.ACCESS_NONE:
        seeded_rights = {'create': False, 'read': False, 'update': False, 'delete': False}
    elif default_access == CustomTable.ACCESS_READ_ONLY:
        seeded_rights = {'create': False, 'read': True, 'update': False, 'delete': False}
    else:
        seeded_rights = {'create': True, 'read': True, 'update': True, 'delete': False}

    for role in Role.objects.filter(workspace=workspace, is_owner=False):
        merged = normalize_role_object_rights(role, workspace=workspace)
        merged[table.object_key] = dict(seeded_rights)
        role.object_rights = merged
        role.save(update_fields=['object_rights', 'updated_at'])

    record_audit_event(
        workspace=workspace,
        object_type=CUSTOM_TABLE_OBJECT_KEY,
        object_id=table.id,
        record_label=table.name,
        action=AuditLog.ACTION_CREATE,
        field_name='custom_table',
        previous_value=None,
        new_value=table.name,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES))
    table = _get_table_or_404(workspace, table.object_key)
    return {
        'custom_table': serialize_custom_table(table, record_count=0),
        'message': f'Custom table "{table.name}" created.',
    }


@transaction.atomic
def update_custom_table(workspace, user, table_key: str, payload: dict) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'update')
    table = _get_table_or_404(workspace, table_key)
    updated_fields: list[str] = []

    if 'name' in payload:
        name = ' '.join(str(payload.get('name') or '').strip().split())
        if not name:
            raise CrmDomainError('Table name is required.')
        if len(name) > 80:
            raise CrmDomainError('Table name must be 80 characters or fewer.')
        if name != table.name:
            record_audit_event(
                workspace=workspace,
                object_type=CUSTOM_TABLE_OBJECT_KEY,
                object_id=table.id,
                record_label=name,
                action=AuditLog.ACTION_UPDATE,
                field_name='name',
                previous_value=table.name,
                new_value=name,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
            )
            table.name = name
            updated_fields.append('name')

    if 'plural_name' in payload:
        plural = ' '.join(str(payload.get('plural_name') or '').strip().split())
        if not plural:
            raise CrmDomainError('Plural name is required.')
        if len(plural) > 100:
            raise CrmDomainError('Plural name must be 100 characters or fewer.')
        if plural != table.plural_name:
            table.plural_name = plural
            updated_fields.append('plural_name')

    if 'description' in payload:
        desc = str(payload.get('description') or '').strip()[:255]
        if desc != table.description:
            table.description = desc
            updated_fields.append('description')

    if 'show_in_sidebar' in payload:
        pinned = bool(payload.get('show_in_sidebar'))
        if pinned != table.show_in_sidebar:
            table.show_in_sidebar = pinned
            updated_fields.append('show_in_sidebar')

    if 'icon_key' in payload:
        next_icon = _validate_icon_key(payload.get('icon_key'))
        if next_icon != table.icon_key:
            table.icon_key = next_icon
            updated_fields.append('icon_key')

    if updated_fields:
        updated_fields.append('updated_at')
        try:
            table.save(update_fields=updated_fields)
        except IntegrityError as exc:
            raise CrmDomainError(f'A custom table named "{table.name}" already exists in this workspace.') from exc
        invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES))

    table = _get_table_or_404(workspace, table.object_key)
    count = CustomRecord.objects.filter(workspace=workspace, table=table).count()
    return {
        'custom_table': serialize_custom_table(table, record_count=count),
        'message': f'Updated "{table.name}".',
    }


@transaction.atomic
def delete_custom_table(workspace, user, table_key: str) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'delete')
    table = _get_table_or_404(workspace, table_key)

    referencing_fields = list(
        CustomField.objects.select_related('table')
        .filter(
            workspace=workspace,
            field_type=CustomField.TYPE_RELATION,
            relation_target_object_key=table.object_key,
        )
        .exclude(table=table)
    )
    if referencing_fields:
        ref_names = ', '.join(sorted({f'{f.table.name} ({f.label})' for f in referencing_fields}))
        raise CrmDomainError(
            f'Cannot delete "{table.name}" because another custom table points to it: {ref_names}.',
            status_code=409,
        )

    table_name = table.name
    table_id = table.id
    obj_key = table.object_key
    table.delete()

    # Clean up stored role permissions referencing this table
    for role in Role.objects.filter(workspace=workspace):
        changed = False
        if isinstance(role.object_rights, dict) and obj_key in role.object_rights:
            role.object_rights.pop(obj_key, None)
            changed = True
        if isinstance(role.field_rights, dict) and obj_key in role.field_rights:
            role.field_rights.pop(obj_key, None)
            changed = True
        if changed:
            role.save(update_fields=['object_rights', 'field_rights', 'updated_at'])

    record_audit_event(
        workspace=workspace,
        object_type=CUSTOM_TABLE_OBJECT_KEY,
        object_id=table_id,
        record_label=table_name,
        action=AuditLog.ACTION_DELETE,
        field_name='custom_table',
        previous_value=table_name,
        new_value=None,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES, DOMAIN_RECORDS))
    return {'deleted': True, 'object_key': obj_key, 'message': f'Deleted custom table "{table_name}".'}


def _create_field_internal(
    workspace,
    user,
    table: CustomTable,
    payload: dict,
    *,
    position: int | None = None,
) -> CustomField:
    label = ' '.join(str(payload.get('label') or '').strip().split())
    if not label:
        raise CrmDomainError('Field label is required.')
    if len(label) > 100:
        raise CrmDomainError('Field label must be 100 characters or fewer.')

    field_type = _validate_field_type(payload.get('field_type') or '')
    if field_type == CustomField.TYPE_SCRIPT:
        _ensure_script_switch(user, workspace)

    options: list[str] = []
    if field_type == CustomField.TYPE_SINGLE_SELECT:
        options = _validate_select_options(payload.get('options'))

    relation_target = ''
    relation_on_delete = CustomField.ON_DELETE_RESTRICT
    if field_type == CustomField.TYPE_RELATION:
        relation_target = _validate_relation_target(
            workspace,
            payload.get('relation_target_object_key') or '',
            source_table_key=table.object_key,
        )
        raw_on_delete = str(payload.get('relation_on_delete') or CustomField.ON_DELETE_RESTRICT).strip().lower()
        if raw_on_delete not in (CustomField.ON_DELETE_RESTRICT, CustomField.ON_DELETE_SET_NULL):
            raise CrmDomainError('relation_on_delete must be restrict or set_null.')
        relation_on_delete = raw_on_delete

    script_expression = ''
    if field_type == CustomField.TYPE_SCRIPT:
        script_expression = str(payload.get('script_expression') or '').strip()
        if script_expression:
            try:
                validate_script_expression(script_expression)
            except ScriptSandboxError as exc:
                raise CrmDomainError(str(exc)) from exc

    is_required = bool(payload.get('is_required', False))
    if field_type in (CustomField.TYPE_CHECKBOX, CustomField.TYPE_SCRIPT):
        is_required = False

    key = _generate_unique_field_key(table, label, explicit_key=str(payload.get('key') or ''))
    if position is None:
        max_pos = table.fields.order_by('-position').values_list('position', flat=True).first()
        position = (max_pos + 1) if max_pos is not None else 0

    return CustomField.objects.create(
        workspace=workspace,
        table=table,
        key=key,
        label=label,
        field_type=field_type,
        is_required=is_required,
        is_primary=False,
        position=position,
        options=options,
        relation_target_object_key=relation_target,
        relation_on_delete=relation_on_delete,
        script_expression=script_expression,
    )


@transaction.atomic
def create_custom_field(workspace, user, table_key: str, payload: dict) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'update')
    table = _get_table_or_404(workspace, table_key)
    field = _create_field_internal(workspace, user, table, payload)
    record_audit_event(
        workspace=workspace,
        object_type=CUSTOM_TABLE_OBJECT_KEY,
        object_id=table.id,
        record_label=table.name,
        action=AuditLog.ACTION_UPDATE,
        field_name=f'field.{field.key}',
        previous_value=None,
        new_value=f'{field.label} ({field.field_type})',
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES))
    table = _get_table_or_404(workspace, table.object_key)
    return {
        'field': _serialize_field(field),
        'custom_table': serialize_custom_table(table),
        'message': f'Added field "{field.label}".',
    }


@transaction.atomic
def update_custom_field(workspace, user, table_key: str, field_id: int, payload: dict) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'update')
    table = _get_table_or_404(workspace, table_key)
    field = CustomField.objects.filter(workspace=workspace, table=table, id=field_id).first()
    if field is None:
        raise CrmDomainError('Custom field not found.', status_code=404)

    if field.field_type == CustomField.TYPE_SCRIPT:
        _ensure_script_switch(user, workspace)

    if 'field_type' in payload and str(payload.get('field_type') or '').strip().lower() != field.field_type:
        raise CrmDomainError('Field type cannot be changed after creation.')
    if (
        'relation_target_object_key' in payload
        and field.field_type == CustomField.TYPE_RELATION
        and str(payload.get('relation_target_object_key') or '').strip().lower() != field.relation_target_object_key
    ):
        raise CrmDomainError('Relation target object cannot be changed after creation.')

    updated: list[str] = []
    if 'label' in payload:
        label = ' '.join(str(payload.get('label') or '').strip().split())
        if not label:
            raise CrmDomainError('Field label is required.')
        if len(label) > 100:
            raise CrmDomainError('Field label must be 100 characters or fewer.')
        if label != field.label:
            field.label = label
            updated.append('label')

    if 'is_required' in payload and not field.is_primary:
        req = bool(payload.get('is_required'))
        if field.field_type in (CustomField.TYPE_CHECKBOX, CustomField.TYPE_SCRIPT):
            req = False
        if req != field.is_required:
            field.is_required = req
            updated.append('is_required')

    if 'options' in payload and field.field_type == CustomField.TYPE_SINGLE_SELECT:
        opts = _validate_select_options(payload.get('options'))
        if opts != field.options:
            field.options = opts
            updated.append('options')

    if 'relation_on_delete' in payload and field.field_type == CustomField.TYPE_RELATION:
        mode = str(payload.get('relation_on_delete') or '').strip().lower()
        if mode not in (CustomField.ON_DELETE_RESTRICT, CustomField.ON_DELETE_SET_NULL):
            raise CrmDomainError('relation_on_delete must be restrict or set_null.')
        if mode != field.relation_on_delete:
            field.relation_on_delete = mode
            updated.append('relation_on_delete')

    if 'script_expression' in payload and field.field_type == CustomField.TYPE_SCRIPT:
        expr = str(payload.get('script_expression') or '').strip()
        if expr:
            try:
                validate_script_expression(expr)
            except ScriptSandboxError as exc:
                raise CrmDomainError(str(exc)) from exc
        if expr != field.script_expression:
            field.script_expression = expr
            updated.append('script_expression')

    if updated:
        updated.append('updated_at')
        field.save(update_fields=updated)
        invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES))

    table = _get_table_or_404(workspace, table.object_key)
    return {
        'field': _serialize_field(field),
        'custom_table': serialize_custom_table(table),
        'message': f'Updated field "{field.label}".',
    }


@transaction.atomic
def delete_custom_field(workspace, user, table_key: str, field_id: int) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'update')
    table = _get_table_or_404(workspace, table_key)
    field = CustomField.objects.filter(workspace=workspace, table=table, id=field_id).first()
    if field is None:
        raise CrmDomainError('Custom field not found.', status_code=404)
    if field.is_primary:
        raise CrmDomainError('The primary display field cannot be deleted.')
    if field.field_type == CustomField.TYPE_SCRIPT:
        _ensure_script_switch(user, workspace)

    field_key = field.key
    field_label = field.label
    field.delete()

    # Remove stored field values from existing rows
    for rec in CustomRecord.objects.filter(workspace=workspace, table=table):
        if isinstance(rec.values, dict) and field_key in rec.values:
            rec.values.pop(field_key, None)
            rec.save(update_fields=['values', 'updated_at'])

    record_audit_event(
        workspace=workspace,
        object_type=CUSTOM_TABLE_OBJECT_KEY,
        object_id=table.id,
        record_label=table.name,
        action=AuditLog.ACTION_UPDATE,
        field_name=f'field.{field_key}',
        previous_value=field_label,
        new_value=None,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES, DOMAIN_RECORDS))
    table = _get_table_or_404(workspace, table.object_key)
    return {
        'deleted': True,
        'custom_table': serialize_custom_table(table),
        'message': f'Deleted field "{field_label}".',
    }


@transaction.atomic
def reorder_custom_fields(workspace, user, table_key: str, field_ids: list) -> dict:
    _ensure_custom_table_schema_right(user, workspace, 'update')
    table = _get_table_or_404(workspace, table_key)
    if not isinstance(field_ids, list) or not field_ids:
        raise CrmDomainError('field_ids must be a non-empty list.')
    fields_by_id = {f.id: f for f in table.fields.all()}
    parsed_ids: list[int] = []
    for raw_id in field_ids:
        try:
            fid = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise CrmDomainError('field_ids must contain integer IDs.') from exc
        if fid in fields_by_id and fid not in parsed_ids:
            parsed_ids.append(fid)
    for fid in fields_by_id:
        if fid not in parsed_ids:
            parsed_ids.append(fid)
    for idx, fid in enumerate(parsed_ids):
        field = fields_by_id[fid]
        if field.position != idx:
            field.position = idx
            field.save(update_fields=['position', 'updated_at'])
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG, DOMAIN_ROLES))
    table = _get_table_or_404(workspace, table.object_key)
    return {'custom_table': serialize_custom_table(table)}


# ---------------------------------------------------------------------------
# Record values, relations, serialization, and CRUD
# ---------------------------------------------------------------------------


def _resolve_target_object_model(workspace, target_key: str):
    from .crm_service import CRM_MODELS_BY_KEY

    if target_key in CRM_MODELS_BY_KEY:
        return CRM_MODELS_BY_KEY[target_key], None
    target_table = get_custom_table_by_key(workspace, target_key)
    if target_table is not None:
        return CustomRecord, target_table
    return None, None


def _resolve_target_record_summary(workspace, user, target_key: str, target_id: int) -> dict | None:
    from .crm_service import RECORD_CODE_PREFIXES, _get_visible_record_label

    if not user_has_object_right(user, workspace, target_key, 'read'):
        return None
    model_cls, target_table = _resolve_target_object_model(workspace, target_key)
    if model_cls is None:
        return None
    qs = model_cls.objects.filter(workspace=workspace, id=target_id)
    if target_table is not None:
        qs = qs.filter(table=target_table)
    record = qs.first()
    if record is None or not user_can_see_record(user, workspace, record):
        return None
    if target_table is not None:
        label = record.primary_label or f'{target_table.name} #{record.id}'
        code = f'{target_table.code_prefix}-{record.id}'
    else:
        label = _get_visible_record_label(record, target_key, user=user, workspace=workspace)
        prefix = RECORD_CODE_PREFIXES.get(target_key, 'REC')
        code = f'{prefix}-{record.id}'
    return {
        'id': record.id,
        'label': label,
        'code': code,
        'object_key': target_key,
    }


def _coerce_field_value(workspace, user, field: CustomField, raw_value):
    if field.field_type == CustomField.TYPE_SCRIPT:
        return None

    if raw_value is None or raw_value == '':
        if field.field_type == CustomField.TYPE_CHECKBOX:
            return False
        if field.is_required:
            raise CrmDomainError(f'{field.label} is required.')
        return None

    if field.field_type == CustomField.TYPE_TEXT:
        text = str(raw_value).strip()
        if not text:
            if field.is_required:
                raise CrmDomainError(f'{field.label} is required.')
            return ''
        if len(text) > 255:
            raise CrmDomainError(f'{field.label} must be 255 characters or fewer.')
        return text

    if field.field_type == CustomField.TYPE_LONG_TEXT:
        text = str(raw_value).strip()
        if not text and field.is_required:
            raise CrmDomainError(f'{field.label} is required.')
        return text

    if field.field_type == CustomField.TYPE_NUMBER:
        if isinstance(raw_value, bool):
            raise CrmDomainError(f'{field.label} must be a valid number.')
        try:
            dec = Decimal(str(raw_value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise CrmDomainError(f'{field.label} must be a valid number.') from exc
        if not dec.is_finite():
            raise CrmDomainError(f'{field.label} must be a finite number.')
        normalized = format(dec.normalize(), 'f') if '.' in format(dec, 'f') else str(dec)
        if '.' in normalized:
            normalized = normalized.rstrip('0').rstrip('.')
        return float(normalized) if '.' in normalized else int(normalized)

    if field.field_type == CustomField.TYPE_DATE:
        if isinstance(raw_value, date):
            return raw_value.isoformat()
        parsed = parse_date(str(raw_value).strip())
        if parsed is None:
            raise CrmDomainError(f'{field.label} must be a valid date (YYYY-MM-DD).')
        return parsed.isoformat()

    if field.field_type == CustomField.TYPE_SINGLE_SELECT:
        choice = str(raw_value).strip()
        if not choice:
            if field.is_required:
                raise CrmDomainError(f'{field.label} is required.')
            return ''
        options = list(field.options or [])
        match = next((opt for opt in options if opt.lower() == choice.lower()), None)
        if match is None:
            raise CrmDomainError(
                f'{field.label} must be one of: {", ".join(options)}.'
            )
        return match

    if field.field_type == CustomField.TYPE_CHECKBOX:
        if isinstance(raw_value, bool):
            return raw_value
        lowered = str(raw_value).strip().lower()
        if lowered in ('true', '1', 'yes', 'y', 'on'):
            return True
        if lowered in ('false', '0', 'no', 'n', 'off', ''):
            return False
        raise CrmDomainError(f'{field.label} must be true or false.')

    if field.field_type == CustomField.TYPE_RELATION:
        try:
            target_id = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise CrmDomainError(f'{field.label} must reference a valid record ID.') from exc
        if target_id <= 0:
            raise CrmDomainError(f'{field.label} must reference a valid record ID.')
        summary = _resolve_target_record_summary(
            workspace, user, field.relation_target_object_key, target_id
        )
        if summary is None:
            raise CrmDomainError(
                f'Selected {field.label} record was not found or is not accessible.'
            )
        return target_id

    return raw_value


def _resolve_owner_and_sharing(workspace, user, payload: dict, *, existing_record=None):
    if existing_record is None:
        owner = user
        if 'owner_id' in payload and payload['owner_id'] is not None:
            owner_id = int(payload['owner_id'])
            owner = User.objects.filter(workspace=workspace, id=owner_id, is_active=True).first()
            if owner is None:
                raise CrmDomainError('Selected owner was not found in this workspace.')
        visibility = str(payload.get('visibility') or CustomRecord.VISIBILITY_WORKSPACE).strip().lower()
        shared_role = None
        if visibility not in (
            CustomRecord.VISIBILITY_WORKSPACE,
            CustomRecord.VISIBILITY_ROLE,
            CustomRecord.VISIBILITY_OWNER,
        ):
            raise CrmDomainError('Invalid visibility option.')
        if visibility == CustomRecord.VISIBILITY_ROLE:
            role_id = payload.get('shared_role_id')
            shared_role = Role.objects.filter(workspace=workspace, id=role_id).first() if role_id else None
            if shared_role is None:
                raise CrmDomainError('Select a role when sharing with a role.')
        return owner, visibility, shared_role

    owner = existing_record.owner
    visibility = existing_record.visibility
    shared_role = existing_record.shared_role

    if 'owner_id' in payload:
        raw_owner = payload.get('owner_id')
        if raw_owner is None:
            owner = None
        else:
            try:
                owner_id = int(raw_owner)
            except (TypeError, ValueError) as exc:
                raise CrmDomainError('Invalid owner_id.') from exc
            owner = User.objects.filter(workspace=workspace, id=owner_id, is_active=True).first()
            if owner is None:
                raise CrmDomainError('Selected owner was not found in this workspace.')

    if 'visibility' in payload or 'shared_role_id' in payload:
        if not user_can_manage_record_sharing(user, workspace, existing_record):
            raise CrmDomainError('You do not have permission to change sharing on this record.', status_code=403)
        next_vis = str(payload.get('visibility', visibility)).strip().lower()
        if next_vis not in (
            CustomRecord.VISIBILITY_WORKSPACE,
            CustomRecord.VISIBILITY_ROLE,
            CustomRecord.VISIBILITY_OWNER,
        ):
            raise CrmDomainError('Invalid visibility option.')
        visibility = next_vis
        if visibility == CustomRecord.VISIBILITY_ROLE:
            role_id = payload.get('shared_role_id', shared_role.id if shared_role else None)
            shared_role = Role.objects.filter(workspace=workspace, id=role_id).first() if role_id else None
            if shared_role is None:
                raise CrmDomainError('Select a role when sharing with a role.')
        else:
            shared_role = None

    return owner, visibility, shared_role


def serialize_custom_record(
    record: CustomRecord,
    *,
    table: CustomTable,
    fields: list[CustomField],
    field_rights: dict[str, str],
    user,
    workspace,
    tags_map: dict[int, list[dict]] | None = None,
    include_files: bool = False,
) -> dict:
    values = record.values if isinstance(record.values, dict) else {}
    raw_script_meta = record.script_meta if isinstance(record.script_meta, dict) else {}
    serialized_values: dict = {}
    script_meta: dict[str, dict] = {}
    relation_summaries: dict[str, dict | None] = {}

    for field in fields:
        right = field_rights.get(field.key, FIELD_RIGHT_EDITABLE)
        if right == FIELD_RIGHT_HIDDEN:
            continue
        if field.field_type == CustomField.TYPE_SCRIPT:
            serialized_values[field.key] = values.get(field.key)
            if field.key in raw_script_meta and isinstance(raw_script_meta[field.key], dict):
                script_meta[field.key] = raw_script_meta[field.key]
            continue
        val = values.get(field.key)
        if field.field_type == CustomField.TYPE_CHECKBOX:
            val = bool(val)
        serialized_values[field.key] = val
        if field.field_type == CustomField.TYPE_RELATION:
            if val:
                relation_summaries[field.key] = _resolve_target_record_summary(
                    workspace, user, field.relation_target_object_key, int(val)
                )
            else:
                relation_summaries[field.key] = None

    from .theme_service import build_user_avatar_url

    owner = record.owner
    shared_role = record.shared_role
    data = {
        'id': record.id,
        'object_key': table.object_key,
        'code': f'{table.code_prefix}-{record.id}',
        'primary_label': record.primary_label or f'{table.name} #{record.id}',
        'values': serialized_values,
        'script_meta': script_meta,
        'relations': relation_summaries,
        **serialized_values,
        'owner_id': owner.id if owner else None,
        'owner_name': owner.email if owner else '',
        'owner_avatar_url': build_user_avatar_url(owner, workspace=workspace) if owner else None,
        'visibility': record.visibility,
        'shared_role_id': shared_role.id if shared_role else None,
        'shared_role_name': shared_role.name if shared_role else '',
        'can_manage_sharing': user_can_manage_record_sharing(user, workspace, record),
        'tags': (tags_map or {}).get(record.id, []),
        'created_at': record.created_at.isoformat() if record.created_at else None,
        'updated_at': record.updated_at.isoformat() if record.updated_at else None,
    }
    if include_files:
        data['files'] = get_record_files_list(workspace, table.object_key, record.id)
    return data


def _sync_record_relations(workspace, table: CustomTable, record: CustomRecord, fields: list[CustomField]) -> None:
    values = record.values if isinstance(record.values, dict) else {}
    for field in fields:
        if field.field_type != CustomField.TYPE_RELATION:
            continue
        target_id = values.get(field.key)
        if target_id:
            CustomRecordRelation.objects.update_or_create(
                source_record=record,
                field=field,
                defaults={
                    'workspace': workspace,
                    'source_table': table,
                    'target_object_type': field.relation_target_object_key,
                    'target_object_id': int(target_id),
                },
            )
        else:
            CustomRecordRelation.objects.filter(source_record=record, field=field).delete()


def _collect_parent_custom_targets(workspace, record: CustomRecord) -> set[tuple[str, int]]:
    links = CustomRecordRelation.objects.filter(
        workspace=workspace,
        source_record=record,
        target_object_type__startswith='custom_',
    ).values_list('target_object_type', 'target_object_id')
    return {(str(obj_type), int(obj_id)) for obj_type, obj_id in links if obj_id}


def _refresh_parent_custom_record_scripts(
    workspace,
    parent_targets: set[tuple[str, int]],
    *,
    user=None,
) -> None:
    if not parent_targets:
        return
    table_keys = {obj_type for obj_type, _ in parent_targets}
    tables_by_key = {
        tbl.object_key: tbl
        for tbl in CustomTable.objects.filter(
            workspace=workspace,
            object_key__in=table_keys,
        ).prefetch_related('fields')
    }
    for target_key, target_id in parent_targets:
        parent_table = tables_by_key.get(target_key)
        if parent_table is None:
            continue
        parent_fields = list(parent_table.fields.all())
        if not any(f.field_type == CustomField.TYPE_SCRIPT for f in parent_fields):
            continue
        parent_record = CustomRecord.objects.filter(
            workspace=workspace,
            table=parent_table,
            id=target_id,
        ).first()
        if parent_record is not None:
            run_record_script_fields(
                workspace,
                parent_table,
                parent_record,
                fields=parent_fields,
                user=user,
            )


def list_custom_records(
    workspace,
    user,
    table_key: str,
    *,
    query_params=None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict:
    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'read')
    fields = list(table.fields.all())
    field_rights = get_user_field_rights(user, workspace, table.object_key)

    qs = (
        CustomRecord.objects.filter(workspace=workspace, table=table)
        .select_related('owner', 'shared_role')
        .filter(build_record_visibility_q(user, workspace))
    )

    params = query_params or {}
    q = str(params.get('q') or '').strip()
    if q:
        q_filter = Q(primary_label__icontains=q)
        for field in fields:
            if field_rights.get(field.key, FIELD_RIGHT_EDITABLE) == FIELD_RIGHT_HIDDEN:
                continue
            if field.field_type in (
                CustomField.TYPE_TEXT,
                CustomField.TYPE_LONG_TEXT,
                CustomField.TYPE_SINGLE_SELECT,
            ):
                q_filter |= Q(**{f'values__{field.key}__icontains': q})
        qs = qs.filter(q_filter)

    tag_ids_raw = params.get('tag_ids') or params.get('tags') or ''
    if tag_ids_raw:
        from ..models import RecordTag

        tag_ids = []
        for part in str(tag_ids_raw).split(','):
            part = part.strip()
            if part.isdigit():
                tag_ids.append(int(part))
        if tag_ids:
            matching_ids = RecordTag.objects.filter(
                workspace=workspace,
                target_object_type=table.object_key,
                tag_id__in=tag_ids,
            ).values_list('target_object_id', flat=True)
            qs = qs.filter(id__in=matching_ids)

    sort_by = str(params.get('sort_by') or '').strip()
    sort_dir = str(params.get('sort_dir') or 'desc').strip().lower()
    desc = sort_dir != 'asc'
    if sort_by == 'primary_label':
        qs = qs.order_by('-primary_label' if desc else 'primary_label', '-id')
    elif sort_by == 'created_at':
        qs = qs.order_by('-created_at' if desc else 'created_at', '-id')
    elif sort_by == 'updated_at' or not sort_by:
        qs = qs.order_by('-updated_at' if desc else 'updated_at', '-id')
    else:
        matching_field = next((f for f in fields if f.key == sort_by), None)
        if matching_field and field_rights.get(matching_field.key, FIELD_RIGHT_EDITABLE) != FIELD_RIGHT_HIDDEN:
            order_expr = f'-values__{matching_field.key}' if desc else f'values__{matching_field.key}'
            qs = qs.order_by(order_expr, '-id')
        else:
            qs = qs.order_by('-updated_at', '-id')

    total_count = qs.count()
    total_pages = max(1, math.ceil(total_count / page_size)) if total_count else 1
    current_page = min(max(1, page), total_pages)
    offset = (current_page - 1) * page_size
    page_rows = list(qs[offset : offset + page_size])
    tags_map = get_record_tags_map(workspace, table.object_key, [r.id for r in page_rows])

    return {
        'object_key': table.object_key,
        'custom_table': serialize_custom_table(table, record_count=total_count),
        'records': [
            serialize_custom_record(
                rec,
                table=table,
                fields=fields,
                field_rights=field_rights,
                user=user,
                workspace=workspace,
                tags_map=tags_map,
            )
            for rec in page_rows
        ],
        'field_rights': field_rights,
        'pagination': {
            'page': current_page,
            'page_size': page_size,
            'total_count': total_count,
            'total_pages': total_pages,
            'has_next': current_page < total_pages,
            'has_previous': current_page > 1,
        },
    }


def get_cached_custom_records_list_bundle(
    workspace,
    user,
    table_key: str,
    *,
    query_params=None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    timeout: int = 120,
) -> dict:
    """Cache paginated/filtered/sorted custom table list responses (120s TTL), bypassing Redis for ?q= searches."""
    import hashlib
    import json

    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'read')
    params = query_params or {}
    raw_q = str(params.get('q') or '').strip()
    caller_scope = build_caller_cache_scope(user, workspace)

    if raw_q:
        payload = list_custom_records(
            workspace,
            user,
            table_key,
            query_params=params,
            page=page,
            page_size=page_size,
        )
        body_bytes = serialize_json_bytes(payload)
        return {
            'payload': payload,
            'body_text': body_bytes.decode('utf-8'),
            'etag': compute_etag(
                body_bytes,
                scope=f'ws:{workspace.id}:list:{table.object_key}:{caller_scope}:search',
            ),
            'cache_hit': None,
        }

    items = []
    if hasattr(params, 'lists'):
        for key, vals in sorted(params.lists()):
            if key in ('page', 'page_size'):
                continue
            items.append((key, [str(v) for v in vals]))
    elif isinstance(params, dict):
        for key, val in sorted(params.items()):
            if key in ('page', 'page_size'):
                continue
            items.append((key, [str(val)]))
    sig = hashlib.sha256(
        json.dumps({'page': page, 'page_size': page_size, 'params': items}, separators=(',', ':')).encode('utf-8')
    ).hexdigest()[:20]
    suffix = f'list:{table.object_key}:{caller_scope}:{sig}'
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_ROLES, DOMAIN_MEMBERS),
        key_suffix=suffix,
        scope=suffix,
        timeout=timeout,
        loader=lambda: list_custom_records(
            workspace,
            user,
            table_key,
            query_params=params,
            page=page,
            page_size=page_size,
        ),
    )


def get_incoming_custom_record_links(
    workspace,
    user,
    target_object_type: str,
    target_object_id: int,
) -> list[dict]:
    """Return RBAC- and visibility-filtered custom table rows linking to a target record."""
    if not workspace or not target_object_type or not target_object_id:
        return []
    links = list(
        CustomRecordRelation.objects.select_related('source_table', 'source_record', 'field')
        .filter(
            workspace=workspace,
            target_object_type=target_object_type,
            target_object_id=target_object_id,
        )
        .order_by('source_table__name', '-source_record__updated_at', '-source_record_id')[:50]
    )
    if not links:
        return []

    readable_by_table: dict[int, bool] = {}
    items: list[dict] = []
    seen: set[tuple[str, int, str]] = set()
    for link in links:
        tbl = link.source_table
        rec = link.source_record
        if tbl.id not in readable_by_table:
            readable_by_table[tbl.id] = user_has_object_right(user, workspace, tbl.object_key, 'read')
        if not readable_by_table[tbl.id]:
            continue
        if not user_can_see_record(user, workspace, rec):
            continue
        dedupe_key = (tbl.object_key, rec.id, link.field.key)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        code = f'{tbl.code_prefix}-{rec.id}'
        items.append(
            {
                'id': rec.id,
                'object_key': tbl.object_key,
                'table_name': tbl.name,
                'table_plural_name': tbl.plural_name,
                'code': code,
                'label': rec.primary_label or f'{tbl.name} #{rec.id}',
                'field_label': link.field.label,
            }
        )
    return items


def get_custom_record_detail(workspace, user, table_key: str, record_id: int) -> dict:
    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'read')
    record = (
        CustomRecord.objects.filter(workspace=workspace, table=table, id=record_id)
        .select_related('owner', 'shared_role')
        .first()
    )
    if record is None or not user_can_see_record(user, workspace, record):
        raise CrmDomainError(f'{table.name} not found.', status_code=404)

    fields = list(table.fields.all())
    field_rights = get_user_field_rights(user, workspace, table.object_key)
    tags_map = get_record_tags_map(workspace, table.object_key, [record.id])
    record_payload = serialize_custom_record(
        record,
        table=table,
        fields=fields,
        field_rights=field_rights,
        user=user,
        workspace=workspace,
        tags_map=tags_map,
        include_files=True,
    )
    incoming_custom = get_incoming_custom_record_links(workspace, user, table.object_key, record.id)
    if incoming_custom:
        record_payload['linked_records'] = {'custom_records': incoming_custom}
    return {
        'object_key': table.object_key,
        'custom_table': serialize_custom_table(table),
        'record': record_payload,
        'field_rights': field_rights,
    }


@transaction.atomic
def create_custom_record(workspace, user, table_key: str, payload: dict) -> dict:
    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'create')
    fields = list(table.fields.all())
    field_rights = get_user_field_rights(user, workspace, table.object_key)

    raw_values = payload.get('values') if isinstance(payload.get('values'), dict) else payload
    values: dict = {}
    primary_field = next((f for f in fields if f.is_primary), None)

    for field in fields:
        if field.field_type == CustomField.TYPE_SCRIPT:
            continue
        right = field_rights.get(field.key, FIELD_RIGHT_EDITABLE)
        if right != FIELD_RIGHT_EDITABLE:
            if field.is_required:
                raise CrmDomainError(f'Your role cannot edit required field "{field.label}".', status_code=403)
            if field.field_type == CustomField.TYPE_CHECKBOX:
                values[field.key] = False
            continue
        raw_val = raw_values.get(field.key) if field.key in raw_values else payload.get(field.key)
        values[field.key] = _coerce_field_value(workspace, user, field, raw_val)

    owner, visibility, shared_role = _resolve_owner_and_sharing(workspace, user, payload)
    primary_label = str(values.get(primary_field.key) or '') if primary_field else ''

    record = CustomRecord.objects.create(
        workspace=workspace,
        table=table,
        owner=owner,
        created_by=user,
        visibility=visibility,
        shared_role=shared_role,
        values=values,
        primary_label=primary_label[:255],
    )
    _sync_record_relations(workspace, table, record, fields)

    record_audit_event(
        workspace=workspace,
        object_type=table.object_key,
        object_id=record.id,
        record_label=record.primary_label or f'{table.name} #{record.id}',
        action=AuditLog.ACTION_CREATE,
        field_name='record',
        previous_value=None,
        new_value=record.primary_label or f'{table.name} #{record.id}',
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
        record=record,
    )
    run_record_script_fields(workspace, table, record, fields=fields, user=user)
    _refresh_parent_custom_record_scripts(
        workspace,
        _collect_parent_custom_targets(workspace, record),
        user=user,
    )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    from .automation_service import trigger_record_automations

    transaction.on_commit(
        lambda: trigger_record_automations(workspace, table.object_key, record, 'created')
    )
    return {
        'object_key': table.object_key,
        'record': serialize_custom_record(
            record,
            table=table,
            fields=fields,
            field_rights=field_rights,
            user=user,
            workspace=workspace,
        ),
        'message': f'Created {table.name}.',
    }


@transaction.atomic
def update_custom_record(workspace, user, table_key: str, record_id: int, payload: dict) -> dict:
    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'update')
    record = (
        CustomRecord.objects.select_for_update(of=('self',))
        .filter(workspace=workspace, table=table, id=record_id)
        .first()
    )
    if record is None or not user_can_see_record(user, workspace, record):
        raise CrmDomainError(f'{table.name} not found.', status_code=404)

    fields = list(table.fields.all())
    field_rights = get_user_field_rights(user, workspace, table.object_key)
    raw_values = payload.get('values') if isinstance(payload.get('values'), dict) else payload

    values = dict(record.values) if isinstance(record.values, dict) else {}
    changes: list[tuple[str, object, object]] = []
    primary_field = next((f for f in fields if f.is_primary), None)

    for field in fields:
        if field.field_type == CustomField.TYPE_SCRIPT:
            continue
        has_key = field.key in raw_values or field.key in payload
        if not has_key:
            continue
        right = field_rights.get(field.key, FIELD_RIGHT_EDITABLE)
        if right != FIELD_RIGHT_EDITABLE:
            raise CrmDomainError(f'Your role cannot edit "{field.label}".', status_code=403)
        raw_val = raw_values.get(field.key) if field.key in raw_values else payload.get(field.key)
        coerced = _coerce_field_value(workspace, user, field, raw_val)
        prev_val = values.get(field.key)
        if prev_val != coerced:
            values[field.key] = coerced
            changes.append((field.key, prev_val, coerced))

    prev_owner_id = record.owner_id
    prev_vis = record.visibility
    prev_shared_id = record.shared_role_id
    owner, visibility, shared_role = _resolve_owner_and_sharing(
        workspace, user, payload, existing_record=record
    )

    if owner and owner.id != prev_owner_id or (owner is None and prev_owner_id is not None):
        changes.append(('owner', prev_owner_id, owner.id if owner else None))
    if visibility != prev_vis:
        changes.append(('visibility', prev_vis, visibility))
    if (shared_role.id if shared_role else None) != prev_shared_id:
        changes.append(('shared_role', prev_shared_id, shared_role.id if shared_role else None))

    prev_parent_targets = _collect_parent_custom_targets(workspace, record)
    record.values = values
    record.owner = owner
    record.visibility = visibility
    record.shared_role = shared_role
    if primary_field:
        record.primary_label = str(values.get(primary_field.key) or '')[:255]
    record.save()
    _sync_record_relations(workspace, table, record, fields)

    label = record.primary_label or f'{table.name} #{record.id}'
    for field_name, prev_val, next_val in changes:
        record_audit_event(
            workspace=workspace,
            object_type=table.object_key,
            object_id=record.id,
            record_label=label,
            action=AuditLog.ACTION_UPDATE,
            field_name=field_name,
            previous_value=prev_val,
            new_value=next_val,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=record,
        )

    run_record_script_fields(workspace, table, record, fields=fields, user=user)
    next_parent_targets = _collect_parent_custom_targets(workspace, record)
    _refresh_parent_custom_record_scripts(
        workspace,
        prev_parent_targets | next_parent_targets,
        user=user,
    )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    if changes:
        from .automation_service import trigger_record_automations

        changed_fields = {c[0] for c in changes}
        previous_values = {c[0]: c[1] for c in changes}
        transaction.on_commit(
            lambda: trigger_record_automations(
                workspace,
                table.object_key,
                record,
                'updated',
                changed_fields=changed_fields,
                previous_values=previous_values,
            )
        )
    tags_map = get_record_tags_map(workspace, table.object_key, [record.id])
    return {
        'object_key': table.object_key,
        'record': serialize_custom_record(
            record,
            table=table,
            fields=fields,
            field_rights=field_rights,
            user=user,
            workspace=workspace,
            tags_map=tags_map,
            include_files=True,
        ),
        'message': f'Updated {table.name}.',
    }


def handle_target_record_deletion(workspace, target_object_type: str, target_object_id: int) -> None:
    """Enforce restrict / set_null relation integrity when any target record is deleted."""
    links = list(
        CustomRecordRelation.objects.select_related('source_table', 'source_record', 'field')
        .filter(
            workspace=workspace,
            target_object_type=target_object_type,
            target_object_id=target_object_id,
        )
    )
    if not links:
        return

    restrict_tables = sorted(
        {
            link.source_table.plural_name
            for link in links
            if link.field.relation_on_delete == CustomField.ON_DELETE_RESTRICT
        }
    )
    if restrict_tables:
        raise CrmDomainError(
            f'Cannot delete this record because custom table rows still reference it in: {", ".join(restrict_tables)}.',
            status_code=409,
        )

    # Clear reference for set_null fields
    for link in links:
        rec = link.source_record
        if isinstance(rec.values, dict) and link.field.key in rec.values:
            rec.values[link.field.key] = None
            rec.save(update_fields=['values', 'updated_at'])
        link.delete()


@transaction.atomic
def delete_custom_record(workspace, user, table_key: str, record_id: int) -> dict:
    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'delete')
    record = (
        CustomRecord.objects.select_for_update(of=('self',))
        .filter(workspace=workspace, table=table, id=record_id)
        .first()
    )
    if record is None or not user_can_see_record(user, workspace, record):
        raise CrmDomainError(f'{table.name} not found.', status_code=404)

    handle_target_record_deletion(workspace, table.object_key, record.id)
    parent_targets = _collect_parent_custom_targets(workspace, record)

    label = record.primary_label or f'{table.name} #{record.id}'
    rec_id = record.id
    record.delete()

    _refresh_parent_custom_record_scripts(workspace, parent_targets, user=user)

    record_audit_event(
        workspace=workspace,
        object_type=table.object_key,
        object_id=rec_id,
        record_label=label,
        action=AuditLog.ACTION_DELETE,
        field_name='record',
        previous_value=label,
        new_value=None,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    from .automation_service import trigger_record_automations

    transaction.on_commit(
        lambda: trigger_record_automations(workspace, table.object_key, record, 'created')
    )
    return {'deleted': True, 'id': rec_id, 'message': f'Deleted {table.name}.'}


@transaction.atomic
def run_custom_table_script_action(workspace, user, table_key: str, payload: dict) -> dict:
    """Test-run a script expression on a record or re-run all script fields on a record."""
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    _ensure_script_switch(user, workspace)
    table = _get_table_or_404(workspace, table_key)
    _ensure_record_right(user, workspace, table, 'read')

    raw_record_id = payload.get('record_id')
    try:
        record_id = int(raw_record_id)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError('record_id is required.') from exc

    record = (
        CustomRecord.objects.select_for_update(of=('self',))
        .filter(workspace=workspace, table=table, id=record_id)
        .select_related('owner', 'shared_role')
        .first()
    )
    if record is None or not user_can_see_record(user, workspace, record):
        raise CrmDomainError(f'{table.name} not found.', status_code=404)

    fields = list(table.fields.all())
    field_rights = get_user_field_rights(user, workspace, table.object_key)
    persist = bool(payload.get('persist', False))

    if 'script_expression' in payload and not persist:
        expr = str(payload.get('script_expression') or '').strip()
        outcome = evaluate_script_expression(
            workspace,
            table,
            record,
            expr,
            fields=fields,
            persist_writes=False,
            user=user,
        )
        return {
            'ok': outcome['ok'],
            'value': outcome['value'],
            'error': outcome['error'],
            'duration_ms': outcome['duration_ms'],
            'self_writes': outcome['self_writes'],
            'external_writes': outcome['external_writes'],
        }

    _ensure_record_right(user, workspace, table, 'update')
    run_record_script_fields(workspace, table, record, fields=fields, user=user)
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    if changes:
        from .automation_service import trigger_record_automations

        changed_fields = {c[0] for c in changes}
        previous_values = {c[0]: c[1] for c in changes}
        transaction.on_commit(
            lambda: trigger_record_automations(
                workspace,
                table.object_key,
                record,
                'updated',
                changed_fields=changed_fields,
                previous_values=previous_values,
            )
        )
    tags_map = get_record_tags_map(workspace, table.object_key, [record.id])
    return {
        'ok': True,
        'object_key': table.object_key,
        'record': serialize_custom_record(
            record,
            table=table,
            fields=fields,
            field_rights=field_rights,
            user=user,
            workspace=workspace,
            tags_map=tags_map,
            include_files=True,
        ),
        'message': f'Re-ran script fields for {table.name}.',
    }
