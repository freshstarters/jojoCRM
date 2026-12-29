import csv
import io
import json
import re
from datetime import date, datetime

from django.db import transaction

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    AuditLog,
    Contact,
    CustomField,
    CustomRecord,
    CustomTable,
    Invoice,
    Product,
    Program,
    Purchase,
    Supplier,
    User,
    Warehouse,
)
from .audit_service import record_audit_event
from .crm_service import (
    CRM_MODELS_BY_KEY,
    create_crm_record,
    ensure_object_permission,
    resolve_object_key,
)
from .role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    OBJECT_FIELD_SCHEMAS,
    build_record_visibility_q,
    get_field_right,
    get_user_field_rights,
    user_has_role_switch,
)
from .subscription_service import create_subscription

MAX_CSV_FILE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_CSV_IMPORT_ROWS = 5000
MAX_CSV_EXPORT_ROWS = 10000
PREVIEW_SAMPLE_LIMIT = 5

CSV_SUPPORTED_OBJECT_KEYS: tuple[str, ...] = (
    'account',
    'contact',
    'lead',
    'deal',
    'job',
    'appointment',
    'visit',
    'ticket',
    'campaign',
    'product',
    'invoice',
    'payment',
    'contract',
    'customer_subscription',
    'policy',
    'supplier',
    'purchase',
    'shipment',
    'program',
    'enrollment',
    'membership',
    'booking',
    'vehicle',
    'property',
    'asset',
)

# Fields that are not scalar/FK CSV columns (managed via dedicated endpoints).
CSV_EXCLUDED_FIELDS_BY_OBJECT: dict[str, frozenset[str]] = {
    'campaign': frozenset({'members'}),
    'invoice': frozenset({'total_amount'}),
}

REQUIRED_FIELDS_BY_OBJECT: dict[str, frozenset[str]] = {
    'account': frozenset({'name'}),
    'contact': frozenset({'name'}),
    'lead': frozenset({'name'}),
    'deal': frozenset({'title'}),
    'job': frozenset({'title'}),
    'appointment': frozenset({'scheduled_at', 'contact'}),
    'visit': frozenset({'date', 'reason', 'contact'}),
    'ticket': frozenset({'title'}),
    'campaign': frozenset({'name', 'channel'}),
    'product': frozenset({'name'}),
    'invoice': frozenset(),
    'payment': frozenset({'invoice', 'amount'}),
    'contract': frozenset({'title', 'account', 'contact', 'start_date', 'end_date'}),
    'customer_subscription': frozenset({'account', 'product'}),
    'policy': frozenset({'product', 'premium', 'renewal_date'}),
    'supplier': frozenset({'name'}),
    'purchase': frozenset({'title', 'supplier'}),
    'shipment': frozenset({'reference'}),
    'program': frozenset({'name'}),
    'enrollment': frozenset({'contact', 'program'}),
    'membership': frozenset({'plan_name', 'contact'}),
    'booking': frozenset({'title', 'contact', 'start_date'}),
    'vehicle': frozenset({'name'}),
    'property': frozenset({'name'}),
    'asset': frozenset({'name'}),
}

REQUIRED_RELATION_FIELDS_BY_OBJECT: dict[str, frozenset[str]] = {
    'appointment': frozenset({'contact'}),
    'visit': frozenset({'contact'}),
    'payment': frozenset({'invoice'}),
    'contract': frozenset({'account', 'contact'}),
    'customer_subscription': frozenset({'account', 'product'}),
    'purchase': frozenset({'supplier'}),
    'enrollment': frozenset({'contact', 'program'}),
    'membership': frozenset({'contact'}),
    'booking': frozenset({'contact'}),
}

BOOLEAN_FIELD_KEYS = frozenset({'sms_consent', 'is_active'})
RELATION_FIELD_KEYS = frozenset({'account', 'contact', 'assignee', 'product', 'warehouse', 'invoice', 'supplier', 'purchase', 'program'})

HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    'name': ('name', 'full name', 'company name', 'lead name', 'product name', 'campaign name'),
    'title': ('title', 'job title', 'deal title', 'ticket title', 'subject', 'schedule title'),
    'email': ('email', 'email address', 'e-mail'),
    'phone': ('phone', 'phone number', 'mobile', 'telephone'),
    'account': ('account', 'account id', 'account name', 'company'),
    'contact': ('contact', 'contact id', 'contact name', 'patient', 'client', 'customer'),
    'assignee': ('assignee', 'assigned to', 'assignee email'),
    'product': ('product', 'product id', 'product name', 'product sku', 'finance product'),
    'warehouse': ('warehouse', 'warehouse id', 'warehouse name'),
    'invoice': ('invoice', 'invoice id', 'invoice number', 'invoice #'),
    'amount': ('amount', 'amount (ghs)', 'value'),
    'value': ('value', 'value (ghs)'),
    'unit_price': ('unit price', 'unit price (ghs)', 'price'),
    'premium': ('premium', 'premium (ghs)'),
    'coverage_amount': ('coverage amount', 'coverage amount (ghs)'),
    'estimated_margin': ('estimated margin', 'estimated margin (ghs)'),
    'win_probability': ('win probability', 'win probability (%)'),
    'sms_consent': ('sms consent', 'sms opt-in'),
    'is_active': ('active', 'is active'),
    'scheduled_at': ('scheduled time', 'scheduled at', 'appointment time', 'time'),
    'date': ('visit date', 'date', 'visited at'),
    'due_date': ('due date', 'due'),
    'issue_date': ('issue date',),
    'start_date': ('start date', 'start'),
    'end_date': ('end date', 'end'),
    'renewal_date': ('renewal date', 'renewal'),
    'next_billing_date': ('next billing date',),
    'payment_date': ('payment date',),
    'effective_date': ('effective date',),
    'expiry_date': ('expiry date',),
    'target_close_date': ('target close date', 'close date'),
    'invoice_number': ('invoice #', 'invoice number'),
    'policy_number': ('policy number',),
    'billing_frequency': ('billing frequency',),
    'beneficiary_summary': ('beneficiary summary',),
    'claims_notes': ('claims notes',),
    'message_body': ('message body', 'message', 'body'),
    'contact_name': ('contact person', 'contact name', 'vendor contact'),
    'supplies': ('supplies', 'products supplied', 'category'),
    'reference': ('reference', 'tracking', 'waybill', 'shipment reference'),
    'origin': ('origin', 'from', 'origin location'),
    'destination': ('destination', 'to', 'destination location'),
    'order_date': ('order date',),
    'expected_date': ('expected date', 'eta'),
    'shipped_at': ('shipped date', 'shipped at'),
    'delivered_at': ('delivered date', 'delivered at'),
    'total_amount': ('total amount', 'total amount (ghs)', 'total'),
    'supplier': ('supplier', 'supplier id', 'supplier name', 'vendor'),
    'purchase': ('purchase', 'purchase id', 'purchase title', 'po'),
    'program': ('program', 'program id', 'program name', 'course'),
    'plan_name': ('plan name', 'plan', 'membership plan'),
    'resource_name': ('resource', 'resource name', 'room', 'venue'),
    'capacity': ('capacity', 'max seats'),
    'fee': ('fee', 'fee (ghs)'),
    'code': ('code', 'program code'),
    'registration_number': ('registration', 'registration number', 'plate', 'vin'),
    'vehicle_type': ('vehicle type', 'type'),
    'property_type': ('property type', 'unit type'),
    'serial_number': ('serial', 'serial number', 'asset tag'),
    'purchase_date': ('purchase date', 'acquired date'),
}

_SELECT_RELATED_BY_OBJECT: dict[str, tuple[str, ...]] = {
    'contact': ('account',),
    'deal': ('account', 'contact', 'pipeline_stage'),
    'job': ('account', 'contact', 'assignee'),
    'appointment': ('contact', 'assignee'),
    'visit': ('contact', 'assignee'),
    'ticket': ('account', 'contact', 'assignee', 'ticket_status'),
    'invoice': ('account', 'contact', 'invoice_status'),
    'payment': ('invoice',),
    'contract': ('account', 'contact'),
    'customer_subscription': ('account', 'product', 'warehouse'),
    'policy': ('account', 'contact', 'product'),
    'purchase': ('supplier',),
    'shipment': ('invoice', 'purchase', 'account'),
    'enrollment': ('contact', 'program'),
    'membership': ('contact', 'account'),
    'booking': ('contact', 'account'),
    'vehicle': ('assignee', 'account', 'contact'),
    'property': ('assignee', 'account', 'contact'),
    'asset': ('assignee', 'account', 'contact'),
}


def _normalize_header_token(value: str) -> str:
    cleaned = re.sub(r'[^a-z0-9]+', ' ', (value or '').strip().lower())
    return ' '.join(cleaned.split())


def _get_contact_label(workspace) -> str:
    return (getattr(workspace, 'contact_label', '') or 'Contact').strip() or 'Contact'


def _schema_label(schema, workspace) -> str:
    if getattr(schema, 'uses_contact_label', False):
        return _get_contact_label(workspace)
    return schema.label


def _resolve_supported_object(workspace, raw_object_key: str) -> str:
    object_key = resolve_object_key(raw_object_key, workspace=workspace)
    if object_key in CSV_SUPPORTED_OBJECT_KEYS and object_key in OBJECT_FIELD_SCHEMAS:
        return object_key
    if CustomTable.objects.filter(workspace=workspace, object_key=object_key).exists():
        return object_key
    raise CrmDomainError(
        'CSV import and export are not supported for this object.',
        status_code=400,
    )


def _get_custom_table_for_csv(workspace, object_key: str) -> CustomTable | None:
    if object_key in OBJECT_FIELD_SCHEMAS:
        return None
    return (
        CustomTable.objects.filter(workspace=workspace, object_key=object_key)
        .prefetch_related('fields')
        .first()
    )


def _csv_object_labels(object_key: str, custom_table: CustomTable | None = None) -> tuple[str, str]:
    if custom_table is not None:
        return custom_table.name, custom_table.plural_name
    obj = OBJECTS_BY_KEY[object_key]
    return obj.label, obj.plural_label


def _ensure_import_access(user, workspace, object_key: str) -> None:
    if not user_has_role_switch(user, workspace, 'import'):
        raise CrmDomainError(
            'Your role does not have the Import capability switch enabled.',
            status_code=403,
        )
    ensure_object_permission(user, workspace, object_key, 'create')


def _ensure_export_access(user, workspace, object_key: str) -> None:
    if not user_has_role_switch(user, workspace, 'export'):
        raise CrmDomainError(
            'Your role does not have the Export capability switch enabled.',
            status_code=403,
        )
    ensure_object_permission(user, workspace, object_key, 'read')


def _get_import_target_fields(user, workspace, object_key: str) -> list[dict]:
    field_rights = get_user_field_rights(user, workspace, object_key)
    custom_table = _get_custom_table_for_csv(workspace, object_key)
    if custom_table is not None:
        fields = []
        for cf in custom_table.fields.all():
            if cf.field_type == CustomField.TYPE_SCRIPT:
                continue
            right = field_rights.get(cf.key, FIELD_RIGHT_EDITABLE)
            if right != FIELD_RIGHT_EDITABLE:
                continue
            fields.append(
                {
                    'key': cf.key,
                    'label': cf.label,
                    'required': bool(cf.is_required),
                }
            )
        return fields

    excluded = CSV_EXCLUDED_FIELDS_BY_OBJECT.get(object_key, frozenset())
    required_set = REQUIRED_FIELDS_BY_OBJECT.get(object_key, frozenset())
    fields = []
    for schema in OBJECT_FIELD_SCHEMAS[object_key]:
        if schema.key in excluded:
            continue
        right = field_rights.get(schema.key, FIELD_RIGHT_EDITABLE)
        if right != FIELD_RIGHT_EDITABLE:
            continue
        fields.append(
            {
                'key': schema.key,
                'label': _schema_label(schema, workspace),
                'required': schema.key in required_set,
            }
        )
    return fields


def _get_export_columns(user, workspace, object_key: str) -> list[dict]:
    custom_table = _get_custom_table_for_csv(workspace, object_key)
    if custom_table is not None:
        columns = []
        for cf in custom_table.fields.all():
            if get_field_right(user, workspace, object_key, cf.key) == FIELD_RIGHT_HIDDEN:
                continue
            columns.append({'key': cf.key, 'label': cf.label})
        return columns

    excluded = CSV_EXCLUDED_FIELDS_BY_OBJECT.get(object_key, frozenset())
    columns = []
    for schema in OBJECT_FIELD_SCHEMAS[object_key]:
        if schema.key in excluded:
            continue
        if get_field_right(user, workspace, object_key, schema.key) == FIELD_RIGHT_HIDDEN:
            continue
        columns.append(
            {
                'key': schema.key,
                'label': _schema_label(schema, workspace),
            }
        )
    return columns


def _parse_uploaded_csv(uploaded_file) -> tuple[list[str], list[dict[str, str]]]:
    if uploaded_file is None:
        raise CrmDomainError('Select a CSV file to upload.', status_code=400)
    size = getattr(uploaded_file, 'size', None)
    if size is not None and size > MAX_CSV_FILE_BYTES:
        raise CrmDomainError('CSV file exceeds the 5 MB size limit.', status_code=400)

    raw_bytes = uploaded_file.read()
    if len(raw_bytes) > MAX_CSV_FILE_BYTES:
        raise CrmDomainError('CSV file exceeds the 5 MB size limit.', status_code=400)
    if not raw_bytes.strip():
        raise CrmDomainError('Uploaded CSV file is empty.', status_code=400)

    try:
        text = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = raw_bytes.decode('latin-1')
        except UnicodeDecodeError as exc:
            raise CrmDomainError('CSV file must be UTF-8 encoded.', status_code=400) from exc

    reader = csv.reader(io.StringIO(text))
    try:
        raw_headers = next(reader)
    except StopIteration as exc:
        raise CrmDomainError('Uploaded CSV file has no header row.', status_code=400) from exc

    headers: list[str] = []
    seen_headers: set[str] = set()
    for idx, col in enumerate(raw_headers):
        cleaned = (col or '').strip()
        if not cleaned:
            raise CrmDomainError(
                f'CSV column {idx + 1} has an empty header name.',
                status_code=400,
            )
        if cleaned in seen_headers:
            raise CrmDomainError(
                f'Duplicate CSV header "{cleaned}". Each column header must be unique.',
                status_code=400,
            )
        seen_headers.add(cleaned)
        headers.append(cleaned)

    rows: list[dict[str, str]] = []
    for raw_row in reader:
        if not any((cell or '').strip() for cell in raw_row):
            continue
        if len(rows) >= MAX_CSV_IMPORT_ROWS:
            raise CrmDomainError(
                f'CSV import is limited to {MAX_CSV_IMPORT_ROWS} rows per upload.',
                status_code=400,
            )
        row_dict = {
            headers[i]: (raw_row[i].strip() if i < len(raw_row) and raw_row[i] is not None else '')
            for i in range(len(headers))
        }
        rows.append(row_dict)

    if not rows:
        raise CrmDomainError('CSV file contains headers but no data rows.', status_code=400)

    return headers, rows


def _suggest_column_mapping(
    headers: list[str],
    target_fields: list[dict],
    object_key: str,
) -> dict[str, str]:
    schemas_by_key = {s.key: s for s in OBJECT_FIELD_SCHEMAS[object_key]}
    token_to_field: dict[str, str] = {}

    for field in target_fields:
        key = field['key']
        schema = schemas_by_key.get(key)
        candidates = [key, field['label']]
        if schema is not None:
            candidates.extend(schema.payload_keys)
        candidates.extend(HEADER_SYNONYMS.get(key, ()))
        for cand in candidates:
            norm = _normalize_header_token(cand)
            if norm and norm not in token_to_field:
                token_to_field[norm] = key

    suggested: dict[str, str] = {}
    used_targets: set[str] = set()
    for header in headers:
        norm = _normalize_header_token(header)
        matched = token_to_field.get(norm, '')
        if matched and matched not in used_targets:
            suggested[header] = matched
            used_targets.add(matched)
        else:
            suggested[header] = ''
    return suggested


def preview_csv_import(user, workspace, raw_object_key: str, uploaded_file) -> dict:
    """Parse an uploaded CSV file and return column headers, sample rows, and suggested mappings."""
    object_key = _resolve_supported_object(workspace, raw_object_key)
    _ensure_import_access(user, workspace, object_key)

    headers, rows = _parse_uploaded_csv(uploaded_file)
    target_fields = _get_import_target_fields(user, workspace, object_key)
    suggested_mapping = _suggest_column_mapping(headers, target_fields, object_key)

    custom_table = _get_custom_table_for_csv(workspace, object_key)
    singular_label, _ = _csv_object_labels(object_key, custom_table)

    return {
        'object_key': object_key,
        'object_label': singular_label,
        'headers': headers,
        'sample_rows': rows[:PREVIEW_SAMPLE_LIMIT],
        'total_rows': len(rows),
        'target_fields': target_fields,
        'suggested_mapping': suggested_mapping,
    }


def _resolve_optional_fk_by_value(
    workspace,
    user,
    field_key: str,
    raw_value: str,
    *,
    is_required: bool = False,
):
    """Resolve a relation cell value by ID or human-readable name/email/SKU.

    Per design decision:
    - Optional unresolved/ambiguous lookups return None (skip the relation and create record).
    - Required unresolved/ambiguous lookups raise CrmDomainError naming the field.
    """
    cleaned = (raw_value or '').strip()
    if not cleaned:
        return None

    vis_q = build_record_visibility_q(user, workspace)

    if field_key == 'account':
        qs = Account.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        matches = list(qs.filter(name__iexact=cleaned)[:2])
        if len(matches) == 1:
            return matches[0].id
        if is_required:
            reason = (
                f'Multiple Accounts match "{cleaned}".'
                if len(matches) > 1
                else f'Account "{cleaned}" was not found.'
            )
            raise CrmDomainError(reason, status_code=400)
        return None

    if field_key == 'contact':
        qs = Contact.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        if '@' in cleaned:
            email_matches = list(qs.filter(email__iexact=cleaned)[:2])
            if len(email_matches) == 1:
                return email_matches[0].id
        name_matches = list(qs.filter(name__iexact=cleaned)[:2])
        if len(name_matches) == 1:
            return name_matches[0].id
        if is_required:
            label = _get_contact_label(workspace)
            reason = (
                f'Multiple {label}s match "{cleaned}".'
                if len(name_matches) > 1
                else f'{label} "{cleaned}" was not found.'
            )
            raise CrmDomainError(reason, status_code=400)
        return None

    if field_key == 'assignee':
        qs = User.objects.filter(workspace=workspace, is_active=True)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        email_match = qs.filter(email__iexact=cleaned).first()
        if email_match is not None:
            return email_match.id
        for member in qs:
            full_name = f'{member.first_name} {member.last_name}'.strip()
            if full_name and full_name.lower() == cleaned.lower():
                return member.id
        return None

    if field_key == 'product':
        qs = Product.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        sku_match = qs.filter(sku__iexact=cleaned).first()
        if sku_match is not None:
            return sku_match.id
        name_matches = list(qs.filter(name__iexact=cleaned)[:2])
        if len(name_matches) == 1:
            return name_matches[0].id
        if is_required:
            reason = (
                f'Multiple Products match "{cleaned}".'
                if len(name_matches) > 1
                else f'Product "{cleaned}" was not found.'
            )
            raise CrmDomainError(reason, status_code=400)
        return None

    if field_key == 'warehouse':
        qs = Warehouse.objects.filter(workspace=workspace)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        name_match = qs.filter(name__iexact=cleaned).first()
        if name_match is not None:
            return name_match.id
        return None

    if field_key == 'invoice':
        qs = Invoice.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        num_match = qs.filter(invoice_number__iexact=cleaned).first()
        if num_match is not None:
            return num_match.id
        if is_required:
            raise CrmDomainError(f'Invoice "{cleaned}" was not found.', status_code=400)
        return None

    if field_key == 'supplier':
        qs = Supplier.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        name_match = qs.filter(name__iexact=cleaned).first()
        if name_match is not None:
            return name_match.id
        if is_required:
            raise CrmDomainError(f'Supplier "{cleaned}" was not found.', status_code=400)
        return None

    if field_key == 'purchase':
        qs = Purchase.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        title_match = qs.filter(title__iexact=cleaned).first()
        if title_match is not None:
            return title_match.id
        if is_required:
            raise CrmDomainError(f'Purchase "{cleaned}" was not found.', status_code=400)
        return None

    if field_key == 'program':
        qs = Program.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        name_match = qs.filter(name__iexact=cleaned).first()
        if name_match is not None:
            return name_match.id
        if is_required:
            raise CrmDomainError(f'Program "{cleaned}" was not found.', status_code=400)
        return None

    return None


def _infer_error_field(
    object_key: str,
    reason: str,
    target_fields_by_key: dict[str, dict],
) -> str:
    lowered = (reason or '').lower()
    for field_key, field_meta in target_fields_by_key.items():
        label_lower = field_meta['label'].lower()
        if label_lower in lowered or field_key.replace('_', ' ') in lowered:
            return field_key
    for req_key in REQUIRED_FIELDS_BY_OBJECT.get(object_key, ()):
        if req_key in lowered:
            return req_key
    return 'row'


def _build_row_payload(
    *,
    workspace,
    user,
    object_key: str,
    row_dict: dict[str, str],
    mapping: dict[str, str],
    target_fields_by_key: dict[str, dict],
) -> tuple[dict, str | None]:
    """Convert a mapped CSV row into a CRM create payload.

    Returns (payload, failing_field_hint).
    """
    payload: dict = {}
    required_relations = REQUIRED_RELATION_FIELDS_BY_OBJECT.get(object_key, frozenset())

    for csv_header, target_field in mapping.items():
        if not target_field:
            continue
        raw_val = row_dict.get(csv_header, '')
        cleaned = raw_val.strip() if isinstance(raw_val, str) else ''

        if not cleaned:
            if target_fields_by_key[target_field]['required']:
                label = target_fields_by_key[target_field]['label']
                raise _RowFieldError(target_field, f'{label} is required.')
            continue

        if target_field in RELATION_FIELD_KEYS:
            is_req = target_field in required_relations
            try:
                resolved_id = _resolve_optional_fk_by_value(
                    workspace,
                    user,
                    target_field,
                    cleaned,
                    is_required=is_req,
                )
            except CrmDomainError as exc:
                raise _RowFieldError(target_field, exc.message) from exc

            if resolved_id is not None:
                payload[f'{target_field}_id'] = resolved_id
            elif object_key == 'policy' and target_field == 'product':
                # Policy also accepts free-text product_name when no catalog Product matches.
                payload['product_name'] = cleaned
            continue

        payload[target_field] = cleaned

    return payload, None


class _RowFieldError(Exception):
    def __init__(self, field: str, reason: str):
        super().__init__(reason)
        self.field = field
        self.reason = reason


def _resolve_custom_relation_cell(workspace, user, field: CustomField, raw_value: str):
    cleaned = (raw_value or '').strip()
    if not cleaned:
        return None
    target_key = field.relation_target_object_key
    if target_key in ('account', 'contact', 'assignee', 'product', 'warehouse', 'invoice'):
        resolved = _resolve_optional_fk_by_value(
            workspace, user, target_key, cleaned, is_required=field.is_required
        )
        if resolved is not None:
            return resolved
    vis_q = build_record_visibility_q(user, workspace)
    if target_key in CRM_MODELS_BY_KEY:
        model_cls = CRM_MODELS_BY_KEY[target_key]
        qs = model_cls.objects.filter(workspace=workspace).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        for attr in ('name', 'title', 'reference', 'invoice_number', 'policy_number', 'reason'):
            if hasattr(model_cls, attr):
                matches = list(qs.filter(**{f'{attr}__iexact': cleaned})[:2])
                if len(matches) == 1:
                    return matches[0].id
                break
        if field.is_required:
            raise _RowFieldError(field.key, f'{field.label} "{cleaned}" was not found.')
        return None

    target_table = CustomTable.objects.filter(workspace=workspace, object_key=target_key).first()
    if target_table is not None:
        qs = CustomRecord.objects.filter(workspace=workspace, table=target_table).filter(vis_q)
        if cleaned.isdigit():
            match = qs.filter(id=int(cleaned)).first()
            if match is not None:
                return match.id
        matches = list(qs.filter(primary_label__iexact=cleaned)[:2])
        if len(matches) == 1:
            return matches[0].id
        if field.is_required:
            raise _RowFieldError(field.key, f'{field.label} "{cleaned}" was not found.')
    return None


def _build_custom_table_row_payload(
    *,
    workspace,
    user,
    custom_table: CustomTable,
    row_dict: dict[str, str],
    mapping: dict[str, str],
) -> dict:
    fields_by_key = {cf.key: cf for cf in custom_table.fields.all()}
    payload: dict = {}
    for csv_header, target_field_key in mapping.items():
        cf = fields_by_key.get(target_field_key)
        if cf is None:
            continue
        raw_val = (row_dict.get(csv_header) or '').strip()
        if cf.field_type == CustomField.TYPE_RELATION:
            payload[target_field_key] = _resolve_custom_relation_cell(
                workspace, user, cf, raw_val
            )
        else:
            payload[target_field_key] = raw_val
    return payload


def execute_csv_import(
    user,
    workspace,
    raw_object_key: str,
    uploaded_file,
    raw_mapping,
) -> dict:
    """Validate column mappings and import CSV rows into starter CRM objects or custom tables."""
    object_key = _resolve_supported_object(workspace, raw_object_key)
    _ensure_import_access(user, workspace, object_key)
    custom_table = _get_custom_table_for_csv(workspace, object_key)
    singular_label, _ = _csv_object_labels(object_key, custom_table)

    if isinstance(raw_mapping, str):
        try:
            mapping = json.loads(raw_mapping or '{}')
        except json.JSONDecodeError as exc:
            raise CrmDomainError('Column mapping must be valid JSON.', status_code=400) from exc
    elif isinstance(raw_mapping, dict):
        mapping = raw_mapping
    else:
        raise CrmDomainError('Column mapping must be a JSON object.', status_code=400)

    headers, rows = _parse_uploaded_csv(uploaded_file)
    target_fields = _get_import_target_fields(user, workspace, object_key)
    target_fields_by_key = {f['key']: f for f in target_fields}

    cleaned_mapping: dict[str, str] = {}
    used_targets: set[str] = set()
    for csv_header, target_field in mapping.items():
        if csv_header not in headers:
            continue
        target_key = (target_field or '').strip() if isinstance(target_field, str) else ''
        if not target_key:
            continue
        if target_key not in target_fields_by_key:
            raise CrmDomainError(
                f'Field "{target_key}" is not writable or not available for import on {singular_label}.',
                status_code=400,
            )
        if target_key in used_targets:
            raise CrmDomainError(
                f'Multiple CSV columns cannot be mapped to the same field ("{target_key}").',
                status_code=400,
            )
        used_targets.add(target_key)
        cleaned_mapping[csv_header] = target_key

    if not cleaned_mapping:
        raise CrmDomainError('Map at least one CSV column before importing.', status_code=400)

    created_ids: list[int] = []
    merged_ids: list[int] = []
    errors: list[dict] = []

    from .custom_table_service import create_custom_record

    for index, row_dict in enumerate(rows, start=2):
        try:
            if custom_table is not None:
                payload = _build_custom_table_row_payload(
                    workspace=workspace,
                    user=user,
                    custom_table=custom_table,
                    row_dict=row_dict,
                    mapping=cleaned_mapping,
                )
                with transaction.atomic():
                    created = create_custom_record(workspace, user, object_key, payload)
                    created_record = created.get('record') or created
            else:
                payload, _ = _build_row_payload(
                    workspace=workspace,
                    user=user,
                    object_key=object_key,
                    row_dict=row_dict,
                    mapping=cleaned_mapping,
                    target_fields_by_key=target_fields_by_key,
                )
                with transaction.atomic():
                    if object_key == 'customer_subscription':
                        created = create_subscription(workspace, user, payload)
                        created_record = created.get('subscription') or created.get('record') or created
                    else:
                        created = create_crm_record(workspace, user, object_key, payload)
                        created_record = created.get('record') or created
            if isinstance(created, dict) and created.get('merged'):
                merged_ids.append(int(created_record['id']))
            else:
                created_ids.append(int(created_record['id']))
        except _RowFieldError as exc:
            errors.append(
                {
                    'row_number': index,
                    'field': exc.field,
                    'reason': exc.reason,
                }
            )
        except CrmDomainError as exc:
            errors.append(
                {
                    'row_number': index,
                    'field': _infer_error_field(object_key, exc.message, target_fields_by_key),
                    'reason': exc.message,
                }
            )

    return {
        'object_key': object_key,
        'object_label': singular_label,
        'total_rows': len(rows),
        'created_count': len(created_ids),
        'merged_count': len(merged_ids),
        'failed_count': len(errors),
        'created_ids': created_ids,
        'merged_ids': merged_ids,
        'errors': errors,
    }


def _sanitize_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula-injection prefixes on non-numeric strings."""
    if not value:
        return ''
    if value[0] in ('=', '+', '-', '@', '\t', '\r'):
        # Allow plain negative numbers like -42.50.
        if value[0] == '-' and re.fullmatch(r'-\d+(\.\d+)?', value):
            return value
        return f"'{value}"
    return value


def _extract_export_cell(record, object_key: str, field_key: str) -> str:
    if field_key == 'account':
        acc = getattr(record, 'account', None)
        return acc.name if acc is not None else ''
    if field_key == 'contact':
        con = getattr(record, 'contact', None)
        if con is None:
            return ''
        return con.email or con.name or ''
    if field_key == 'assignee':
        assignee = getattr(record, 'assignee', None)
        return assignee.email if assignee is not None else ''
    if field_key == 'product':
        prod = getattr(record, 'product', None)
        if prod is not None:
            return prod.sku or prod.name or ''
        return getattr(record, 'product_name', '') or ''
    if field_key == 'warehouse':
        wh = getattr(record, 'warehouse', None)
        return wh.name if wh is not None else ''
    if field_key == 'invoice':
        inv = getattr(record, 'invoice', None)
        return inv.invoice_number if inv is not None else ''
    if field_key == 'stage' and object_key == 'deal':
        ps = getattr(record, 'pipeline_stage', None)
        return ps.name if ps is not None else (getattr(record, 'stage', '') or '')
    if field_key == 'status':
        if object_key == 'ticket':
            ts = getattr(record, 'ticket_status', None)
            return ts.name if ts is not None else (getattr(record, 'status', '') or '')
        if object_key == 'invoice':
            ist = getattr(record, 'invoice_status', None)
            return ist.name if ist is not None else (getattr(record, 'status', '') or '')

    raw = getattr(record, field_key, None)
    if raw is None:
        return ''
    if field_key in BOOLEAN_FIELD_KEYS or isinstance(raw, bool):
        return 'true' if raw else 'false'
    if isinstance(raw, datetime):
        return raw.isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    return str(raw)


def _extract_custom_export_cell(workspace, user, record: CustomRecord, field: CustomField) -> str:
    values = record.values if isinstance(record.values, dict) else {}
    raw = values.get(field.key)
    if field.field_type == CustomField.TYPE_SCRIPT:
        return ''
    if field.field_type == CustomField.TYPE_CHECKBOX:
        return 'true' if raw else 'false'
    if field.field_type == CustomField.TYPE_RELATION:
        if not raw:
            return ''
        from .custom_table_service import _resolve_target_record_summary

        summary = _resolve_target_record_summary(
            workspace, user, field.relation_target_object_key, int(raw)
        )
        return summary['label'] if summary else ''
    if raw is None:
        return ''
    return str(raw)


def export_crm_records_csv(user, workspace, raw_object_key: str) -> tuple[str, str, int]:
    """Export all visible records for an enabled CRM object or custom table as UTF-8 CSV."""
    object_key = _resolve_supported_object(workspace, raw_object_key)
    _ensure_export_access(user, workspace, object_key)

    custom_table = _get_custom_table_for_csv(workspace, object_key)
    _, plural_label = _csv_object_labels(object_key, custom_table)
    columns = _get_export_columns(user, workspace, object_key)
    vis_q = build_record_visibility_q(user, workspace)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([col['label'] for col in columns])

    if custom_table is not None:
        fields_by_key = {cf.key: cf for cf in custom_table.fields.all()}
        records = list(
            CustomRecord.objects.filter(workspace=workspace, table=custom_table)
            .filter(vis_q)
            .order_by('id')[:MAX_CSV_EXPORT_ROWS]
        )
        for rec in records:
            writer.writerow(
                [
                    _sanitize_csv_cell(
                        _extract_custom_export_cell(workspace, user, rec, fields_by_key[col['key']])
                    )
                    for col in columns
                ]
            )
    else:
        model_cls = CRM_MODELS_BY_KEY[object_key]
        qs = model_cls.objects.filter(workspace=workspace).filter(vis_q)
        select_rel = _SELECT_RELATED_BY_OBJECT.get(object_key)
        if select_rel:
            qs = qs.select_related(*select_rel)
        records = list(qs.order_by('id')[:MAX_CSV_EXPORT_ROWS])
        for rec in records:
            writer.writerow(
                [
                    _sanitize_csv_cell(_extract_export_cell(rec, object_key, col['key']))
                    for col in columns
                ]
            )

    record_audit_event(
        workspace=workspace,
        object_type=object_key,
        object_id='csv_export',
        record_label=f'{plural_label} CSV export ({len(records)} rows)',
        action=AuditLog.ACTION_CREATE,
        field_name='csv_export',
        new_value={'exported_count': len(records)},
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )

    filename = f'{workspace.slug}-{object_key}.csv'
    return buf.getvalue(), filename, len(records)
