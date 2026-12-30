from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import math
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    Booking,
    Campaign,
    Contact,
    Contract,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    Enrollment,
    FileAttachment,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    Job,
    Lead,
    LineItem,
    Membership,
    Payment,
    Pipeline,
    PipelineStage,
    Policy,
    Product,
    Program,
    Property,
    Purchase,
    RecordTag,
    Role,
    Shipment,
    Supplier,
    Ticket,
    TicketStatus,
    User,
    Vehicle,
    Visit,
    Warehouse,
    WorkspaceRecordBase,
    WorkspaceTable,
)
from .audit_service import list_workspace_audit_entries, record_audit_event
from .file_service import get_record_files_list
from .tag_service import get_record_tags_map
from .cache_service import (
    DOMAIN_CATALOG,
    DOMAIN_LOOKUP_RECORDS,
    DOMAIN_MEMBERS,
    DOMAIN_RECORDS,
    DOMAIN_ROLES,
    build_caller_cache_scope,
    get_or_set_workspace_cache_bundle,
)
from .campaign_service import (
    CAMPAIGN_CHANNEL_LABELS,
    CAMPAIGN_CHANNEL_OPTIONS,
    attach_members_to_campaign,
    get_campaign_members_snapshot,
    normalize_campaign_channel,
    normalize_campaign_status,
    validate_campaign_dates,
)
from .catalog_service import ensure_workspace_catalog, get_workspace_table_record_counts
from .commercial_service import (
    ACTIVE_INVOICE_CATEGORIES,
    assert_account_can_be_deleted,
    assert_invoice_editable_for_lines,
    assert_product_can_be_deleted,
    generate_next_invoice_number,
    prepare_line_item_values,
    recalculate_deal_amount,
    recalculate_invoice_totals_and_status,
    reject_forbidden_card_fields,
    replace_contract_line_items,
    replace_invoice_line_items,
)
from .inventory_service import (
    deduct_stock_for_invoice,
    get_product_warehouse_stocks,
    is_inventory_enabled,
    restore_stock_for_invoice,
    serialize_warehouse_ref,
)
from .invoice_status_service import (
    ensure_workspace_invoice_statuses,
    resolve_invoice_status,
    serialize_invoice_status,
)
from .pipeline_service import (
    ensure_workspace_pipeline,
    get_or_ensure_pipeline,
    get_ordered_pipeline_stages,
    resolve_deal_stage,
    serialize_pipeline_stage,
)
from .ticket_status_service import (
    ensure_workspace_ticket_statuses,
    resolve_ticket_status,
    serialize_ticket_status,
)
from .role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    OBJECT_FIELD_SCHEMAS,
    PRIMARY_LABEL_FIELD_BY_OBJECT,
    build_record_visibility_q,
    ensure_workspace_default_roles,
    get_field_right,
    get_user_field_rights,
    is_workspace_owner,
    user_can_manage_record_sharing,
    user_can_manage_sales_settings,
    user_can_see_record,
    user_has_object_right,
)

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100

# Maps object_key -> {sort_key: (orm_field, field_right_key_or_None)}
SORTABLE_FIELDS_BY_OBJECT: dict[str, dict[str, tuple[str, str | None]]] = {
    'account': {
        'name': ('name', 'name'),
        'city': ('city', 'city'),
        'email': ('email', 'email'),
        'phone': ('phone', 'phone'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'contact': {
        'name': ('name', 'name'),
        'title': ('title', 'title'),
        'email': ('email', 'email'),
        'phone': ('phone', 'phone'),
        'account': ('account__name', 'account'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'lead': {
        'name': ('name', 'name'),
        'company': ('company', 'company'),
        'email': ('email', 'email'),
        'phone': ('phone', 'phone'),
        'status': ('status', 'status'),
        'lead_score': ('lead_score', 'lead_score'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'deal': {
        'title': ('title', 'title'),
        'amount': ('amount', 'amount'),
        'stage': ('stage', 'stage'),
        'target_close_date': ('target_close_date', 'target_close_date'),
        'win_probability': ('win_probability', 'win_probability'),
        'estimated_margin': ('estimated_margin', 'estimated_margin'),
        'account': ('account__name', 'account'),
        'contact': ('contact__name', 'contact'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'job': {
        'title': ('title', 'title'),
        'status': ('status', 'status'),
        'due_date': ('due_date', 'due_date'),
        'account': ('account__name', 'account'),
        'contact': ('contact__name', 'contact'),
        'assignee': ('assignee__email', 'assignee'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'appointment': {
        'title': ('title', 'title'),
        'scheduled_at': ('scheduled_at', 'scheduled_at'),
        'status': ('status', 'status'),
        'contact': ('contact__name', 'contact'),
        'assignee': ('assignee__email', 'assignee'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'visit': {
        'date': ('date', 'date'),
        'reason': ('reason', 'reason'),
        'contact': ('contact__name', 'contact'),
        'assignee': ('assignee__email', 'assignee'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'ticket': {
        'title': ('title', 'title'),
        'status': ('status', 'status'),
        'priority': ('priority', 'priority'),
        'sentiment': ('sentiment', 'sentiment'),
        'account': ('account__name', 'account'),
        'contact': ('contact__name', 'contact'),
        'assignee': ('assignee__email', 'assignee'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'campaign': {
        'name': ('name', 'name'),
        'channel': ('channel', 'channel'),
        'status': ('status', 'status'),
        'start_date': ('start_date', 'start_date'),
        'end_date': ('end_date', 'end_date'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'product': {
        'name': ('name', 'name'),
        'sku': ('sku', 'sku'),
        'unit_price': ('unit_price', 'unit_price'),
        'is_active': ('is_active', 'is_active'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'invoice': {
        'invoice_number': ('invoice_number', 'invoice_number'),
        'status': ('status', 'status'),
        'issue_date': ('issue_date', 'issue_date'),
        'due_date': ('due_date', 'due_date'),
        'total_amount': ('total_amount', 'total_amount'),
        'amount_paid': ('amount_paid', 'amount_paid'),
        'balance_due': ('balance_due', 'balance_due'),
        'account': ('account__name', 'account'),
        'contact': ('contact__name', 'contact'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'customer_subscription': {
        'title': ('title', 'title'),
        'status': ('status', 'status'),
        'billing_frequency': ('billing_frequency', 'billing_frequency'),
        'amount': ('amount', 'amount'),
        'next_billing_date': ('next_billing_date', 'next_billing_date'),
        'account': ('account__name', 'account'),
        'product': ('product__name', 'product'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'contract': {
        'title': ('title', 'title'),
        'status': ('status', 'status'),
        'start_date': ('start_date', 'start_date'),
        'end_date': ('end_date', 'end_date'),
        'renewal_date': ('renewal_date', 'renewal_date'),
        'value': ('value', 'value'),
        'account': ('account__name', 'account'),
        'contact': ('contact__name', 'contact'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'policy': {
        'policy_number': ('policy_number', 'policy_number'),
        'title': ('title', 'title'),
        'product': ('product_name', 'product'),
        'carrier': ('carrier', 'carrier'),
        'status': ('status', 'status'),
        'effective_date': ('effective_date', 'effective_date'),
        'renewal_date': ('renewal_date', 'renewal_date'),
        'premium': ('premium', 'premium'),
        'account': ('account__name', 'account'),
        'contact': ('contact__name', 'contact'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'payment': {
        'amount': ('amount', 'amount'),
        'payment_date': ('payment_date', 'payment_date'),
        'method': ('method', 'method'),
        'status': ('status', 'status'),
        'reference': ('reference', 'reference'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'activity': {
        'activity_type': ('activity_type', 'activity_type'),
        'due_at': ('due_at', 'due_at'),
        'is_completed': ('is_completed', 'is_completed'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'supplier': {
        'name': ('name', 'name'),
        'contact_name': ('contact_name', 'contact_name'),
        'supplies': ('supplies', 'supplies'),
        'city': ('city', 'city'),
        'status': ('status', 'status'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'purchase': {
        'title': ('title', 'title'),
        'supplier': ('supplier__name', 'supplier'),
        'status': ('status', 'status'),
        'order_date': ('order_date', 'order_date'),
        'expected_date': ('expected_date', 'expected_date'),
        'total_amount': ('total_amount', 'total_amount'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'shipment': {
        'reference': ('reference', 'reference'),
        'status': ('status', 'status'),
        'origin': ('origin', 'origin'),
        'destination': ('destination', 'destination'),
        'carrier': ('carrier', 'carrier'),
        'shipped_at': ('shipped_at', 'shipped_at'),
        'expected_date': ('expected_date', 'expected_date'),
        'delivered_at': ('delivered_at', 'delivered_at'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'program': {
        'name': ('name', 'name'),
        'code': ('code', 'code'),
        'status': ('status', 'status'),
        'start_date': ('start_date', 'start_date'),
        'end_date': ('end_date', 'end_date'),
        'capacity': ('capacity', 'capacity'),
        'fee': ('fee', 'fee'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'enrollment': {
        'contact': ('contact__name', 'contact'),
        'program': ('program__name', 'program'),
        'status': ('status', 'status'),
        'start_date': ('start_date', 'start_date'),
        'end_date': ('end_date', 'end_date'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'membership': {
        'plan_name': ('plan_name', 'plan_name'),
        'contact': ('contact__name', 'contact'),
        'account': ('account__name', 'account'),
        'status': ('status', 'status'),
        'start_date': ('start_date', 'start_date'),
        'end_date': ('end_date', 'end_date'),
        'fee': ('fee', 'fee'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'booking': {
        'title': ('title', 'title'),
        'contact': ('contact__name', 'contact'),
        'resource_name': ('resource_name', 'resource_name'),
        'status': ('status', 'status'),
        'start_date': ('start_date', 'start_date'),
        'end_date': ('end_date', 'end_date'),
        'amount': ('amount', 'amount'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'vehicle': {
        'name': ('name', 'name'),
        'registration_number': ('registration_number', 'registration_number'),
        'vehicle_type': ('vehicle_type', 'vehicle_type'),
        'status': ('status', 'status'),
        'assignee': ('assignee__email', 'assignee'),
        'account': ('account__name', 'account'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'property': {
        'name': ('name', 'name'),
        'address': ('address', 'address'),
        'city': ('city', 'city'),
        'property_type': ('property_type', 'property_type'),
        'status': ('status', 'status'),
        'assignee': ('assignee__email', 'assignee'),
        'account': ('account__name', 'account'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
    'asset': {
        'name': ('name', 'name'),
        'serial_number': ('serial_number', 'serial_number'),
        'category': ('category', 'category'),
        'status': ('status', 'status'),
        'location': ('location', 'location'),
        'value': ('value', 'value'),
        'assignee': ('assignee__email', 'assignee'),
        'account': ('account__name', 'account'),
        'created_at': ('created_at', None),
        'updated_at': ('updated_at', None),
    },
}
DEFAULT_BOARD_PER_STAGE_LIMIT = 100

OBJECT_KEY_ALIASES: dict[str, str] = {
    'account': 'account',
    'accounts': 'account',
    'contact': 'contact',
    'contacts': 'contact',
    'lead': 'lead',
    'leads': 'lead',
    'deal': 'deal',
    'deals': 'deal',
    'activity': 'activity',
    'activities': 'activity',
    'job': 'job',
    'jobs': 'job',
    'appointment': 'appointment',
    'appointments': 'appointment',
    'visit': 'visit',
    'visits': 'visit',
    'ticket': 'ticket',
    'tickets': 'ticket',
    'campaign': 'campaign',
    'campaigns': 'campaign',
    'product': 'product',
    'products': 'product',
    'line_item': 'line_item',
    'line_items': 'line_item',
    'line-item': 'line_item',
    'line-items': 'line_item',
    'invoice': 'invoice',
    'invoices': 'invoice',
    'payment': 'payment',
    'payments': 'payment',
    'contract': 'contract',
    'contracts': 'contract',
    'customer_subscription': 'customer_subscription',
    'customer_subscriptions': 'customer_subscription',
    'subscription': 'customer_subscription',
    'subscriptions': 'customer_subscription',
    'policy': 'policy',
    'policies': 'policy',
    'supplier': 'supplier',
    'suppliers': 'supplier',
    'purchase': 'purchase',
    'purchases': 'purchase',
    'shipment': 'shipment',
    'shipments': 'shipment',
    'program': 'program',
    'programs': 'program',
    'enrollment': 'enrollment',
    'enrollments': 'enrollment',
    'membership': 'membership',
    'memberships': 'membership',
    'booking': 'booking',
    'bookings': 'booking',
    'vehicle': 'vehicle',
    'vehicles': 'vehicle',
    'property': 'property',
    'properties': 'property',
    'asset': 'asset',
    'assets': 'asset',
}

RECORD_CODE_PREFIXES: dict[str, str] = {
    'account': 'ACC',
    'contact': 'CON',
    'lead': 'LD',
    'deal': 'DL',
    'activity': 'ACT',
    'job': 'JOB',
    'appointment': 'APT',
    'visit': 'VIS',
    'ticket': 'TCK',
    'campaign': 'CMP',
    'product': 'PRD',
    'line_item': 'LI',
    'invoice': 'INV',
    'payment': 'PAY',
    'contract': 'CTR',
    'customer_subscription': 'SUB',
    'policy': 'POL',
    'supplier': 'SUP',
    'purchase': 'PUR',
    'shipment': 'SHP',
    'program': 'PRG',
    'enrollment': 'ENR',
    'membership': 'MEM',
    'booking': 'BKG',
    'vehicle': 'VEH',
    'property': 'PRP',
    'asset': 'AST',
}

CRM_MODELS_BY_KEY = {
    'account': Account,
    'contact': Contact,
    'lead': Lead,
    'deal': Deal,
    'activity': Activity,
    'job': Job,
    'appointment': Appointment,
    'visit': Visit,
    'ticket': Ticket,
    'campaign': Campaign,
    'product': Product,
    'line_item': LineItem,
    'invoice': Invoice,
    'payment': Payment,
    'contract': Contract,
    'customer_subscription': CustomerSubscription,
    'policy': Policy,
    'supplier': Supplier,
    'purchase': Purchase,
    'shipment': Shipment,
    'program': Program,
    'enrollment': Enrollment,
    'membership': Membership,
    'booking': Booking,
    'vehicle': Vehicle,
    'property': Property,
    'asset': Asset,
}


def resolve_object_key(raw_key: str, *, workspace=None) -> str:
    """Resolve singular or plural S2.1 CRM object key (or workspace custom table) or raise 404."""
    normalized = (raw_key or '').strip().lower()
    canonical = OBJECT_KEY_ALIASES.get(normalized)
    if canonical is not None:
        return canonical
    if workspace is not None and normalized:
        custom_key = (
            CustomTable.objects.filter(workspace=workspace, object_key=normalized)
            .values_list('object_key', flat=True)
            .first()
        )
        if custom_key is not None:
            return custom_key
    raise CrmDomainError('CRM object not found.', status_code=404)


def ensure_object_table_enabled(workspace, object_key: str) -> None:
    """Ensure the requested CRM object table is active in this workspace."""
    if object_key in OBJECTS_BY_KEY:
        ensure_workspace_catalog(workspace)
        is_enabled = WorkspaceTable.objects.filter(
            workspace=workspace,
            object_key=object_key,
            is_enabled=True,
        ).exists()
        if not is_enabled:
            label = OBJECTS_BY_KEY[object_key].label
            raise CrmDomainError(
                f'{label} table is not enabled in this workspace.',
                status_code=404,
            )
        return
    if CustomTable.objects.filter(workspace=workspace, object_key=object_key).exists():
        return
    raise CrmDomainError('CRM object not found.', status_code=404)


def ensure_object_permission(user, workspace, object_key: str, action: str) -> None:
    """Enforce table enablement first, then caller role CRUD permission."""
    ensure_object_table_enabled(workspace, object_key)
    if not user_has_object_right(user, workspace, object_key, action):
        if object_key in OBJECTS_BY_KEY:
            label = OBJECTS_BY_KEY[object_key].label
        else:
            tbl = CustomTable.objects.filter(workspace=workspace, object_key=object_key).first()
            label = tbl.plural_name if tbl else object_key
        raise CrmDomainError(
            f'Your role does not have {action} permission for {label}.',
            status_code=403,
        )


def _get_contact_screen_label(workspace) -> str:
    return (getattr(workspace, 'contact_label', '') or 'Contact').strip() or 'Contact'


def _has_any_key(payload: dict, *keys: str) -> bool:
    return any(k in payload for k in keys)


def _first_present(payload: dict, *keys: str, default=None):
    for key in keys:
        if key in payload:
            return payload[key]
    return default


def _parse_required_str(payload: dict, *keys: str, label: str, max_length: int = 255) -> str:
    raw = _first_present(payload, *keys)
    if not isinstance(raw, str) or not raw.strip():
        raise CrmDomainError(f'{label} is required.', status_code=400)
    cleaned = ' '.join(raw.strip().split())
    if len(cleaned) > max_length:
        raise CrmDomainError(
            f'{label} must be {max_length} characters or fewer.',
            status_code=400,
        )
    return cleaned


def _parse_optional_str(
    payload: dict,
    *keys: str,
    label: str,
    max_length: int | None = None,
    preserve_newlines: bool = False,
) -> str:
    raw = _first_present(payload, *keys)
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise CrmDomainError(f'{label} must be text.', status_code=400)
    cleaned = raw.strip() if preserve_newlines else ' '.join(raw.strip().split())
    if max_length is not None and len(cleaned) > max_length:
        raise CrmDomainError(
            f'{label} must be {max_length} characters or fewer.',
            status_code=400,
        )
    return cleaned


def _parse_optional_email(payload: dict, *keys: str) -> str:
    raw = _first_present(payload, *keys)
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise CrmDomainError('Email must be a string.', status_code=400)
    cleaned = raw.strip().lower()
    if not cleaned:
        return ''
    try:
        validate_email(cleaned)
    except ValidationError as exc:
        raise CrmDomainError('Enter a valid email address.', status_code=400) from exc
    return cleaned


def _parse_bool(raw, *, field_name: str, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ('true', '1', 'yes', 'on'):
            return True
        if lowered in ('false', '0', 'no', 'off', ''):
            return False
    raise CrmDomainError(f'{field_name} must be a boolean.', status_code=400)


def _parse_decimal(
    raw,
    *,
    field_name: str,
    allow_null: bool = False,
    default: Decimal | None = None,
) -> Decimal | None:
    if raw is None or raw == '':
        if allow_null:
            return None
        if default is not None:
            return default
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise CrmDomainError(f'{field_name} must be a valid number.', status_code=400) from exc
    if not value.is_finite() or value < Decimal('0'):
        raise CrmDomainError(f'{field_name} must be zero or greater.', status_code=400)
    return value.quantize(Decimal('0.01'))


def _parse_int_range(
    raw,
    *,
    field_name: str,
    min_val: int = 0,
    max_val: int = 100,
    allow_null: bool = True,
) -> int | None:
    if raw is None or raw == '':
        if allow_null:
            return None
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    if isinstance(raw, bool):
        raise CrmDomainError(f'{field_name} must be an integer.', status_code=400)
    try:
        parsed = int(raw)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError(f'{field_name} must be an integer.', status_code=400) from exc
    if parsed < min_val or parsed > max_val:
        raise CrmDomainError(
            f'{field_name} must be between {min_val} and {max_val}.',
            status_code=400,
        )
    return parsed


def _parse_optional_date(raw, *, field_name: str):
    if raw is None or raw == '':
        return None
    if not isinstance(raw, str):
        raise CrmDomainError(f'{field_name} must be a YYYY-MM-DD date string.', status_code=400)
    parsed = parse_date(raw.strip())
    if parsed is None:
        raise CrmDomainError(f'{field_name} must be formatted as YYYY-MM-DD.', status_code=400)
    return parsed


def _parse_datetime_value(
    raw,
    *,
    field_name: str,
    user_timezone: str = 'Africa/Accra',
    required: bool = False,
):
    if raw is None or raw == '':
        if required:
            raise CrmDomainError(f'{field_name} is required.', status_code=400)
        return None
    if not isinstance(raw, str):
        raise CrmDomainError(f'{field_name} must be an ISO date/time string.', status_code=400)
    cleaned = raw.strip()
    if not cleaned:
        if required:
            raise CrmDomainError(f'{field_name} is required.', status_code=400)
        return None

    dt = parse_datetime(cleaned)
    if dt is None:
        d = parse_date(cleaned)
        if d is not None:
            dt = datetime.combine(d, time(9, 0))
    if dt is None:
        raise CrmDomainError(f'{field_name} must be a valid date and time.', status_code=400)

    if timezone.is_naive(dt):
        try:
            tz = ZoneInfo(user_timezone or 'Africa/Accra')
        except Exception:
            tz = ZoneInfo('Africa/Accra')
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(ZoneInfo('UTC'))


def _parse_filter_datetime(raw, *, end_of_day: bool = False):
    """Parse ISO datetime or date query parameter, restoring '+' offsets if URL-decoded as space."""
    text = (raw or '').strip()
    if not text:
        return None
    if ' ' in text and ('T' in text or len(text) > 19):
        head, tail = text.rsplit(' ', 1)
        if len(tail) in (4, 5) and (':' in tail or tail.isdigit()):
            text = f'{head}+{tail}'
    dt = parse_datetime(text)
    if dt is None:
        parsed_date = parse_date(text)
        if parsed_date is not None:
            if end_of_day:
                dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, 23, 59, 59, 999999)
            else:
                dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day)
    if dt is not None and timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _parse_fk_id(raw, *, field_name: str) -> int | None:
    if raw is None or raw == '':
        return None
    if isinstance(raw, dict):
        raw = raw.get('id')
        if raw is None or raw == '':
            return None
    if isinstance(raw, bool):
        raise CrmDomainError(f'{field_name} must be a valid ID.', status_code=400)
    try:
        parsed = int(raw)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError(f'{field_name} must be a valid ID.', status_code=400) from exc
    if parsed < 1:
        raise CrmDomainError(f'{field_name} must be a valid ID.', status_code=400)
    return parsed


VALID_VISIBILITY_VALUES: tuple[str, ...] = (
    WorkspaceRecordBase.VISIBILITY_WORKSPACE,
    WorkspaceRecordBase.VISIBILITY_ROLE,
    WorkspaceRecordBase.VISIBILITY_OWNER,
)

REQUIRED_CREATE_FIELDS_BY_OBJECT: dict[str, tuple[str, ...]] = {
    'account': ('name',),
    'contact': ('name',),
    'lead': ('name',),
    'deal': ('title',),
    'job': ('title',),
    'appointment': ('contact', 'scheduled_at'),
    'visit': ('contact', 'date', 'reason'),
    'ticket': ('title',),
    'campaign': ('name', 'channel', 'start_date', 'end_date'),
    'activity': ('activity_type', 'summary'),
    'product': ('name',),
    'line_item': ('quantity',),
    'invoice': ('issue_date', 'due_date'),
    'payment': ('invoice', 'amount', 'payment_date'),
    'contract': ('title', 'account', 'contact', 'start_date', 'end_date'),
    'policy': ('product', 'premium', 'renewal_date'),
}

FORBIDDEN_POLICY_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        'bank_account',
        'bank_account_number',
        'account_number',
        'iban',
        'swift',
        'swift_code',
        'routing_number',
        'sort_code',
        'bban',
        'mobile_money_number',
        'momo_number',
        'kyc',
        'kyc_document',
        'kyc_file',
        'kyc_status',
        'ghana_card',
        'ghana_card_number',
        'national_id',
        'id_document',
        'passport_number',
        'tin_number',
        'bvn',
        'ssn',
        'tax_id',
    }
)


def _reject_forbidden_policy_fields(payload: dict) -> None:
    """Explicitly refuse bank account or KYC fields on Policy payloads (S3.5 guardrail)."""
    for key in payload.keys():
        if isinstance(key, str) and key.strip().lower() in FORBIDDEN_POLICY_SENSITIVE_KEYS:
            raise CrmDomainError(
                'Policies store a product, premium, status, and renewal only. They do not collect bank account numbers or KYC documents.',
                status_code=400,
            )

FORBIDDEN_VISIT_CLINICAL_KEYS: frozenset[str] = frozenset(
    {
        'diagnosis',
        'diagnosis_code',
        'icd_code',
        'chart',
        'medical_chart',
        'lab',
        'labs',
        'lab_result',
        'lab_results',
        'prescription',
        'prescriptions',
        'medication',
        'medications',
    }
)


def _reject_forbidden_visit_fields(payload: dict) -> None:
    """Explicitly refuse clinical/EHR keys on Visit payloads (S2.6 guardrail)."""
    for key in payload.keys():
        if isinstance(key, str) and key.strip().lower() in FORBIDDEN_VISIT_CLINICAL_KEYS:
            raise CrmDomainError(
                'Visits do not store diagnosis codes, charts, lab results, or prescriptions.',
                status_code=400,
            )


def _ensure_writable_fields(
    user,
    workspace,
    object_key: str,
    payload: dict,
    *,
    is_create: bool = False,
) -> None:
    """Reject writes to hidden or read-only fields for non-Owner roles."""
    if is_workspace_owner(user, workspace):
        return

    field_rights = get_user_field_rights(user, workspace, object_key)
    schemas = OBJECT_FIELD_SCHEMAS.get(object_key, ())
    contact_label = _get_contact_screen_label(workspace)

    for schema in schemas:
        level = field_rights.get(schema.key, FIELD_RIGHT_EDITABLE)
        if level == FIELD_RIGHT_EDITABLE:
            continue
        label = contact_label if schema.uses_contact_label else schema.label
        level_label = 'hidden' if level == FIELD_RIGHT_HIDDEN else 'read-only'
        if any(k in payload for k in schema.payload_keys):
            raise CrmDomainError(
                f'Your role cannot modify {label} because this field is {level_label}.',
                status_code=403,
            )
        if is_create and schema.key in REQUIRED_CREATE_FIELDS_BY_OBJECT.get(object_key, ()):
            raise CrmDomainError(
                f'Your role cannot set required field {label} because it is {level_label}.',
                status_code=403,
            )


def _resolve_sharing_fields(
    workspace,
    payload: dict,
    *,
    existing=None,
    user=None,
) -> tuple[str, Role | None, bool]:
    """Parse and authorize record visibility and shared_role."""
    explicit = _has_any_key(payload, 'visibility', 'shared_role_id', 'shared_role')
    if not explicit:
        if existing is not None:
            return existing.visibility, existing.shared_role, False
        return WorkspaceRecordBase.VISIBILITY_WORKSPACE, None, False

    raw_vis = payload.get('visibility')
    if raw_vis is None or raw_vis == '':
        visibility = existing.visibility if existing is not None else WorkspaceRecordBase.VISIBILITY_WORKSPACE
    else:
        if not isinstance(raw_vis, str):
            raise CrmDomainError('Visibility must be owner, role, or workspace.', status_code=400)
        visibility = raw_vis.strip().lower()
        if visibility not in VALID_VISIBILITY_VALUES:
            raise CrmDomainError(
                'Visibility must be one of: owner, role, workspace.',
                status_code=400,
            )

    shared_role = None
    if visibility == WorkspaceRecordBase.VISIBILITY_ROLE:
        if _has_any_key(payload, 'shared_role_id', 'shared_role'):
            raw_role = _first_present(payload, 'shared_role_id', 'shared_role')
            role_id = _parse_fk_id(raw_role, field_name='Shared role')
        elif existing is not None and existing.shared_role_id is not None:
            role_id = existing.shared_role_id
        else:
            role_id = None

        if role_id is None:
            raise CrmDomainError(
                'Select a workspace role when sharing a record with one role.',
                status_code=400,
            )
        shared_role = Role.objects.filter(workspace=workspace, id=role_id).first()
        if shared_role is None:
            raise CrmDomainError(
                'Selected sharing role was not found in this workspace.',
                status_code=400,
            )

    if existing is not None and user is not None:
        next_role_id = shared_role.id if shared_role is not None else None
        if visibility != existing.visibility or next_role_id != existing.shared_role_id:
            if not user_can_manage_record_sharing(user, workspace, existing):
                raise CrmDomainError(
                    'Only the record owner, workspace Owner, or a role with users-and-roles access can change sharing settings.',
                    status_code=403,
                )

    return visibility, shared_role, True


def _resolve_account(
    workspace,
    payload: dict,
    *,
    existing=None,
    user=None,
) -> tuple[Account | None, bool]:
    explicit = _has_any_key(payload, 'account_id', 'account')
    if not explicit:
        return (existing.account if existing is not None else None), False
    raw = _first_present(payload, 'account_id', 'account')
    pk = _parse_fk_id(raw, field_name='Account')
    if pk is None:
        return None, True
    qs = Account.objects.filter(workspace=workspace, id=pk)
    if user is not None:
        qs = qs.filter(build_record_visibility_q(user, workspace))
    account = qs.first()
    if account is None:
        raise CrmDomainError('Selected Account was not found in this workspace.', status_code=400)
    return account, True


def _resolve_contact(
    workspace,
    payload: dict,
    *,
    existing=None,
    user=None,
) -> tuple[Contact | None, bool]:
    contact_label = _get_contact_screen_label(workspace)
    explicit = _has_any_key(payload, 'contact_id', 'contact')
    if not explicit:
        return (existing.contact if existing is not None else None), False
    raw = _first_present(payload, 'contact_id', 'contact')
    pk = _parse_fk_id(raw, field_name=contact_label)
    if pk is None:
        return None, True
    qs = Contact.objects.select_related('account').filter(workspace=workspace, id=pk)
    if user is not None:
        qs = qs.filter(build_record_visibility_q(user, workspace))
    contact = qs.first()
    if contact is None:
        raise CrmDomainError(
            f'Selected {contact_label} was not found in this workspace.',
            status_code=400,
        )
    return contact, True


def _resolve_assignee(workspace, payload: dict, *, existing=None) -> User | None:
    if not _has_any_key(payload, 'assignee_id', 'assignee'):
        return existing.assignee if existing is not None else None
    raw = _first_present(payload, 'assignee_id', 'assignee')
    pk = _parse_fk_id(raw, field_name='Assignee')
    if pk is None:
        return None
    member = User.objects.filter(
        workspace=workspace,
        id=pk,
        is_active=True,
        email_verified=True,
    ).first()
    if member is None:
        raise CrmDomainError(
            'Selected assignee must be an active verified member of this workspace.',
            status_code=400,
        )
    return member


def _resolve_owner(
    workspace,
    payload: dict,
    *,
    default_user: User | None = None,
    existing=None,
) -> User | None:
    if not _has_any_key(payload, 'owner_id', 'owner'):
        return existing.owner if existing is not None else default_user
    raw = _first_present(payload, 'owner_id', 'owner')
    pk = _parse_fk_id(raw, field_name='Owner')
    if pk is None:
        return existing.owner if existing is not None else default_user
    member = User.objects.filter(
        workspace=workspace,
        id=pk,
        is_active=True,
        email_verified=True,
    ).first()
    if member is None:
        raise CrmDomainError(
            'Selected owner must be an active verified member of this workspace.',
            status_code=400,
        )
    return member


def _resolve_account_and_contact_pair(
    workspace,
    payload: dict,
    *,
    existing=None,
    user=None,
) -> tuple[Account | None, Contact | None]:
    """Resolve linked Account and Contact with auto-fill and mismatch enforcement."""
    contact_label = _get_contact_screen_label(workspace)
    account, account_explicit = _resolve_account(workspace, payload, existing=existing, user=user)
    contact, contact_explicit = _resolve_contact(workspace, payload, existing=existing, user=user)

    if contact is not None and contact.account_id is not None:
        if not account_explicit:
            # Auto-fill Account from Contact when omitted or when Contact changed without specifying Account.
            if existing is None or contact_explicit or account is None:
                if user is None or user_can_see_record(user, workspace, contact.account):
                    account = contact.account
        elif account is None:
            raise CrmDomainError(
                f'Cannot clear Account while the linked {contact_label} belongs to {contact.account.name}.',
                status_code=400,
            )
        elif account.id != contact.account_id:
            raise CrmDomainError(
                f'Selected {contact_label} belongs to {contact.account.name}, not {account.name}.',
                status_code=400,
            )

    return account, contact


def _validate_choice(value: str, valid_choices: tuple[str, ...], *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    cleaned = ' '.join(value.strip().split())
    by_lower = {choice.lower(): choice for choice in valid_choices}
    canonical = by_lower.get(cleaned.lower())
    if canonical is None:
        raise CrmDomainError(
            f'{field_name} must be one of: {", ".join(valid_choices)}.',
            status_code=400,
        )
    return canonical


def get_record_label(record, object_key: str) -> str:
    """Return a concise human-readable label for a CRM record."""
    if object_key in ('account', 'contact', 'lead', 'product', 'campaign', 'supplier', 'program', 'vehicle', 'property', 'asset'):
        return record.name
    if object_key in ('deal', 'job', 'appointment', 'ticket', 'contract', 'purchase', 'booking'):
        return record.title
    if object_key == 'shipment':
        return record.reference
    if object_key == 'membership':
        return record.plan_name
    if object_key == 'enrollment':
        con = record.contact.name if getattr(record, 'contact_id', None) and record.contact else ''
        prg = record.program.name if getattr(record, 'program_id', None) and record.program else ''
        if con and prg:
            return f'{con} · {prg}'
        return con or prg or f'ENR-{record.id}'
    if object_key == 'visit':
        return record.reason
    if object_key == 'policy':
        return record.product_name or f'POL-{record.id}'
    if object_key == 'invoice':
        return record.invoice_number
    if object_key == 'customer_subscription':
        acc_label = record.account.name if record.account_id and record.account else record.account_name
        prod_label = record.product.name if record.product_id and record.product else record.product_name
        if acc_label and prod_label:
            return f'{acc_label} · {prod_label}'
        return acc_label or prod_label or f'SUB-{record.id}'
    if object_key == 'line_item':
        return record.product_name or record.description or f'Line #{record.id}'
    if object_key == 'payment':
        if record.reference:
            return f'{record.reference} (GHS {record.amount:.2f})'
        return f'{record.method} · GHS {record.amount:.2f}'
    if object_key == 'activity':
        snippet = (record.summary or '').strip()
        if len(snippet) > 60:
            snippet = snippet[:57] + '...'
        return f"{record.activity_type.title()}: {snippet}"
    return str(record)


def _format_audit_field_value(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return f'{value:.2f}'
    if isinstance(value, Account):
        return value.name
    if isinstance(value, Contact):
        return value.name
    if isinstance(value, User):
        return value.email
    if isinstance(value, Role):
        return value.name
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return str(value)


def _resolve_activity_target(workspace, user, target_type_raw, target_id_raw):
    """Validate an Activity target record inside the same workspace and caller visibility."""
    if not isinstance(target_type_raw, str) or not target_type_raw.strip():
        raise CrmDomainError('target_object_type is required for an Activity.', status_code=400)
    raw_lower = target_type_raw.strip().lower()
    normalized_type = OBJECT_KEY_ALIASES.get(raw_lower)
    custom_table = None
    if normalized_type is None:
        custom_table = CustomTable.objects.filter(workspace=workspace, object_key=raw_lower).first()
        if custom_table is not None:
            normalized_type = custom_table.object_key

    if normalized_type is None or (custom_table is None and normalized_type not in Activity.VALID_TARGET_OBJECTS):
        raise CrmDomainError(
            f'Activity target_object_type must be one of: {", ".join(Activity.VALID_TARGET_OBJECTS)}.',
            status_code=400,
        )

    ensure_object_table_enabled(workspace, normalized_type)
    if not user_has_object_right(user, workspace, normalized_type, 'read'):
        label = custom_table.name if custom_table else OBJECTS_BY_KEY[normalized_type].label
        raise CrmDomainError(
            f'Your role does not have read permission for {label}.',
            status_code=403,
        )

    target_id = _parse_fk_id(target_id_raw, field_name='target_object_id')
    if target_id is None:
        raise CrmDomainError('target_object_id is required for an Activity.', status_code=400)

    if custom_table is not None:
        target_record = (
            CustomRecord.objects.filter(workspace=workspace, table=custom_table, id=target_id)
            .filter(build_record_visibility_q(user, workspace))
            .first()
        )
    else:
        target_model = CRM_MODELS_BY_KEY[normalized_type]
        target_record = (
            target_model.objects.filter(workspace=workspace, id=target_id)
            .filter(build_record_visibility_q(user, workspace))
            .first()
        )
    if target_record is None:
        raise CrmDomainError('Target record not found in this workspace.', status_code=404)

    return normalized_type, target_id, target_record


def _serialize_user_ref(user_obj: User | None, *, workspace=None) -> dict | None:
    if user_obj is None:
        return None
    from .theme_service import build_user_avatar_url

    return {
        'id': user_obj.id,
        'email': user_obj.email,
        'avatar_url': build_user_avatar_url(user_obj, workspace=workspace),
    }


def _serialize_role_ref(role_obj: Role | None) -> dict | None:
    if role_obj is None:
        return None
    return {
        'id': role_obj.id,
        'name': role_obj.name,
        'is_owner': bool(role_obj.is_owner),
        'is_default_staff': bool(role_obj.is_default_staff),
    }


def _get_visible_record_label(record, object_key: str, *, user=None, workspace=None) -> str:
    """Return display label or record_code fallback when the primary label field is hidden."""
    primary_field = PRIMARY_LABEL_FIELD_BY_OBJECT.get(object_key)
    if (
        primary_field
        and user is not None
        and workspace is not None
        and get_field_right(user, workspace, object_key, primary_field) == FIELD_RIGHT_HIDDEN
    ):
        return f'{RECORD_CODE_PREFIXES[object_key]}-{record.id}'
    return get_record_label(record, object_key)


def _strip_hidden_fields(
    data: dict,
    object_key: str,
    *,
    user=None,
    workspace=None,
) -> dict:
    """Remove any field keys marked hidden for the caller's role on object_key."""
    if user is None or workspace is None or is_workspace_owner(user, workspace):
        return data
    field_rights = get_user_field_rights(user, workspace, object_key)
    for schema in OBJECT_FIELD_SCHEMAS.get(object_key, ()):
        if field_rights.get(schema.key) == FIELD_RIGHT_HIDDEN:
            for key in schema.serialized_keys:
                data.pop(key, None)
    return data


def _serialize_account_ref(account: Account | None, *, user=None, workspace=None) -> dict | None:
    if account is None:
        return None
    if user is not None and workspace is not None:
        if not user_can_see_record(user, workspace, account):
            return None
        ref = {'id': account.id}
        if get_field_right(user, workspace, 'account', 'name') != FIELD_RIGHT_HIDDEN:
            ref['name'] = account.name
        else:
            ref['name'] = f'{RECORD_CODE_PREFIXES["account"]}-{account.id}'
        if get_field_right(user, workspace, 'account', 'city') != FIELD_RIGHT_HIDDEN:
            ref['city'] = account.city
        return ref
    return {'id': account.id, 'name': account.name, 'city': account.city}


def _serialize_contact_ref(contact: Contact | None, *, user=None, workspace=None) -> dict | None:
    if contact is None:
        return None
    if user is not None and workspace is not None:
        if not user_can_see_record(user, workspace, contact):
            return None
        ref = {'id': contact.id}
        if get_field_right(user, workspace, 'contact', 'name') != FIELD_RIGHT_HIDDEN:
            ref['name'] = contact.name
        else:
            ref['name'] = f'{RECORD_CODE_PREFIXES["contact"]}-{contact.id}'
        if get_field_right(user, workspace, 'contact', 'email') != FIELD_RIGHT_HIDDEN:
            ref['email'] = contact.email
        if get_field_right(user, workspace, 'contact', 'phone') != FIELD_RIGHT_HIDDEN:
            ref['phone'] = contact.phone
        if get_field_right(user, workspace, 'contact', 'account') != FIELD_RIGHT_HIDDEN:
            ref['account_id'] = contact.account_id
        return ref
    return {
        'id': contact.id,
        'name': contact.name,
        'email': contact.email,
        'phone': contact.phone,
        'account_id': contact.account_id,
    }


def _serialize_lead_ref(lead: Lead | None, *, user=None, workspace=None) -> dict | None:
    if lead is None:
        return None
    if user is not None and workspace is not None:
        if not user_can_see_record(user, workspace, lead):
            return None
        ref = {
            'id': lead.id,
            'record_code': f'{RECORD_CODE_PREFIXES["lead"]}-{lead.id}',
            'name': (
                lead.name
                if get_field_right(user, workspace, 'lead', 'name') != FIELD_RIGHT_HIDDEN
                else f'{RECORD_CODE_PREFIXES["lead"]}-{lead.id}'
            ),
        }
        if get_field_right(user, workspace, 'lead', 'company') != FIELD_RIGHT_HIDDEN:
            ref['company'] = lead.company
        if get_field_right(user, workspace, 'lead', 'email') != FIELD_RIGHT_HIDDEN:
            ref['email'] = lead.email
        if get_field_right(user, workspace, 'lead', 'phone') != FIELD_RIGHT_HIDDEN:
            ref['phone'] = lead.phone
        if get_field_right(user, workspace, 'lead', 'status') != FIELD_RIGHT_HIDDEN:
            ref['status'] = lead.status
        return ref
    return {
        'id': lead.id,
        'record_code': f'{RECORD_CODE_PREFIXES["lead"]}-{lead.id}',
        'name': lead.name,
        'company': lead.company,
        'email': lead.email,
        'phone': lead.phone,
        'status': lead.status,
    }


_STARTER_STAGE_TONES = {
    name.lower(): tone for name, tone in PipelineStage.STARTER_STAGE_SPECS
}

_STARTER_INVOICE_TONES = {
    name.lower(): tone for name, tone, _cat in InvoiceStatus.STARTER_STATUS_SPECS
}

_STARTER_TICKET_TONES = {
    name.lower(): tone for name, tone, _closed in TicketStatus.STARTER_STATUS_SPECS
}


def _resolve_invoice_status_tone(invoice: Invoice) -> str:
    if getattr(invoice, 'invoice_status_id', None) and getattr(invoice, 'invoice_status', None):
        return invoice.invoice_status.tone
    return _STARTER_INVOICE_TONES.get(
        (invoice.status or '').strip().lower(),
        PipelineStage.TONE_NEUTRAL,
    )


def _resolve_ticket_status_tone(ticket: Ticket) -> str:
    if getattr(ticket, 'ticket_status_id', None) and getattr(ticket, 'ticket_status', None):
        return ticket.ticket_status.tone
    return _STARTER_TICKET_TONES.get(
        (ticket.status or '').strip().lower(),
        PipelineStage.TONE_NEUTRAL,
    )


def _serialize_product_ref(product: Product | None, *, user=None, workspace=None) -> dict | None:
    if product is None:
        return None
    if user is not None and workspace is not None:
        if not user_can_see_record(user, workspace, product):
            return None
        ref = {
            'id': product.id,
            'record_code': f'{RECORD_CODE_PREFIXES["product"]}-{product.id}',
            'name': (
                product.name
                if get_field_right(user, workspace, 'product', 'name') != FIELD_RIGHT_HIDDEN
                else f'{RECORD_CODE_PREFIXES["product"]}-{product.id}'
            ),
        }
        if get_field_right(user, workspace, 'product', 'sku') != FIELD_RIGHT_HIDDEN:
            ref['sku'] = product.sku
        if get_field_right(user, workspace, 'product', 'unit_price') != FIELD_RIGHT_HIDDEN:
            ref['unit_price'] = f'{product.unit_price:.2f}'
        return ref
    return {
        'id': product.id,
        'record_code': f'{RECORD_CODE_PREFIXES["product"]}-{product.id}',
        'name': product.name,
        'sku': product.sku,
        'unit_price': f'{product.unit_price:.2f}',
    }


def _serialize_invoice_ref(invoice: Invoice | None, *, user=None, workspace=None) -> dict | None:
    if invoice is None:
        return None
    if user is not None and workspace is not None:
        if not user_can_see_record(user, workspace, invoice):
            return None
        ref = {
            'id': invoice.id,
            'record_code': f'{RECORD_CODE_PREFIXES["invoice"]}-{invoice.id}',
            'invoice_number': (
                invoice.invoice_number
                if get_field_right(user, workspace, 'invoice', 'invoice_number') != FIELD_RIGHT_HIDDEN
                else f'{RECORD_CODE_PREFIXES["invoice"]}-{invoice.id}'
            ),
        }
        if get_field_right(user, workspace, 'invoice', 'status') != FIELD_RIGHT_HIDDEN:
            ref['status'] = invoice.status
            ref['status_tone'] = _resolve_invoice_status_tone(invoice)
            ref['status_category'] = invoice.status_category
        if get_field_right(user, workspace, 'invoice', 'total_amount') != FIELD_RIGHT_HIDDEN:
            ref['total_amount'] = f'{invoice.total_amount:.2f}'
            ref['amount_paid'] = f'{invoice.amount_paid:.2f}'
            ref['balance_due'] = f'{invoice.balance_due:.2f}'
        if (
            get_field_right(user, workspace, 'invoice', 'account') != FIELD_RIGHT_HIDDEN
            and invoice.account_id
            and invoice.account
            and user_can_see_record(user, workspace, invoice.account)
        ):
            ref['account_name'] = _get_visible_record_label(
                invoice.account, 'account', user=user, workspace=workspace
            )
        return ref
    return {
        'id': invoice.id,
        'record_code': f'{RECORD_CODE_PREFIXES["invoice"]}-{invoice.id}',
        'invoice_number': invoice.invoice_number,
        'status': invoice.status,
        'status_tone': _resolve_invoice_status_tone(invoice),
        'status_category': invoice.status_category,
        'total_amount': f'{invoice.total_amount:.2f}',
        'amount_paid': f'{invoice.amount_paid:.2f}',
        'balance_due': f'{invoice.balance_due:.2f}',
        'account_name': invoice.account.name if invoice.account_id and invoice.account else '',
    }


def _resolve_deal_stage_tone(deal: Deal) -> str:
    if getattr(deal, 'pipeline_stage_id', None) and getattr(deal, 'pipeline_stage', None):
        return deal.pipeline_stage.tone
    return _STARTER_STAGE_TONES.get((deal.stage or '').strip().lower(), PipelineStage.TONE_NEUTRAL)


def _serialize_deal_ref(deal: Deal | None, *, user=None, workspace=None) -> dict | None:
    if deal is None:
        return None
    if user is not None and workspace is not None:
        if not user_can_see_record(user, workspace, deal):
            return None
        ref = {
            'id': deal.id,
            'record_code': f'{RECORD_CODE_PREFIXES["deal"]}-{deal.id}',
            'title': (
                deal.title
                if get_field_right(user, workspace, 'deal', 'title') != FIELD_RIGHT_HIDDEN
                else f'{RECORD_CODE_PREFIXES["deal"]}-{deal.id}'
            ),
        }
        if get_field_right(user, workspace, 'deal', 'stage') != FIELD_RIGHT_HIDDEN:
            ref['stage'] = deal.stage
            ref['stage_tone'] = _resolve_deal_stage_tone(deal)
        if get_field_right(user, workspace, 'deal', 'amount') != FIELD_RIGHT_HIDDEN:
            ref['amount'] = f'{deal.amount:.2f}'
        return ref
    return {
        'id': deal.id,
        'record_code': f'{RECORD_CODE_PREFIXES["deal"]}-{deal.id}',
        'title': deal.title,
        'stage': deal.stage,
        'stage_tone': _resolve_deal_stage_tone(deal),
        'amount': f'{deal.amount:.2f}',
    }


def is_lead_conversion_available(workspace) -> bool:
    """Return True when the workspace has Account, Contact, Lead, and Deal enabled."""
    if workspace is None:
        return False
    ensure_workspace_catalog(workspace)
    enabled = set(
        WorkspaceTable.objects.filter(
            workspace=workspace,
            object_key__in=('account', 'contact', 'lead', 'deal'),
            is_enabled=True,
        ).values_list('object_key', flat=True)
    )
    return enabled == {'account', 'contact', 'lead', 'deal'}


def get_lead_conversion_capability(user, workspace) -> dict:
    """Compute whether the workspace supports lead conversion and what the caller role can do."""
    available = is_lead_conversion_available(workspace)
    if not available:
        return {
            'conversion_available': False,
            'can_convert_lead': False,
            'can_update_lead': False,
            'can_create_account': False,
            'can_reuse_account': False,
            'can_create_contact': False,
            'can_reuse_contact': False,
            'can_update_contact': False,
            'can_create_deal': False,
        }

    can_update_lead = user_has_object_right(user, workspace, 'lead', 'update')
    can_create_account = user_has_object_right(user, workspace, 'account', 'create')
    can_reuse_account = user_has_object_right(user, workspace, 'account', 'read')
    can_create_contact = user_has_object_right(user, workspace, 'contact', 'create')
    can_reuse_contact = user_has_object_right(user, workspace, 'contact', 'read')
    can_update_contact = user_has_object_right(user, workspace, 'contact', 'update')
    can_create_deal = user_has_object_right(user, workspace, 'deal', 'create')
    can_convert = bool(
        can_update_lead
        and can_create_deal
        and (can_create_account or can_reuse_account)
        and (can_create_contact or can_reuse_contact)
    )
    return {
        'conversion_available': True,
        'can_convert_lead': can_convert,
        'can_update_lead': can_update_lead,
        'can_create_account': can_create_account,
        'can_reuse_account': can_reuse_account,
        'can_create_contact': can_create_contact,
        'can_reuse_contact': can_reuse_contact,
        'can_update_contact': can_update_contact,
        'can_create_deal': can_create_deal,
    }


def _resolve_target_record_label(workspace, target_type: str, target_id: int, *, user=None) -> str:
    model_cls = CRM_MODELS_BY_KEY.get(target_type)
    code = f'{RECORD_CODE_PREFIXES.get(target_type, target_type)}-{target_id}'
    if model_cls is None:
        return f'{target_type} #{target_id}'
    qs = model_cls.objects.filter(workspace=workspace, id=target_id)
    if user is not None:
        qs = qs.filter(build_record_visibility_q(user, workspace))
    row = qs.first()
    if row is None:
        return code
    label = _get_visible_record_label(row, target_type, user=user, workspace=workspace)
    if label and label != code:
        return f'{label} ({code})'
    return code


def _is_enabled_and_readable(user, workspace, object_key: str) -> bool:
    if not WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key=object_key,
        is_enabled=True,
    ).exists():
        return False
    return user_has_object_right(user, workspace, object_key, 'read')


def serialize_crm_record(
    record,
    object_key: str,
    *,
    include_detail: bool = False,
    user=None,
    workspace=None,
    preloaded_tags: list[dict] | None = None,
) -> dict:
    """Serialize any S2.1 CRM record for list or detail views, enforcing field rights and sharing."""
    ws = workspace or getattr(record, 'workspace', None)
    prefix = RECORD_CODE_PREFIXES[object_key]
    data = {
        'id': record.id,
        'object_key': object_key,
        'record_code': f'{prefix}-{record.id}',
        'display_label': _get_visible_record_label(record, object_key, user=user, workspace=ws),
        'visibility': record.visibility,
        'shared_role_id': record.shared_role_id,
        'shared_role': _serialize_role_ref(record.shared_role),
        'can_manage_sharing': (
            user_can_manage_record_sharing(user, ws, record)
            if user is not None and ws is not None
            else False
        ),
        'owner': _serialize_user_ref(record.owner, workspace=ws),
        'created_by': _serialize_user_ref(record.created_by, workspace=ws),
        'created_at': record.created_at.isoformat(),
        'updated_at': record.updated_at.isoformat(),
    }

    if object_key == 'account':
        source_lead_ref = _serialize_lead_ref(record.source_lead, user=user, workspace=ws)
        data.update(
            {
                'name': record.name,
                'city': record.city,
                'phone': record.phone,
                'email': record.email,
                'notes': record.notes,
                'contacts_count': getattr(record, 'contacts_count', record.contacts.count()),
                'source_lead_id': source_lead_ref['id'] if source_lead_ref else None,
                'lead_id': source_lead_ref['id'] if source_lead_ref else None,
                'source_lead': source_lead_ref,
                'lead': source_lead_ref,
            }
        )
    elif object_key == 'contact':
        source_lead_ref = _serialize_lead_ref(record.source_lead, user=user, workspace=ws)
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        data.update(
            {
                'name': record.name,
                'title': record.title,
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'email': record.email,
                'phone': record.phone,
                'sms_consent': bool(record.sms_consent),
                'notes': record.notes,
                'source_lead_id': source_lead_ref['id'] if source_lead_ref else None,
                'lead_id': source_lead_ref['id'] if source_lead_ref else None,
                'source_lead': source_lead_ref,
                'lead': source_lead_ref,
            }
        )
    elif object_key == 'lead':
        converted_account_ref = _serialize_account_ref(record.converted_account, user=user, workspace=ws)
        converted_contact_ref = _serialize_contact_ref(record.converted_contact, user=user, workspace=ws)
        converted_deal_ref = _serialize_deal_ref(record.converted_deal, user=user, workspace=ws)
        data.update(
            {
                'name': record.name,
                'company': record.company,
                'email': record.email,
                'phone': record.phone,
                'sms_consent': bool(record.sms_consent),
                'status': record.status,
                'lead_score': record.lead_score,
                'converted': record.status == Lead.STATUS_CONVERTED,
                'converted_at': record.converted_at.isoformat() if record.converted_at else None,
                'converted_by': _serialize_user_ref(record.converted_by),
                'converted_account_id': converted_account_ref['id'] if converted_account_ref else None,
                'converted_contact_id': converted_contact_ref['id'] if converted_contact_ref else None,
                'converted_deal_id': converted_deal_ref['id'] if converted_deal_ref else None,
                'converted_account': converted_account_ref,
                'converted_contact': converted_contact_ref,
                'converted_deal': converted_deal_ref,
                'notes': record.notes,
            }
        )
    elif object_key == 'deal':
        source_lead_ref = _serialize_lead_ref(record.source_lead, user=user, workspace=ws)
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        stage_outcome = (
            record.pipeline_stage.outcome
            if getattr(record, 'pipeline_stage_id', None) and getattr(record, 'pipeline_stage', None)
            else PipelineStage.STARTER_STAGE_OUTCOMES.get(
                (record.stage or '').strip().lower(),
                PipelineStage.OUTCOME_OPEN,
            )
        )
        data.update(
            {
                'title': record.title,
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'amount': f'{record.amount:.2f}',
                'stage': record.stage,
                'stage_tone': _resolve_deal_stage_tone(record),
                'stage_outcome': stage_outcome,
                'pipeline_id': record.pipeline_id,
                'pipeline_name': (
                    record.pipeline.name
                    if getattr(record, 'pipeline_id', None) and getattr(record, 'pipeline', None)
                    else None
                ),
                'pipeline_stage_id': record.pipeline_stage_id,
                'target_close_date': (
                    record.target_close_date.isoformat() if record.target_close_date else None
                ),
                'closed_at': record.closed_at.isoformat() if record.closed_at else None,
                'close_reason': record.close_reason or '',
                'win_probability': record.win_probability,
                'estimated_margin': (
                    f'{record.estimated_margin:.2f}'
                    if record.estimated_margin is not None
                    else None
                ),
                'notes': record.notes,
                'source_lead_id': source_lead_ref['id'] if source_lead_ref else None,
                'lead_id': source_lead_ref['id'] if source_lead_ref else None,
                'source_lead': source_lead_ref,
                'lead': source_lead_ref,
            }
        )
    elif object_key == 'job':
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        data.update(
            {
                'title': record.title,
                'status': record.status,
                'assignee_id': record.assignee_id,
                'assignee': _serialize_user_ref(record.assignee, workspace=ws),
                'due_date': record.due_date.isoformat() if record.due_date else None,
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'notes': record.notes,
            }
        )
    elif object_key == 'appointment':
        iso_time = record.scheduled_at.isoformat()
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        data.update(
            {
                'title': record.title,
                'scheduled_at': iso_time,
                'time': iso_time,
                'status': record.status,
                'assignee_id': record.assignee_id,
                'assignee': _serialize_user_ref(record.assignee, workspace=ws),
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'notes': record.notes,
            }
        )
    elif object_key == 'visit':
        iso_date = record.date.isoformat()
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        data.update(
            {
                'date': iso_date,
                'visited_at': iso_date,
                'reason': record.reason,
                'notes': record.notes,
                'follow_up': record.follow_up,
                'assignee_id': record.assignee_id,
                'assignee': _serialize_user_ref(record.assignee, workspace=ws),
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
            }
        )
    elif object_key == 'ticket':
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        data.update(
            {
                'title': record.title,
                'status': record.status,
                'ticket_status_id': record.ticket_status_id,
                'status_tone': _resolve_ticket_status_tone(record),
                'status_is_closed': record.status_is_closed,
                'priority': record.priority,
                'sentiment': record.sentiment or '',
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'assignee_id': record.assignee_id,
                'assignee': _serialize_user_ref(record.assignee, workspace=ws),
                'description': record.description,
            }
        )
    elif object_key == 'campaign':
        members_snapshot = get_campaign_members_snapshot(record, user=user, workspace=ws)
        data.update(
            {
                'name': record.name,
                'channel': record.channel,
                'channel_label': CAMPAIGN_CHANNEL_LABELS.get(record.channel, record.channel),
                'status': record.status,
                'start_date': record.start_date.isoformat() if record.start_date else None,
                'end_date': record.end_date.isoformat() if record.end_date else None,
                'subject': record.subject,
                'message_body': record.message_body,
                'notes': record.notes,
                'owner_id': record.owner_id,
                'sent_at': record.sent_at.isoformat() if record.sent_at else None,
                'sent_by': _serialize_user_ref(record.sent_by),
                'is_sending': bool(record.sending_started_at),
                'send_summary': record.send_summary if isinstance(record.send_summary, dict) else {},
                'member_count': members_snapshot['member_count'],
                'visible_member_count': members_snapshot['visible_member_count'],
                'hidden_member_count': members_snapshot['hidden_member_count'],
                'total_member_count': members_snapshot['total_member_count'],
            }
        )
        if include_detail:
            data['members'] = members_snapshot['members']
    elif object_key == 'product':
        data.update(
            {
                'name': record.name,
                'sku': record.sku,
                'unit_price': f'{record.unit_price:.2f}',
                'description': record.description,
                'is_active': bool(record.is_active),
            }
        )
    elif object_key == 'line_item':
        product_ref = _serialize_product_ref(record.product, user=user, workspace=ws)
        wh_ref = serialize_warehouse_ref(record.warehouse) if record.warehouse_id else None
        wh_name = wh_ref['name'] if wh_ref else record.warehouse_name
        data.update(
            {
                'product_id': product_ref['id'] if product_ref else None,
                'product': product_ref,
                'product_name': record.product_name,
                'product_sku': record.product_sku,
                'warehouse_id': wh_ref['id'] if wh_ref else record.warehouse_id,
                'warehouse': wh_ref,
                'warehouse_name': wh_name,
                'description': record.description,
                'deal_id': record.deal_id,
                'invoice_id': record.invoice_id,
                'contract_id': record.contract_id,
                'quantity': f'{record.quantity:.2f}',
                'unit_price': f'{record.unit_price:.2f}',
                'line_total': f'{record.line_total:.2f}',
                'position': record.position,
            }
        )
    elif object_key == 'invoice':
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        deal_ref = _serialize_deal_ref(record.source_deal, user=user, workspace=ws)
        today = timezone.localdate()
        is_overdue = bool(
            record.due_date
            and record.due_date < today
            and record.status_category in (
                InvoiceStatus.CATEGORY_ISSUED,
                InvoiceStatus.CATEGORY_PARTIALLY_PAID,
            )
            and record.balance_due > Decimal('0.00')
        )
        warehouse_summary = ''
        if _is_field_visible(user, ws, 'line_item', 'warehouse'):
            wh_names: list[str] = []
            seen_wh: set[str] = set()
            for li in record.line_items.all():
                wh_label = (
                    li.warehouse.name
                    if (li.warehouse_id and li.warehouse)
                    else (li.warehouse_name or '')
                )
                if wh_label and wh_label not in seen_wh:
                    seen_wh.add(wh_label)
                    wh_names.append(wh_label)
            if len(wh_names) == 1:
                warehouse_summary = wh_names[0]
            elif len(wh_names) > 1:
                warehouse_summary = 'Multiple warehouses'
        data.update(
            {
                'invoice_number': record.invoice_number,
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'source_deal_id': deal_ref['id'] if deal_ref else None,
                'source_deal': deal_ref,
                'issue_date': record.issue_date.isoformat() if record.issue_date else None,
                'due_date': record.due_date.isoformat() if record.due_date else None,
                'is_overdue': is_overdue,
                'status': record.status,
                'status_tone': _resolve_invoice_status_tone(record),
                'status_category': record.status_category,
                'invoice_status_id': record.invoice_status_id,
                'subtotal': f'{record.subtotal:.2f}',
                'total_amount': f'{record.total_amount:.2f}',
                'amount_paid': f'{record.amount_paid:.2f}',
                'balance_due': f'{record.balance_due:.2f}',
                'notes': record.notes,
                'stock_deducted': bool(record.stock_deducted),
                'source_subscription_id': record.source_subscription_id,
                'source_subscription': (
                    {'id': record.source_subscription_id, 'code': f'SUB-{record.source_subscription_id}'}
                    if record.source_subscription_id and _is_field_visible(user, ws, 'invoice', 'status')
                    else None
                ),
                'subscription_period_date': (
                    record.subscription_period_date.isoformat()
                    if record.subscription_period_date
                    else None
                ),
                'warehouse_summary': warehouse_summary,
                'issued_at': record.issued_at.isoformat() if record.issued_at else None,
                'voided_at': record.voided_at.isoformat() if record.voided_at else None,
                'line_items_count': getattr(
                    record,
                    'line_items_count',
                    record.line_items.count(),
                ),
            }
        )
    elif object_key == 'payment':
        inv_ref = _serialize_invoice_ref(record.invoice, user=user, workspace=ws)
        data.update(
            {
                'invoice_id': inv_ref['id'] if inv_ref else record.invoice_id,
                'invoice': inv_ref,
                'amount': f'{record.amount:.2f}',
                'payment_date': record.payment_date.isoformat() if record.payment_date else None,
                'method': record.method,
                'status': record.status,
                'reference': record.reference,
                'notes': record.notes,
            }
        )
    elif object_key == 'contract':
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        deal_ref = _serialize_deal_ref(record.source_deal, user=user, workspace=ws)
        data.update(
            {
                'title': record.title,
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'source_deal_id': deal_ref['id'] if deal_ref else None,
                'source_deal': deal_ref,
                'status': record.status,
                'start_date': record.start_date.isoformat() if record.start_date else None,
                'end_date': record.end_date.isoformat() if record.end_date else None,
                'renewal_date': record.renewal_date.isoformat() if record.renewal_date else None,
                'value': f'{record.value:.2f}',
                'notes': record.notes,
                'line_items_count': getattr(
                    record,
                    'line_items_count',
                    record.line_items.count(),
                ),
            }
        )
    elif object_key == 'policy':
        account_ref = _serialize_account_ref(record.account, user=user, workspace=ws)
        contact_ref = _serialize_contact_ref(record.contact, user=user, workspace=ws)
        product_ref = _serialize_product_ref(record.product, user=user, workspace=ws)
        data.update(
            {
                'policy_number': record.policy_number,
                'title': record.title,
                'product_id': product_ref['id'] if product_ref else None,
                'product': product_ref,
                'product_name': record.product_name,
                'product_sku': record.product_sku,
                'carrier': record.carrier,
                'account_id': account_ref['id'] if account_ref else None,
                'account': account_ref,
                'contact_id': contact_ref['id'] if contact_ref else None,
                'contact': contact_ref,
                'premium': f'{record.premium:.2f}',
                'billing_frequency': record.billing_frequency,
                'coverage_amount': f'{record.coverage_amount:.2f}' if record.coverage_amount is not None else None,
                'effective_date': record.effective_date.isoformat() if record.effective_date else None,
                'expiry_date': record.expiry_date.isoformat() if record.expiry_date else None,
                'status': record.status,
                'renewal_date': record.renewal_date.isoformat() if record.renewal_date else None,
                'beneficiary_summary': record.beneficiary_summary,
                'claims_notes': record.claims_notes,
                'notes': record.notes,
            }
        )
    elif object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
        from .pack_object_service import serialize_pack_record

        data.update(
            serialize_pack_record(
                object_key,
                record,
                user=user,
                workspace=ws,
                include_lines=bool(include_detail and object_key == 'purchase'),
            )
        )
    elif object_key == 'activity':
        summary_visible = _is_field_visible(user, ws, 'activity', 'summary')
        email_payload = {}
        sms_payload = {}
        if record.activity_type == Activity.TYPE_EMAIL and summary_visible:
            email_payload = {
                'email_subject': record.email_subject,
                'email_from': record.email_from,
                'email_to': list(record.email_to or []),
                'email_cc': list(record.email_cc or []),
                'email_bcc': list(record.email_bcc or []),
                'email_body': record.email_body,
                'email_provider': record.email_provider,
                'email_direction': record.email_direction,
                'email_attachment_count': int(record.email_attachment_count or 0),
                'sent_at': record.sent_at.isoformat() if record.sent_at else None,
            }
        elif record.activity_type == Activity.TYPE_SMS and summary_visible:
            sms_payload = {
                'sms_sender_id': record.sms_sender_id,
                'sms_direction': record.sms_direction or 'outbound',
                'sms_from_phone': record.sms_from_phone,
                'sms_to_phone': record.sms_to_phone,
                'sms_body': record.sms_body,
                'sms_segments': int(record.sms_segments or 0),
                'sms_cost_ghs': (
                    f'{record.sms_cost_ghs:.2f}'
                    if record.sms_cost_ghs is not None
                    else None
                ),
                'sms_provider': record.sms_provider,
                'sms_status': record.sms_status,
                'sms_message_id': record.sms_message_id,
                'sent_at': record.sent_at.isoformat() if record.sent_at else None,
            }
        whatsapp_payload = {}
        if record.activity_type == Activity.TYPE_WHATSAPP and summary_visible:
            whatsapp_payload = {
                'whatsapp_direction': record.whatsapp_direction,
                'whatsapp_from_phone': record.whatsapp_from_phone,
                'whatsapp_to_phone': record.whatsapp_to_phone,
                'whatsapp_body': record.whatsapp_body,
                'whatsapp_media_type': record.whatsapp_media_type,
                'whatsapp_status': record.whatsapp_status,
                'whatsapp_template_name': record.whatsapp_template_name,
                'whatsapp_is_synced': bool(record.whatsapp_is_synced),
                'sent_at': record.sent_at.isoformat() if record.sent_at else None,
            }
        call_payload = {}
        if record.activity_type == Activity.TYPE_CALL and summary_visible:
            call_payload = {
                'call_channel': record.call_channel or 'phone',
                'call_direction': record.call_direction,
                'call_status': record.call_status,
                'call_duration_seconds': record.call_duration_seconds,
                'whatsapp_is_synced': bool(record.whatsapp_is_synced),
                'sent_at': record.sent_at.isoformat() if record.sent_at else None,
            }
        audio_payload = {}
        if record.audio_file_id and summary_visible:
            can_read_audio = _is_enabled_and_readable(user, ws, 'file')
            if can_read_audio and record.audio_file is not None:
                af = record.audio_file
                audio_payload = {
                    'audio_readable': True,
                    'audio_file': {
                        'id': af.id,
                        'name': af.name,
                        'mime_type': af.mime_type or 'audio/ogg',
                        'file_size': af.file_size,
                        'stream_url': (
                            f'/api/v1/workspaces/{ws.slug}/records/'
                            f'{record.target_object_type}/{record.target_object_id}/'
                            f'files/{af.id}/download/?disposition=inline'
                        ),
                    },
                }
            else:
                audio_payload = {
                    'audio_readable': False,
                    'audio_file': None,
                }
        data.update(
            {
                'activity_type': record.activity_type,
                'type': record.activity_type,
                'target_object_type': record.target_object_type,
                'target_object_id': record.target_object_id,
                'target_pane_id': _DASHBOARD_PANE_MAP.get(record.target_object_type),
                'target_record_label': _resolve_target_record_label(
                    ws,
                    record.target_object_type,
                    record.target_object_id,
                    user=user,
                ),
                'summary': record.summary,
                'text': record.summary,
                'due_at': record.due_at.isoformat() if record.due_at else None,
                'is_completed': bool(record.is_completed),
                'assignee_id': record.assignee_id,
                'assignee': _serialize_user_ref(record.assignee, workspace=ws),
                **email_payload,
                **sms_payload,
                **whatsapp_payload,
                **call_payload,
                **audio_payload,
            }
        )

    _strip_hidden_fields(data, object_key, user=user, workspace=ws)

    if object_key != 'activity':
        can_read_tags = (
            _is_enabled_and_readable(user, ws, 'tag')
            if user is not None and ws is not None
            else True
        )
        if can_read_tags and ws is not None:
            data['tags'] = (
                preloaded_tags
                if preloaded_tags is not None
                else get_record_tags_map(ws, object_key, [record.id]).get(record.id, [])
            )
        else:
            data['tags'] = []

    if include_detail and ws is not None and user is not None:
        if object_key != 'activity':
            can_read_files = _is_enabled_and_readable(user, ws, 'file')
            data['files_readable'] = can_read_files
            data['files'] = (
                get_record_files_list(ws, object_key, record.id)
                if can_read_files
                else []
            )
        if object_key != 'activity':
            can_read_activities = _is_enabled_and_readable(user, ws, 'activity')
            data['activities_readable'] = can_read_activities
            if can_read_activities:
                activities_qs = (
                    Activity.objects.filter(
                        workspace=ws,
                        target_object_type=object_key,
                        target_object_id=record.id,
                    )
                    .filter(build_record_visibility_q(user, ws))
                    .select_related('owner', 'created_by', 'assignee', 'shared_role', 'audio_file')
                    .annotate(timeline_at=Coalesce('sent_at', 'created_at'))
                    .order_by('-timeline_at', '-id')
                )
                activities_total_count = activities_qs.count()
                activities = list(activities_qs[:100])
                data['activities'] = [
                    serialize_crm_record(act, 'activity', user=user, workspace=ws)
                    for act in activities
                ]
                data['activities_total_count'] = activities_total_count
                data['has_more_activities'] = activities_total_count > len(activities)
            else:
                data['activities'] = []
                data['activities_total_count'] = 0
                data['has_more_activities'] = False

        data['linked_records'] = _serialize_linked_records(record, object_key, user=user, workspace=ws)

        if object_key in ('deal', 'invoice', 'contract'):
            can_read_lines = _is_enabled_and_readable(user, ws, 'line_item')
            data['line_items_readable'] = can_read_lines
            if can_read_lines:
                parent_filter = (
                    {'deal': record}
                    if object_key == 'deal'
                    else {'invoice': record}
                    if object_key == 'invoice'
                    else {'contract': record}
                )
                lines_qs = (
                    LineItem.objects.filter(workspace=ws, **parent_filter)
                    .filter(build_record_visibility_q(user, ws))
                    .select_related('product', 'warehouse', 'owner', 'created_by', 'shared_role')
                    .order_by('position', 'id')
                )
                serialized_lines = [
                    serialize_crm_record(li, 'line_item', user=user, workspace=ws)
                    for li in lines_qs[:200]
                ]
                data['line_items'] = serialized_lines
                if object_key == 'contract':
                    lines_sum = sum(
                        (Decimal(str(item.get('line_total') or '0.00')) for item in serialized_lines),
                        Decimal('0.00'),
                    )
                    data['line_items_total'] = f'{lines_sum:.2f}'
            else:
                data['line_items'] = []
                if object_key == 'contract':
                    data['line_items_total'] = '0.00'

        if object_key == 'product':
            can_read_inv = _is_enabled_and_readable(user, ws, 'inventory')
            data['inventory_readable'] = can_read_inv
            data['warehouse_stocks'] = (
                get_product_warehouse_stocks(ws, record) if can_read_inv else []
            )

        if object_key == 'invoice':
            can_read_payments = _is_enabled_and_readable(user, ws, 'payment')
            data['payments_readable'] = can_read_payments
            if can_read_payments:
                pay_qs = (
                    Payment.objects.filter(workspace=ws, invoice=record)
                    .filter(build_record_visibility_q(user, ws))
                    .select_related('invoice', 'invoice__account', 'invoice__invoice_status', 'owner', 'created_by', 'shared_role')
                    .order_by('-payment_date', '-id')
                )
                data['payments'] = [
                    serialize_crm_record(pay, 'payment', user=user, workspace=ws)
                    for pay in pay_qs[:200]
                ]
            else:
                data['payments'] = []
            has_recorded_payment = Payment.objects.filter(
                workspace=ws,
                invoice=record,
                status=Payment.STATUS_RECORDED,
            ).exists()
            data['can_edit_lines'] = record.status_category == InvoiceStatus.CATEGORY_DRAFT
            if record.source_subscription_id:
                data['subscription_lines'] = [
                    {
                        'id': li.id,
                        'product_id': li.product_id,
                        'product_name': li.product_name,
                        'quantity': f'{li.quantity:.2f}',
                        'line_total': f'{li.line_total:.2f}',
                        'warehouse_id': li.warehouse_id,
                        'warehouse_name': (
                            li.warehouse.name if li.warehouse_id and li.warehouse else li.warehouse_name
                        ),
                    }
                    for li in LineItem.objects.filter(workspace=ws, invoice=record)
                    .select_related('warehouse')
                    .order_by('position', 'id')[:50]
                ]
            data['can_issue'] = record.status_category == InvoiceStatus.CATEGORY_DRAFT
            data['can_record_payment'] = (
                record.status_category in (
                    InvoiceStatus.CATEGORY_ISSUED,
                    InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                )
                and record.balance_due > Decimal('0.00')
            )
            data['can_void'] = (
                record.status_category in (
                    InvoiceStatus.CATEGORY_DRAFT,
                    InvoiceStatus.CATEGORY_ISSUED,
                )
                and not has_recorded_payment
                and (record.amount_paid or Decimal('0.00')) == Decimal('0.00')
            )

    return data


def _attach_source_leads(linked: dict, record, *, user, workspace) -> None:
    if not _is_enabled_and_readable(user, workspace, 'lead'):
        return
    leads_by_id: dict[int, Lead] = {}
    if getattr(record, 'source_lead_id', None) and getattr(record, 'source_lead', None):
        if user_can_see_record(user, workspace, record.source_lead):
            leads_by_id[record.source_lead_id] = record.source_lead
    if hasattr(record, 'source_leads'):
        for row in (
            record.source_leads.filter(workspace=workspace)
            .filter(build_record_visibility_q(user, workspace))
            .order_by('-converted_at', '-id')[:25]
        ):
            leads_by_id.setdefault(row.id, row)
    if leads_by_id:
        serialized = [
            ref
            for row in leads_by_id.values()
            if (ref := _serialize_lead_ref(row, user=user, workspace=workspace)) is not None
        ]
        if serialized:
            linked['lead'] = serialized[0]
            linked['source_leads'] = serialized


def _serialize_linked_records(record, object_key: str, *, user, workspace) -> dict:
    linked: dict = {}
    vis_q = build_record_visibility_q(user, workspace)

    def _linked_contact_item(c: Contact) -> dict:
        item = {'id': c.id, 'name': _get_visible_record_label(c, 'contact', user=user, workspace=workspace)}
        if get_field_right(user, workspace, 'contact', 'title') != FIELD_RIGHT_HIDDEN:
            item['title'] = c.title
        if get_field_right(user, workspace, 'contact', 'email') != FIELD_RIGHT_HIDDEN:
            item['email'] = c.email
        return item

    def _linked_deal_item(d: Deal) -> dict:
        item = {'id': d.id, 'title': _get_visible_record_label(d, 'deal', user=user, workspace=workspace)}
        if get_field_right(user, workspace, 'deal', 'stage') != FIELD_RIGHT_HIDDEN:
            item['stage'] = d.stage
        if get_field_right(user, workspace, 'deal', 'amount') != FIELD_RIGHT_HIDDEN:
            item['amount'] = f'{d.amount:.2f}'
        return item

    def _linked_job_item(j: Job) -> dict:
        item = {'id': j.id, 'title': _get_visible_record_label(j, 'job', user=user, workspace=workspace)}
        if get_field_right(user, workspace, 'job', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = j.status
        if get_field_right(user, workspace, 'job', 'due_date') != FIELD_RIGHT_HIDDEN:
            item['due_date'] = j.due_date.isoformat() if j.due_date else None
        return item

    def _linked_ticket_item(t: Ticket) -> dict:
        item = {'id': t.id, 'title': _get_visible_record_label(t, 'ticket', user=user, workspace=workspace)}
        if get_field_right(user, workspace, 'ticket', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = t.status
            item['status_tone'] = _resolve_ticket_status_tone(t)
            item['status_is_closed'] = t.status_is_closed
        if get_field_right(user, workspace, 'ticket', 'priority') != FIELD_RIGHT_HIDDEN:
            item['priority'] = t.priority
        return item

    def _linked_appointment_item(a: Appointment) -> dict:
        item = {'id': a.id, 'title': _get_visible_record_label(a, 'appointment', user=user, workspace=workspace)}
        if get_field_right(user, workspace, 'appointment', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = a.status
        if get_field_right(user, workspace, 'appointment', 'scheduled_at') != FIELD_RIGHT_HIDDEN:
            item['scheduled_at'] = a.scheduled_at.isoformat()
        return item

    def _linked_visit_item(v: Visit) -> dict:
        item = {'id': v.id, 'reason': _get_visible_record_label(v, 'visit', user=user, workspace=workspace)}
        if get_field_right(user, workspace, 'visit', 'date') != FIELD_RIGHT_HIDDEN:
            item['date'] = v.date.isoformat()
        if get_field_right(user, workspace, 'visit', 'follow_up') != FIELD_RIGHT_HIDDEN:
            item['follow_up'] = v.follow_up
        return item

    def _linked_invoice_item(inv: Invoice) -> dict:
        item = {
            'id': inv.id,
            'invoice_number': _get_visible_record_label(inv, 'invoice', user=user, workspace=workspace),
        }
        if get_field_right(user, workspace, 'invoice', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = inv.status
            item['status_tone'] = _resolve_invoice_status_tone(inv)
        if get_field_right(user, workspace, 'invoice', 'total_amount') != FIELD_RIGHT_HIDDEN:
            item['total_amount'] = f'{inv.total_amount:.2f}'
            item['balance_due'] = f'{inv.balance_due:.2f}'
        return item

    def _linked_contract_item(ctr: Contract) -> dict:
        item = {
            'id': ctr.id,
            'title': _get_visible_record_label(ctr, 'contract', user=user, workspace=workspace),
        }
        if get_field_right(user, workspace, 'contract', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = ctr.status
        if get_field_right(user, workspace, 'contract', 'value') != FIELD_RIGHT_HIDDEN:
            item['value'] = f'{ctr.value:.2f}'
        if get_field_right(user, workspace, 'contract', 'renewal_date') != FIELD_RIGHT_HIDDEN:
            item['renewal_date'] = ctr.renewal_date.isoformat() if ctr.renewal_date else None
        return item

    def _linked_subscription_item(sub: CustomerSubscription) -> dict:
        item = {
            'id': sub.id,
            'code': f'SUB-{sub.id}',
            'label': _get_visible_record_label(sub, 'customer_subscription', user=user, workspace=workspace),
        }
        if get_field_right(user, workspace, 'customer_subscription', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = sub.status
        if get_field_right(user, workspace, 'customer_subscription', 'interval') != FIELD_RIGHT_HIDDEN:
            item['interval'] = sub.interval
        if get_field_right(user, workspace, 'customer_subscription', 'amount') != FIELD_RIGHT_HIDDEN:
            item['amount'] = f'{sub.amount:.2f}'
        return item

    def _linked_policy_item(pol: Policy) -> dict:
        item = {
            'id': pol.id,
            'code': f'POL-{pol.id}',
            'product_name': _get_visible_record_label(pol, 'policy', user=user, workspace=workspace),
        }
        if get_field_right(user, workspace, 'policy', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = pol.status
        if get_field_right(user, workspace, 'policy', 'premium') != FIELD_RIGHT_HIDDEN:
            item['premium'] = f'{pol.premium:.2f}'
        if get_field_right(user, workspace, 'policy', 'renewal_date') != FIELD_RIGHT_HIDDEN:
            item['renewal_date'] = pol.renewal_date.isoformat() if pol.renewal_date else None
        return item

    def _linked_campaign_item(cmp: Campaign) -> dict:
        item = {
            'id': cmp.id,
            'code': f'CMP-{cmp.id}',
            'name': _get_visible_record_label(cmp, 'campaign', user=user, workspace=workspace),
        }
        if get_field_right(user, workspace, 'campaign', 'channel') != FIELD_RIGHT_HIDDEN:
            item['channel'] = cmp.channel
            item['channel_label'] = CAMPAIGN_CHANNEL_LABELS.get(cmp.channel, cmp.channel)
        if get_field_right(user, workspace, 'campaign', 'status') != FIELD_RIGHT_HIDDEN:
            item['status'] = cmp.status
        if get_field_right(user, workspace, 'campaign', 'start_date') != FIELD_RIGHT_HIDDEN:
            item['start_date'] = cmp.start_date.isoformat() if cmp.start_date else None
        if get_field_right(user, workspace, 'campaign', 'end_date') != FIELD_RIGHT_HIDDEN:
            item['end_date'] = cmp.end_date.isoformat() if cmp.end_date else None
        return item

    if object_key == 'account':
        _attach_source_leads(linked, record, user=user, workspace=workspace)
        if _is_enabled_and_readable(user, workspace, 'contact'):
            linked['contacts'] = [
                _linked_contact_item(c)
                for c in record.contacts.filter(workspace=workspace).filter(vis_q).order_by('name', 'id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'deal'):
            linked['deals'] = [
                _linked_deal_item(d)
                for d in record.deals.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'invoice'):
            linked['invoices'] = [
                _linked_invoice_item(inv)
                for inv in record.invoices.select_related('invoice_status').filter(workspace=workspace).filter(vis_q).order_by('-issue_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'contract'):
            linked['contracts'] = [
                _linked_contract_item(ctr)
                for ctr in record.contracts.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'policy'):
            linked['policies'] = [
                _linked_policy_item(pol)
                for pol in record.policies.filter(workspace=workspace).filter(vis_q).order_by('renewal_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'customer_subscription'):
            linked['customer_subscriptions'] = [
                _linked_subscription_item(sub)
                for sub in record.customer_subscriptions.select_related('account', 'product').filter(workspace=workspace).filter(vis_q).order_by('next_billing_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'policy'):
            linked['policies'] = [
                _linked_policy_item(pol)
                for pol in record.policies.filter(workspace=workspace).filter(vis_q).order_by('renewal_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'job'):
            linked['jobs'] = [
                _linked_job_item(j)
                for j in record.jobs.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'ticket'):
            linked['tickets'] = [
                _linked_ticket_item(t)
                for t in record.tickets.select_related('ticket_status').filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'shipment'):
            shps = record.shipments.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:25]
            if shps:
                linked['shipments'] = [
                    {'id': s.id, 'reference': s.reference, 'status': s.status, 'destination': s.destination}
                    for s in shps
                ]
        if _is_enabled_and_readable(user, workspace, 'booking'):
            bkgs = record.bookings.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:25]
            if bkgs:
                linked['bookings'] = [
                    {'id': b.id, 'title': b.title, 'status': b.status, 'start_date': b.start_date.isoformat() if b.start_date else None}
                    for b in bkgs
                ]
        if _is_enabled_and_readable(user, workspace, 'membership'):
            mems = record.memberships.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:25]
            if mems:
                linked['memberships'] = [
                    {'id': m.id, 'plan_name': m.plan_name, 'status': m.status, 'end_date': m.end_date.isoformat() if m.end_date else None}
                    for m in mems
                ]
        if _is_enabled_and_readable(user, workspace, 'vehicle'):
            vehs = record.vehicles.filter(workspace=workspace).filter(vis_q).order_by('name', '-id')[:25]
            if vehs:
                linked['vehicles'] = [
                    {'id': v.id, 'name': v.name, 'status': v.status, 'registration_number': v.registration_number}
                    for v in vehs
                ]
        if _is_enabled_and_readable(user, workspace, 'property'):
            prps = record.properties.filter(workspace=workspace).filter(vis_q).order_by('name', '-id')[:25]
            if prps:
                linked['properties'] = [
                    {'id': p.id, 'name': p.name, 'status': p.status, 'city': p.city}
                    for p in prps
                ]
        if _is_enabled_and_readable(user, workspace, 'asset'):
            asts = record.assets.filter(workspace=workspace).filter(vis_q).order_by('name', '-id')[:25]
            if asts:
                linked['assets'] = [
                    {'id': a.id, 'name': a.name, 'status': a.status, 'serial_number': a.serial_number}
                    for a in asts
                ]

    elif object_key == 'contact':
        _attach_source_leads(linked, record, user=user, workspace=workspace)
        if record.account_id and _is_enabled_and_readable(user, workspace, 'account'):
            acc_ref = _serialize_account_ref(record.account, user=user, workspace=workspace)
            if acc_ref is not None:
                linked['account'] = acc_ref
        if _is_enabled_and_readable(user, workspace, 'deal'):
            linked['deals'] = [
                _linked_deal_item(d)
                for d in record.deals.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'invoice'):
            linked['invoices'] = [
                _linked_invoice_item(inv)
                for inv in record.invoices.select_related('invoice_status').filter(workspace=workspace).filter(vis_q).order_by('-issue_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'contract'):
            linked['contracts'] = [
                _linked_contract_item(ctr)
                for ctr in record.contracts.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'policy'):
            linked['policies'] = [
                _linked_policy_item(pol)
                for pol in record.policies.filter(workspace=workspace).filter(vis_q).order_by('renewal_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'job'):
            linked['jobs'] = [
                _linked_job_item(j)
                for j in record.jobs.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'appointment'):
            linked['appointments'] = [
                _linked_appointment_item(a)
                for a in record.appointments.filter(workspace=workspace).filter(vis_q).order_by('scheduled_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'visit'):
            linked['visits'] = [
                _linked_visit_item(v)
                for v in record.visits.filter(workspace=workspace).filter(vis_q).order_by('-date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'ticket'):
            linked['tickets'] = [
                _linked_ticket_item(t)
                for t in record.tickets.select_related('ticket_status').filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'campaign'):
            linked['campaigns'] = [
                _linked_campaign_item(cmp)
                for cmp in Campaign.objects.filter(workspace=workspace, members__contact=record)
                .filter(vis_q)
                .distinct()
                .order_by('-updated_at', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'enrollment'):
            enrs = record.enrollments.select_related('program').filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:25]
            if enrs:
                linked['enrollments'] = [
                    {
                        'id': e.id,
                        'label': e.program.name if e.program_id and e.program else f'ENR-{e.id}',
                        'status': e.status,
                        'start_date': e.start_date.isoformat() if e.start_date else None,
                    }
                    for e in enrs
                ]
        if _is_enabled_and_readable(user, workspace, 'membership'):
            mems = record.memberships.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:25]
            if mems:
                linked['memberships'] = [
                    {'id': m.id, 'plan_name': m.plan_name, 'status': m.status, 'end_date': m.end_date.isoformat() if m.end_date else None}
                    for m in mems
                ]
        if _is_enabled_and_readable(user, workspace, 'booking'):
            bkgs = record.bookings.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:25]
            if bkgs:
                linked['bookings'] = [
                    {'id': b.id, 'title': b.title, 'status': b.status, 'start_date': b.start_date.isoformat() if b.start_date else None}
                    for b in bkgs
                ]
        if _is_enabled_and_readable(user, workspace, 'vehicle'):
            vehs = record.vehicles.filter(workspace=workspace).filter(vis_q).order_by('name', '-id')[:25]
            if vehs:
                linked['vehicles'] = [
                    {'id': v.id, 'name': v.name, 'status': v.status, 'registration_number': v.registration_number}
                    for v in vehs
                ]
        if _is_enabled_and_readable(user, workspace, 'property'):
            prps = record.properties.filter(workspace=workspace).filter(vis_q).order_by('name', '-id')[:25]
            if prps:
                linked['properties'] = [
                    {'id': p.id, 'name': p.name, 'status': p.status, 'city': p.city}
                    for p in prps
                ]
        if _is_enabled_and_readable(user, workspace, 'asset'):
            asts = record.assets.filter(workspace=workspace).filter(vis_q).order_by('name', '-id')[:25]
            if asts:
                linked['assets'] = [
                    {'id': a.id, 'name': a.name, 'status': a.status, 'serial_number': a.serial_number}
                    for a in asts
                ]

    elif object_key == 'lead':
        if record.converted_account_id and _is_enabled_and_readable(user, workspace, 'account'):
            acc_ref = _serialize_account_ref(record.converted_account, user=user, workspace=workspace)
            if acc_ref is not None:
                linked['account'] = acc_ref
        if record.converted_contact_id and _is_enabled_and_readable(user, workspace, 'contact'):
            con_ref = _serialize_contact_ref(record.converted_contact, user=user, workspace=workspace)
            if con_ref is not None:
                linked['contact'] = con_ref
        if record.converted_deal_id and _is_enabled_and_readable(user, workspace, 'deal'):
            deal_ref = _serialize_deal_ref(record.converted_deal, user=user, workspace=workspace)
            if deal_ref is not None:
                linked['deal'] = deal_ref
                linked['deals'] = [deal_ref]
        if _is_enabled_and_readable(user, workspace, 'campaign'):
            linked['campaigns'] = [
                _linked_campaign_item(cmp)
                for cmp in Campaign.objects.filter(workspace=workspace, members__lead=record)
                .filter(vis_q)
                .distinct()
                .order_by('-updated_at', '-id')[:50]
            ]

    elif object_key in ('deal', 'job', 'ticket', 'invoice', 'contract'):
        if object_key == 'deal':
            _attach_source_leads(linked, record, user=user, workspace=workspace)
            if _is_enabled_and_readable(user, workspace, 'invoice'):
                linked['invoices'] = [
                    _linked_invoice_item(inv)
                    for inv in record.invoices.select_related('invoice_status').filter(workspace=workspace).filter(vis_q).order_by('-issue_date', '-id')[:50]
                ]
            if _is_enabled_and_readable(user, workspace, 'contract'):
                linked['contracts'] = [
                    _linked_contract_item(ctr)
                    for ctr in record.contracts.filter(workspace=workspace).filter(vis_q).order_by('-start_date', '-id')[:50]
                ]
            if _is_enabled_and_readable(user, workspace, 'job'):
                linked['jobs'] = [
                    _linked_job_item(j)
                    for j in record.jobs.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:50]
                ]
        elif object_key in ('job', 'invoice', 'contract') and getattr(record, 'source_deal_id', None) and _is_enabled_and_readable(user, workspace, 'deal'):
            deal_ref = _serialize_deal_ref(record.source_deal, user=user, workspace=workspace)
            if deal_ref is not None:
                linked['deal'] = deal_ref
                linked['deals'] = [deal_ref]
        if (
            object_key == 'invoice'
            and getattr(record, 'source_subscription_id', None)
            and record.source_subscription is not None
            and user_can_see_record(user, workspace, record.source_subscription)
            and _is_enabled_and_readable(user, workspace, 'customer_subscription')
        ):
            linked['customer_subscription'] = _linked_subscription_item(record.source_subscription)
        if object_key == 'invoice' and _is_enabled_and_readable(user, workspace, 'shipment'):
            shps = record.shipments.filter(workspace=workspace).filter(vis_q).order_by('-updated_at', '-id')[:25]
            if shps:
                linked['shipments'] = [
                    {'id': s.id, 'reference': s.reference, 'status': s.status, 'destination': s.destination}
                    for s in shps
                ]
        if record.account_id and _is_enabled_and_readable(user, workspace, 'account'):
            acc_ref = _serialize_account_ref(record.account, user=user, workspace=workspace)
            if acc_ref is not None:
                linked['account'] = acc_ref
        if record.contact_id and _is_enabled_and_readable(user, workspace, 'contact'):
            con_ref = _serialize_contact_ref(record.contact, user=user, workspace=workspace)
            if con_ref is not None:
                linked['contact'] = con_ref

    elif object_key in ('appointment', 'visit'):
        if record.contact_id and _is_enabled_and_readable(user, workspace, 'contact'):
            con_ref = _serialize_contact_ref(record.contact, user=user, workspace=workspace)
            if con_ref is not None:
                linked['contact'] = con_ref

    elif object_key == 'product':
        if _is_enabled_and_readable(user, workspace, 'customer_subscription'):
            linked['customer_subscriptions'] = [
                _linked_subscription_item(sub)
                for sub in record.customer_subscriptions.select_related('account', 'product').filter(workspace=workspace).filter(vis_q).order_by('next_billing_date', '-id')[:50]
            ]
        if _is_enabled_and_readable(user, workspace, 'policy'):
            linked['policies'] = [
                _linked_policy_item(pol)
                for pol in record.policies.filter(workspace=workspace).filter(vis_q).order_by('renewal_date', '-id')[:50]
            ]

    elif object_key == 'policy':
        if record.account_id and _is_enabled_and_readable(user, workspace, 'account'):
            acc_ref = _serialize_account_ref(record.account, user=user, workspace=workspace)
            if acc_ref is not None:
                linked['account'] = acc_ref
        if record.contact_id and _is_enabled_and_readable(user, workspace, 'contact'):
            con_ref = _serialize_contact_ref(record.contact, user=user, workspace=workspace)
            if con_ref is not None:
                linked['contact'] = con_ref
        if record.product_id and _is_enabled_and_readable(user, workspace, 'product'):
            prod_ref = _serialize_product_ref(record.product, user=user, workspace=workspace)
            if prod_ref is not None:
                linked['product'] = prod_ref

    elif object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
        from .pack_object_service import build_pack_linked_records

        linked.update(build_pack_linked_records(object_key, record, workspace=workspace, user=user))

    from .custom_table_service import get_incoming_custom_record_links

    incoming_custom = get_incoming_custom_record_links(workspace, user, object_key, record.id)
    if incoming_custom:
        linked['custom_records'] = incoming_custom

    return linked


def _is_field_visible(user, workspace, object_key: str, field_name: str) -> bool:
    if user is None or workspace is None:
        return True
    return get_field_right(user, workspace, object_key, field_name) != FIELD_RIGHT_HIDDEN


def _apply_visibility_query_filters(qs, query_params):
    vis_filter = (query_params.get('visibility') or '').strip().lower()
    if vis_filter in VALID_VISIBILITY_VALUES:
        qs = qs.filter(visibility=vis_filter)
    raw_shared_role = query_params.get('shared_role_id')
    if raw_shared_role:
        role_id = _parse_fk_id(raw_shared_role, field_name='Shared role')
        qs = qs.filter(visibility=WorkspaceRecordBase.VISIBILITY_ROLE, shared_role_id=role_id)
    return qs


def _apply_deal_filters(qs, query_params, *, include_stage: bool = True, user=None, workspace=None):
    qs = _apply_visibility_query_filters(qs, query_params)
    q = (query_params.get('q') or '').strip()
    if q:
        search_q = Q()
        if _is_field_visible(user, workspace, 'deal', 'title'):
            search_q |= Q(title__icontains=q)
        if _is_field_visible(user, workspace, 'deal', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
            search_q |= Q(account__name__icontains=q)
        if _is_field_visible(user, workspace, 'deal', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
            search_q |= Q(contact__name__icontains=q)
        qs = qs.filter(search_q) if search_q else qs.none()
    if include_stage and _is_field_visible(user, workspace, 'deal', 'stage'):
        pipeline_filter = query_params.get('pipeline_id')
        if pipeline_filter:
            parsed_pid = _parse_fk_id(pipeline_filter, field_name='Pipeline')
            default_p = Pipeline.objects.filter(workspace=workspace, is_default=True).first()
            if default_p is not None and default_p.id == parsed_pid:
                qs = qs.filter(Q(pipeline_id=parsed_pid) | Q(pipeline__isnull=True))
            else:
                qs = qs.filter(pipeline_id=parsed_pid)
        stage_filter = (query_params.get('stage') or '').strip()
        if stage_filter:
            qs = qs.filter(stage__iexact=stage_filter)
    if query_params.get('account_id') and _is_field_visible(user, workspace, 'deal', 'account'):
        qs = qs.filter(account_id=_parse_fk_id(query_params.get('account_id'), field_name='Account'))
    if query_params.get('contact_id') and _is_field_visible(user, workspace, 'deal', 'contact'):
        qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))
    return qs


def _build_deal_stage_summary(workspace, qs, *, user=None, pipeline_id=None) -> dict:
    pipeline = get_or_ensure_pipeline(workspace, pipeline_id=pipeline_id, require_enabled=False)
    stages = (
        list(PipelineStage.objects.filter(pipeline=pipeline).order_by('position', 'id'))
        if pipeline is not None
        else []
    )
    amount_visible = _is_field_visible(user, workspace, 'deal', 'amount')
    stage_visible = _is_field_visible(user, workspace, 'deal', 'stage')
    total_amount = (
        (qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'))
        if amount_visible
        else None
    )

    counts_by_id: dict[int, int] = {stage.id: 0 for stage in stages}
    amounts_by_id: dict[int, Decimal] = {stage.id: Decimal('0.00') for stage in stages}
    stages_by_lower = {stage.name.lower(): stage for stage in stages}

    open_count = 0
    won_count = 0
    lost_count = 0
    open_value = Decimal('0.00')
    won_value = Decimal('0.00')
    lost_value = Decimal('0.00')

    if stage_visible:
        for row in qs.values('pipeline_stage_id', 'pipeline_stage__outcome', 'stage').annotate(
            cnt=Count('id'),
            val=Sum('amount'),
        ):
            cnt = int(row['cnt'] or 0)
            val = row['val'] or Decimal('0.00')
            outcome = row['pipeline_stage__outcome']
            if not outcome:
                outcome = PipelineStage.STARTER_STAGE_OUTCOMES.get(
                    (row['stage'] or '').strip().lower(),
                    PipelineStage.OUTCOME_OPEN,
                )
            if outcome == PipelineStage.OUTCOME_WON:
                won_count += cnt
                if amount_visible:
                    won_value += val
            elif outcome == PipelineStage.OUTCOME_LOST:
                lost_count += cnt
                if amount_visible:
                    lost_value += val
            else:
                open_count += cnt
                if amount_visible:
                    open_value += val

            stage_id = row['pipeline_stage_id']
            if stage_id not in counts_by_id:
                matched = stages_by_lower.get((row['stage'] or '').strip().lower())
                stage_id = matched.id if matched else None
            if stage_id is not None:
                counts_by_id[stage_id] += cnt
                if amount_visible:
                    amounts_by_id[stage_id] += val

    stage_counts = {stage.name: counts_by_id[stage.id] for stage in stages} if stage_visible else {}
    stage_amounts = (
        {stage.name: f'{amounts_by_id[stage.id]:.2f}' for stage in stages}
        if stage_visible and amount_visible
        else {}
    )
    stage_tones = {stage.name: stage.tone for stage in stages}
    return {
        'pipeline': (
            {'id': pipeline.id, 'name': pipeline.name, 'is_default': bool(pipeline.is_default)}
            if pipeline is not None
            else None
        ),
        'total_amount': f'{total_amount:.2f}' if total_amount is not None else None,
        'open_pipeline_value': f'{open_value:.2f}' if (stage_visible and amount_visible) else None,
        'won_revenue': f'{won_value:.2f}' if (stage_visible and amount_visible) else None,
        'lost_revenue': f'{lost_value:.2f}' if (stage_visible and amount_visible) else None,
        'open_count': open_count if stage_visible else None,
        'won_count': won_count if stage_visible else None,
        'lost_count': lost_count if stage_visible else None,
        'stages': [serialize_pipeline_stage(stage) for stage in stages],
        'stage_counts': stage_counts,
        'stage_amounts': stage_amounts,
        'stage_tones': stage_tones,
    }


def _build_base_queryset(workspace, object_key: str, *, user=None):
    model_cls = CRM_MODELS_BY_KEY[object_key]
    qs = model_cls.objects.filter(workspace=workspace).select_related(
        'owner', 'created_by', 'shared_role'
    )
    if user is not None:
        qs = qs.filter(build_record_visibility_q(user, workspace))
    if object_key == 'account':
        contact_count_filter = (
            build_record_visibility_q(user, workspace, prefix='contacts__')
            if user is not None
            else Q()
        )
        qs = qs.select_related('source_lead').annotate(
            contacts_count=Count('contacts', filter=contact_count_filter, distinct=True)
        )
    elif object_key == 'contact':
        qs = qs.select_related('account', 'source_lead')
    elif object_key == 'lead':
        qs = qs.select_related(
            'converted_by',
            'converted_account',
            'converted_contact',
            'converted_deal',
        )
    elif object_key == 'deal':
        qs = qs.select_related('account', 'contact', 'source_lead', 'pipeline', 'pipeline_stage')
    elif object_key == 'job':
        qs = qs.select_related('account', 'contact', 'assignee')
    elif object_key == 'appointment':
        qs = qs.select_related('contact', 'assignee')
    elif object_key == 'visit':
        qs = qs.select_related('contact', 'assignee')
    elif object_key == 'ticket':
        qs = qs.select_related('account', 'contact', 'assignee', 'ticket_status')
    elif object_key == 'campaign':
        qs = qs.prefetch_related('members__contact__account', 'members__lead', 'members__added_by')
    elif object_key == 'line_item':
        qs = qs.select_related('product', 'warehouse', 'deal', 'invoice', 'contract')
    elif object_key == 'invoice':
        qs = (
            qs.select_related('account', 'contact', 'source_deal', 'source_subscription', 'invoice_status')
            .prefetch_related('line_items__warehouse')
            .annotate(line_items_count=Count('line_items', distinct=True))
        )
    elif object_key == 'payment':
        qs = qs.select_related('invoice', 'invoice__account', 'invoice__invoice_status')
    elif object_key == 'contract':
        qs = (
            qs.select_related('account', 'contact', 'source_deal')
            .annotate(line_items_count=Count('line_items', distinct=True))
        )
    elif object_key == 'customer_subscription':
        qs = qs.select_related('account', 'product', 'warehouse')
    elif object_key == 'policy':
        qs = qs.select_related('account', 'contact', 'product')
    elif object_key == 'purchase':
        qs = qs.select_related('supplier').annotate(line_items_count_ann=Count('line_items', distinct=True))
    elif object_key == 'shipment':
        qs = qs.select_related('invoice', 'purchase', 'account')
    elif object_key == 'program':
        qs = qs.annotate(
            enrolled_count_ann=Count('enrollments', distinct=True),
            active_enrolled_count_ann=Count(
                'enrollments',
                filter=Q(enrollments__status=Enrollment.STATUS_ACTIVE),
                distinct=True,
            ),
        )
    elif object_key == 'enrollment':
        qs = qs.select_related('contact', 'program')
    elif object_key == 'membership':
        qs = qs.select_related('contact', 'account', 'renewed_from')
    elif object_key == 'booking':
        qs = qs.select_related('contact', 'account')
    elif object_key in ('vehicle', 'property', 'asset'):
        qs = qs.select_related('assignee', 'account', 'contact')
    elif object_key == 'activity':
        qs = qs.select_related('assignee', 'audio_file')
    return qs


def list_crm_records(
    workspace,
    user,
    object_key: str,
    *,
    query_params,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict:
    """List paginated, filtered, and searched records for an enabled CRM object."""
    ensure_object_permission(user, workspace, object_key, 'read')

    qs = _build_base_queryset(workspace, object_key, user=user)
    if object_key != 'deal':
        qs = _apply_visibility_query_filters(qs, query_params)
    q = (query_params.get('q') or '').strip()

    if object_key == 'account':
        if q:
            search_q = Q()
            for f in ('name', 'city', 'email', 'phone'):
                if _is_field_visible(user, workspace, 'account', f):
                    search_q |= Q(**{f'{f}__icontains': q})
            qs = qs.filter(search_q) if search_q else qs.none()
        city = (query_params.get('city') or '').strip()
        if city and _is_field_visible(user, workspace, 'account', 'city'):
            qs = qs.filter(city__iexact=city)

    elif object_key == 'contact':
        if q:
            search_q = Q()
            for f in ('name', 'title', 'email', 'phone'):
                if _is_field_visible(user, workspace, 'contact', f):
                    search_q |= Q(**{f'{f}__icontains': q})
            if _is_field_visible(user, workspace, 'contact', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                search_q |= Q(account__name__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        raw_acc = query_params.get('account_id')
        if raw_acc and _is_field_visible(user, workspace, 'contact', 'account'):
            acc_id = _parse_fk_id(raw_acc, field_name='Account')
            qs = qs.filter(account_id=acc_id)
        raw_compat_acc = query_params.get('compatible_account_id')
        if raw_compat_acc and _is_field_visible(user, workspace, 'contact', 'account'):
            compat_acc_id = _parse_fk_id(raw_compat_acc, field_name='Account')
            qs = qs.filter(Q(account_id=compat_acc_id) | Q(account_id__isnull=True))
        raw_consent = (query_params.get('sms_consent') or '').strip().lower()
        if _is_field_visible(user, workspace, 'contact', 'sms_consent'):
            if raw_consent in ('on', 'true', '1'):
                qs = qs.filter(sms_consent=True)
            elif raw_consent in ('off', 'false', '0'):
                qs = qs.filter(sms_consent=False)

    elif object_key == 'lead':
        if q:
            search_q = Q()
            for f in ('name', 'company', 'email', 'phone'):
                if _is_field_visible(user, workspace, 'lead', f):
                    search_q |= Q(**{f'{f}__icontains': q})
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip().lower()
        if status_filter in (Lead.STATUS_OPEN, Lead.STATUS_CONVERTED) and _is_field_visible(user, workspace, 'lead', 'status'):
            qs = qs.filter(status=status_filter)

    elif object_key == 'deal':
        qs = _apply_deal_filters(qs, query_params, include_stage=True, user=user, workspace=workspace)

    elif object_key == 'job':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'job', 'title'):
                search_q |= Q(title__icontains=q)
            if _is_field_visible(user, workspace, 'job', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                search_q |= Q(account__name__icontains=q)
            if _is_field_visible(user, workspace, 'job', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            if _is_field_visible(user, workspace, 'job', 'assignee'):
                search_q |= Q(assignee__email__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and _is_field_visible(user, workspace, 'job', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        if query_params.get('assignee_id') and _is_field_visible(user, workspace, 'job', 'assignee'):
            qs = qs.filter(assignee_id=_parse_fk_id(query_params.get('assignee_id'), field_name='Assignee'))
        if query_params.get('account_id') and _is_field_visible(user, workspace, 'job', 'account'):
            qs = qs.filter(account_id=_parse_fk_id(query_params.get('account_id'), field_name='Account'))
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'job', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))

    elif object_key == 'appointment':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'appointment', 'title'):
                search_q |= Q(title__icontains=q)
            if _is_field_visible(user, workspace, 'appointment', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            if _is_field_visible(user, workspace, 'appointment', 'assignee'):
                search_q |= Q(assignee__email__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and _is_field_visible(user, workspace, 'appointment', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        if query_params.get('assignee_id') and _is_field_visible(user, workspace, 'appointment', 'assignee'):
            qs = qs.filter(assignee_id=_parse_fk_id(query_params.get('assignee_id'), field_name='Assignee'))
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'appointment', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))
        if _is_field_visible(user, workspace, 'appointment', 'scheduled_at'):
            dt_from = _parse_filter_datetime(query_params.get('scheduled_from'))
            if dt_from is not None:
                qs = qs.filter(scheduled_at__gte=dt_from)
            dt_to = _parse_filter_datetime(query_params.get('scheduled_to'), end_of_day=True)
            if dt_to is not None:
                qs = qs.filter(scheduled_at__lte=dt_to)

    elif object_key == 'visit':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'visit', 'reason'):
                search_q |= Q(reason__icontains=q)
            if _is_field_visible(user, workspace, 'visit', 'notes'):
                search_q |= Q(notes__icontains=q)
            if _is_field_visible(user, workspace, 'visit', 'follow_up'):
                search_q |= Q(follow_up__icontains=q)
            if _is_field_visible(user, workspace, 'visit', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            if _is_field_visible(user, workspace, 'visit', 'assignee'):
                search_q |= Q(assignee__email__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'visit', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name=_get_contact_screen_label(workspace)))
        if query_params.get('assignee_id') and _is_field_visible(user, workspace, 'visit', 'assignee'):
            qs = qs.filter(assignee_id=_parse_fk_id(query_params.get('assignee_id'), field_name='Assignee'))
        raw_follow_up = (query_params.get('has_follow_up') or '').strip().lower()
        if raw_follow_up and _is_field_visible(user, workspace, 'visit', 'follow_up'):
            if raw_follow_up in ('yes', 'true', '1', 'on'):
                qs = qs.exclude(follow_up='')
            elif raw_follow_up in ('no', 'false', '0', 'off'):
                qs = qs.filter(follow_up='')
        if _is_field_visible(user, workspace, 'visit', 'date'):
            dt_from = _parse_filter_datetime(query_params.get('date_from'))
            if dt_from is not None:
                qs = qs.filter(date__gte=dt_from)
            dt_to = _parse_filter_datetime(query_params.get('date_to'), end_of_day=True)
            if dt_to is not None:
                qs = qs.filter(date__lte=dt_to)

    elif object_key == 'ticket':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'ticket', 'title'):
                search_q |= Q(title__icontains=q)
            if _is_field_visible(user, workspace, 'ticket', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                search_q |= Q(account__name__icontains=q)
            if _is_field_visible(user, workspace, 'ticket', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            if _is_field_visible(user, workspace, 'ticket', 'description'):
                search_q |= Q(description__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and _is_field_visible(user, workspace, 'ticket', 'status'):
            qs = qs.filter(
                Q(ticket_status__name__iexact=status_filter)
                | Q(status__iexact=status_filter)
            )
        if query_params.get('ticket_status_id') and _is_field_visible(user, workspace, 'ticket', 'status'):
            qs = qs.filter(
                ticket_status_id=_parse_fk_id(
                    query_params.get('ticket_status_id'),
                    field_name='Ticket status',
                )
            )
        priority_filter = (query_params.get('priority') or '').strip()
        if priority_filter and _is_field_visible(user, workspace, 'ticket', 'priority'):
            qs = qs.filter(priority__iexact=priority_filter)
        if query_params.get('assignee_id') and _is_field_visible(user, workspace, 'ticket', 'assignee'):
            qs = qs.filter(assignee_id=_parse_fk_id(query_params.get('assignee_id'), field_name='Assignee'))
        if query_params.get('account_id') and _is_field_visible(user, workspace, 'ticket', 'account'):
            qs = qs.filter(account_id=_parse_fk_id(query_params.get('account_id'), field_name='Account'))
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'ticket', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))

    elif object_key == 'campaign':
        if q:
            search_q = Q()
            for f in ('name', 'channel', 'status', 'subject', 'message_body', 'notes'):
                if _is_field_visible(user, workspace, 'campaign', f):
                    search_q |= Q(**{f'{f}__icontains': q})
            qs = qs.filter(search_q) if search_q else qs.none()
        channel_filter = (query_params.get('channel') or '').strip()
        if channel_filter and channel_filter.upper() != 'ALL' and _is_field_visible(user, workspace, 'campaign', 'channel'):
            qs = qs.filter(channel=normalize_campaign_channel(channel_filter))
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and status_filter.upper() != 'ALL' and _is_field_visible(user, workspace, 'campaign', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'campaign', 'members'):
            qs = qs.filter(members__contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact')).distinct()
        if query_params.get('lead_id') and _is_field_visible(user, workspace, 'campaign', 'members'):
            qs = qs.filter(members__lead_id=_parse_fk_id(query_params.get('lead_id'), field_name='Lead')).distinct()

    elif object_key == 'product':
        if q:
            search_q = Q()
            for f in ('name', 'sku', 'description'):
                if _is_field_visible(user, workspace, 'product', f):
                    search_q |= Q(**{f'{f}__icontains': q})
            qs = qs.filter(search_q) if search_q else qs.none()
        raw_active = (query_params.get('is_active') or '').strip().lower()
        if raw_active and _is_field_visible(user, workspace, 'product', 'is_active'):
            if raw_active in ('true', '1', 'yes', 'active'):
                qs = qs.filter(is_active=True)
            elif raw_active in ('false', '0', 'no', 'inactive'):
                qs = qs.filter(is_active=False)

    elif object_key == 'line_item':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'line_item', 'product'):
                search_q |= Q(product_name__icontains=q) | Q(product_sku__icontains=q)
            if _is_field_visible(user, workspace, 'line_item', 'description'):
                search_q |= Q(description__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        if query_params.get('deal_id'):
            qs = qs.filter(deal_id=_parse_fk_id(query_params.get('deal_id'), field_name='Deal'))
        if query_params.get('invoice_id'):
            qs = qs.filter(invoice_id=_parse_fk_id(query_params.get('invoice_id'), field_name='Invoice'))
        if query_params.get('contract_id'):
            qs = qs.filter(contract_id=_parse_fk_id(query_params.get('contract_id'), field_name='Contract'))
        if query_params.get('product_id') and _is_field_visible(user, workspace, 'line_item', 'product'):
            qs = qs.filter(product_id=_parse_fk_id(query_params.get('product_id'), field_name='Product'))

    elif object_key == 'invoice':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'invoice', 'invoice_number'):
                search_q |= Q(invoice_number__icontains=q)
            if _is_field_visible(user, workspace, 'invoice', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                search_q |= Q(account__name__icontains=q)
            if _is_field_visible(user, workspace, 'invoice', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            if _is_field_visible(user, workspace, 'invoice', 'notes'):
                search_q |= Q(notes__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and status_filter.upper() != 'ALL' and _is_field_visible(user, workspace, 'invoice', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        if query_params.get('invoice_status_id') and _is_field_visible(user, workspace, 'invoice', 'status'):
            qs = qs.filter(
                invoice_status_id=_parse_fk_id(
                    query_params.get('invoice_status_id'),
                    field_name='Invoice status',
                )
            )
        if query_params.get('account_id') and _is_field_visible(user, workspace, 'invoice', 'account'):
            qs = qs.filter(account_id=_parse_fk_id(query_params.get('account_id'), field_name='Account'))
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'invoice', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))
        if query_params.get('source_deal_id'):
            qs = qs.filter(source_deal_id=_parse_fk_id(query_params.get('source_deal_id'), field_name='Deal'))
        raw_overdue = (query_params.get('overdue') or '').strip().lower()
        if raw_overdue in ('true', '1', 'yes') and _is_field_visible(user, workspace, 'invoice', 'due_date'):
            today = timezone.localdate()
            qs = qs.filter(
                due_date__lt=today,
                invoice_status__category__in=(
                    InvoiceStatus.CATEGORY_ISSUED,
                    InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                ),
            )

    elif object_key == 'payment':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'payment', 'reference'):
                search_q |= Q(reference__icontains=q)
            if _is_field_visible(user, workspace, 'payment', 'method'):
                search_q |= Q(method__icontains=q)
            if _is_field_visible(user, workspace, 'payment', 'notes'):
                search_q |= Q(notes__icontains=q)
            if _is_field_visible(user, workspace, 'payment', 'invoice'):
                if _is_field_visible(user, workspace, 'invoice', 'invoice_number'):
                    search_q |= Q(invoice__invoice_number__icontains=q)
                if _is_field_visible(user, workspace, 'invoice', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                    search_q |= Q(invoice__account__name__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        if query_params.get('invoice_id') and _is_field_visible(user, workspace, 'payment', 'invoice'):
            qs = qs.filter(invoice_id=_parse_fk_id(query_params.get('invoice_id'), field_name='Invoice'))
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and _is_field_visible(user, workspace, 'payment', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        method_filter = (query_params.get('method') or '').strip()
        if method_filter and _is_field_visible(user, workspace, 'payment', 'method'):
            qs = qs.filter(method__iexact=method_filter)

    elif object_key == 'contract':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'contract', 'title'):
                search_q |= Q(title__icontains=q)
            if _is_field_visible(user, workspace, 'contract', 'status'):
                search_q |= Q(status__icontains=q)
            if _is_field_visible(user, workspace, 'contract', 'notes'):
                search_q |= Q(notes__icontains=q)
            if _is_field_visible(user, workspace, 'contract', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                search_q |= Q(account__name__icontains=q)
            if _is_field_visible(user, workspace, 'contract', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and status_filter.upper() != 'ALL' and _is_field_visible(user, workspace, 'contract', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        if query_params.get('account_id') and _is_field_visible(user, workspace, 'contract', 'account'):
            qs = qs.filter(account_id=_parse_fk_id(query_params.get('account_id'), field_name='Account'))
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'contract', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))
        if query_params.get('source_deal_id'):
            qs = qs.filter(source_deal_id=_parse_fk_id(query_params.get('source_deal_id'), field_name='Deal'))

    elif object_key == 'policy':
        if q:
            search_q = Q()
            if _is_field_visible(user, workspace, 'policy', 'policy_number'):
                search_q |= Q(policy_number__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'title'):
                search_q |= Q(title__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'carrier'):
                search_q |= Q(carrier__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'product'):
                search_q |= Q(product_name__icontains=q) | Q(product_sku__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'status'):
                search_q |= Q(status__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'notes'):
                search_q |= Q(notes__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                search_q |= Q(account__name__icontains=q)
            if _is_field_visible(user, workspace, 'policy', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                search_q |= Q(contact__name__icontains=q)
            qs = qs.filter(search_q) if search_q else qs.none()
        status_filter = (query_params.get('status') or '').strip()
        if status_filter and status_filter.upper() != 'ALL' and _is_field_visible(user, workspace, 'policy', 'status'):
            qs = qs.filter(status__iexact=status_filter)
        if query_params.get('account_id') and _is_field_visible(user, workspace, 'policy', 'account'):
            qs = qs.filter(account_id=_parse_fk_id(query_params.get('account_id'), field_name='Account'))
        if query_params.get('contact_id') and _is_field_visible(user, workspace, 'policy', 'contact'):
            qs = qs.filter(contact_id=_parse_fk_id(query_params.get('contact_id'), field_name='Contact'))
        if query_params.get('product_id') and _is_field_visible(user, workspace, 'policy', 'product'):
            qs = qs.filter(product_id=_parse_fk_id(query_params.get('product_id'), field_name='Product'))

    elif object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
        from .pack_object_service import apply_pack_list_filters

        if q:
            search_q = Q()
            if object_key == 'supplier':
                for fname in ('name', 'contact_name', 'supplies', 'email', 'phone', 'city', 'notes'):
                    if _is_field_visible(user, workspace, 'supplier', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
            elif object_key == 'purchase':
                if _is_field_visible(user, workspace, 'purchase', 'title'):
                    search_q |= Q(title__icontains=q)
                if _is_field_visible(user, workspace, 'purchase', 'notes'):
                    search_q |= Q(notes__icontains=q)
                if _is_field_visible(user, workspace, 'purchase', 'supplier') and _is_field_visible(user, workspace, 'supplier', 'name'):
                    search_q |= Q(supplier__name__icontains=q)
            elif object_key == 'shipment':
                for fname in ('reference', 'origin', 'destination', 'carrier', 'notes'):
                    if _is_field_visible(user, workspace, 'shipment', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
                if _is_field_visible(user, workspace, 'shipment', 'account') and _is_field_visible(user, workspace, 'account', 'name'):
                    search_q |= Q(account__name__icontains=q)
            elif object_key == 'program':
                for fname in ('name', 'code', 'description', 'notes'):
                    if _is_field_visible(user, workspace, 'program', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
            elif object_key == 'enrollment':
                if _is_field_visible(user, workspace, 'enrollment', 'notes'):
                    search_q |= Q(notes__icontains=q)
                if _is_field_visible(user, workspace, 'enrollment', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                    search_q |= Q(contact__name__icontains=q)
                if _is_field_visible(user, workspace, 'enrollment', 'program') and _is_field_visible(user, workspace, 'program', 'name'):
                    search_q |= Q(program__name__icontains=q)
            elif object_key == 'membership':
                for fname in ('plan_name', 'notes'):
                    if _is_field_visible(user, workspace, 'membership', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
                if _is_field_visible(user, workspace, 'membership', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                    search_q |= Q(contact__name__icontains=q)
            elif object_key == 'booking':
                for fname in ('title', 'resource_name', 'notes'):
                    if _is_field_visible(user, workspace, 'booking', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
                if _is_field_visible(user, workspace, 'booking', 'contact') and _is_field_visible(user, workspace, 'contact', 'name'):
                    search_q |= Q(contact__name__icontains=q)
            elif object_key == 'vehicle':
                for fname in ('name', 'registration_number', 'vehicle_type', 'notes'):
                    if _is_field_visible(user, workspace, 'vehicle', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
            elif object_key == 'property':
                for fname in ('name', 'address', 'city', 'property_type', 'notes'):
                    if _is_field_visible(user, workspace, 'property', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
            elif object_key == 'asset':
                for fname in ('name', 'serial_number', 'category', 'location', 'notes'):
                    if _is_field_visible(user, workspace, 'asset', fname):
                        search_q |= Q(**{f'{fname}__icontains': q})
            qs = qs.filter(search_q) if search_q else qs.none()
        qs = apply_pack_list_filters(object_key, qs, query_params, user=user, workspace=workspace)

    elif object_key == 'activity':
        if q:
            if _is_field_visible(user, workspace, 'activity', 'summary'):
                qs = qs.filter(Q(summary__icontains=q))
            else:
                qs = qs.none()
        act_type = (query_params.get('activity_type') or '').strip().lower()
        if act_type and _is_field_visible(user, workspace, 'activity', 'activity_type'):
            qs = qs.filter(activity_type=act_type)
        target_type = (query_params.get('target_object_type') or '').strip().lower()
        if target_type:
            canonical_target = OBJECT_KEY_ALIASES.get(target_type, target_type)
            qs = qs.filter(target_object_type=canonical_target)
        if query_params.get('target_object_id'):
            qs = qs.filter(
                target_object_id=_parse_fk_id(
                    query_params.get('target_object_id'),
                    field_name='target_object_id',
                )
            )
        if query_params.get('assignee_id') and _is_field_visible(user, workspace, 'activity', 'assignee'):
            qs = qs.filter(assignee_id=_parse_fk_id(query_params.get('assignee_id'), field_name='Assignee'))
        raw_is_completed = (query_params.get('is_completed') or '').strip().lower()
        if raw_is_completed and _is_field_visible(user, workspace, 'activity', 'is_completed'):
            if raw_is_completed in ('true', '1', 'yes', 'completed'):
                qs = qs.filter(is_completed=True)
            elif raw_is_completed in ('false', '0', 'no', 'open'):
                qs = qs.filter(is_completed=False)

    if object_key != 'activity':
        raw_tag_ids = (query_params.get('tag_ids') or query_params.get('tag_id') or '').strip()
        if raw_tag_ids:
            parsed_tag_ids: list[int] = []
            for part in raw_tag_ids.split(','):
                part_clean = part.strip()
                if part_clean:
                    parsed_tag_ids.append(_parse_fk_id(part_clean, field_name='Tag'))
            if parsed_tag_ids:
                tagged_ids = RecordTag.objects.filter(
                    workspace=workspace,
                    target_object_type=object_key,
                    tag_id__in=parsed_tag_ids,
                ).values('target_object_id')
                qs = qs.filter(id__in=tagged_ids)
        raw_tag_names = (query_params.get('tag') or query_params.get('tags') or '').strip()
        if raw_tag_names:
            name_q = Q()
            for part in raw_tag_names.split(','):
                part_clean = part.strip()
                if part_clean:
                    name_q |= Q(tag__name__iexact=part_clean)
            if name_q:
                tagged_ids = RecordTag.objects.filter(
                    workspace=workspace,
                    target_object_type=object_key,
                ).filter(name_q).values('target_object_id')
                qs = qs.filter(id__in=tagged_ids)

    summary = _compute_list_summary(workspace, object_key, qs, user=user, query_params=query_params)
    sort_by = (query_params.get('sort_by') or '').strip()
    sort_dir = (query_params.get('sort_dir') or 'desc').strip().lower()
    if sort_dir not in ('asc', 'desc'):
        sort_dir = 'desc'
    sortable_map = SORTABLE_FIELDS_BY_OBJECT.get(object_key, {})
    if sort_by and sort_by in sortable_map:
        orm_field, field_right_key = sortable_map[sort_by]
        if field_right_key is None or _is_field_visible(user, workspace, object_key, field_right_key):
            order_prefix = '' if sort_dir == 'asc' else '-'
            qs = qs.order_by(f'{order_prefix}{orm_field}', '-id')

    total_count = qs.count()
    total_pages = max(1, math.ceil(total_count / page_size)) if total_count else 1
    offset = (page - 1) * page_size
    rows = list(qs[offset : offset + page_size])
    tags_map = (
        get_record_tags_map(workspace, object_key, [row.id for row in rows])
        if object_key != 'activity' and rows and _is_enabled_and_readable(user, workspace, 'tag')
        else {}
    )

    permissions_payload = {
        'can_create': user_has_object_right(user, workspace, object_key, 'create'),
        'can_read': True,
        'can_update': user_has_object_right(user, workspace, object_key, 'update'),
        'can_delete': user_has_object_right(user, workspace, object_key, 'delete'),
        'field_rights': get_user_field_rights(user, workspace, object_key),
    }
    if object_key in ('lead', 'deal'):
        cap = get_lead_conversion_capability(user, workspace)
        permissions_payload['conversion_available'] = cap['conversion_available']
        permissions_payload['can_convert_lead'] = cap['can_convert_lead']

    return {
        'results': [
            serialize_crm_record(
                row,
                object_key,
                user=user,
                workspace=workspace,
                preloaded_tags=tags_map.get(row.id, []),
            )
            for row in rows
        ],
        'total_count': total_count,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'has_next': page < total_pages,
        'has_previous': page > 1,
        'summary': summary,
        'permissions': permissions_payload,
    }


def _compute_list_summary(
    workspace,
    object_key: str,
    qs,
    *,
    user=None,
    query_params=None,
) -> dict:
    if object_key == 'account':
        if not _is_field_visible(user, workspace, 'account', 'city'):
            return {'cities': [], 'city_counts': []}
        city_base = Account.objects.filter(workspace=workspace)
        if user is not None:
            city_base = city_base.filter(build_record_visibility_q(user, workspace))
        cities = list(
            city_base
            .exclude(city='')
            .values_list('city', flat=True)
            .distinct()
            .order_by('city')
        )
        city_counts = [
            {'city': row['city'] or 'No city', 'count': row['cnt']}
            for row in qs.values('city').annotate(cnt=Count('id')).order_by('-cnt', 'city')
        ]
        return {'cities': cities, 'city_counts': city_counts}
    if object_key == 'contact':
        if not _is_field_visible(user, workspace, 'contact', 'sms_consent'):
            return {}
        return {
            'sms_consented_count': qs.filter(sms_consent=True).count(),
        }
    if object_key == 'lead':
        if not _is_field_visible(user, workspace, 'lead', 'status'):
            return {}
        return {
            'open_count': qs.filter(status=Lead.STATUS_OPEN).count(),
            'converted_count': qs.filter(status=Lead.STATUS_CONVERTED).count(),
        }
    if object_key == 'deal':
        return _build_deal_stage_summary(workspace, qs, user=user)
    if object_key == 'job':
        if not _is_field_visible(user, workspace, 'job', 'status'):
            return {}
        return {
            'open_count': qs.filter(status__in=('Pending', 'In Progress')).count(),
            'completed_count': qs.filter(status='Completed').count(),
        }
    if object_key == 'appointment':
        if not _is_field_visible(user, workspace, 'appointment', 'status'):
            return {}
        return {
            'upcoming_count': qs.filter(status__in=('Scheduled', 'Confirmed')).count(),
            'completed_count': qs.filter(status='Completed').count(),
        }
    if object_key == 'visit':
        if not _is_field_visible(user, workspace, 'visit', 'follow_up'):
            return {}
        return {
            'with_follow_up_count': qs.exclude(follow_up='').count(),
        }
    if object_key == 'ticket':
        result = {}
        if _is_field_visible(user, workspace, 'ticket', 'status'):
            statuses = ensure_workspace_ticket_statuses(workspace, require_enabled=False)
            closed_q = Q(ticket_status__is_closed=True) | (
                Q(ticket_status__isnull=True) & Q(status__in=('Resolved', 'Closed'))
            )
            result['open_count'] = qs.exclude(closed_q).count()
            result['resolved_count'] = qs.filter(closed_q).count()
            status_counts = {s.name: 0 for s in statuses}
            for row in qs.values('ticket_status__name', 'status').annotate(cnt=Count('id')):
                label = row['ticket_status__name'] or row['status']
                if label:
                    status_counts[label] = status_counts.get(label, 0) + row['cnt']
            result['status_counts'] = status_counts
        if _is_field_visible(user, workspace, 'ticket', 'priority'):
            priority_counts = {prio: 0 for prio in Ticket.DEFAULT_PRIORITIES}
            for row in qs.values('priority').annotate(cnt=Count('id')):
                priority_counts[row['priority']] = row['cnt']
            result['priority_counts'] = priority_counts
        return result
    if object_key == 'campaign':
        channel_vis = _is_field_visible(user, workspace, 'campaign', 'channel')
        status_vis = _is_field_visible(user, workspace, 'campaign', 'status')
        clean_qs = Campaign.objects.filter(id__in=qs.values('id'))
        channel_counts = {c: 0 for c in Campaign.VALID_CHANNELS}
        if channel_vis:
            for row in clean_qs.values('channel').annotate(cnt=Count('id')):
                key = row['channel']
                if key in channel_counts:
                    channel_counts[key] += int(row['cnt'] or 0)
        status_counts = {s: 0 for s in Campaign.ALL_STATUSES}
        if status_vis:
            for row in clean_qs.values('status').annotate(cnt=Count('id')):
                key = row['status']
                status_counts[key] = status_counts.get(key, 0) + int(row['cnt'] or 0)
        return {
            'total_count': clean_qs.count(),
            'draft_count': status_counts.get(Campaign.STATUS_DRAFT, 0) if status_vis else 0,
            'planned_count': status_counts.get(Campaign.STATUS_PLANNED, 0) if status_vis else 0,
            'paused_count': status_counts.get(Campaign.STATUS_PAUSED, 0) if status_vis else 0,
            'cancelled_count': status_counts.get(Campaign.STATUS_CANCELLED, 0) if status_vis else 0,
            'sent_count': status_counts.get(Campaign.STATUS_SENT, 0) if status_vis else 0,
            'channel_counts': channel_counts if channel_vis else {},
            'status_counts': status_counts if status_vis else {},
        }
    if object_key == 'product':
        active_vis = _is_field_visible(user, workspace, 'product', 'is_active')
        return {
            'active_count': qs.filter(is_active=True).count() if active_vis else qs.count(),
            'inactive_count': qs.filter(is_active=False).count() if active_vis else 0,
        }
    if object_key == 'invoice':
        statuses = ensure_workspace_invoice_statuses(workspace, require_enabled=False)
        total_vis = _is_field_visible(user, workspace, 'invoice', 'total_amount')
        status_vis = _is_field_visible(user, workspace, 'invoice', 'status')
        due_vis = _is_field_visible(user, workspace, 'invoice', 'due_date')

        include_draft_void = str(
            (query_params or {}).get('include_draft_void') or ''
        ).strip().lower() in ('1', 'true', 'yes')

        clean_qs = Invoice.objects.filter(id__in=qs.values('id'))
        receivable_q = ~(
            Q(invoice_status__category__in=(InvoiceStatus.CATEGORY_DRAFT, InvoiceStatus.CATEGORY_VOID))
            | Q(invoice_status__isnull=True, status__iexact='Draft')
            | Q(invoice_status__isnull=True, status__iexact='Void')
        )
        all_agg = clean_qs.aggregate(
            total_val=Sum('total_amount'),
            paid_val=Sum('amount_paid'),
        )
        rec_agg = clean_qs.filter(receivable_q).aggregate(
            total_val=Sum('total_amount'),
            paid_val=Sum('amount_paid'),
        )

        rec_inv = (rec_agg['total_val'] or Decimal('0.00')) if total_vis else None
        rec_paid = (rec_agg['paid_val'] or Decimal('0.00')) if total_vis else None
        rec_out = (
            max(Decimal('0.00'), rec_inv - rec_paid)
            if rec_inv is not None and rec_paid is not None
            else None
        )

        all_inv = (all_agg['total_val'] or Decimal('0.00')) if total_vis else None
        all_paid = (all_agg['paid_val'] or Decimal('0.00')) if total_vis else None
        all_out = (
            max(Decimal('0.00'), all_inv - all_paid)
            if all_inv is not None and all_paid is not None
            else None
        )

        total_invoiced = all_inv if include_draft_void else rec_inv
        total_collected = all_paid if include_draft_void else rec_paid
        total_outstanding = all_out if include_draft_void else rec_out

        counts_by_id: dict[int, int] = {s.id: 0 for s in statuses}
        amounts_by_id: dict[int, Decimal] = {s.id: Decimal('0.00') for s in statuses}
        by_lower = {s.name.lower(): s for s in statuses}
        if status_vis:
            for row in clean_qs.values('invoice_status_id', 'status').annotate(
                cnt=Count('id'),
                val=Sum('total_amount'),
            ):
                sid = row['invoice_status_id']
                if sid not in counts_by_id:
                    matched = by_lower.get((row['status'] or '').strip().lower())
                    sid = matched.id if matched else None
                if sid is not None:
                    counts_by_id[sid] += int(row['cnt'] or 0)
                    if total_vis:
                        amounts_by_id[sid] += row['val'] or Decimal('0.00')
        today = timezone.localdate()
        overdue_count = (
            clean_qs.filter(
                due_date__lt=today,
                invoice_status__category__in=(
                    InvoiceStatus.CATEGORY_ISSUED,
                    InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                ),
            ).count()
            if (due_vis and status_vis)
            else 0
        )
        return {
            'include_draft_void': include_draft_void,
            'total_invoiced': f'{total_invoiced:.2f}' if total_invoiced is not None else None,
            'total_collected': f'{total_collected:.2f}' if total_collected is not None else None,
            'total_outstanding': f'{total_outstanding:.2f}' if total_outstanding is not None else None,
            'receivable_total_invoiced': f'{rec_inv:.2f}' if rec_inv is not None else None,
            'receivable_total_collected': f'{rec_paid:.2f}' if rec_paid is not None else None,
            'receivable_total_outstanding': f'{rec_out:.2f}' if rec_out is not None else None,
            'all_total_invoiced': f'{all_inv:.2f}' if all_inv is not None else None,
            'all_total_collected': f'{all_paid:.2f}' if all_paid is not None else None,
            'all_total_outstanding': f'{all_out:.2f}' if all_out is not None else None,
            'overdue_count': overdue_count,
            'statuses': [serialize_invoice_status(s) for s in statuses],
            'status_counts': {s.name: counts_by_id[s.id] for s in statuses} if status_vis else {},
            'status_amounts': (
                {s.name: f'{amounts_by_id[s.id]:.2f}' for s in statuses}
                if (status_vis and total_vis)
                else {}
            ),
        }
    if object_key == 'payment':
        amount_vis = _is_field_visible(user, workspace, 'payment', 'amount')
        status_vis = _is_field_visible(user, workspace, 'payment', 'status')
        recorded_qs = qs.filter(status=Payment.STATUS_RECORDED) if status_vis else qs
        total_collected = (
            (recorded_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'))
            if amount_vis
            else None
        )
        return {
            'total_collected': f'{total_collected:.2f}' if total_collected is not None else None,
            'recorded_count': qs.filter(status=Payment.STATUS_RECORDED).count() if status_vis else qs.count(),
            'reversed_count': qs.filter(status=Payment.STATUS_REVERSED).count() if status_vis else 0,
        }
    if object_key == 'contract':
        value_vis = _is_field_visible(user, workspace, 'contract', 'value')
        status_vis = _is_field_visible(user, workspace, 'contract', 'status')
        renewal_vis = _is_field_visible(user, workspace, 'contract', 'renewal_date')
        clean_qs = Contract.objects.filter(id__in=qs.values('id'))
        status_counts = {s: 0 for s in Contract.DEFAULT_STATUSES}
        status_values = {s: Decimal('0.00') for s in Contract.DEFAULT_STATUSES}
        if status_vis:
            for row in clean_qs.values('status').annotate(cnt=Count('id'), val=Sum('value')):
                key = row['status']
                if key in status_counts:
                    status_counts[key] += int(row['cnt'] or 0)
                    if value_vis:
                        status_values[key] += row['val'] or Decimal('0.00')
        active_value = (
            status_values[Contract.STATUS_ACTIVE]
            if (status_vis and value_vis)
            else None
        )
        current_year = timezone.localdate().year
        renewing_this_year_count = (
            clean_qs.filter(renewal_date__year=current_year).count()
            if renewal_vis
            else 0
        )
        return {
            'total_count': clean_qs.count(),
            'active_value': f'{active_value:.2f}' if active_value is not None else None,
            'renewing_this_year_count': renewing_this_year_count,
            'renewing_year': current_year,
            'status_counts': status_counts if status_vis else {},
            'status_values': (
                {s: f'{status_values[s]:.2f}' for s in Contract.DEFAULT_STATUSES}
                if (status_vis and value_vis)
                else {}
            ),
        }
    if object_key == 'policy':
        premium_vis = _is_field_visible(user, workspace, 'policy', 'premium')
        status_vis = _is_field_visible(user, workspace, 'policy', 'status')
        renewal_vis = _is_field_visible(user, workspace, 'policy', 'renewal_date')
        clean_qs = Policy.objects.filter(id__in=qs.values('id'))
        status_counts = {s: 0 for s in Policy.DEFAULT_STATUSES}
        status_premiums = {s: Decimal('0.00') for s in Policy.DEFAULT_STATUSES}
        if status_vis:
            for row in clean_qs.values('status').annotate(cnt=Count('id'), val=Sum('premium')):
                key = row['status']
                if key in status_counts:
                    status_counts[key] += int(row['cnt'] or 0)
                    if premium_vis:
                        status_premiums[key] += row['val'] or Decimal('0.00')
        active_premium = (
            status_premiums[Policy.STATUS_ACTIVE]
            if (status_vis and premium_vis)
            else None
        )
        current_year = timezone.localdate().year
        renewing_this_year_count = (
            clean_qs.filter(renewal_date__year=current_year).count()
            if renewal_vis
            else 0
        )
        return {
            'total_count': clean_qs.count(),
            'active_premium': f'{active_premium:.2f}' if active_premium is not None else None,
            'renewing_this_year_count': renewing_this_year_count,
            'renewing_year': current_year,
            'status_counts': status_counts if status_vis else {},
            'status_premiums': (
                {s: f'{status_premiums[s]:.2f}' for s in Policy.DEFAULT_STATUSES}
                if (status_vis and premium_vis)
                else {}
            ),
        }
    if object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
        from .pack_object_service import compute_pack_list_summary

        return compute_pack_list_summary(object_key, qs, user=user, workspace=workspace)
    if object_key == 'activity':
        completed_vis = _is_field_visible(user, workspace, 'activity', 'is_completed')
        due_vis = _is_field_visible(user, workspace, 'activity', 'due_at')
        type_vis = _is_field_visible(user, workspace, 'activity', 'activity_type')
        now = timezone.now()
        by_type = {}
        if type_vis:
            for t in Activity.VALID_ALL_TYPES:
                by_type[t] = qs.filter(activity_type=t).count()
        tasks_qs = qs.filter(activity_type=Activity.TYPE_TASK) if type_vis else qs.none()
        open_task_count = tasks_qs.filter(is_completed=False).count() if completed_vis else tasks_qs.count()
        return {
            'total_count': qs.count(),
            'open_task_count': open_task_count,
            'completed_task_count': tasks_qs.filter(is_completed=True).count() if completed_vis else 0,
            'overdue_task_count': (
                tasks_qs.filter(is_completed=False, due_at__lt=now).count()
                if (completed_vis and due_vis)
                else 0
            ),
            'by_type': by_type,
        }
    return {}


def get_crm_record_detail(workspace, user, object_key: str, record_id: int) -> dict:
    """Fetch a single CRM record with linked summaries and activities."""
    ensure_object_permission(user, workspace, object_key, 'read')
    record = _build_base_queryset(workspace, object_key, user=user).filter(id=record_id).first()
    if record is None:
        raise CrmDomainError(f'{OBJECTS_BY_KEY[object_key].label} not found.', status_code=404)
    permissions_payload = {
        'can_create': user_has_object_right(user, workspace, object_key, 'create'),
        'can_read': True,
        'can_update': user_has_object_right(user, workspace, object_key, 'update'),
        'can_delete': user_has_object_right(user, workspace, object_key, 'delete'),
        'can_manage_sharing': user_can_manage_record_sharing(user, workspace, record),
        'field_rights': get_user_field_rights(user, workspace, object_key),
        'activity': {
            'can_create': user_has_object_right(user, workspace, 'activity', 'create'),
            'can_read': user_has_object_right(user, workspace, 'activity', 'read'),
            'can_update': user_has_object_right(user, workspace, 'activity', 'update'),
            'can_delete': user_has_object_right(user, workspace, 'activity', 'delete'),
            'field_rights': get_user_field_rights(user, workspace, 'activity'),
        },
    }
    if object_key in ('lead', 'deal'):
        cap = get_lead_conversion_capability(user, workspace)
        permissions_payload['conversion_available'] = cap['conversion_available']
        permissions_payload['can_convert_lead'] = cap['can_convert_lead']

    return {
        'record': serialize_crm_record(
            record,
            object_key,
            include_detail=True,
            user=user,
            workspace=workspace,
        ),
        'permissions': permissions_payload,
    }


def create_crm_record(workspace, user, object_key: str, payload: dict) -> dict:
    """Validate and create a new S2.1 CRM record with audit logging."""
    ensure_object_permission(user, workspace, object_key, 'create')
    _ensure_writable_fields(user, workspace, object_key, payload, is_create=True)
    user_tz = getattr(user, 'timezone', 'Africa/Accra') or 'Africa/Accra'
    visibility, shared_role, _ = _resolve_sharing_fields(
        workspace,
        payload,
        existing=None,
        user=user,
    )

    with transaction.atomic():
        if object_key == 'account':
            name = _parse_required_str(payload, 'name', label='Company name', max_length=255)
            city = _parse_optional_str(payload, 'city', label='City', max_length=120)
            phone = _parse_optional_str(payload, 'phone', label='Phone', max_length=64)
            email = _parse_optional_email(payload, 'email')
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)
            from .duplicate_service import (
                find_exact_duplicates,
                merge_incoming_into_survivors,
                scan_fuzzy_duplicates_for_record,
            )
            exact_matches = find_exact_duplicates(workspace, 'account', email=email, phone=phone)
            if exact_matches:
                survivor, changed_fields, merge_info = merge_incoming_into_survivors(
                    workspace,
                    user,
                    'account',
                    exact_matches,
                    {
                        'name': name,
                        'city': city,
                        'phone': phone,
                        'email': email,
                        'notes': notes,
                        'visibility': visibility,
                        'owner_id': user.id,
                        'shared_role_id': shared_role.id if shared_role else None,
                    },
                    mode='auto_exact_create',
                )
                fresh = _build_base_queryset(workspace, 'account', user=user).get(pk=survivor.pk)
                if changed_fields:
                    from .automation_service import trigger_record_automations
                    trigger_record_automations(
                        workspace,
                        'account',
                        fresh,
                        'updated',
                        changed_fields=set(changed_fields),
                        previous_values={},
                    )
                return {
                    'record': serialize_crm_record(
                        fresh,
                        'account',
                        include_detail=True,
                        user=user,
                        workspace=workspace,
                    ),
                    'merged': True,
                    'merge_info': merge_info,
                    'message': (
                        f'Matched existing Account {merge_info["survivor_code"]} and auto-merged '
                        f'({", ".join(merge_info["match_reasons"])}).'
                    ),
                }
            record = Account.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                name=name,
                city=city,
                phone=phone,
                email=email,
                notes=notes,
            )
            scan_fuzzy_duplicates_for_record(workspace, 'account', record, actor_user=user)

        elif object_key == 'contact':
            name = _parse_required_str(
                payload,
                'name',
                label=_get_contact_screen_label(workspace) + ' name',
                max_length=255,
            )
            account, _ = _resolve_account(workspace, payload, user=user)
            title = _parse_optional_str(payload, 'title', label='Title', max_length=150)
            email = _parse_optional_email(payload, 'email')
            phone = _parse_optional_str(payload, 'phone', label='Phone', max_length=64)
            sms_consent = _parse_bool(
                payload.get('sms_consent'),
                field_name='SMS consent',
                default=False,
            )
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)
            from .duplicate_service import (
                find_exact_duplicates,
                merge_incoming_into_survivors,
                scan_fuzzy_duplicates_for_record,
            )
            exact_matches = find_exact_duplicates(workspace, 'contact', email=email, phone=phone)
            if exact_matches:
                survivor, changed_fields, merge_info = merge_incoming_into_survivors(
                    workspace,
                    user,
                    'contact',
                    exact_matches,
                    {
                        'name': name,
                        'title': title,
                        'email': email,
                        'phone': phone,
                        'sms_consent': sms_consent,
                        'notes': notes,
                        'account_id': account.id if account else None,
                        'visibility': visibility,
                        'owner_id': user.id,
                        'shared_role_id': shared_role.id if shared_role else None,
                    },
                    mode='auto_exact_create',
                )
                fresh = _build_base_queryset(workspace, 'contact', user=user).get(pk=survivor.pk)
                if changed_fields:
                    from .automation_service import trigger_record_automations
                    trigger_record_automations(
                        workspace,
                        'contact',
                        fresh,
                        'updated',
                        changed_fields=set(changed_fields),
                        previous_values={},
                    )
                return {
                    'record': serialize_crm_record(
                        fresh,
                        'contact',
                        include_detail=True,
                        user=user,
                        workspace=workspace,
                    ),
                    'merged': True,
                    'merge_info': merge_info,
                    'message': (
                        f'Matched existing {_get_contact_screen_label(workspace)} '
                        f'{merge_info["survivor_code"]} and auto-merged '
                        f'({", ".join(merge_info["match_reasons"])}).'
                    ),
                }
            record = Contact.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                account=account,
                name=name,
                title=title,
                email=email,
                phone=phone,
                sms_consent=sms_consent,
                notes=notes,
            )
            scan_fuzzy_duplicates_for_record(workspace, 'contact', record, actor_user=user)

        elif object_key == 'lead':
            name = _parse_required_str(payload, 'name', label='Lead name', max_length=255)
            raw_status = payload.get('status')
            if raw_status is not None and str(raw_status).strip().lower() != Lead.STATUS_OPEN:
                raise CrmDomainError(
                    'New leads start as open. Use lead conversion to convert a lead.',
                    status_code=400,
                )
            record = Lead.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                name=name,
                company=_parse_optional_str(payload, 'company', label='Company', max_length=255),
                email=_parse_optional_email(payload, 'email'),
                phone=_parse_optional_str(payload, 'phone', label='Phone', max_length=64),
                sms_consent=_parse_bool(
                    payload.get('sms_consent'),
                    field_name='SMS consent',
                    default=False,
                ),
                status=Lead.STATUS_OPEN,
                lead_score=_parse_int_range(
                    payload.get('lead_score'),
                    field_name='Lead score',
                    min_val=0,
                    max_val=100,
                    allow_null=True,
                ),
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
            )

        elif object_key == 'deal':
            title = _parse_required_str(payload, 'title', 'name', label='Deal title', max_length=255)
            account, contact = _resolve_account_and_contact_pair(workspace, payload, user=user)
            stage_obj = resolve_deal_stage(
                workspace,
                payload.get('stage'),
                pipeline_id=payload.get('pipeline_id'),
                stage_id=_first_present(payload, 'stage_id', 'pipeline_stage_id'),
                allow_default=True,
            )
            amount = _parse_decimal(
                payload.get('amount'),
                field_name='Amount',
                allow_null=False,
                default=Decimal('0.00'),
            )
            if stage_obj.outcome in (PipelineStage.OUTCOME_WON, PipelineStage.OUTCOME_LOST):
                closed_at = (
                    _parse_datetime_value(
                        payload.get('closed_at'),
                        field_name='Closed at',
                        user_timezone=getattr(user, 'timezone', 'Africa/Accra') or 'Africa/Accra',
                        required=False,
                    )
                    or timezone.now()
                )
                close_reason = _parse_optional_str(
                    payload,
                    'close_reason',
                    label='Close reason',
                    max_length=255,
                )
            else:
                closed_at = None
                close_reason = ''
            record = Deal.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                pipeline=stage_obj.pipeline,
                pipeline_stage=stage_obj,
                title=title,
                account=account,
                contact=contact,
                amount=amount,
                stage=stage_obj.name,
                target_close_date=_parse_optional_date(
                    payload.get('target_close_date'),
                    field_name='Target close date',
                ),
                closed_at=closed_at,
                close_reason=close_reason,
                win_probability=_parse_int_range(
                    payload.get('win_probability'),
                    field_name='Win probability',
                    min_val=0,
                    max_val=100,
                    allow_null=True,
                ),
                estimated_margin=_parse_decimal(
                    payload.get('estimated_margin'),
                    field_name='Estimated margin',
                    allow_null=True,
                ),
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
            )

        elif object_key == 'job':
            title = _parse_required_str(payload, 'title', 'name', label='Job title', max_length=255)
            account, contact = _resolve_account_and_contact_pair(workspace, payload, user=user)
            if account is None and contact is None:
                contact_label = _get_contact_screen_label(workspace)
                raise CrmDomainError(
                    f'A Job must link to an Account or a {contact_label}.',
                    status_code=400,
                )
            status = _validate_choice(
                payload.get('status', 'Pending'),
                Job.DEFAULT_STATUSES,
                field_name='Status',
            )
            assignee = _resolve_assignee(workspace, payload)
            record = Job.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                title=title,
                status=status,
                assignee=assignee,
                due_date=_parse_optional_date(payload.get('due_date'), field_name='Due date'),
                account=account,
                contact=contact,
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
            )

        elif object_key == 'appointment':
            contact_label = _get_contact_screen_label(workspace)
            contact, _ = _resolve_contact(workspace, payload, user=user)
            if contact is None:
                raise CrmDomainError(
                    f'An Appointment must link to a {contact_label}.',
                    status_code=400,
                )
            raw_title = _first_present(payload, 'title', 'name')
            if isinstance(raw_title, str) and raw_title.strip():
                title = _parse_required_str(payload, 'title', 'name', label='Title', max_length=255)
            elif raw_title is not None and not isinstance(raw_title, str):
                raise CrmDomainError('Title must be text.', status_code=400)
            else:
                title = f'Appointment with {contact.name}'
            scheduled_at = _parse_datetime_value(
                _first_present(payload, 'scheduled_at', 'time'),
                field_name='Appointment time',
                user_timezone=user_tz,
                required=True,
            )
            status = _validate_choice(
                payload.get('status', 'Scheduled'),
                Appointment.DEFAULT_STATUSES,
                field_name='Status',
            )
            assignee = _resolve_assignee(workspace, payload)
            record = Appointment.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                title=title,
                scheduled_at=scheduled_at,
                status=status,
                assignee=assignee,
                contact=contact,
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
            )

        elif object_key == 'visit':
            _reject_forbidden_visit_fields(payload)
            contact_label = _get_contact_screen_label(workspace)
            contact, _ = _resolve_contact(workspace, payload, user=user)
            if contact is None:
                raise CrmDomainError(
                    f'A Visit must link to a {contact_label}.',
                    status_code=400,
                )
            visited_at = _parse_datetime_value(
                _first_present(payload, 'date', 'visited_at'),
                field_name='Visit date',
                user_timezone=user_tz,
                required=True,
            )
            reason = _parse_required_str(payload, 'reason', label='Reason', max_length=255)
            assignee = _resolve_assignee(workspace, payload)
            record = Visit.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                contact=contact,
                date=visited_at,
                reason=reason,
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                follow_up=_parse_optional_str(
                    payload,
                    'follow_up',
                    label='Follow-up',
                    preserve_newlines=True,
                ),
                assignee=assignee,
            )

        elif object_key == 'ticket':
            ensure_workspace_ticket_statuses(workspace, require_enabled=True)
            title = _parse_required_str(
                payload,
                'title',
                'subject',
                label='Ticket title',
                max_length=255,
            )
            account, contact = _resolve_account_and_contact_pair(workspace, payload, user=user)
            status_obj = resolve_ticket_status(
                workspace,
                payload.get('status'),
                status_id=payload.get('ticket_status_id'),
                allow_default=True,
            )
            priority = _validate_choice(
                payload.get('priority', 'Normal'),
                Ticket.DEFAULT_PRIORITIES,
                field_name='Priority',
            )
            raw_sentiment = str(payload.get('sentiment') or '').strip()
            sentiment = (
                _validate_choice(
                    raw_sentiment,
                    Ticket.SENTIMENT_CHOICES,
                    field_name='Sentiment',
                )
                if raw_sentiment
                else ''
            )
            assignee = _resolve_assignee(workspace, payload)
            record = Ticket.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                title=title,
                ticket_status=status_obj,
                status=status_obj.name,
                priority=priority,
                sentiment=sentiment,
                account=account,
                contact=contact,
                assignee=assignee,
                description=_parse_optional_str(
                    payload,
                    'description',
                    'notes',
                    label='Description',
                    preserve_newlines=True,
                ),
            )

        elif object_key == 'campaign':
            name = _parse_required_str(payload, 'name', 'title', label='Campaign name', max_length=255)
            channel = normalize_campaign_channel(payload.get('channel'))
            status = normalize_campaign_status(
                payload.get('status', Campaign.STATUS_DRAFT),
                allow_sent=False,
            )
            start_date = _parse_optional_date(
                _first_present(payload, 'start_date', 'start'),
                field_name='Start date',
            )
            end_date = _parse_optional_date(
                _first_present(payload, 'end_date', 'end'),
                field_name='End date',
            )
            validate_campaign_dates(start_date, end_date)
            subject = _parse_optional_str(payload, 'subject', label='Subject', max_length=255)
            message_body = _parse_optional_str(
                payload,
                'message_body',
                'message',
                'body',
                label='Message body',
                preserve_newlines=True,
            )
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)
            campaign_owner = _resolve_owner(workspace, payload, default_user=user)
            record = Campaign.objects.create(
                workspace=workspace,
                owner=campaign_owner,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                name=name,
                channel=channel,
                status=status,
                start_date=start_date,
                end_date=end_date,
                subject=subject,
                message_body=message_body,
                notes=notes,
            )
            raw_members = payload.get('members')
            if raw_members is not None:
                if not isinstance(raw_members, list):
                    raise CrmDomainError('Campaign members must be a list.', status_code=400)
                if raw_members:
                    attach_members_to_campaign(
                        campaign=record,
                        workspace=workspace,
                        user=user,
                        specs=raw_members,
                        raise_on_duplicate=False,
                        audit_members=False,
                    )

        elif object_key == 'product':
            name = _parse_required_str(payload, 'name', label='Product name', max_length=255)
            sku = _parse_optional_str(payload, 'sku', label='SKU', max_length=80)
            if sku and Product.objects.filter(workspace=workspace, sku__iexact=sku).exists():
                raise CrmDomainError(
                    f'A Product with SKU "{sku}" already exists in this workspace.',
                    status_code=400,
                )
            unit_price = _parse_decimal(
                payload.get('unit_price'),
                field_name='Unit price',
                allow_null=False,
                default=Decimal('0.00'),
            )
            record = Product.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                name=name,
                sku=sku,
                unit_price=unit_price,
                description=_parse_optional_str(
                    payload,
                    'description',
                    label='Description',
                    preserve_newlines=True,
                ),
                is_active=_parse_bool(
                    payload.get('is_active'),
                    field_name='Active',
                    default=True,
                ),
            )

        elif object_key == 'line_item':
            deal_id = _parse_fk_id(payload.get('deal_id'), field_name='Deal')
            invoice_id = _parse_fk_id(payload.get('invoice_id'), field_name='Invoice')
            contract_id = _parse_fk_id(payload.get('contract_id'), field_name='Contract')
            if sum(bool(x) for x in (deal_id, invoice_id, contract_id)) != 1:
                raise CrmDomainError(
                    'A Line item must belong to either one Deal, one Invoice, or one Contract.',
                    status_code=400,
                )
            parent_deal = None
            parent_invoice = None
            parent_contract = None
            if deal_id is not None:
                ensure_object_permission(user, workspace, 'deal', 'update')
                parent_deal = Deal.objects.filter(workspace=workspace, id=deal_id).first()
                if parent_deal is None or not user_can_see_record(user, workspace, parent_deal):
                    raise CrmDomainError('Selected Deal was not found in this workspace.', status_code=404)
                next_pos = LineItem.objects.filter(workspace=workspace, deal=parent_deal).count() + 1
            elif invoice_id is not None:
                ensure_object_permission(user, workspace, 'invoice', 'update')
                parent_invoice = (
                    Invoice.objects.select_for_update()
                    .filter(workspace=workspace, id=invoice_id)
                    .first()
                )
                if parent_invoice is None or not user_can_see_record(user, workspace, parent_invoice):
                    raise CrmDomainError('Selected Invoice was not found in this workspace.', status_code=404)
                assert_invoice_editable_for_lines(parent_invoice, action_label='add line items')
                next_pos = LineItem.objects.filter(workspace=workspace, invoice=parent_invoice).count() + 1
            else:
                ensure_object_permission(user, workspace, 'contract', 'update')
                parent_contract = (
                    Contract.objects.select_for_update()
                    .filter(workspace=workspace, id=contract_id)
                    .first()
                )
                if parent_contract is None or not user_can_see_record(user, workspace, parent_contract):
                    raise CrmDomainError('Selected Contract was not found in this workspace.', status_code=404)
                next_pos = LineItem.objects.filter(workspace=workspace, contract=parent_contract).count() + 1

            line_vals = prepare_line_item_values(
                workspace,
                user,
                payload,
                is_invoice_line=(parent_invoice is not None),
            )
            record = LineItem.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                deal=parent_deal,
                invoice=parent_invoice,
                contract=parent_contract,
                position=next_pos,
                **line_vals,
            )
            if parent_deal is not None:
                recalculate_deal_amount(parent_deal, user=user)
            elif parent_invoice is not None:
                recalculate_invoice_totals_and_status(
                    parent_invoice,
                    user=user,
                    recompute_lines=True,
                    sync_payment_status=False,
                )

        elif object_key == 'invoice':
            ensure_workspace_invoice_statuses(workspace, require_enabled=True)
            account, contact = _resolve_account_and_contact_pair(workspace, payload, user=user)
            source_deal_id = _parse_fk_id(payload.get('source_deal_id'), field_name='Source deal')
            source_deal = None
            if source_deal_id is not None:
                source_deal = Deal.objects.filter(workspace=workspace, id=source_deal_id).first()
                if source_deal is None or not user_can_see_record(user, workspace, source_deal):
                    raise CrmDomainError('Selected Deal was not found in this workspace.', status_code=404)

            today = timezone.localdate()
            issue_date = (
                _parse_optional_date(payload.get('issue_date'), field_name='Issue date')
                or today
            )
            due_date = (
                _parse_optional_date(payload.get('due_date'), field_name='Due date')
                or (issue_date + timedelta(days=14))
            )
            if due_date < issue_date:
                raise CrmDomainError('Due date cannot be earlier than issue date.', status_code=400)

            raw_number = _parse_optional_str(payload, 'invoice_number', label='Invoice #', max_length=64)
            invoice_number = raw_number or generate_next_invoice_number(workspace, year=issue_date.year)
            if Invoice.objects.filter(workspace=workspace, invoice_number__iexact=invoice_number).exists():
                raise CrmDomainError(
                    f'Invoice number "{invoice_number}" already exists in this workspace.',
                    status_code=400,
                )

            status_obj = resolve_invoice_status(
                workspace,
                payload.get('status'),
                status_id=payload.get('invoice_status_id'),
                allow_default=True,
                prefer_category=InvoiceStatus.CATEGORY_DRAFT,
            )
            if status_obj.category in (
                InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                InvoiceStatus.CATEGORY_PAID,
            ):
                raise CrmDomainError(
                    'Create the invoice as Draft or Issued first, then record payments to mark it paid.',
                    status_code=400,
                )

            manual_total = _parse_decimal(
                _first_present(payload, 'total_amount', 'subtotal'),
                field_name='Total (GHS)',
                allow_null=False,
                default=Decimal('0.00'),
            )
            raw_lines = payload.get('line_items')
            if status_obj.category == InvoiceStatus.CATEGORY_ISSUED:
                has_lines = isinstance(raw_lines, list) and len(raw_lines) > 0
                if not has_lines and manual_total <= Decimal('0.00'):
                    raise CrmDomainError(
                        'Add at least one line item or positive total before issuing an invoice.',
                        status_code=400,
                    )

            now = timezone.now()
            record = Invoice.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                invoice_number=invoice_number,
                account=account,
                contact=contact,
                source_deal=source_deal,
                issue_date=issue_date,
                due_date=due_date,
                invoice_status=status_obj,
                status=status_obj.name,
                subtotal=manual_total,
                total_amount=manual_total,
                amount_paid=Decimal('0.00'),
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                issued_at=now if status_obj.category == InvoiceStatus.CATEGORY_ISSUED else None,
                voided_at=now if status_obj.category == InvoiceStatus.CATEGORY_VOID else None,
            )
            if raw_lines is not None:
                replace_invoice_line_items(record, workspace, user, raw_lines, is_create=True)
            if status_obj.category == InvoiceStatus.CATEGORY_ISSUED:
                deduct_stock_for_invoice(record, user)

        elif object_key == 'payment':
            reject_forbidden_card_fields(payload)
            ensure_workspace_invoice_statuses(workspace, require_enabled=True)
            invoice_id = _parse_fk_id(_first_present(payload, 'invoice_id', 'invoice'), field_name='Invoice')
            if invoice_id is None:
                raise CrmDomainError('Invoice is required.', status_code=400)
            invoice = (
                Invoice.objects.select_for_update(of=('self',))
                .select_related('invoice_status')
                .filter(workspace=workspace, id=invoice_id)
                .first()
            )
            if invoice is None or not user_can_see_record(user, workspace, invoice):
                raise CrmDomainError('Selected Invoice was not found in this workspace.', status_code=404)

            if invoice.status_category == InvoiceStatus.CATEGORY_DRAFT:
                raise CrmDomainError(
                    'Cannot record a payment against a Draft invoice. Issue the invoice first.',
                    status_code=409,
                )
            if invoice.status_category == InvoiceStatus.CATEGORY_VOID:
                raise CrmDomainError(
                    'Cannot record a payment against a Void invoice.',
                    status_code=409,
                )

            amount = _parse_decimal(
                payload.get('amount'),
                field_name='Amount (GHS)',
                allow_null=False,
            )
            if amount <= Decimal('0.00'):
                raise CrmDomainError('Payment amount must be greater than zero.', status_code=400)

            pay_status = _validate_choice(
                payload.get('status', Payment.STATUS_RECORDED),
                Payment.DEFAULT_STATUSES,
                field_name='Status',
            )
            if pay_status == Payment.STATUS_RECORDED and amount > invoice.balance_due:
                raise CrmDomainError(
                    f'Payment of GHS {amount:.2f} exceeds remaining unpaid balance of GHS {invoice.balance_due:.2f}.',
                    status_code=400,
                )

            payment_date = (
                _parse_optional_date(payload.get('payment_date'), field_name='Payment date')
                or timezone.localdate()
            )
            method = (
                _parse_optional_str(payload, 'method', label='Payment method', max_length=64)
                or 'Bank Transfer'
            )
            record = Payment.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                invoice=invoice,
                amount=amount,
                payment_date=payment_date,
                method=method,
                status=pay_status,
                reference=_parse_optional_str(payload, 'reference', label='Reference', max_length=120),
                notes=_parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
            )
            recalculate_invoice_totals_and_status(
                invoice,
                user=user,
                recompute_lines=False,
                sync_payment_status=True,
            )

        elif object_key == 'contract':
            contact_label = _get_contact_screen_label(workspace)
            title = _parse_required_str(payload, 'title', 'name', label='Title', max_length=255)
            account, contact = _resolve_account_and_contact_pair(workspace, payload, user=user)
            if account is None:
                raise CrmDomainError('Account is required for a Contract.', status_code=400)
            if contact is None:
                raise CrmDomainError(f'{contact_label} is required for a Contract.', status_code=400)
            if contact.account_id is not None and contact.account_id != account.id:
                raise CrmDomainError(
                    f'Selected {contact_label} belongs to {contact.account.name}, not {account.name}.',
                    status_code=400,
                )

            source_deal_id = _parse_fk_id(payload.get('source_deal_id'), field_name='Source deal')
            source_deal = None
            if source_deal_id is not None:
                source_deal = Deal.objects.filter(workspace=workspace, id=source_deal_id).first()
                if source_deal is None or not user_can_see_record(user, workspace, source_deal):
                    raise CrmDomainError('Selected Deal was not found in this workspace.', status_code=404)

            status = _validate_choice(
                payload.get('status', Contract.STATUS_DRAFT),
                Contract.DEFAULT_STATUSES,
                field_name='Status',
            )
            start_date = _parse_optional_date(payload.get('start_date'), field_name='Start date')
            if start_date is None:
                raise CrmDomainError('Start date is required.', status_code=400)
            end_date = _parse_optional_date(payload.get('end_date'), field_name='End date')
            if end_date is None:
                raise CrmDomainError('End date is required.', status_code=400)
            if end_date < start_date:
                raise CrmDomainError('End date cannot be earlier than start date.', status_code=400)
            renewal_date = _parse_optional_date(payload.get('renewal_date'), field_name='Renewal date')
            value = _parse_decimal(
                payload.get('value'),
                field_name='Value (GHS)',
                allow_null=False,
                default=Decimal('0.00'),
            )
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)

            record = Contract.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                title=title,
                account=account,
                contact=contact,
                source_deal=source_deal,
                status=status,
                start_date=start_date,
                end_date=end_date,
                renewal_date=renewal_date,
                value=value,
                notes=notes,
            )
            raw_lines = payload.get('line_items')
            if raw_lines is not None:
                replace_contract_line_items(record, workspace, user, raw_lines, is_create=True)

        elif object_key == 'policy':
            _reject_forbidden_policy_fields(payload)
            contact_label = _get_contact_screen_label(workspace)
            prod_id = _parse_fk_id(_first_present(payload, 'product_id', 'product'), field_name='Product')
            product = None
            if prod_id is not None:
                product = Product.objects.filter(workspace=workspace, id=prod_id).first()
                if product is None or not user_can_see_record(user, workspace, product):
                    raise CrmDomainError('Selected Product was not found in this workspace.', status_code=404)
            raw_prod_name = _parse_optional_str(payload, 'product_name', label='Finance product', max_length=255)
            product_name = raw_prod_name or (product.name if product is not None else '')
            if not product_name:
                raise CrmDomainError('Finance product is required.', status_code=400)
            product_sku = product.sku if product is not None else ''

            account, contact = _resolve_account_and_contact_pair(workspace, payload, user=user)
            if account is None and contact is None:
                raise CrmDomainError(
                    f'Link the Policy to an Account or {contact_label}.',
                    status_code=400,
                )
            if (
                account is not None
                and contact is not None
                and contact.account_id is not None
                and contact.account_id != account.id
            ):
                raise CrmDomainError(
                    f'Selected {contact_label} belongs to {contact.account.name}, not {account.name}.',
                    status_code=400,
                )

            raw_premium = payload.get('premium')
            if raw_premium is None or raw_premium == '':
                raise CrmDomainError('Premium (GHS) is required.', status_code=400)
            premium = _parse_decimal(
                raw_premium,
                field_name='Premium (GHS)',
                allow_null=False,
            )
            if premium < Decimal('0.00'):
                raise CrmDomainError('Premium (GHS) cannot be negative.', status_code=400)

            status = _validate_choice(
                payload.get('status', Policy.STATUS_ACTIVE),
                Policy.DEFAULT_STATUSES,
                field_name='Status',
            )
            renewal_date = _parse_optional_date(
                _first_present(payload, 'renewal_date', 'renewal'),
                field_name='Renewal date',
            )
            if renewal_date is None:
                raise CrmDomainError('Renewal date is required.', status_code=400)
            policy_number = _parse_optional_str(payload, 'policy_number', label='Policy number', max_length=80)
            title = _parse_optional_str(payload, 'title', label='Schedule title', max_length=255)
            carrier = _parse_optional_str(payload, 'carrier', label='Carrier', max_length=160)
            billing_frequency = _parse_optional_str(payload, 'billing_frequency', label='Billing frequency', max_length=40)
            raw_coverage = payload.get('coverage_amount')
            coverage_amount = (
                _parse_decimal(raw_coverage, field_name='Coverage amount (GHS)', allow_null=True)
                if raw_coverage not in (None, '')
                else None
            )
            if coverage_amount is not None and coverage_amount < Decimal('0.00'):
                raise CrmDomainError('Coverage amount (GHS) cannot be negative.', status_code=400)
            effective_date = _parse_optional_date(payload.get('effective_date'), field_name='Effective date')
            expiry_date = _parse_optional_date(payload.get('expiry_date'), field_name='Expiry date')
            beneficiary_summary = _parse_optional_str(
                payload, 'beneficiary_summary', label='Beneficiary summary', preserve_newlines=True
            )
            claims_notes = _parse_optional_str(
                payload, 'claims_notes', label='Claims notes', preserve_newlines=True
            )
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)

            record = Policy.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                policy_number=policy_number,
                title=title,
                product=product,
                product_name=product_name,
                product_sku=product_sku,
                carrier=carrier,
                account=account,
                contact=contact,
                premium=premium,
                billing_frequency=billing_frequency,
                coverage_amount=coverage_amount,
                effective_date=effective_date,
                expiry_date=expiry_date,
                status=status,
                renewal_date=renewal_date,
                beneficiary_summary=beneficiary_summary,
                claims_notes=claims_notes,
                notes=notes,
            )

        elif object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
            from .pack_object_service import (
                _receive_purchase_locked,
                build_pack_record_values_for_create,
                replace_purchase_line_items,
            )

            field_vals, raw_lines = build_pack_record_values_for_create(
                object_key, workspace, user, payload
            )
            initial_status = field_vals.get('status') if object_key == 'purchase' else None
            if object_key == 'purchase' and initial_status == Purchase.STATUS_RECEIVED:
                field_vals['status'] = Purchase.STATUS_DRAFT
            record = CRM_MODELS_BY_KEY[object_key].objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                **field_vals,
            )
            if object_key == 'purchase' and raw_lines:
                lines_total = replace_purchase_line_items(
                    record, workspace, user, raw_lines, is_create=True
                )
                record.total_amount = lines_total
                record.save(update_fields=['total_amount', 'updated_at'])
            if object_key == 'purchase' and initial_status == Purchase.STATUS_RECEIVED:
                _receive_purchase_locked(record, workspace, user)

        elif object_key == 'activity':
            raw_type = _first_present(payload, 'activity_type', 'type')
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise CrmDomainError('Activity type is required.', status_code=400)
            act_type = raw_type.strip().lower()
            allowed_manual_types = Activity.VALID_SPRINT2_TYPES + (Activity.TYPE_WHATSAPP,)
            if act_type not in allowed_manual_types:
                raise CrmDomainError(
                    'Activity type must be note, task, call, meeting, or whatsapp.',
                    status_code=400,
                )
            summary = _parse_required_str(
                payload,
                'summary',
                'text',
                'body',
                'notes',
                label='Summary',
                max_length=4000,
            )
            target_type, target_id, _target_record = _resolve_activity_target(
                workspace,
                user,
                _first_present(payload, 'target_object_type', 'record_type', 'object_type'),
                _first_present(payload, 'target_object_id', 'record_id', 'object_id'),
            )
            due_at = _parse_datetime_value(
                _first_present(payload, 'due_at', 'due_date'),
                field_name='Due date/time',
                user_timezone=user_tz,
                required=False,
            )
            is_completed = _parse_bool(
                _first_present(payload, 'is_completed', 'done'),
                field_name='Completed',
                default=False,
            )
            assignee = _resolve_assignee(workspace, payload)

            extra_fields: dict = {}
            if act_type == Activity.TYPE_CALL:
                raw_ch = str(payload.get('call_channel') or 'phone').strip().lower()
                if raw_ch not in ('phone', 'whatsapp'):
                    raise CrmDomainError('Call channel must be phone or whatsapp.', status_code=400)
                raw_dir = str(payload.get('call_direction') or '').strip().lower()
                if raw_dir and raw_dir not in ('inbound', 'outbound'):
                    raise CrmDomainError('Call direction must be inbound or outbound.', status_code=400)
                raw_status = str(payload.get('call_status') or '').strip().lower()[:32]
                raw_dur = payload.get('call_duration_seconds')
                dur_val = None
                if raw_dur not in (None, ''):
                    try:
                        dur_val = int(raw_dur)
                    except (TypeError, ValueError) as exc:
                        raise CrmDomainError('Call duration must be a whole number of seconds.', status_code=400) from exc
                    if dur_val < 0:
                        raise CrmDomainError('Call duration cannot be negative.', status_code=400)
                extra_fields.update(
                    {
                        'call_channel': raw_ch,
                        'call_direction': raw_dir,
                        'call_status': raw_status,
                        'call_duration_seconds': dur_val,
                    }
                )
            elif act_type == Activity.TYPE_WHATSAPP:
                raw_dir = str(payload.get('whatsapp_direction') or '').strip().lower()
                if raw_dir and raw_dir not in ('inbound', 'outbound'):
                    raise CrmDomainError('WhatsApp direction must be inbound or outbound.', status_code=400)
                extra_fields.update(
                    {
                        'whatsapp_direction': raw_dir,
                        'whatsapp_from_phone': str(payload.get('whatsapp_from_phone') or '').strip()[:64],
                        'whatsapp_to_phone': str(payload.get('whatsapp_to_phone') or '').strip()[:64],
                        'whatsapp_body': str(payload.get('whatsapp_body') or summary).strip(),
                        'whatsapp_media_type': 'text',
                        'whatsapp_status': 'manual',
                        'whatsapp_is_synced': False,
                    }
                )

            raw_audio_id = payload.get('audio_file_id')
            if raw_audio_id not in (None, ''):
                audio_id = _parse_fk_id(raw_audio_id, field_name='audio_file_id')
                audio_obj = FileAttachment.objects.filter(
                    workspace=workspace,
                    id=audio_id,
                    target_object_type=target_type,
                    target_object_id=target_id,
                ).first()
                if audio_obj is None or not (audio_obj.mime_type or '').lower().startswith('audio/'):
                    raise CrmDomainError('Attached audio file must be a valid audio/* file on this record.', status_code=400)
                extra_fields['audio_file'] = audio_obj
                if act_type == Activity.TYPE_WHATSAPP:
                    extra_fields['whatsapp_media_type'] = 'audio'

            record = Activity.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=visibility,
                shared_role=shared_role,
                activity_type=act_type,
                target_object_type=target_type,
                target_object_id=target_id,
                summary=summary,
                due_at=due_at,
                is_completed=is_completed,
                assignee=assignee,
                **extra_fields,
            )

        record_label = get_record_label(record, object_key)
        record_audit_event(
            workspace=workspace,
            object_type=object_key,
            object_id=record.id,
            record_label=record_label,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=record_label,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=record,
        )

    fresh = _build_base_queryset(workspace, object_key, user=user).get(pk=record.pk)
    from .automation_service import trigger_record_automations

    trigger_record_automations(workspace, object_key, fresh, 'created')
    return {
        'record': serialize_crm_record(
            fresh,
            object_key,
            include_detail=True,
            user=user,
            workspace=workspace,
        ),
        'message': f'{OBJECTS_BY_KEY[object_key].label} created.',
    }


def _apply_field_update(record, field_name: str, new_value, changes: list[tuple[str, object, object]]) -> None:
    old_value = getattr(record, field_name)
    if old_value == new_value:
        return
    old_display = _format_audit_field_value(old_value)
    new_display = _format_audit_field_value(new_value)
    setattr(record, field_name, new_value)
    if old_display != new_display:
        changes.append((field_name, old_display, new_display))


def update_crm_record(workspace, user, object_key: str, record_id: int, payload: dict) -> dict:
    """Validate and update a CRM record with per-field audit logging."""
    ensure_object_permission(user, workspace, object_key, 'update')
    _ensure_writable_fields(user, workspace, object_key, payload, is_create=False)
    user_tz = getattr(user, 'timezone', 'Africa/Accra') or 'Africa/Accra'
    model_cls = CRM_MODELS_BY_KEY[object_key]

    with transaction.atomic():
        record = (
            model_cls.objects.select_for_update(of=('self',))
            .select_related('shared_role')
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if record is None or not user_can_see_record(user, workspace, record):
            raise CrmDomainError(f'{OBJECTS_BY_KEY[object_key].label} not found.', status_code=404)

        changes: list[tuple[str, object, object]] = []
        link_synced = False

        if _has_any_key(payload, 'visibility', 'shared_role_id', 'shared_role'):
            next_visibility, next_shared_role, _ = _resolve_sharing_fields(
                workspace,
                payload,
                existing=record,
                user=user,
            )
            _apply_field_update(record, 'visibility', next_visibility, changes)
            _apply_field_update(record, 'shared_role', next_shared_role, changes)

        if object_key == 'account':
            if 'name' in payload:
                _apply_field_update(
                    record,
                    'name',
                    _parse_required_str(payload, 'name', label='Company name', max_length=255),
                    changes,
                )
            if 'city' in payload:
                _apply_field_update(
                    record,
                    'city',
                    _parse_optional_str(payload, 'city', label='City', max_length=120),
                    changes,
                )
            if 'phone' in payload:
                _apply_field_update(
                    record,
                    'phone',
                    _parse_optional_str(payload, 'phone', label='Phone', max_length=64),
                    changes,
                )
            if 'email' in payload:
                _apply_field_update(
                    record,
                    'email',
                    _parse_optional_email(payload, 'email'),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )

        elif object_key == 'contact':
            contact_label = _get_contact_screen_label(workspace)
            if 'name' in payload:
                _apply_field_update(
                    record,
                    'name',
                    _parse_required_str(
                        payload,
                        'name',
                        label=f'{contact_label} name',
                        max_length=255,
                    ),
                    changes,
                )
            if 'title' in payload:
                _apply_field_update(
                    record,
                    'title',
                    _parse_optional_str(payload, 'title', label='Title', max_length=150),
                    changes,
                )
            if 'phone' in payload:
                _apply_field_update(
                    record,
                    'phone',
                    _parse_optional_str(payload, 'phone', label='Phone', max_length=64),
                    changes,
                )
            if 'email' in payload:
                _apply_field_update(
                    record,
                    'email',
                    _parse_optional_email(payload, 'email'),
                    changes,
                )
            if 'sms_consent' in payload:
                _apply_field_update(
                    record,
                    'sms_consent',
                    _parse_bool(payload.get('sms_consent'), field_name='SMS consent'),
                    changes,
                )
            if 'lead_score' in payload:
                _apply_field_update(
                    record,
                    'lead_score',
                    _parse_int_range(
                        payload.get('lead_score'),
                        field_name='Lead score',
                        min_val=0,
                        max_val=100,
                        allow_null=True,
                    ),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )
            if _has_any_key(payload, 'account_id', 'account'):
                next_account, _ = _resolve_account(workspace, payload, existing=record, user=user)
                old_account_id = record.account_id
                next_account_id = next_account.id if next_account else None
                if old_account_id is not None and next_account_id != old_account_id:
                    has_paired_links = (
                        Deal.objects.filter(
                            workspace=workspace,
                            contact=record,
                            account_id=old_account_id,
                        ).exists()
                        or Job.objects.filter(
                            workspace=workspace,
                            contact=record,
                            account_id=old_account_id,
                        ).exists()
                        or Ticket.objects.filter(
                            workspace=workspace,
                            contact=record,
                            account_id=old_account_id,
                        ).exists()
                    )
                    if has_paired_links:
                        raise CrmDomainError(
                            f'Cannot change Account for this {contact_label} while linked Deals, Jobs, or Tickets pair them with {record.account.name}.',
                            status_code=409,
                        )
                _apply_field_update(record, 'account', next_account, changes)

        elif object_key == 'lead':
            is_converted = record.status == Lead.STATUS_CONVERTED
            next_name = (
                _parse_required_str(payload, 'name', label='Lead name', max_length=255)
                if 'name' in payload
                else record.name
            )
            next_company = (
                _parse_optional_str(payload, 'company', label='Company', max_length=255)
                if 'company' in payload
                else record.company
            )
            next_phone = (
                _parse_optional_str(payload, 'phone', label='Phone', max_length=64)
                if 'phone' in payload
                else record.phone
            )
            next_email = (
                _parse_optional_email(payload, 'email')
                if 'email' in payload
                else record.email
            )
            if is_converted and (
                next_name != record.name
                or next_company != record.company
                or next_phone != record.phone
                or next_email != record.email
            ):
                contact_label = _get_contact_screen_label(workspace)
                raise CrmDomainError(
                    f'Name, company, email, and phone stay with the Account and {contact_label} created from this converted lead.',
                    status_code=400,
                )
            if 'name' in payload:
                _apply_field_update(record, 'name', next_name, changes)
            if 'company' in payload:
                _apply_field_update(record, 'company', next_company, changes)
            if 'phone' in payload:
                _apply_field_update(record, 'phone', next_phone, changes)
            if 'email' in payload:
                _apply_field_update(record, 'email', next_email, changes)
            if 'sms_consent' in payload:
                _apply_field_update(
                    record,
                    'sms_consent',
                    _parse_bool(payload.get('sms_consent'), field_name='SMS consent'),
                    changes,
                )
            if 'lead_score' in payload:
                _apply_field_update(
                    record,
                    'lead_score',
                    _parse_int_range(
                        payload.get('lead_score'),
                        field_name='Lead score',
                        min_val=0,
                        max_val=100,
                        allow_null=True,
                    ),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )
            if 'status' in payload:
                requested = str(payload.get('status') or '').strip().lower()
                if requested != record.status:
                    raise CrmDomainError(
                        'Lead conversion status cannot be changed directly via edit.',
                        status_code=400,
                    )

        elif object_key == 'deal':
            if _has_any_key(payload, 'title', 'name'):
                _apply_field_update(
                    record,
                    'title',
                    _parse_required_str(payload, 'title', 'name', label='Deal title', max_length=255),
                    changes,
                )
            if _has_any_key(payload, 'stage', 'stage_id', 'pipeline_stage_id', 'pipeline_id'):
                has_explicit_stage = _has_any_key(payload, 'stage', 'stage_id', 'pipeline_stage_id')
                stage_obj = resolve_deal_stage(
                    workspace,
                    payload.get('stage'),
                    pipeline_id=payload.get('pipeline_id'),
                    stage_id=_first_present(payload, 'stage_id', 'pipeline_stage_id'),
                    allow_default=bool('pipeline_id' in payload and not has_explicit_stage),
                )
                if (
                    record.pipeline_id != stage_obj.pipeline_id
                    or record.pipeline_stage_id != stage_obj.id
                ):
                    record.pipeline = stage_obj.pipeline
                    record.pipeline_stage = stage_obj
                    link_synced = True
                _apply_field_update(
                    record,
                    'stage',
                    stage_obj.name,
                    changes,
                )
                target_outcome = stage_obj.outcome
            else:
                target_outcome = (
                    record.pipeline_stage.outcome
                    if record.pipeline_stage_id and record.pipeline_stage
                    else PipelineStage.STARTER_STAGE_OUTCOMES.get(
                        (record.stage or '').strip().lower(),
                        PipelineStage.OUTCOME_OPEN,
                    )
                )

            if target_outcome == PipelineStage.OUTCOME_OPEN:
                if record.closed_at is not None:
                    _apply_field_update(record, 'closed_at', None, changes)
                if record.close_reason:
                    _apply_field_update(record, 'close_reason', '', changes)
            else:
                if 'closed_at' in payload:
                    parsed_closed_at = _parse_datetime_value(
                        payload.get('closed_at'),
                        field_name='Closed at',
                        user_timezone=getattr(user, 'timezone', 'Africa/Accra') or 'Africa/Accra',
                        required=False,
                    )
                    _apply_field_update(
                        record,
                        'closed_at',
                        parsed_closed_at or timezone.now(),
                        changes,
                    )
                elif record.closed_at is None:
                    stage_changed = any(field == 'stage' for field, _, _ in changes)
                    if stage_changed:
                        _apply_field_update(record, 'closed_at', timezone.now(), changes)
                    else:
                        record.closed_at = timezone.now()
                        link_synced = True
                if 'close_reason' in payload:
                    _apply_field_update(
                        record,
                        'close_reason',
                        _parse_optional_str(
                            payload,
                            'close_reason',
                            label='Close reason',
                            max_length=255,
                        ),
                        changes,
                    )
            if 'amount' in payload:
                _apply_field_update(
                    record,
                    'amount',
                    _parse_decimal(
                        payload.get('amount'),
                        field_name='Amount',
                        allow_null=False,
                        default=Decimal('0.00'),
                    ),
                    changes,
                )
            if 'target_close_date' in payload:
                _apply_field_update(
                    record,
                    'target_close_date',
                    _parse_optional_date(
                        payload.get('target_close_date'),
                        field_name='Target close date',
                    ),
                    changes,
                )
            if 'win_probability' in payload:
                _apply_field_update(
                    record,
                    'win_probability',
                    _parse_int_range(
                        payload.get('win_probability'),
                        field_name='Win probability',
                        min_val=0,
                        max_val=100,
                        allow_null=True,
                    ),
                    changes,
                )
            if 'estimated_margin' in payload:
                _apply_field_update(
                    record,
                    'estimated_margin',
                    _parse_decimal(
                        payload.get('estimated_margin'),
                        field_name='Estimated margin',
                        allow_null=True,
                    ),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )
            if _has_any_key(payload, 'account_id', 'account', 'contact_id', 'contact'):
                next_account, next_contact = _resolve_account_and_contact_pair(
                    workspace,
                    payload,
                    existing=record,
                    user=user,
                )
                _apply_field_update(record, 'account', next_account, changes)
                _apply_field_update(record, 'contact', next_contact, changes)

        elif object_key == 'job':
            if _has_any_key(payload, 'title', 'name'):
                _apply_field_update(
                    record,
                    'title',
                    _parse_required_str(payload, 'title', 'name', label='Job title', max_length=255),
                    changes,
                )
            if 'status' in payload:
                _apply_field_update(
                    record,
                    'status',
                    _validate_choice(payload.get('status'), Job.DEFAULT_STATUSES, field_name='Status'),
                    changes,
                )
            if _has_any_key(payload, 'assignee_id', 'assignee'):
                _apply_field_update(
                    record,
                    'assignee',
                    _resolve_assignee(workspace, payload, existing=record),
                    changes,
                )
            if 'due_date' in payload:
                _apply_field_update(
                    record,
                    'due_date',
                    _parse_optional_date(payload.get('due_date'), field_name='Due date'),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )
            if _has_any_key(payload, 'account_id', 'account', 'contact_id', 'contact'):
                next_account, next_contact = _resolve_account_and_contact_pair(
                    workspace,
                    payload,
                    existing=record,
                    user=user,
                )
                if next_account is None and next_contact is None:
                    contact_label = _get_contact_screen_label(workspace)
                    raise CrmDomainError(
                        f'A Job must link to an Account or a {contact_label}.',
                        status_code=400,
                    )
                _apply_field_update(record, 'account', next_account, changes)
                _apply_field_update(record, 'contact', next_contact, changes)

        elif object_key == 'appointment':
            contact_label = _get_contact_screen_label(workspace)
            if _has_any_key(payload, 'title', 'name'):
                _apply_field_update(
                    record,
                    'title',
                    _parse_required_str(payload, 'title', 'name', label='Title', max_length=255),
                    changes,
                )
            if _has_any_key(payload, 'scheduled_at', 'time'):
                _apply_field_update(
                    record,
                    'scheduled_at',
                    _parse_datetime_value(
                        _first_present(payload, 'scheduled_at', 'time'),
                        field_name='Appointment time',
                        user_timezone=user_tz,
                        required=True,
                    ),
                    changes,
                )
            if 'status' in payload:
                _apply_field_update(
                    record,
                    'status',
                    _validate_choice(
                        payload.get('status'),
                        Appointment.DEFAULT_STATUSES,
                        field_name='Status',
                    ),
                    changes,
                )
            if _has_any_key(payload, 'assignee_id', 'assignee'):
                _apply_field_update(
                    record,
                    'assignee',
                    _resolve_assignee(workspace, payload, existing=record),
                    changes,
                )
            if _has_any_key(payload, 'contact_id', 'contact'):
                next_contact, _ = _resolve_contact(workspace, payload, existing=record, user=user)
                if next_contact is None:
                    raise CrmDomainError(
                        f'An Appointment must link to a {contact_label}.',
                        status_code=400,
                    )
                _apply_field_update(record, 'contact', next_contact, changes)
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )

        elif object_key == 'visit':
            _reject_forbidden_visit_fields(payload)
            contact_label = _get_contact_screen_label(workspace)
            if _has_any_key(payload, 'date', 'visited_at'):
                _apply_field_update(
                    record,
                    'date',
                    _parse_datetime_value(
                        _first_present(payload, 'date', 'visited_at'),
                        field_name='Visit date',
                        user_timezone=user_tz,
                        required=True,
                    ),
                    changes,
                )
            if 'reason' in payload:
                _apply_field_update(
                    record,
                    'reason',
                    _parse_required_str(payload, 'reason', label='Reason', max_length=255),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )
            if 'follow_up' in payload:
                _apply_field_update(
                    record,
                    'follow_up',
                    _parse_optional_str(
                        payload,
                        'follow_up',
                        label='Follow-up',
                        preserve_newlines=True,
                    ),
                    changes,
                )
            if _has_any_key(payload, 'assignee_id', 'assignee'):
                _apply_field_update(
                    record,
                    'assignee',
                    _resolve_assignee(workspace, payload, existing=record),
                    changes,
                )
            if _has_any_key(payload, 'contact_id', 'contact'):
                next_contact, _ = _resolve_contact(workspace, payload, existing=record, user=user)
                if next_contact is None:
                    raise CrmDomainError(
                        f'A Visit must link to a {contact_label}.',
                        status_code=400,
                    )
                _apply_field_update(record, 'contact', next_contact, changes)

        elif object_key == 'ticket':
            if _has_any_key(payload, 'title', 'subject'):
                _apply_field_update(
                    record,
                    'title',
                    _parse_required_str(
                        payload,
                        'title',
                        'subject',
                        label='Ticket title',
                        max_length=255,
                    ),
                    changes,
                )
            if _has_any_key(payload, 'status', 'ticket_status_id'):
                target_status = resolve_ticket_status(
                    workspace,
                    payload.get('status'),
                    status_id=payload.get('ticket_status_id'),
                    allow_default=False,
                )
                if (
                    record.ticket_status_id != target_status.id
                    or record.status != target_status.name
                ):
                    record.ticket_status = target_status
                    link_synced = True
                    _apply_field_update(record, 'status', target_status.name, changes)
            if 'priority' in payload:
                _apply_field_update(
                    record,
                    'priority',
                    _validate_choice(
                        payload.get('priority'),
                        Ticket.DEFAULT_PRIORITIES,
                        field_name='Priority',
                    ),
                    changes,
                )
            if 'sentiment' in payload:
                raw_sentiment = str(payload.get('sentiment') or '').strip()
                sentiment_val = (
                    _validate_choice(
                        raw_sentiment,
                        Ticket.SENTIMENT_CHOICES,
                        field_name='Sentiment',
                    )
                    if raw_sentiment
                    else ''
                )
                _apply_field_update(record, 'sentiment', sentiment_val, changes)
            if _has_any_key(payload, 'assignee_id', 'assignee'):
                _apply_field_update(
                    record,
                    'assignee',
                    _resolve_assignee(workspace, payload, existing=record),
                    changes,
                )
            if _has_any_key(payload, 'description', 'notes'):
                _apply_field_update(
                    record,
                    'description',
                    _parse_optional_str(
                        payload,
                        'description',
                        'notes',
                        label='Description',
                        preserve_newlines=True,
                    ),
                    changes,
                )
            if _has_any_key(payload, 'account_id', 'account', 'contact_id', 'contact'):
                next_account, next_contact = _resolve_account_and_contact_pair(
                    workspace,
                    payload,
                    existing=record,
                    user=user,
                )
                _apply_field_update(record, 'account', next_account, changes)
                _apply_field_update(record, 'contact', next_contact, changes)

        elif object_key == 'campaign':
            if record.status == Campaign.STATUS_SENT:
                raise CrmDomainError(
                    'Cannot edit this campaign because it has already been sent.',
                    status_code=409,
                )
            if record.sending_started_at is not None:
                raise CrmDomainError(
                    'Cannot edit this campaign while it is currently sending.',
                    status_code=409,
                )
            if _has_any_key(payload, 'owner_id', 'owner'):
                _apply_field_update(
                    record,
                    'owner',
                    _resolve_owner(workspace, payload, existing=record),
                    changes,
                )
            if _has_any_key(payload, 'name', 'title'):
                _apply_field_update(
                    record,
                    'name',
                    _parse_required_str(payload, 'name', 'title', label='Campaign name', max_length=255),
                    changes,
                )
            if 'channel' in payload:
                _apply_field_update(
                    record,
                    'channel',
                    normalize_campaign_channel(payload.get('channel')),
                    changes,
                )
            if 'status' in payload:
                _apply_field_update(
                    record,
                    'status',
                    normalize_campaign_status(payload.get('status'), allow_sent=False),
                    changes,
                )
            next_start = record.start_date
            next_end = record.end_date
            if _has_any_key(payload, 'start_date', 'start'):
                next_start = _parse_optional_date(
                    _first_present(payload, 'start_date', 'start'),
                    field_name='Start date',
                )
            if _has_any_key(payload, 'end_date', 'end'):
                next_end = _parse_optional_date(
                    _first_present(payload, 'end_date', 'end'),
                    field_name='End date',
                )
            validate_campaign_dates(next_start, next_end)
            _apply_field_update(record, 'start_date', next_start, changes)
            _apply_field_update(record, 'end_date', next_end, changes)
            if 'subject' in payload:
                _apply_field_update(
                    record,
                    'subject',
                    _parse_optional_str(payload, 'subject', label='Subject', max_length=255),
                    changes,
                )
            if _has_any_key(payload, 'message_body', 'message', 'body'):
                _apply_field_update(
                    record,
                    'message_body',
                    _parse_optional_str(
                        payload,
                        'message_body',
                        'message',
                        'body',
                        label='Message body',
                        preserve_newlines=True,
                    ),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )

        elif object_key == 'product':
            if 'name' in payload:
                _apply_field_update(
                    record,
                    'name',
                    _parse_required_str(payload, 'name', label='Product name', max_length=255),
                    changes,
                )
            if 'sku' in payload:
                next_sku = _parse_optional_str(payload, 'sku', label='SKU', max_length=80)
                if (
                    next_sku
                    and Product.objects.filter(workspace=workspace, sku__iexact=next_sku)
                    .exclude(pk=record.pk)
                    .exists()
                ):
                    raise CrmDomainError(
                        f'A Product with SKU "{next_sku}" already exists in this workspace.',
                        status_code=400,
                    )
                _apply_field_update(record, 'sku', next_sku, changes)
            if 'unit_price' in payload:
                _apply_field_update(
                    record,
                    'unit_price',
                    _parse_decimal(
                        payload.get('unit_price'),
                        field_name='Unit price',
                        allow_null=False,
                        default=Decimal('0.00'),
                    ),
                    changes,
                )
            if 'description' in payload:
                _apply_field_update(
                    record,
                    'description',
                    _parse_optional_str(
                        payload,
                        'description',
                        label='Description',
                        preserve_newlines=True,
                    ),
                    changes,
                )
            if 'is_active' in payload:
                _apply_field_update(
                    record,
                    'is_active',
                    _parse_bool(payload.get('is_active'), field_name='Active'),
                    changes,
                )

        elif object_key == 'line_item':
            if record.deal_id is not None:
                ensure_object_permission(user, workspace, 'deal', 'update')
            elif record.invoice_id is not None:
                ensure_object_permission(user, workspace, 'invoice', 'update')
                assert_invoice_editable_for_lines(record.invoice, action_label='edit line items')
            elif record.contract_id is not None:
                ensure_object_permission(user, workspace, 'contract', 'update')

            line_vals = prepare_line_item_values(
                workspace,
                user,
                payload,
                existing=record,
                is_invoice_line=(record.invoice_id is not None),
            )
            for field_name in (
                'product',
                'product_name',
                'product_sku',
                'warehouse',
                'warehouse_name',
                'description',
                'quantity',
                'unit_price',
                'line_total',
            ):
                if field_name in line_vals:
                    _apply_field_update(record, field_name, line_vals[field_name], changes)

            if changes:
                record.save()
                if record.deal_id is not None:
                    recalculate_deal_amount(record.deal, user=user)
                elif record.invoice_id is not None:
                    recalculate_invoice_totals_and_status(
                        record.invoice,
                        user=user,
                        recompute_lines=True,
                        sync_payment_status=False,
                    )

        elif object_key == 'invoice':
            ensure_workspace_invoice_statuses(workspace, require_enabled=True)
            if 'invoice_number' in payload:
                next_num = _parse_required_str(
                    payload,
                    'invoice_number',
                    label='Invoice #',
                    max_length=64,
                )
                if next_num != record.invoice_number:
                    if record.status_category != InvoiceStatus.CATEGORY_DRAFT:
                        raise CrmDomainError(
                            'Invoice number can only be edited while the invoice is in Draft.',
                            status_code=409,
                        )
                    if (
                        Invoice.objects.filter(workspace=workspace, invoice_number__iexact=next_num)
                        .exclude(pk=record.pk)
                        .exists()
                    ):
                        raise CrmDomainError(
                            f'Invoice number "{next_num}" already exists in this workspace.',
                            status_code=400,
                        )
                    _apply_field_update(record, 'invoice_number', next_num, changes)

            if _has_any_key(payload, 'account_id', 'account', 'contact_id', 'contact'):
                next_account, next_contact = _resolve_account_and_contact_pair(
                    workspace,
                    payload,
                    existing=record,
                    user=user,
                )
                _apply_field_update(record, 'account', next_account, changes)
                _apply_field_update(record, 'contact', next_contact, changes)

            next_issue_date = record.issue_date
            next_due_date = record.due_date
            if 'issue_date' in payload:
                parsed_issue = _parse_optional_date(payload.get('issue_date'), field_name='Issue date')
                if parsed_issue is None:
                    raise CrmDomainError('Issue date is required.', status_code=400)
                next_issue_date = parsed_issue
            if 'due_date' in payload:
                parsed_due = _parse_optional_date(payload.get('due_date'), field_name='Due date')
                if parsed_due is None:
                    raise CrmDomainError('Due date is required.', status_code=400)
                next_due_date = parsed_due
            if next_due_date < next_issue_date:
                raise CrmDomainError('Due date cannot be earlier than issue date.', status_code=400)
            _apply_field_update(record, 'issue_date', next_issue_date, changes)
            _apply_field_update(record, 'due_date', next_due_date, changes)

            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )

            if 'line_items' in payload:
                replace_invoice_line_items(
                    record,
                    workspace,
                    user,
                    payload.get('line_items'),
                    is_create=False,
                )
                link_synced = True
            elif _has_any_key(payload, 'total_amount', 'subtotal'):
                assert_invoice_editable_for_lines(record, action_label='edit invoice totals')
                if record.line_items.exists():
                    raise CrmDomainError(
                        'Invoice total is calculated from its line items.',
                        status_code=400,
                    )
                next_total = _parse_decimal(
                    _first_present(payload, 'total_amount', 'subtotal'),
                    field_name='Total (GHS)',
                    allow_null=False,
                    default=Decimal('0.00'),
                )
                _apply_field_update(record, 'subtotal', next_total, changes)
                _apply_field_update(record, 'total_amount', next_total, changes)

            if _has_any_key(payload, 'status', 'invoice_status_id'):
                target_status = resolve_invoice_status(
                    workspace,
                    payload.get('status'),
                    status_id=payload.get('invoice_status_id'),
                    allow_default=False,
                )
                if (
                    record.invoice_status_id != target_status.id
                    or record.status != target_status.name
                ):
                    has_recorded_payments = Payment.objects.filter(
                        workspace=workspace,
                        invoice=record,
                        status=Payment.STATUS_RECORDED,
                    ).exists()
                    if target_status.category == InvoiceStatus.CATEGORY_VOID and (
                        record.status_category in (
                            InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                            InvoiceStatus.CATEGORY_PAID,
                        )
                        or has_recorded_payments
                        or (record.amount_paid or Decimal('0.00')) > Decimal('0.00')
                    ):
                        raise CrmDomainError(
                            f'Cannot void invoice {record.invoice_number} while active payments exist.',
                            status_code=409,
                        )
                    if target_status.category == InvoiceStatus.CATEGORY_DRAFT and (
                        has_recorded_payments or record.stock_deducted
                    ):
                        raise CrmDomainError(
                            'Cannot move an issued or paid invoice back to Draft. Void unpaid issued invoices instead.',
                            status_code=409,
                        )
                    if (
                        record.status_category == InvoiceStatus.CATEGORY_DRAFT
                        and target_status.category in ACTIVE_INVOICE_CATEGORIES
                    ):
                        if not record.line_items.exists() and (record.total_amount or Decimal('0.00')) <= Decimal('0.00'):
                            raise CrmDomainError(
                                'Add at least one line item or positive total before issuing this invoice.',
                                status_code=400,
                            )
                        deduct_stock_for_invoice(record, user)
                        if record.issued_at is None:
                            record.issued_at = timezone.now()
                            link_synced = True
                    if target_status.category == InvoiceStatus.CATEGORY_VOID:
                        restore_stock_for_invoice(record, user)
                        if record.voided_at is None:
                            record.voided_at = timezone.now()
                            link_synced = True
                    record.invoice_status = target_status
                    link_synced = True
                    _apply_field_update(record, 'status', target_status.name, changes)

        elif object_key == 'payment':
            reject_forbidden_card_fields(payload)
            if _has_any_key(payload, 'invoice_id', 'invoice'):
                req_inv_id = _parse_fk_id(_first_present(payload, 'invoice_id', 'invoice'), field_name='Invoice')
                if req_inv_id != record.invoice_id:
                    raise CrmDomainError(
                        'A Payment cannot be moved to a different Invoice.',
                        status_code=400,
                    )
            if 'amount' in payload:
                req_amount = _parse_decimal(
                    payload.get('amount'),
                    field_name='Amount (GHS)',
                    allow_null=False,
                )
                if req_amount <= Decimal('0.00'):
                    raise CrmDomainError('Payment amount must be greater than zero.', status_code=400)
                if req_amount != record.amount:
                    if record.status == Payment.STATUS_RECORDED:
                        raise CrmDomainError(
                            'Recorded payment amounts cannot be edited. Reverse this payment and record a new one instead.',
                            status_code=409,
                        )
                    _apply_field_update(record, 'amount', req_amount, changes)

            if 'status' in payload:
                next_pay_status = _validate_choice(
                    payload.get('status'),
                    Payment.DEFAULT_STATUSES,
                    field_name='Status',
                )
                if (
                    next_pay_status == Payment.STATUS_RECORDED
                    and record.status != Payment.STATUS_RECORDED
                ):
                    inv = record.invoice
                    if inv.status_category in (
                        InvoiceStatus.CATEGORY_DRAFT,
                        InvoiceStatus.CATEGORY_VOID,
                    ):
                        raise CrmDomainError(
                            f'Cannot mark payment Recorded because invoice {inv.invoice_number} is {inv.status}.',
                            status_code=409,
                        )
                    if record.amount > inv.balance_due:
                        raise CrmDomainError(
                            f'Payment of GHS {record.amount:.2f} exceeds remaining unpaid balance of GHS {inv.balance_due:.2f}.',
                            status_code=400,
                        )
                _apply_field_update(record, 'status', next_pay_status, changes)

            if 'payment_date' in payload:
                parsed_pd = _parse_optional_date(payload.get('payment_date'), field_name='Payment date')
                if parsed_pd is None:
                    raise CrmDomainError('Payment date is required.', status_code=400)
                _apply_field_update(record, 'payment_date', parsed_pd, changes)
            if 'method' in payload:
                _apply_field_update(
                    record,
                    'method',
                    _parse_required_str(payload, 'method', label='Payment method', max_length=64),
                    changes,
                )
            if 'reference' in payload:
                _apply_field_update(
                    record,
                    'reference',
                    _parse_optional_str(payload, 'reference', label='Reference', max_length=120),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )

        elif object_key == 'contract':
            contact_label = _get_contact_screen_label(workspace)
            if _has_any_key(payload, 'title', 'name'):
                _apply_field_update(
                    record,
                    'title',
                    _parse_required_str(payload, 'title', 'name', label='Title', max_length=255),
                    changes,
                )
            if _has_any_key(payload, 'account_id', 'account', 'contact_id', 'contact'):
                next_account, next_contact = _resolve_account_and_contact_pair(
                    workspace,
                    payload,
                    existing=record,
                    user=user,
                )
                if next_account is None:
                    raise CrmDomainError('Account is required for a Contract.', status_code=400)
                if next_contact is None:
                    raise CrmDomainError(f'{contact_label} is required for a Contract.', status_code=400)
                if next_contact.account_id is not None and next_contact.account_id != next_account.id:
                    raise CrmDomainError(
                        f'Selected {contact_label} belongs to {next_contact.account.name}, not {next_account.name}.',
                        status_code=400,
                    )
                _apply_field_update(record, 'account', next_account, changes)
                _apply_field_update(record, 'contact', next_contact, changes)
            if 'status' in payload:
                next_status = _validate_choice(
                    payload.get('status'),
                    Contract.DEFAULT_STATUSES,
                    field_name='Status',
                )
                _apply_field_update(record, 'status', next_status, changes)
            next_start = record.start_date
            next_end = record.end_date
            if 'start_date' in payload:
                parsed_start = _parse_optional_date(payload.get('start_date'), field_name='Start date')
                if parsed_start is None:
                    raise CrmDomainError('Start date is required.', status_code=400)
                next_start = parsed_start
            if 'end_date' in payload:
                parsed_end = _parse_optional_date(payload.get('end_date'), field_name='End date')
                if parsed_end is None:
                    raise CrmDomainError('End date is required.', status_code=400)
                next_end = parsed_end
            if next_end < next_start:
                raise CrmDomainError('End date cannot be earlier than start date.', status_code=400)
            _apply_field_update(record, 'start_date', next_start, changes)
            _apply_field_update(record, 'end_date', next_end, changes)
            if 'renewal_date' in payload:
                _apply_field_update(
                    record,
                    'renewal_date',
                    _parse_optional_date(payload.get('renewal_date'), field_name='Renewal date'),
                    changes,
                )
            if 'value' in payload:
                _apply_field_update(
                    record,
                    'value',
                    _parse_decimal(
                        payload.get('value'),
                        field_name='Value (GHS)',
                        allow_null=False,
                        default=Decimal('0.00'),
                    ),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )
            if 'line_items' in payload:
                replace_contract_line_items(
                    record,
                    workspace,
                    user,
                    payload.get('line_items'),
                    is_create=False,
                )
                link_synced = True

        elif object_key == 'policy':
            _reject_forbidden_policy_fields(payload)
            contact_label = _get_contact_screen_label(workspace)
            if _has_any_key(payload, 'product_id', 'product', 'product_name'):
                next_product = record.product
                next_prod_name = record.product_name
                next_prod_sku = record.product_sku
                if _has_any_key(payload, 'product_id', 'product'):
                    prod_id = _parse_fk_id(_first_present(payload, 'product_id', 'product'), field_name='Product')
                    if prod_id is None:
                        next_product = None
                        next_prod_sku = ''
                    else:
                        next_product = Product.objects.filter(workspace=workspace, id=prod_id).first()
                        if next_product is None or not user_can_see_record(user, workspace, next_product):
                            raise CrmDomainError('Selected Product was not found in this workspace.', status_code=404)
                        next_prod_sku = next_product.sku
                if 'product_name' in payload:
                    parsed_name = _parse_optional_str(payload, 'product_name', label='Finance product', max_length=255)
                    next_prod_name = parsed_name or (next_product.name if next_product is not None else '')
                elif next_product is not None:
                    next_prod_name = next_product.name
                if not next_prod_name:
                    raise CrmDomainError('Finance product is required.', status_code=400)
                _apply_field_update(record, 'product', next_product, changes)
                _apply_field_update(record, 'product_name', next_prod_name, changes)
                if next_prod_sku != record.product_sku:
                    record.product_sku = next_prod_sku
                    link_synced = True

            if _has_any_key(payload, 'account_id', 'account', 'contact_id', 'contact'):
                next_account, next_contact = _resolve_account_and_contact_pair(
                    workspace,
                    payload,
                    existing=record,
                    user=user,
                )
                if next_account is None and next_contact is None:
                    raise CrmDomainError(
                        f'Link the Policy to an Account or {contact_label}.',
                        status_code=400,
                    )
                if (
                    next_account is not None
                    and next_contact is not None
                    and next_contact.account_id is not None
                    and next_contact.account_id != next_account.id
                ):
                    raise CrmDomainError(
                        f'Selected {contact_label} belongs to {next_contact.account.name}, not {next_account.name}.',
                        status_code=400,
                    )
                _apply_field_update(record, 'account', next_account, changes)
                _apply_field_update(record, 'contact', next_contact, changes)

            if 'premium' in payload:
                if payload.get('premium') is None or payload.get('premium') == '':
                    raise CrmDomainError('Premium (GHS) is required.', status_code=400)
                next_premium = _parse_decimal(
                    payload.get('premium'),
                    field_name='Premium (GHS)',
                    allow_null=False,
                )
                if next_premium < Decimal('0.00'):
                    raise CrmDomainError('Premium (GHS) cannot be negative.', status_code=400)
                _apply_field_update(record, 'premium', next_premium, changes)

            if 'status' in payload:
                next_status = _validate_choice(
                    payload.get('status'),
                    Policy.DEFAULT_STATUSES,
                    field_name='Status',
                )
                _apply_field_update(record, 'status', next_status, changes)

            if _has_any_key(payload, 'renewal_date', 'renewal'):
                next_renewal = _parse_optional_date(
                    _first_present(payload, 'renewal_date', 'renewal'),
                    field_name='Renewal date',
                )
                if next_renewal is None:
                    raise CrmDomainError('Renewal date is required.', status_code=400)
                _apply_field_update(record, 'renewal_date', next_renewal, changes)

            if 'policy_number' in payload:
                _apply_field_update(
                    record,
                    'policy_number',
                    _parse_optional_str(payload, 'policy_number', label='Policy number', max_length=80),
                    changes,
                )
            if 'title' in payload:
                _apply_field_update(
                    record,
                    'title',
                    _parse_optional_str(payload, 'title', label='Schedule title', max_length=255),
                    changes,
                )
            if 'carrier' in payload:
                _apply_field_update(
                    record,
                    'carrier',
                    _parse_optional_str(payload, 'carrier', label='Carrier', max_length=160),
                    changes,
                )
            if 'billing_frequency' in payload:
                _apply_field_update(
                    record,
                    'billing_frequency',
                    _parse_optional_str(payload, 'billing_frequency', label='Billing frequency', max_length=40),
                    changes,
                )
            if 'coverage_amount' in payload:
                raw_coverage = payload.get('coverage_amount')
                next_coverage = (
                    _parse_decimal(raw_coverage, field_name='Coverage amount (GHS)', allow_null=True)
                    if raw_coverage not in (None, '')
                    else None
                )
                if next_coverage is not None and next_coverage < Decimal('0.00'):
                    raise CrmDomainError('Coverage amount (GHS) cannot be negative.', status_code=400)
                _apply_field_update(record, 'coverage_amount', next_coverage, changes)
            if 'effective_date' in payload:
                _apply_field_update(
                    record,
                    'effective_date',
                    _parse_optional_date(payload.get('effective_date'), field_name='Effective date'),
                    changes,
                )
            if 'expiry_date' in payload:
                _apply_field_update(
                    record,
                    'expiry_date',
                    _parse_optional_date(payload.get('expiry_date'), field_name='Expiry date'),
                    changes,
                )
            if 'beneficiary_summary' in payload:
                _apply_field_update(
                    record,
                    'beneficiary_summary',
                    _parse_optional_str(
                        payload, 'beneficiary_summary', label='Beneficiary summary', preserve_newlines=True
                    ),
                    changes,
                )
            if 'claims_notes' in payload:
                _apply_field_update(
                    record,
                    'claims_notes',
                    _parse_optional_str(
                        payload, 'claims_notes', label='Claims notes', preserve_newlines=True
                    ),
                    changes,
                )
            if 'notes' in payload:
                _apply_field_update(
                    record,
                    'notes',
                    _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True),
                    changes,
                )

        elif object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
            from .pack_object_service import apply_pack_record_update

            pack_changes = apply_pack_record_update(object_key, record, workspace, user, payload)
            for fname, (old_v, new_v) in pack_changes.items():
                old_d = _format_audit_field_value(old_v)
                new_d = _format_audit_field_value(new_v)
                if old_d != new_d:
                    changes.append((fname, old_d, new_d))

        elif object_key == 'activity':
            if record.activity_type == Activity.TYPE_EMAIL:
                raise CrmDomainError(
                    'Sent email activities cannot be edited.',
                    status_code=400,
                )
            if record.activity_type == Activity.TYPE_SMS:
                raise CrmDomainError(
                    'Sent SMS activities cannot be edited.',
                    status_code=400,
                )
            if record.whatsapp_is_synced:
                raise CrmDomainError(
                    'Synced WhatsApp activities cannot be edited.',
                    status_code=400,
                )
            if _has_any_key(payload, 'target_object_type', 'record_type', 'object_type', 'target_object_id', 'record_id', 'object_id'):
                req_type = _first_present(payload, 'target_object_type', 'record_type', 'object_type')
                req_id = _first_present(payload, 'target_object_id', 'record_id', 'object_id')
                norm_req_type = (
                    OBJECT_KEY_ALIASES.get(req_type.strip().lower(), req_type.strip().lower())
                    if isinstance(req_type, str) and req_type.strip()
                    else record.target_object_type
                )
                norm_req_id = (
                    _parse_fk_id(req_id, field_name='target_object_id')
                    if req_id is not None and req_id != ''
                    else record.target_object_id
                )
                if norm_req_type != record.target_object_type or norm_req_id != record.target_object_id:
                    raise CrmDomainError(
                        'An Activity cannot be moved to a different parent record.',
                        status_code=400,
                    )
            if _has_any_key(payload, 'activity_type', 'type'):
                raw_type = _first_present(payload, 'activity_type', 'type')
                if not isinstance(raw_type, str) or not raw_type.strip():
                    raise CrmDomainError('Activity type is required.', status_code=400)
                act_type = raw_type.strip().lower()
                if act_type not in Activity.VALID_SPRINT2_TYPES + (Activity.TYPE_WHATSAPP,):
                    raise CrmDomainError(
                        'Activity type must be note, task, call, meeting, or whatsapp.',
                        status_code=400,
                    )
                _apply_field_update(record, 'activity_type', act_type, changes)
            if 'call_channel' in payload:
                raw_ch = str(payload.get('call_channel') or 'phone').strip().lower()
                if raw_ch not in ('phone', 'whatsapp'):
                    raise CrmDomainError('Call channel must be phone or whatsapp.', status_code=400)
                _apply_field_update(record, 'call_channel', raw_ch, changes)
            if 'call_direction' in payload:
                raw_dir = str(payload.get('call_direction') or '').strip().lower()
                if raw_dir and raw_dir not in ('inbound', 'outbound'):
                    raise CrmDomainError('Call direction must be inbound or outbound.', status_code=400)
                _apply_field_update(record, 'call_direction', raw_dir, changes)
            if 'call_status' in payload:
                _apply_field_update(record, 'call_status', str(payload.get('call_status') or '').strip().lower()[:32], changes)
            if 'call_duration_seconds' in payload:
                raw_dur = payload.get('call_duration_seconds')
                dur_val = None
                if raw_dur not in (None, ''):
                    try:
                        dur_val = int(raw_dur)
                    except (TypeError, ValueError) as exc:
                        raise CrmDomainError('Call duration must be a whole number of seconds.', status_code=400) from exc
                    if dur_val < 0:
                        raise CrmDomainError('Call duration cannot be negative.', status_code=400)
                _apply_field_update(record, 'call_duration_seconds', dur_val, changes)
            if 'whatsapp_direction' in payload:
                raw_dir = str(payload.get('whatsapp_direction') or '').strip().lower()
                if raw_dir and raw_dir not in ('inbound', 'outbound'):
                    raise CrmDomainError('WhatsApp direction must be inbound or outbound.', status_code=400)
                _apply_field_update(record, 'whatsapp_direction', raw_dir, changes)
            if _has_any_key(payload, 'summary', 'text', 'body', 'notes'):
                _apply_field_update(
                    record,
                    'summary',
                    _parse_required_str(
                        payload,
                        'summary',
                        'text',
                        'body',
                        'notes',
                        label='Summary',
                        max_length=4000,
                    ),
                    changes,
                )
            if _has_any_key(payload, 'due_at', 'due_date'):
                _apply_field_update(
                    record,
                    'due_at',
                    _parse_datetime_value(
                        _first_present(payload, 'due_at', 'due_date'),
                        field_name='Due date/time',
                        user_timezone=user_tz,
                        required=False,
                    ),
                    changes,
                )
            if _has_any_key(payload, 'is_completed', 'done'):
                _apply_field_update(
                    record,
                    'is_completed',
                    _parse_bool(
                        _first_present(payload, 'is_completed', 'done'),
                        field_name='Completed',
                    ),
                    changes,
                )
            if _has_any_key(payload, 'assignee_id', 'assignee'):
                _apply_field_update(
                    record,
                    'assignee',
                    _resolve_assignee(workspace, payload, existing=record),
                    changes,
                )

        if changes or link_synced:
            record.save()
        if changes:
            record_label = get_record_label(record, object_key)
            for field_name, prev_val, next_val in changes:
                record_audit_event(
                    workspace=workspace,
                    object_type=object_key,
                    object_id=record.id,
                    record_label=record_label,
                    action=AuditLog.ACTION_UPDATE,
                    field_name=field_name,
                    previous_value=prev_val,
                    new_value=next_val,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                    record=record,
                )

        merge_info = None
        if object_key in ('account', 'contact') and changes:
            changed_field_names = {c[0] for c in changes}
            from .duplicate_service import (
                find_exact_duplicates,
                merge_crm_records,
                scan_fuzzy_duplicates_for_record,
            )
            if changed_field_names & {'email', 'phone'}:
                exact_matches = find_exact_duplicates(
                    workspace,
                    object_key,
                    email=record.email,
                    phone=record.phone,
                    exclude_id=record.id,
                )
                if exact_matches:
                    all_recs = [record] + [m[0] for m in exact_matches]
                    all_recs.sort(key=lambda r: r.id)
                    survivor = all_recs[0]
                    dups = all_recs[1:]
                    reasons: list[str] = []
                    for _, r_list in exact_matches:
                        for reason in r_list:
                            if reason not in reasons:
                                reasons.append(reason)
                    record, _, merge_info = merge_crm_records(
                        workspace,
                        user,
                        object_key,
                        survivor,
                        dups,
                        match_reasons=reasons,
                        mode='auto_exact_update',
                    )
                elif changed_field_names & {'name', 'email', 'phone'}:
                    scan_fuzzy_duplicates_for_record(workspace, object_key, record, actor_user=user)
            elif 'name' in changed_field_names:
                scan_fuzzy_duplicates_for_record(workspace, object_key, record, actor_user=user)

        if object_key == 'payment' and (changes or link_synced):
            recalculate_invoice_totals_and_status(
                record.invoice,
                user=user,
                recompute_lines=False,
                sync_payment_status=True,
            )

    fresh = _build_base_queryset(workspace, object_key).get(pk=record.pk)
    if changes:
        from .automation_service import trigger_record_automations

        changed_fields = {c[0] for c in changes}
        previous_values = {c[0]: c[1] for c in changes}
        trigger_record_automations(
            workspace,
            object_key,
            fresh,
            'updated',
            changed_fields=changed_fields,
            previous_values=previous_values,
        )
    response_payload = {
        'record': serialize_crm_record(
            fresh,
            object_key,
            include_detail=True,
            user=user,
            workspace=workspace,
        ),
        'changed': bool(changes),
        'merged': bool(merge_info),
        'message': (
            f'Changes saved and auto-merged into {merge_info["survivor_code"]} '
            f'({", ".join(merge_info["match_reasons"])}).'
            if merge_info
            else f'{OBJECTS_BY_KEY[object_key].label} updated.'
            if changes
            else f'No changes made to {OBJECTS_BY_KEY[object_key].label}.'
        ),
    }
    if merge_info:
        response_payload['merge_info'] = merge_info
    return response_payload


def delete_crm_record(workspace, user, object_key: str, record_id: int) -> dict:
    """Delete a CRM record if relational guards allow, cleaning up attached activities."""
    ensure_object_permission(user, workspace, object_key, 'delete')
    model_cls = CRM_MODELS_BY_KEY[object_key]
    contact_label = _get_contact_screen_label(workspace)

    with transaction.atomic():
        record = (
            model_cls.objects.select_for_update(of=('self',))
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if record is None or not user_can_see_record(user, workspace, record):
            raise CrmDomainError(f'{OBJECTS_BY_KEY[object_key].label} not found.', status_code=404)

        if object_key == 'account':
            assert_account_can_be_deleted(workspace, record)
            if Job.objects.filter(
                workspace=workspace,
                account=record,
                contact__isnull=True,
            ).exists():
                raise CrmDomainError(
                    'Cannot delete this Account because one or more Jobs link only to it.',
                    status_code=409,
                )
        elif object_key == 'product':
            assert_product_can_be_deleted(workspace, record)
        elif object_key in ('supplier', 'purchase', 'shipment', 'program', 'enrollment', 'membership', 'booking', 'vehicle', 'property', 'asset'):
            from .pack_object_service import assert_pack_record_can_be_deleted

            assert_pack_record_can_be_deleted(object_key, record, workspace)
        elif object_key == 'campaign':
            if record.status == Campaign.STATUS_SENT:
                raise CrmDomainError(
                    'Cannot delete this campaign because it has already been sent.',
                    status_code=409,
                )
            if record.sending_started_at is not None:
                raise CrmDomainError(
                    'Cannot delete this campaign while it is currently sending.',
                    status_code=409,
                )
        elif object_key == 'line_item':
            if record.deal_id is not None:
                ensure_object_permission(user, workspace, 'deal', 'update')
            elif record.invoice_id is not None:
                ensure_object_permission(user, workspace, 'invoice', 'update')
                assert_invoice_editable_for_lines(record.invoice, action_label='delete line items')
            elif record.contract_id is not None:
                ensure_object_permission(user, workspace, 'contract', 'update')
        elif object_key == 'invoice':
            if record.status_category in ACTIVE_INVOICE_CATEGORIES or record.stock_deducted:
                raise CrmDomainError(
                    f'Cannot delete invoice {record.invoice_number} because its status is "{record.status}". Void unpaid issued invoices instead.',
                    status_code=409,
                )
            if Payment.objects.filter(
                workspace=workspace,
                invoice=record,
                status=Payment.STATUS_RECORDED,
            ).exists():
                raise CrmDomainError(
                    f'Cannot delete invoice {record.invoice_number} while recorded payments exist.',
                    status_code=409,
                )
        elif object_key == 'contact':
            if Appointment.objects.filter(workspace=workspace, contact=record).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Appointments are linked to it.',
                    status_code=409,
                )
            if Booking.objects.filter(workspace=workspace, contact=record).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Bookings are linked to it.',
                    status_code=409,
                )
            if Enrollment.objects.filter(workspace=workspace, contact=record).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Enrollments are linked to it.',
                    status_code=409,
                )
            if Membership.objects.filter(workspace=workspace, contact=record).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Memberships are linked to it.',
                    status_code=409,
                )
            if Visit.objects.filter(workspace=workspace, contact=record).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Visits are linked to it.',
                    status_code=409,
                )
            if Policy.objects.filter(workspace=workspace, contact=record).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Policies are linked to it.',
                    status_code=409,
                )
            if Job.objects.filter(
                workspace=workspace,
                contact=record,
                account__isnull=True,
            ).exists():
                raise CrmDomainError(
                    f'Cannot delete this {contact_label} because one or more Jobs link only to it.',
                    status_code=409,
                )
        elif object_key == 'lead':
            if record.status == Lead.STATUS_CONVERTED or record.converted_at is not None:
                raise CrmDomainError(
                    'Cannot delete a converted lead. Converted leads remain on record.',
                    status_code=409,
                )

        from .custom_table_service import handle_target_record_deletion

        handle_target_record_deletion(workspace, object_key, record.id)

        record_label = get_record_label(record, object_key)
        deleted_id = record.id
        deleted_visibility = record.visibility
        deleted_owner = record.owner
        deleted_shared_role = record.shared_role

        if object_key != 'activity':
            Activity.objects.filter(
                workspace=workspace,
                target_object_type=object_key,
                target_object_id=deleted_id,
            ).delete()

        parent_deal_after_delete = record.deal if object_key == 'line_item' and record.deal_id else None
        parent_invoice_after_delete = (
            record.invoice
            if (object_key == 'line_item' and record.invoice_id) or object_key == 'payment'
            else None
        )

        record.delete()
        if parent_deal_after_delete is not None:
            recalculate_deal_amount(parent_deal_after_delete, user=user)
        elif parent_invoice_after_delete is not None:
            recalculate_invoice_totals_and_status(
                parent_invoice_after_delete,
                user=user,
                recompute_lines=(object_key == 'line_item'),
                sync_payment_status=(object_key == 'payment'),
            )
        record_audit_event(
            workspace=workspace,
            object_type=object_key,
            object_id=deleted_id,
            record_label=record_label,
            action=AuditLog.ACTION_DELETE,
            field_name='record',
            previous_value=record_label,
            new_value=None,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record_visibility=deleted_visibility,
            record_owner=deleted_owner,
            record_shared_role=deleted_shared_role,
        )

    return {
        'ok': True,
        'deleted_id': deleted_id,
        'message': f'{OBJECTS_BY_KEY[object_key].label} deleted.',
    }


def _compute_crm_options(workspace, user) -> dict:
    """Compute workspace assignees, roles, readable Accounts/Contacts summaries, and choice constants."""
    ensure_workspace_default_roles(workspace)
    vis_q = build_record_visibility_q(user, workspace)

    from .theme_service import build_user_avatar_url

    assignees = [
        {
            'id': member.id,
            'email': member.email,
            'role_name': member.role.name if member.role else 'Staff',
            'avatar_url': build_user_avatar_url(member, workspace=workspace),
        }
        for member in workspace.users.select_related('role')
        .filter(is_active=True, email_verified=True)
        .order_by('email', 'id')
    ]

    roles = [
        {
            'id': role.id,
            'name': role.name,
            'is_owner': bool(role.is_owner),
            'is_default_staff': bool(role.is_default_staff),
        }
        for role in workspace.roles.order_by('-is_owner', '-is_default_staff', 'name', 'id')
    ]

    accounts = []
    accounts_total_count = 0
    if _is_enabled_and_readable(user, workspace, 'account'):
        acc_qs = Account.objects.filter(workspace=workspace).filter(vis_q).order_by('name', 'id')
        accounts_total_count = acc_qs.count()
        show_acc_city = _is_field_visible(user, workspace, 'account', 'city')
        accounts = [
            {
                'id': acc.id,
                'name': _get_visible_record_label(acc, 'account', user=user, workspace=workspace),
                **({'city': acc.city} if show_acc_city else {}),
            }
            for acc in acc_qs[:250]
        ]

    contacts = []
    contacts_total_count = 0
    if _is_enabled_and_readable(user, workspace, 'contact'):
        con_qs = (
            Contact.objects.select_related('account')
            .filter(workspace=workspace)
            .filter(vis_q)
            .order_by('name', 'id')
        )
        contacts_total_count = con_qs.count()
        show_con_email = _is_field_visible(user, workspace, 'contact', 'email')
        show_con_account = _is_field_visible(user, workspace, 'contact', 'account')
        contacts = []
        for con in con_qs[:250]:
            item = {
                'id': con.id,
                'name': _get_visible_record_label(con, 'contact', user=user, workspace=workspace),
            }
            if show_con_email:
                item['email'] = con.email
            if show_con_account and con.account_id and con.account and user_can_see_record(user, workspace, con.account):
                item['account_id'] = con.account_id
                item['account_name'] = _get_visible_record_label(con.account, 'account', user=user, workspace=workspace)
            else:
                item['account_id'] = None
                item['account_name'] = ''
            contacts.append(item)

    conversion_cap = get_lead_conversion_capability(user, workspace)
    pipeline = ensure_workspace_pipeline(workspace, require_enabled=False)
    all_pipelines = (
        list(Pipeline.objects.filter(workspace=workspace).order_by('-is_default', 'id'))
        if pipeline is not None
        else []
    )
    all_pipeline_stages = (
        list(PipelineStage.objects.filter(workspace=workspace).order_by('pipeline_id', 'position', 'id'))
        if pipeline is not None
        else []
    )
    stages_by_pid: dict[int, list[dict]] = {p.id: [] for p in all_pipelines}
    for st in all_pipeline_stages:
        if st.pipeline_id in stages_by_pid:
            stages_by_pid[st.pipeline_id].append(serialize_pipeline_stage(st))
    pipeline_stages = (
        [s for s in all_pipeline_stages if s.pipeline_id == pipeline.id]
        if pipeline is not None
        else []
    )
    invoice_statuses = ensure_workspace_invoice_statuses(workspace, require_enabled=False)
    ticket_statuses = ensure_workspace_ticket_statuses(workspace, require_enabled=False)

    products = []
    products_total_count = 0
    if _is_enabled_and_readable(user, workspace, 'product'):
        prod_qs = Product.objects.filter(workspace=workspace, is_active=True).filter(vis_q).order_by('name', 'id')
        products_total_count = prod_qs.count()
        show_prod_sku = _is_field_visible(user, workspace, 'product', 'sku')
        show_prod_price = _is_field_visible(user, workspace, 'product', 'unit_price')
        for prod in prod_qs[:250]:
            item = {
                'id': prod.id,
                'name': _get_visible_record_label(prod, 'product', user=user, workspace=workspace),
            }
            if show_prod_sku:
                item['sku'] = prod.sku
            if show_prod_price:
                item['unit_price'] = f'{prod.unit_price:.2f}'
            products.append(item)

    inventory_enabled = is_inventory_enabled(workspace)
    warehouses = []
    if inventory_enabled and (
        _is_enabled_and_readable(user, workspace, 'inventory')
        or _is_enabled_and_readable(user, workspace, 'invoice')
        or _is_enabled_and_readable(user, workspace, 'line_item')
        or _is_enabled_and_readable(user, workspace, 'customer_subscription')
        or _is_enabled_and_readable(user, workspace, 'purchase')
    ):
        warehouses = [
            serialize_warehouse_ref(wh)
            for wh in Warehouse.objects.filter(workspace=workspace, is_active=True).order_by(
                '-is_default', 'name', 'id'
            )
        ]

    suppliers = []
    if _is_enabled_and_readable(user, workspace, 'supplier'):
        sup_qs = Supplier.objects.filter(workspace=workspace).filter(
            build_record_visibility_q(user, workspace)
        ).order_by('name', 'id')[:250]
        suppliers = [
            {'id': s.id, 'name': s.name, 'code': f'SUP-{s.id}'}
            for s in sup_qs
        ]

    purchases_opts = []
    if _is_enabled_and_readable(user, workspace, 'purchase'):
        pur_qs = Purchase.objects.filter(workspace=workspace).filter(
            build_record_visibility_q(user, workspace)
        ).order_by('-order_date', '-id')[:250]
        purchases_opts = [
            {'id': p.id, 'name': p.title, 'title': p.title, 'code': f'PUR-{p.id}'}
            for p in pur_qs
        ]

    invoices_opts = []
    if _is_enabled_and_readable(user, workspace, 'invoice'):
        inv_qs = Invoice.objects.filter(workspace=workspace).filter(
            build_record_visibility_q(user, workspace)
        ).order_by('-issue_date', '-id')[:250]
        invoices_opts = [
            {'id': inv.id, 'name': inv.invoice_number, 'invoice_number': inv.invoice_number, 'code': f'INV-{inv.id}'}
            for inv in inv_qs
        ]

    programs_opts = []
    if _is_enabled_and_readable(user, workspace, 'program'):
        prg_qs = Program.objects.filter(workspace=workspace).filter(
            build_record_visibility_q(user, workspace)
        ).order_by('name', 'id')[:250]
        programs_opts = [
            {'id': p.id, 'name': p.name, 'code': p.code or f'PRG-{p.id}'}
            for p in prg_qs
        ]

    return {
        'assignees': assignees,
        'roles': roles,
        'accounts': accounts,
        'accounts_total_count': accounts_total_count,
        'accounts_truncated': accounts_total_count > len(accounts),
        'contacts': contacts,
        'contacts_total_count': contacts_total_count,
        'contacts_truncated': contacts_total_count > len(contacts),
        'products': products,
        'products_total_count': products_total_count,
        'products_truncated': products_total_count > len(products),
        'suppliers': suppliers,
        'purchases': purchases_opts,
        'invoices': invoices_opts,
        'programs': programs_opts,
        'warehouses': warehouses,
        'inventory_enabled': inventory_enabled,
        'lead_conversion_available': conversion_cap['conversion_available'],
        'can_convert_lead': conversion_cap['can_convert_lead'],
        'constants': {
            'pipeline': (
                {'id': pipeline.id, 'name': pipeline.name, 'is_default': bool(pipeline.is_default)}
                if pipeline is not None
                else None
            ),
            'pipelines': [
                {
                    'id': p.id,
                    'name': p.name,
                    'is_default': bool(p.is_default),
                    'stages': stages_by_pid.get(p.id, []),
                }
                for p in all_pipelines
            ],
            'deal_stages': [stage.name for stage in pipeline_stages],
            'deal_pipeline_stages': [serialize_pipeline_stage(stage) for stage in pipeline_stages],
            'invoice_statuses': [serialize_invoice_status(s) for s in invoice_statuses],
            'contract_statuses': list(Contract.DEFAULT_STATUSES),
            'policy_statuses': list(Policy.DEFAULT_STATUSES),
            'supplier_statuses': list(Supplier.DEFAULT_STATUSES),
            'purchase_statuses': list(Purchase.DEFAULT_STATUSES),
            'shipment_statuses': list(Shipment.DEFAULT_STATUSES),
            'program_statuses': list(Program.DEFAULT_STATUSES),
            'enrollment_statuses': list(Enrollment.DEFAULT_STATUSES),
            'membership_statuses': list(Membership.DEFAULT_STATUSES),
            'booking_statuses': list(Booking.DEFAULT_STATUSES),
            'vehicle_statuses': list(Vehicle.DEFAULT_STATUSES),
            'property_statuses': list(Property.DEFAULT_STATUSES),
            'asset_statuses': list(Asset.DEFAULT_STATUSES),
            'payment_methods': list(Payment.DEFAULT_METHODS),
            'payment_statuses': list(Payment.DEFAULT_STATUSES),
            'job_statuses': list(Job.DEFAULT_STATUSES),
            'appointment_statuses': list(Appointment.DEFAULT_STATUSES),
            'ticket_statuses': [serialize_ticket_status(s) for s in ticket_statuses],
            'ticket_priorities': list(Ticket.DEFAULT_PRIORITIES),
            'ticket_sentiments': list(Ticket.SENTIMENT_CHOICES),
            'subscription_cancellation_risks': list(CustomerSubscription.CANCELLATION_RISK_CHOICES),
            'campaign_channels': CAMPAIGN_CHANNEL_OPTIONS,
            'campaign_statuses': list(Campaign.EDITABLE_STATUSES),
            'activity_types': list(Activity.VALID_ALL_TYPES),
        },
    }


def get_cached_crm_options_bundle(workspace, user) -> dict:
    """Return cached CRM lookup options with serialized JSON text and ETag, isolated by workspace and caller."""
    caller_scope = build_caller_cache_scope(user, workspace)
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_LOOKUP_RECORDS, DOMAIN_MEMBERS, DOMAIN_ROLES),
        key_suffix=f'crm_options:{caller_scope}',
        scope=f'crm_options:{caller_scope}',
        loader=lambda: _compute_crm_options(workspace, user),
    )


def get_crm_options(workspace, user) -> dict:
    """Return workspace assignees, roles, readable Accounts/Contacts summaries, and choice constants."""
    return dict(get_cached_crm_options_bundle(workspace, user)['payload'])


_GHANA_CITY_TO_REGION: tuple[tuple[str, str], ...] = (
    ('accra', 'Greater Accra'),
    ('tema', 'Greater Accra'),
    ('madina', 'Greater Accra'),
    ('kasoa', 'Central'),
    ('spintex', 'Greater Accra'),
    ('east legon', 'Greater Accra'),
    ('cantonments', 'Greater Accra'),
    ('osu', 'Greater Accra'),
    ('labadi', 'Greater Accra'),
    ('kumasi', 'Ashanti'),
    ('obuasi', 'Ashanti'),
    ('suame', 'Ashanti'),
    ('ejisu', 'Ashanti'),
    ('takoradi', 'Western'),
    ('sekondi', 'Western'),
    ('tarkwa', 'Western'),
    ('sefwi', 'Western North'),
    ('bibiani', 'Western North'),
    ('tamale', 'Northern'),
    ('yendi', 'Northern'),
    ('koforidua', 'Eastern'),
    ('nsawam', 'Eastern'),
    ('nkawkaw', 'Eastern'),
    ('cape coast', 'Central'),
    ('winneba', 'Central'),
    ('ho', 'Volta'),
    ('hohoe', 'Volta'),
    ('keta', 'Volta'),
    ('sunyani', 'Bono'),
    ('berekum', 'Bono'),
    ('techiman', 'Bono East'),
    ('kintampo', 'Bono East'),
    ('goaso', 'Ahafo'),
    ('bolgatanga', 'Upper East'),
    ('navrongo', 'Upper East'),
    ('wa', 'Upper West'),
    ('damongo', 'Savannah'),
    ('nalerigu', 'North East'),
    ('dambai', 'Oti'),
)

_DASHBOARD_PANE_MAP: dict[str, str] = {
    'account': 'accounts',
    'contact': 'contacts',
    'lead': 'leads',
    'deal': 'deals',
    'product': 'products',
    'invoice': 'invoicing',
    'customer_subscription': 'invoicing',
    'contract': 'contracts',
    'policy': 'policies',
    'job': 'jobs',
    'appointment': 'appointments',
    'visit': 'visits',
    'ticket': 'tickets',
    'campaign': 'campaigns',
    'supplier': 'suppliers',
    'purchase': 'purchases',
    'shipment': 'shipments',
    'program': 'programs',
    'enrollment': 'enrollments',
    'membership': 'memberships',
    'booking': 'bookings',
    'vehicle': 'vehicles',
    'property': 'properties',
    'asset': 'assets',
}


def _map_city_to_ghana_region(city: str | None) -> str | None:
    cleaned = ' '.join((city or '').strip().lower().split())
    if not cleaned:
        return None
    for token, region in _GHANA_CITY_TO_REGION:
        if token in cleaned:
            return region
    return None


def _build_dashboard_ghana_hubs(workspace, user, vis_q, readable_object_keys) -> dict | None:
    if (
        'account' not in readable_object_keys
        or not _is_field_visible(user, workspace, 'account', 'city')
    ):
        return None

    rows = (
        Account.objects.filter(workspace=workspace)
        .filter(vis_q)
        .exclude(city='')
        .values_list('city', flat=True)
    )
    city_counts: dict[str, tuple[str, int]] = {}
    region_counts: dict[str, int] = {}
    total_with_city = 0

    for raw_city in rows:
        city_name = ' '.join((raw_city or '').strip().split())
        if not city_name:
            continue
        total_with_city += 1
        region = _map_city_to_ghana_region(city_name)
        key = city_name.lower()
        prev = city_counts.get(key)
        if prev is None:
            city_counts[key] = (city_name, 1)
        else:
            city_counts[key] = (prev[0], prev[1] + 1)
        if region:
            region_counts[region] = region_counts.get(region, 0) + 1

    sorted_cities = sorted(
        city_counts.values(),
        key=lambda item: (-item[1], item[0].lower()),
    )[:4]
    cities_payload = [
        {
            'name': name,
            'region': _map_city_to_ghana_region(name) or 'Other',
            'count': cnt,
            'percent': round((cnt / total_with_city) * 100) if total_with_city else 0,
        }
        for name, cnt in sorted_cities
    ]
    regions_payload = {
        region: {
            'count': cnt,
            'percent': round((cnt / total_with_city) * 100) if total_with_city else 0,
        }
        for region, cnt in sorted(
            region_counts.items(),
            key=lambda item: (-item[1], item[0]),
        )
    }
    return {
        'total_accounts_with_city': total_with_city,
        'cities': cities_payload,
        'regions': regions_payload,
    }


def _build_dashboard_velocity_series(
    *,
    deals_qs,
    deal_readable: bool,
    amount_visible: bool,
    visit_qs,
    appointment_qs,
    activity_qs,
    today: date,
) -> dict[str, list[dict]]:
    """Aggregate real record dates into week/month/year/all buckets for SVG charts."""
    week_buckets: list[tuple[str, date, date]] = []
    for offset in range(6, -1, -1):
        d = today - timedelta(days=offset)
        week_buckets.append((d.strftime('%a'), d, d))

    month_buckets: list[tuple[str, date, date]] = []
    for idx in range(3, -1, -1):
        end_d = today - timedelta(days=idx * 7)
        start_d = end_d - timedelta(days=6)
        month_buckets.append((f'Wk {4 - idx}', start_d, end_d))

    def _shift_month(base: date, delta_months: int) -> tuple[int, int]:
        zero_m = (base.year * 12 + (base.month - 1)) + delta_months
        return zero_m // 12, (zero_m % 12) + 1

    year_buckets: list[tuple[str, date, date]] = []
    for m_off in range(-5, 1):
        yr, mo = _shift_month(today, m_off)
        start_d = date(yr, mo, 1)
        next_yr, next_mo = _shift_month(start_d, 1)
        end_d = date(next_yr, next_mo, 1) - timedelta(days=1)
        year_buckets.append((start_d.strftime('%b'), start_d, end_d))

    records_with_dates: list[tuple[date, float]] = []
    if deal_readable and deals_qs is not None:
        for close_d, created_dt, amt in deals_qs.values_list('target_close_date', 'created_at', 'amount'):
            ref_d = close_d or timezone.localdate(created_dt)
            records_with_dates.append((ref_d, float(amt or 0) if amount_visible else 1.0))
    else:
        if visit_qs is not None:
            for dt in visit_qs.values_list('date', flat=True):
                if dt:
                    records_with_dates.append((timezone.localdate(dt), 1.0))
        if appointment_qs is not None:
            for dt in appointment_qs.values_list('scheduled_at', flat=True):
                if dt:
                    records_with_dates.append((timezone.localdate(dt), 1.0))
        if activity_qs is not None:
            for due_dt, created_dt in activity_qs.values_list('due_at', 'created_at'):
                ref_dt = due_dt or created_dt
                if ref_dt:
                    records_with_dates.append((timezone.localdate(ref_dt), 1.0))

    def _fill(buckets: list[tuple[str, date, date]]) -> list[dict]:
        series = []
        for label, start_d, end_d in buckets:
            cnt = 0
            val = 0.0
            for rec_d, metric in records_with_dates:
                if start_d <= rec_d <= end_d:
                    cnt += 1
                    val += metric
            series.append({'label': label, 'count': cnt, 'value': round(val, 2)})
        return series

    return {
        'week': _fill(week_buckets),
        'month': _fill(month_buckets),
        'year': _fill(year_buckets),
        'all': _fill(year_buckets),
    }


def _normalize_dashboard_period(period: str | None) -> str:
    norm = str(period or '').strip().lower()
    if norm in ('this_month', 'quarter', 'ytd', 'all_time'):
        return norm
    return 'all_time'


def _resolve_dashboard_period_start(period: str, now) -> datetime | None:
    local_now = timezone.localtime(now)
    if period == 'this_month':
        return local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == 'quarter':
        quarter_month = ((local_now.month - 1) // 3) * 3 + 1
        return local_now.replace(month=quarter_month, day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == 'ytd':
        return local_now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return None


def _build_deal_analytics(workspace, deal_qs, *, user=None, pipeline_id=None) -> dict:
    """Compute cycle velocity, win/loss reason breakdowns, and per-pipeline conversion funnels."""
    stage_visible = _is_field_visible(user, workspace, 'deal', 'stage')
    amount_visible = _is_field_visible(user, workspace, 'deal', 'amount')
    if not stage_visible:
        return {
            'cycle_velocity': {'avg_days': None, 'closed_count': 0},
            'win_loss_reasons': {'won': [], 'lost': []},
            'pipeline_funnels': [],
            'available_pipelines': [],
            'selected_pipeline_id': None,
        }

    default_pipeline = ensure_workspace_pipeline(workspace, require_enabled=False)
    pipelines = (
        list(Pipeline.objects.filter(workspace=workspace).order_by('-is_default', 'id'))
        if default_pipeline is not None
        else []
    )

    scoped_pipeline_id = None
    if pipeline_id is not None and str(pipeline_id).strip().lower() not in ('', 'all'):
        try:
            pid_int = int(pipeline_id)
            if any(p.id == pid_int for p in pipelines):
                scoped_pipeline_id = pid_int
        except (TypeError, ValueError):
            scoped_pipeline_id = None

    analytics_deal_qs = deal_qs
    if scoped_pipeline_id is not None:
        if default_pipeline is not None and scoped_pipeline_id == default_pipeline.id:
            analytics_deal_qs = deal_qs.filter(Q(pipeline_id=scoped_pipeline_id) | Q(pipeline_id__isnull=True))
        else:
            analytics_deal_qs = deal_qs.filter(pipeline_id=scoped_pipeline_id)

    # 1. Pipeline-scoped cycle velocity (created_at -> closed_at)
    durations_days: list[float] = []
    for created_at, closed_at in analytics_deal_qs.filter(closed_at__isnull=False).values_list(
        'created_at', 'closed_at'
    ):
        if created_at and closed_at:
            diff_days = max(0.0, (closed_at - created_at).total_seconds() / 86400.0)
            durations_days.append(diff_days)
    avg_cycle_days = (
        round(sum(durations_days) / len(durations_days), 1)
        if durations_days
        else None
    )

    # 2. Win/loss reason breakdown
    won_reasons_map: dict[str, dict] = {}
    lost_reasons_map: dict[str, dict] = {}
    closed_reason_rows = (
        analytics_deal_qs.filter(
            Q(pipeline_stage__outcome__in=[PipelineStage.OUTCOME_WON, PipelineStage.OUTCOME_LOST])
            | Q(pipeline_stage__isnull=True, stage__iexact='won')
            | Q(pipeline_stage__isnull=True, stage__iexact='lost')
        )
        .values('pipeline_stage__outcome', 'stage', 'close_reason')
        .annotate(cnt=Count('id'), val=Sum('amount'))
    )
    for row in closed_reason_rows:
        outcome = row['pipeline_stage__outcome'] or PipelineStage.STARTER_STAGE_OUTCOMES.get(
            (row['stage'] or '').strip().lower(),
            PipelineStage.OUTCOME_OPEN,
        )
        if outcome not in (PipelineStage.OUTCOME_WON, PipelineStage.OUTCOME_LOST):
            continue
        reason_label = (row['close_reason'] or '').strip() or 'Unspecified'
        bucket = won_reasons_map if outcome == PipelineStage.OUTCOME_WON else lost_reasons_map
        entry = bucket.setdefault(reason_label, {'count': 0, 'amount': Decimal('0.00')})
        entry['count'] += int(row['cnt'] or 0)
        if amount_visible:
            entry['amount'] += row['val'] or Decimal('0.00')

    def _format_reasons(reason_map: dict[str, dict]) -> list[dict]:
        items = [
            {
                'reason': key,
                'count': val['count'],
                'total_amount': f'{val["amount"]:.2f}' if amount_visible else None,
            }
            for key, val in reason_map.items()
        ]
        items.sort(key=lambda item: (-item['count'], item['reason'].lower()))
        return items

    # 3. Per-pipeline cumulative conversion funnels
    all_stages = (
        list(
            PipelineStage.objects.filter(workspace=workspace).order_by(
                'pipeline_id', 'position', 'id'
            )
        )
        if pipelines
        else []
    )
    stages_by_pid: dict[int, list[PipelineStage]] = {p.id: [] for p in pipelines}
    for st in all_stages:
        if st.pipeline_id in stages_by_pid:
            stages_by_pid[st.pipeline_id].append(st)

    stage_stats: dict[int, dict] = {
        st.id: {'count': 0, 'amount': Decimal('0.00')}
        for st in all_stages
    }
    stages_by_pid_lower = {
        pid: {s.name.lower(): s for s in st_list}
        for pid, st_list in stages_by_pid.items()
    }
    agg_rows = deal_qs.values('pipeline_id', 'pipeline_stage_id', 'stage').annotate(
        cnt=Count('id'),
        val=Sum('amount'),
    )
    for row in agg_rows:
        sid = row['pipeline_stage_id']
        if sid not in stage_stats and default_pipeline is not None:
            pid = row['pipeline_id'] or default_pipeline.id
            matched = stages_by_pid_lower.get(pid, {}).get(
                (row['stage'] or '').strip().lower()
            )
            sid = matched.id if matched else None
        if sid is not None and sid in stage_stats:
            stage_stats[sid]['count'] += int(row['cnt'] or 0)
            if amount_visible:
                stage_stats[sid]['amount'] += row['val'] or Decimal('0.00')

    pipeline_funnels: list[dict] = []
    for p in pipelines:
        p_stages = stages_by_pid.get(p.id, [])
        open_stages = [s for s in p_stages if s.outcome == PipelineStage.OUTCOME_OPEN]
        won_stages = [s for s in p_stages if s.outcome == PipelineStage.OUTCOME_WON]
        lost_stages = [s for s in p_stages if s.outcome == PipelineStage.OUTCOME_LOST]

        p_open_cnt = sum(stage_stats[s.id]['count'] for s in open_stages)
        p_won_cnt = sum(stage_stats[s.id]['count'] for s in won_stages)
        p_lost_cnt = sum(stage_stats[s.id]['count'] for s in lost_stages)
        p_open_val = sum((stage_stats[s.id]['amount'] for s in open_stages), Decimal('0.00'))
        p_won_val = sum((stage_stats[s.id]['amount'] for s in won_stages), Decimal('0.00'))
        p_lost_val = sum((stage_stats[s.id]['amount'] for s in lost_stages), Decimal('0.00'))
        p_closed_cnt = p_won_cnt + p_lost_cnt

        funnel_stages = open_stages + won_stages
        steps: list[dict] = []
        first_cum = 0
        prev_cum = 0
        for idx, st in enumerate(funnel_stages):
            if st.outcome == PipelineStage.OUTCOME_OPEN:
                open_idx = open_stages.index(st)
                later_open = open_stages[open_idx:]
                cum_cnt = sum(stage_stats[s.id]['count'] for s in later_open) + p_won_cnt
                cum_val = (
                    sum((stage_stats[s.id]['amount'] for s in later_open), Decimal('0.00'))
                    + p_won_val
                )
            else:
                won_idx = won_stages.index(st)
                later_won = won_stages[won_idx:]
                cum_cnt = sum(stage_stats[s.id]['count'] for s in later_won)
                cum_val = sum((stage_stats[s.id]['amount'] for s in later_won), Decimal('0.00'))

            if idx == 0:
                first_cum = cum_cnt
                step_pct = 100.0 if cum_cnt > 0 else 0.0
                overall_pct = 100.0 if cum_cnt > 0 else 0.0
            else:
                step_pct = round((cum_cnt / prev_cum) * 100, 1) if prev_cum > 0 else 0.0
                overall_pct = round((cum_cnt / first_cum) * 100, 1) if first_cum > 0 else 0.0
            prev_cum = cum_cnt

            steps.append({
                'stage_id': st.id,
                'name': st.name,
                'tone': st.tone,
                'outcome': st.outcome,
                'stage_count': stage_stats[st.id]['count'],
                'stage_amount': (
                    f'{stage_stats[st.id]["amount"]:.2f}' if amount_visible else None
                ),
                'cumulative_count': cum_cnt,
                'cumulative_amount': f'{cum_val:.2f}' if amount_visible else None,
                'step_conversion_pct': step_pct,
                'overall_conversion_pct': overall_pct,
            })

        pipeline_funnels.append({
            'pipeline_id': p.id,
            'pipeline_name': p.name,
            'is_default': bool(p.is_default),
            'open_count': p_open_cnt,
            'won_count': p_won_cnt,
            'lost_count': p_lost_cnt,
            'win_rate': round((p_won_cnt / p_closed_cnt) * 100) if p_closed_cnt else None,
            'open_value': f'{p_open_val:.2f}' if amount_visible else None,
            'won_value': f'{p_won_val:.2f}' if amount_visible else None,
            'lost_value': f'{p_lost_val:.2f}' if amount_visible else None,
            'steps': steps,
        })

    available_pipelines = [
        {
            'id': p.id,
            'name': p.name,
            'is_default': bool(p.is_default),
        }
        for p in pipelines
    ]

    return {
        'cycle_velocity': {
            'avg_days': avg_cycle_days,
            'closed_count': len(durations_days),
            'pipeline_id': scoped_pipeline_id,
        },
        'win_loss_reasons': {
            'won': _format_reasons(won_reasons_map),
            'lost': _format_reasons(lost_reasons_map),
            'pipeline_id': scoped_pipeline_id,
        },
        'pipeline_funnels': pipeline_funnels,
        'available_pipelines': available_pipelines,
        'selected_pipeline_id': scoped_pipeline_id,
    }


def _compute_workspace_dashboard_summary(
    workspace,
    user,
    *,
    period: str = 'all_time',
    pipeline_id=None,
) -> dict:
    """Compute role-, visibility-, and pack-aware record counts, pipeline metrics, and bento widgets."""
    ensure_workspace_catalog(workspace)
    vis_q = build_record_visibility_q(user, workspace)
    now = timezone.now()
    today = timezone.localdate(now)
    norm_period = _normalize_dashboard_period(period)
    period_start = _resolve_dashboard_period_start(norm_period, now)
    enabled_keys = set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True)
        .values_list('object_key', flat=True)
    )

    s21_keys = (
        'account',
        'contact',
        'lead',
        'deal',
        'job',
        'appointment',
        'visit',
        'ticket',
        'activity',
        'product',
        'invoice',
        'payment',
        'customer_subscription',
        'contract',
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
    readable_object_keys = [
        obj_key
        for obj_key in s21_keys
        if obj_key in enabled_keys and user_has_object_right(user, workspace, obj_key, 'read')
    ]
    if is_workspace_owner(user, workspace):
        counts_by_object = (
            get_workspace_table_record_counts(workspace, readable_object_keys)
            if readable_object_keys
            else {}
        )
    else:
        counts_by_object = {
            obj_key: CRM_MODELS_BY_KEY[obj_key].objects.filter(workspace=workspace).filter(vis_q).count()
            for obj_key in readable_object_keys
        }
    total_records = sum(counts_by_object.values())

    open_counts: dict[str, int] = {}
    if 'lead' in readable_object_keys:
        open_counts['lead_open'] = Lead.objects.filter(
            workspace=workspace,
            status=Lead.STATUS_OPEN,
        ).filter(vis_q).count()
    if 'job' in readable_object_keys:
        open_counts['job_open'] = Job.objects.filter(
            workspace=workspace,
            status__in=('Pending', 'In Progress'),
        ).filter(vis_q).count()
    if 'appointment' in readable_object_keys:
        open_counts['appointment_upcoming'] = Appointment.objects.filter(
            workspace=workspace,
            status__in=('Scheduled', 'Confirmed'),
        ).filter(vis_q).count()
    if 'visit' in readable_object_keys and _is_field_visible(user, workspace, 'visit', 'follow_up'):
        open_counts['visit_with_follow_up'] = Visit.objects.filter(
            workspace=workspace,
        ).exclude(follow_up='').filter(vis_q).count()
    if 'ticket' in readable_object_keys:
        ticket_closed_q = Q(ticket_status__is_closed=True) | (
            Q(ticket_status__isnull=True) & Q(status__in=('Resolved', 'Closed'))
        )
        open_counts['ticket_open'] = (
            Ticket.objects.filter(workspace=workspace)
            .exclude(ticket_closed_q)
            .filter(vis_q)
            .count()
        )
    if 'activity' in readable_object_keys:
        open_counts['task_open'] = Activity.objects.filter(
            workspace=workspace,
            activity_type=Activity.TYPE_TASK,
            is_completed=False,
        ).filter(vis_q).count()

    deal_summary = None
    active_deals: list[dict] = []
    deal_qs = None
    period_deal_qs = None
    if 'deal' in readable_object_keys:
        deal_qs = Deal.objects.filter(workspace=workspace).filter(vis_q)
        period_deal_qs = (
            deal_qs.filter(created_at__gte=period_start)
            if period_start is not None
            else deal_qs
        )
        stage_summary = _build_deal_stage_summary(workspace, period_deal_qs, user=user)
        deal_analytics = _build_deal_analytics(
            workspace,
            period_deal_qs,
            user=user,
            pipeline_id=pipeline_id,
        )
        won_count = stage_summary.get('won_count') or 0
        lost_count = stage_summary.get('lost_count') or 0
        closed_count = won_count + lost_count
        total_deal_count = period_deal_qs.count() if period_start is not None else counts_by_object.get('deal', 0)
        open_deal_count = stage_summary.get('open_count')
        if open_deal_count is None:
            open_deal_count = max(0, total_deal_count - closed_count)
        win_rate = round((won_count / closed_count) * 100) if closed_count else None
        deal_summary = {
            'total_count': total_deal_count,
            'open_count': open_deal_count,
            'won_count': won_count,
            'lost_count': lost_count,
            'win_rate': win_rate,
            **stage_summary,
            **deal_analytics,
        }

        acc_visible = _is_field_visible(user, workspace, 'deal', 'account')
        con_visible = _is_field_visible(user, workspace, 'deal', 'contact')
        amt_visible = _is_field_visible(user, workspace, 'deal', 'amount')
        stage_visible = _is_field_visible(user, workspace, 'deal', 'stage')
        prob_visible = _is_field_visible(user, workspace, 'deal', 'win_probability')
        close_visible = _is_field_visible(user, workspace, 'deal', 'target_close_date')

        for deal in deal_qs.select_related('account', 'contact', 'pipeline_stage').order_by('-updated_at', '-id')[:6]:
            row = {
                'id': deal.id,
                'record_code': f'{RECORD_CODE_PREFIXES["deal"]}-{deal.id}',
                'title': _get_visible_record_label(deal, 'deal', user=user, workspace=workspace),
                'updated_at': deal.updated_at.isoformat(),
            }
            if acc_visible and deal.account_id and deal.account and user_can_see_record(user, workspace, deal.account):
                row['account_id'] = deal.account_id
                row['account_name'] = _get_visible_record_label(deal.account, 'account', user=user, workspace=workspace)
            if con_visible and deal.contact_id and deal.contact and user_can_see_record(user, workspace, deal.contact):
                row['contact_id'] = deal.contact_id
                row['contact_name'] = _get_visible_record_label(deal.contact, 'contact', user=user, workspace=workspace)
            if amt_visible and deal.amount is not None:
                row['amount'] = f'{deal.amount:.2f}'
            if stage_visible:
                row['stage'] = deal.stage
                row['stage_tone'] = _resolve_deal_stage_tone(deal)
            if prob_visible and deal.win_probability is not None:
                row['win_probability'] = int(deal.win_probability)
            if close_visible and deal.target_close_date is not None:
                row['target_close_date'] = deal.target_close_date.isoformat()
            active_deals.append(row)

    # Activity / Task Summary (Row 1 KPI & Row 2 Action Items Checklist)
    task_summary = None
    activity_breakdown = None
    activity_qs = None
    period_activity_qs = None
    if 'activity' in readable_object_keys:
        activity_qs = Activity.objects.filter(workspace=workspace).filter(vis_q)
        period_activity_qs = (
            activity_qs.filter(created_at__gte=period_start)
            if period_start is not None
            else activity_qs
        )
        type_rows = period_activity_qs.values('activity_type').annotate(cnt=Count('id'))
        counts_by_type = {'note': 0, 'task': 0, 'call': 0, 'meeting': 0}
        for row in type_rows:
            t_key = row['activity_type']
            if t_key in counts_by_type:
                counts_by_type[t_key] = int(row['cnt'] or 0)
        activity_breakdown = {
            **counts_by_type,
            'total': sum(counts_by_type.values()),
        }

        tasks_qs = activity_qs.filter(activity_type=Activity.TYPE_TASK)
        task_total = tasks_qs.count()
        completed_visible = _is_field_visible(user, workspace, 'activity', 'is_completed')
        due_visible = _is_field_visible(user, workspace, 'activity', 'due_at')
        completed_count = tasks_qs.filter(is_completed=True).count() if completed_visible else 0
        open_task_count = max(0, task_total - completed_count) if completed_visible else task_total
        overdue_count = (
            tasks_qs.filter(is_completed=False, due_at__lt=now).count()
            if (completed_visible and due_visible)
            else 0
        )
        can_toggle_tasks = (
            user_has_object_right(user, workspace, 'activity', 'update')
            and (
                is_workspace_owner(user, workspace)
                or get_user_field_rights(user, workspace, 'activity').get('is_completed') == FIELD_RIGHT_EDITABLE
            )
        )
        act_field_rights = get_user_field_rights(user, workspace, 'activity')
        creatable_target_types = [
            obj_key for obj_key in Activity.VALID_TARGET_OBJECTS
            if obj_key in readable_object_keys
        ]
        can_create_tasks = (
            user_has_object_right(user, workspace, 'activity', 'create')
            and bool(creatable_target_types)
            and (
                is_workspace_owner(user, workspace)
                or (
                    act_field_rights.get('summary') == FIELD_RIGHT_EDITABLE
                    and act_field_rights.get('activity_type') == FIELD_RIGHT_EDITABLE
                )
            )
        )

        ordered_tasks = list(tasks_qs.order_by('is_completed', 'due_at', '-updated_at', '-id')[:6])
        task_items: list[dict] = []
        for act in ordered_tasks:
            item = {
                'id': act.id,
                'record_code': f'{RECORD_CODE_PREFIXES["activity"]}-{act.id}',
                'summary': _get_visible_record_label(act, 'activity', user=user, workspace=workspace),
                'target_object_type': act.target_object_type,
                'target_pane_id': _DASHBOARD_PANE_MAP.get(act.target_object_type),
                'target_object_id': act.target_object_id,
                'target_record_label': _resolve_target_record_label(
                    workspace,
                    act.target_object_type,
                    act.target_object_id,
                    user=user,
                ),
            }
            if completed_visible:
                item['is_completed'] = bool(act.is_completed)
            if due_visible and act.due_at is not None:
                item['due_at'] = act.due_at.isoformat()
                item['is_overdue'] = bool((not act.is_completed) and act.due_at < now)
            else:
                item['is_overdue'] = False
            task_items.append(item)

        task_summary = {
            'total_count': task_total,
            'completed_count': completed_count,
            'open_count': open_task_count,
            'overdue_count': overdue_count,
            'can_toggle': can_toggle_tasks,
            'can_create': can_create_tasks,
            'creatable_target_types': creatable_target_types,
            'items': task_items,
        }

    # Visits & Appointments for Healthcare / service timelines
    recent_visits: list[dict] = []
    visit_qs = None
    if 'visit' in readable_object_keys:
        visit_qs = Visit.objects.filter(workspace=workspace).filter(vis_q)
        v_con_vis = _is_field_visible(user, workspace, 'visit', 'contact')
        v_date_vis = _is_field_visible(user, workspace, 'visit', 'date')
        v_fu_vis = _is_field_visible(user, workspace, 'visit', 'follow_up')
        for v in visit_qs.select_related('contact').order_by('-date', '-id')[:6]:
            row = {
                'id': v.id,
                'record_code': f'{RECORD_CODE_PREFIXES["visit"]}-{v.id}',
                'reason': _get_visible_record_label(v, 'visit', user=user, workspace=workspace),
            }
            if v_con_vis and v.contact_id and v.contact and user_can_see_record(user, workspace, v.contact):
                row['contact_id'] = v.contact_id
                row['contact_name'] = _get_visible_record_label(v.contact, 'contact', user=user, workspace=workspace)
            if v_date_vis and v.date:
                row['date'] = v.date.isoformat()
            if v_fu_vis and v.follow_up:
                row['follow_up'] = v.follow_up
            recent_visits.append(row)

    upcoming_appointments: list[dict] = []
    appointment_qs = None
    if 'appointment' in readable_object_keys:
        appointment_qs = Appointment.objects.filter(workspace=workspace).filter(vis_q)
        a_con_vis = _is_field_visible(user, workspace, 'appointment', 'contact')
        a_sched_vis = _is_field_visible(user, workspace, 'appointment', 'scheduled_at')
        a_status_vis = _is_field_visible(user, workspace, 'appointment', 'status')
        for a in appointment_qs.select_related('contact').order_by('-scheduled_at', '-id')[:6]:
            row = {
                'id': a.id,
                'record_code': f'{RECORD_CODE_PREFIXES["appointment"]}-{a.id}',
                'title': _get_visible_record_label(a, 'appointment', user=user, workspace=workspace),
            }
            if a_con_vis and a.contact_id and a.contact and user_can_see_record(user, workspace, a.contact):
                row['contact_id'] = a.contact_id
                row['contact_name'] = _get_visible_record_label(a.contact, 'contact', user=user, workspace=workspace)
            if a_sched_vis and a.scheduled_at:
                row['scheduled_at'] = a.scheduled_at.isoformat()
            if a_status_vis:
                row['status'] = a.status
            upcoming_appointments.append(row)

    # Active Tickets SLA Queue (Row 3 Right Bottom)
    active_tickets: list[dict] = []
    if 'ticket' in readable_object_keys:
        t_qs = Ticket.objects.filter(workspace=workspace).filter(vis_q).select_related(
            'account',
            'contact',
            'ticket_status',
        )
        t_closed_q = Q(ticket_status__is_closed=True) | (
            Q(ticket_status__isnull=True) & Q(status__in=('Resolved', 'Closed'))
        )
        open_t = list(t_qs.exclude(t_closed_q).order_by('-updated_at', '-id')[:4])
        if len(open_t) < 4:
            seen_ids = {t.id for t in open_t}
            extra_t = list(t_qs.exclude(id__in=seen_ids).order_by('-updated_at', '-id')[: 4 - len(open_t)])
            open_t.extend(extra_t)
        t_status_vis = _is_field_visible(user, workspace, 'ticket', 'status')
        t_prio_vis = _is_field_visible(user, workspace, 'ticket', 'priority')
        t_acc_vis = _is_field_visible(user, workspace, 'ticket', 'account')
        for t in open_t:
            row = {
                'id': t.id,
                'record_code': f'{RECORD_CODE_PREFIXES["ticket"]}-{t.id}',
                'title': _get_visible_record_label(t, 'ticket', user=user, workspace=workspace),
                'updated_at': t.updated_at.isoformat(),
            }
            if t_status_vis:
                row['status'] = t.status
                row['status_tone'] = _resolve_ticket_status_tone(t)
                row['status_is_closed'] = t.status_is_closed
            if t_prio_vis:
                row['priority'] = t.priority
            if t_acc_vis and t.account_id and t.account and user_can_see_record(user, workspace, t.account):
                row['account_name'] = _get_visible_record_label(t.account, 'account', user=user, workspace=workspace)
            active_tickets.append(row)

    ghana_hubs = _build_dashboard_ghana_hubs(workspace, user, vis_q, readable_object_keys)
    velocity_series = _build_dashboard_velocity_series(
        deals_qs=period_deal_qs if period_deal_qs is not None else deal_qs,
        deal_readable='deal' in readable_object_keys,
        amount_visible=_is_field_visible(user, workspace, 'deal', 'amount'),
        visit_qs=visit_qs,
        appointment_qs=appointment_qs,
        activity_qs=period_activity_qs if period_activity_qs is not None else activity_qs,
        today=today,
    )

    latest_audit_res = list_workspace_audit_entries(workspace, user, page=1, page_size=1)
    latest_audit = latest_audit_res['results'][0] if latest_audit_res.get('results') else None

    recent_candidates: list[tuple[datetime, dict]] = []
    for obj_key, pane_id in _DASHBOARD_PANE_MAP.items():
        if obj_key not in readable_object_keys:
            continue
        model_cls = CRM_MODELS_BY_KEY[obj_key]
        row_qs = model_cls.objects.filter(workspace=workspace).filter(vis_q)
        if obj_key == 'visit':
            row_qs = row_qs.select_related('contact')
        rows = row_qs.order_by('-updated_at', '-id')[:4]
        for row in rows:
            meta_parts: list[str] = []
            if obj_key == 'account':
                if _is_field_visible(user, workspace, 'account', 'city') and row.city:
                    meta_parts.append(row.city)
                elif _is_field_visible(user, workspace, 'account', 'email') and row.email:
                    meta_parts.append(row.email)
                else:
                    meta_parts.append('Account')
            elif obj_key == 'contact':
                if _is_field_visible(user, workspace, 'contact', 'title') and row.title:
                    meta_parts.append(row.title)
                elif _is_field_visible(user, workspace, 'contact', 'email') and row.email:
                    meta_parts.append(row.email)
                else:
                    meta_parts.append(_get_contact_screen_label(workspace))
            elif obj_key == 'lead':
                if _is_field_visible(user, workspace, 'lead', 'company') and row.company:
                    meta_parts.append(row.company)
                if _is_field_visible(user, workspace, 'lead', 'status'):
                    meta_parts.append('Converted' if row.status == Lead.STATUS_CONVERTED else row.status.title())
            elif obj_key == 'deal':
                if _is_field_visible(user, workspace, 'deal', 'stage'):
                    meta_parts.append(row.stage)
                if _is_field_visible(user, workspace, 'deal', 'amount'):
                    meta_parts.append(f'GHS {row.amount:.2f}')
            elif obj_key == 'job':
                if _is_field_visible(user, workspace, 'job', 'status'):
                    meta_parts.append(row.status)
            elif obj_key == 'appointment':
                if _is_field_visible(user, workspace, 'appointment', 'status'):
                    meta_parts.append(row.status)
            elif obj_key == 'visit':
                if (
                    _is_field_visible(user, workspace, 'visit', 'contact')
                    and row.contact_id
                    and row.contact
                    and user_can_see_record(user, workspace, row.contact)
                ):
                    meta_parts.append(
                        _get_visible_record_label(row.contact, 'contact', user=user, workspace=workspace)
                    )
                if _is_field_visible(user, workspace, 'visit', 'date') and row.date:
                    meta_parts.append(row.date.strftime('%Y-%m-%d'))
            elif obj_key == 'ticket':
                if _is_field_visible(user, workspace, 'ticket', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'ticket', 'priority'):
                    meta_parts.append(row.priority)
            elif obj_key == 'campaign':
                if _is_field_visible(user, workspace, 'campaign', 'channel'):
                    meta_parts.append(CAMPAIGN_CHANNEL_LABELS.get(row.channel, row.channel))
                if _is_field_visible(user, workspace, 'campaign', 'status'):
                    meta_parts.append(row.status)
            elif obj_key == 'product':
                if _is_field_visible(user, workspace, 'product', 'sku') and row.sku:
                    meta_parts.append(row.sku)
                if _is_field_visible(user, workspace, 'product', 'unit_price'):
                    meta_parts.append(f'GHS {row.unit_price:.2f}')
            elif obj_key == 'invoice':
                if _is_field_visible(user, workspace, 'invoice', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'invoice', 'total_amount'):
                    meta_parts.append(f'GHS {row.total_amount:.2f}')
            elif obj_key == 'contract':
                if _is_field_visible(user, workspace, 'contract', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'contract', 'value'):
                    meta_parts.append(f'GHS {row.value:.2f}')
            elif obj_key == 'policy':
                if _is_field_visible(user, workspace, 'policy', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'policy', 'premium'):
                    meta_parts.append(f'GHS {row.premium:.2f}')
            elif obj_key == 'customer_subscription':
                if _is_field_visible(user, workspace, 'customer_subscription', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'customer_subscription', 'amount'):
                    meta_parts.append(f'GHS {row.amount:.2f}')
            elif obj_key == 'supplier':
                if _is_field_visible(user, workspace, 'supplier', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'supplier', 'city') and row.city:
                    meta_parts.append(row.city)
            elif obj_key == 'purchase':
                if _is_field_visible(user, workspace, 'purchase', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'purchase', 'total_amount'):
                    meta_parts.append(f'GHS {row.total_amount:.2f}')
            elif obj_key == 'shipment':
                if _is_field_visible(user, workspace, 'shipment', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'shipment', 'destination') and row.destination:
                    meta_parts.append(row.destination)
            elif obj_key == 'program':
                if _is_field_visible(user, workspace, 'program', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'program', 'code') and row.code:
                    meta_parts.append(row.code)
            elif obj_key == 'enrollment':
                if _is_field_visible(user, workspace, 'enrollment', 'status'):
                    meta_parts.append(row.status)
            elif obj_key == 'membership':
                if _is_field_visible(user, workspace, 'membership', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'membership', 'fee') and row.fee is not None:
                    meta_parts.append(f'GHS {row.fee:.2f}')
            elif obj_key == 'booking':
                if _is_field_visible(user, workspace, 'booking', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'booking', 'start_date') and row.start_date:
                    meta_parts.append(row.start_date.isoformat())
            elif obj_key == 'vehicle':
                if _is_field_visible(user, workspace, 'vehicle', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'vehicle', 'registration_number') and row.registration_number:
                    meta_parts.append(row.registration_number)
            elif obj_key == 'property':
                if _is_field_visible(user, workspace, 'property', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'property', 'city') and row.city:
                    meta_parts.append(row.city)
            elif obj_key == 'asset':
                if _is_field_visible(user, workspace, 'asset', 'status'):
                    meta_parts.append(row.status)
                if _is_field_visible(user, workspace, 'asset', 'location') and row.location:
                    meta_parts.append(row.location)

            meta = ' · '.join(meta_parts) or OBJECTS_BY_KEY[obj_key].label
            recent_candidates.append(
                (
                    row.updated_at,
                    {
                        'id': row.id,
                        'object_key': obj_key,
                        'pane_id': pane_id,
                        'record_code': f'{RECORD_CODE_PREFIXES[obj_key]}-{row.id}',
                        'display_label': _get_visible_record_label(row, obj_key, user=user, workspace=workspace),
                        'meta': meta,
                        'updated_at': row.updated_at.isoformat(),
                    },
                )
            )

    recent_candidates.sort(key=lambda item: (item[0], item[1]['id']), reverse=True)
    recent_records = [item[1] for item in recent_candidates[:8]]

    inventory_summary = None
    if 'product' in readable_object_keys:
        prod_qs = Product.objects.filter(
            workspace=workspace,
            is_active=True,
        ).filter(vis_q)
        prod_sku_vis = _is_field_visible(user, workspace, 'product', 'sku')
        stock_rows = list(
            InventoryStock.objects.filter(workspace=workspace, product__in=prod_qs)
            .select_related('product', 'warehouse')
            .order_by('quantity_on_hand', 'id')
        )
        low_stock_items: list[dict] = []
        seen_prod_ids: set[int] = set()
        for stock in stock_rows:
            threshold = stock.reorder_level if stock.reorder_level is not None else Decimal('0.00')
            if threshold > Decimal('0.00') and stock.quantity_on_hand <= threshold:
                seen_prod_ids.add(stock.product_id)
                if len(low_stock_items) < 6:
                    item = {
                        'product_id': stock.product_id,
                        'record_code': f'{RECORD_CODE_PREFIXES["product"]}-{stock.product_id}',
                        'name': _get_visible_record_label(stock.product, 'product', user=user, workspace=workspace),
                        'warehouse_name': stock.warehouse.name if stock.warehouse_id else 'Default',
                        'quantity_on_hand': f'{stock.quantity_on_hand:.2f}',
                        'reorder_level': f'{threshold:.2f}',
                    }
                    if prod_sku_vis and stock.product.sku:
                        item['sku'] = stock.product.sku
                    low_stock_items.append(item)
        inventory_summary = {
            'tracked_product_count': prod_qs.count(),
            'low_stock_count': len(seen_prod_ids),
            'low_stock_items': low_stock_items,
        }

    invoice_summary = None
    if 'invoice' in readable_object_keys:
        inv_qs = Invoice.objects.filter(workspace=workspace).filter(vis_q)
        receivable_q = ~(
            Q(invoice_status__category__in=(InvoiceStatus.CATEGORY_DRAFT, InvoiceStatus.CATEGORY_VOID))
            | Q(invoice_status__isnull=True, status__iexact='Draft')
            | Q(invoice_status__isnull=True, status__iexact='Void')
        )
        rec_agg = inv_qs.filter(receivable_q).aggregate(
            total_invoiced=Sum('total_amount'),
            total_collected=Sum('amount_paid'),
        )
        period_inv_qs = (
            inv_qs.filter(created_at__gte=period_start)
            if period_start is not None
            else inv_qs
        )
        period_rec_agg = period_inv_qs.filter(receivable_q).aggregate(
            total_invoiced=Sum('total_amount'),
            total_collected=Sum('amount_paid'),
        )
        all_agg = inv_qs.aggregate(total_invoiced=Sum('total_amount'))
        inv_total_vis = _is_field_visible(user, workspace, 'invoice', 'total_amount')
        inv_status_vis = _is_field_visible(user, workspace, 'invoice', 'status')
        inv_due_vis = _is_field_visible(user, workspace, 'invoice', 'due_date')
        inv_acc_vis = _is_field_visible(user, workspace, 'invoice', 'account')
        inv_tot = rec_agg['total_invoiced'] or Decimal('0.00')
        inv_paid = rec_agg['total_collected'] or Decimal('0.00')
        p_inv_tot = period_rec_agg['total_invoiced'] or Decimal('0.00')
        p_inv_paid = period_rec_agg['total_collected'] or Decimal('0.00')
        all_tot = all_agg['total_invoiced'] or Decimal('0.00')

        open_receivables_qs = inv_qs.filter(receivable_q).filter(
            total_amount__gt=F('amount_paid'),
        ).select_related('account', 'invoice_status').order_by('due_date', '-updated_at', '-id')
        top_receivables: list[dict] = []
        for inv in open_receivables_qs[:5]:
            row = {
                'id': inv.id,
                'record_code': f'{RECORD_CODE_PREFIXES["invoice"]}-{inv.id}',
                'display_label': _get_visible_record_label(inv, 'invoice', user=user, workspace=workspace),
            }
            if inv_acc_vis and inv.account_id and inv.account and user_can_see_record(user, workspace, inv.account):
                row['account_name'] = _get_visible_record_label(inv.account, 'account', user=user, workspace=workspace)
            if inv_status_vis:
                row['status'] = inv.status
            if inv_due_vis and inv.due_date:
                row['due_date'] = inv.due_date.isoformat()
                row['is_overdue'] = bool(inv.due_date < today)
            if inv_total_vis:
                balance = max(Decimal('0.00'), (inv.total_amount or Decimal('0.00')) - (inv.amount_paid or Decimal('0.00')))
                row['balance_due'] = f'{balance:.2f}'
            top_receivables.append(row)

        invoice_summary = {
            'total_count': counts_by_object.get('invoice', 0),
            'total_invoiced': f'{inv_tot:.2f}' if inv_total_vis else None,
            'total_collected': f'{inv_paid:.2f}' if inv_total_vis else None,
            'total_outstanding': f'{max(Decimal("0.00"), inv_tot - inv_paid):.2f}' if inv_total_vis else None,
            'period_invoiced': f'{p_inv_tot:.2f}' if inv_total_vis else None,
            'period_collected': f'{p_inv_paid:.2f}' if inv_total_vis else None,
            'all_total_invoiced': f'{all_tot:.2f}' if inv_total_vis else None,
            'overdue_count': (
                inv_qs.filter(
                    due_date__lt=today,
                    invoice_status__category__in=(
                        InvoiceStatus.CATEGORY_ISSUED,
                        InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                    ),
                ).count()
                if (inv_due_vis and inv_status_vis)
                else 0
            ),
            'top_receivables': top_receivables,
        }

    return {
        'period': norm_period,
        'pipeline_id': deal_summary.get('selected_pipeline_id') if deal_summary else None,
        'total_records': total_records,
        'counts_by_object': counts_by_object,
        'readable_object_keys': readable_object_keys,
        'open_counts': open_counts,
        'deal_summary': deal_summary,
        'invoice_summary': invoice_summary,
        'inventory_summary': inventory_summary,
        'task_summary': task_summary,
        'activity_breakdown': activity_breakdown,
        'active_deals': active_deals,
        'recent_visits': recent_visits,
        'upcoming_appointments': upcoming_appointments,
        'active_tickets': active_tickets,
        'ghana_hubs': ghana_hubs,
        'velocity_series': velocity_series,
        'latest_audit': latest_audit,
        'recent_records': recent_records,
    }


def get_cached_dashboard_summary_bundle(
    workspace,
    user,
    *,
    period: str = 'all_time',
    pipeline_id=None,
) -> dict:
    """Return cached dashboard summary with serialized JSON text and ETag, isolated by workspace and caller."""
    norm_period = _normalize_dashboard_period(period)
    norm_pid = str(pipeline_id or 'all').strip() or 'all'
    caller_scope = build_caller_cache_scope(user, workspace)
    suffix = f'dashboard:{caller_scope}:p={norm_period}:pl={norm_pid}'
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_ROLES, DOMAIN_MEMBERS),
        key_suffix=suffix,
        scope=suffix,
        loader=lambda: _compute_workspace_dashboard_summary(
            workspace,
            user,
            period=norm_period,
            pipeline_id=pipeline_id,
        ),
    )


def _normalize_list_query_signature(query_params, *, page: int, page_size: int) -> str:
    import hashlib
    import json

    items = []
    if hasattr(query_params, 'lists'):
        for key, vals in sorted(query_params.lists()):
            if key in ('page', 'page_size'):
                continue
            items.append((key, [str(v) for v in vals]))
    elif isinstance(query_params, dict):
        for key, val in sorted(query_params.items()):
            if key in ('page', 'page_size'):
                continue
            items.append((key, [str(val)]))
    canonical = json.dumps(
        {'page': page, 'page_size': page_size, 'params': items},
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:20]


def get_cached_crm_records_list_bundle(
    workspace,
    user,
    object_key: str,
    *,
    query_params,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    timeout: int = 120,
) -> dict:
    """Cache paginated/filtered/sorted list_crm_records responses (120s TTL).

    Free-text search queries (?q=...) intentionally bypass Redis to prevent
    unbounded key cardinality while still enforcing permissions and returning
    consistent ETag/Vary headers from the view.
    """
    # Always verify read access up front so unauthorized callers never hit cache.
    ensure_object_permission(user, workspace, object_key, 'read')
    raw_q = str((query_params or {}).get('q') or '').strip()
    if raw_q:
        from .cache_service import compute_etag, serialize_json_bytes

        payload = list_crm_records(
            workspace,
            user,
            object_key,
            query_params=query_params,
            page=page,
            page_size=page_size,
        )
        body_bytes = serialize_json_bytes(payload)
        caller_scope = build_caller_cache_scope(user, workspace)
        return {
            'payload': payload,
            'body_text': body_bytes.decode('utf-8'),
            'etag': compute_etag(body_bytes, scope=f'ws:{workspace.id}:list:{object_key}:{caller_scope}:search'),
            'cache_hit': None,
        }

    caller_scope = build_caller_cache_scope(user, workspace)
    sig = _normalize_list_query_signature(query_params, page=page, page_size=page_size)
    suffix = f'list:{object_key}:{caller_scope}:{sig}'
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_ROLES, DOMAIN_MEMBERS),
        key_suffix=suffix,
        scope=suffix,
        timeout=timeout,
        loader=lambda: list_crm_records(
            workspace,
            user,
            object_key,
            query_params=query_params,
            page=page,
            page_size=page_size,
        ),
    )


def get_workspace_dashboard_summary(
    workspace,
    user,
    *,
    period: str = 'all_time',
    pipeline_id=None,
) -> dict:
    """Return role-, visibility-, and pack-aware record counts, pipeline metrics, and recent records."""
    return dict(
        get_cached_dashboard_summary_bundle(
            workspace,
            user,
            period=period,
            pipeline_id=pipeline_id,
        )['payload']
    )


def get_deals_board(
    workspace,
    user,
    *,
    query_params,
    per_stage_limit: int = DEFAULT_BOARD_PER_STAGE_LIMIT,
) -> dict:
    """Return ordered pipeline columns with per-stage bounded Deal slices and SQL totals."""
    ensure_object_permission(user, workspace, 'deal', 'read')
    requested_pipeline_id = query_params.get('pipeline_id')
    pipeline = get_or_ensure_pipeline(
        workspace,
        pipeline_id=requested_pipeline_id,
        require_enabled=True,
    )
    stages = list(PipelineStage.objects.filter(pipeline=pipeline).order_by('position', 'id'))
    all_pipelines = list(
        Pipeline.objects.filter(workspace=workspace).order_by('-is_default', 'id')
    )

    base_qs = _apply_deal_filters(
        _build_base_queryset(workspace, 'deal', user=user),
        query_params,
        include_stage=False,
        user=user,
        workspace=workspace,
    )
    if pipeline.is_default:
        pipeline_qs = base_qs.filter(Q(pipeline=pipeline) | Q(pipeline__isnull=True))
    else:
        pipeline_qs = base_qs.filter(pipeline=pipeline)

    summary = _build_deal_stage_summary(
        workspace,
        pipeline_qs,
        user=user,
        pipeline_id=pipeline.id,
    )
    total_count = pipeline_qs.count()
    amount_visible = _is_field_visible(user, workspace, 'deal', 'amount')

    columns = []
    for stage in stages:
        if pipeline.is_default:
            col_qs = pipeline_qs.filter(
                Q(pipeline_stage=stage)
                | Q(pipeline_stage__isnull=True, stage__iexact=stage.name)
            )
        else:
            col_qs = pipeline_qs.filter(
                Q(pipeline_stage=stage)
                | Q(pipeline_stage__isnull=True, pipeline=pipeline, stage__iexact=stage.name)
            )
        col_deals = list(col_qs[:per_stage_limit])
        col_count = summary['stage_counts'].get(stage.name, 0) if summary['stage_counts'] else col_qs.count()
        col_amount = summary['stage_amounts'].get(stage.name, '0.00') if amount_visible else None
        columns.append(
            {
                **serialize_pipeline_stage(stage),
                'deal_count': col_count,
                'total_amount': col_amount,
                'has_more': col_count > len(col_deals),
                'deals': [
                    serialize_crm_record(deal, 'deal', user=user, workspace=workspace)
                    for deal in col_deals
                ],
            }
        )

    conversion_cap = get_lead_conversion_capability(user, workspace)
    return {
        'pipeline': {
            'id': pipeline.id,
            'name': pipeline.name,
            'is_default': bool(pipeline.is_default),
        },
        'pipelines': [
            {
                'id': p.id,
                'name': p.name,
                'is_default': bool(p.is_default),
            }
            for p in all_pipelines
        ],
        'stages': columns,
        'total_count': total_count,
        'per_stage_limit': per_stage_limit,
        'summary': summary,
        'permissions': {
            'can_create': user_has_object_right(user, workspace, 'deal', 'create'),
            'can_read': True,
            'can_update': user_has_object_right(user, workspace, 'deal', 'update'),
            'can_delete': user_has_object_right(user, workspace, 'deal', 'delete'),
            'can_manage_sales_settings': user_can_manage_sales_settings(user, workspace),
            'conversion_available': conversion_cap['conversion_available'],
            'can_convert_lead': conversion_cap['can_convert_lead'],
            'field_rights': get_user_field_rights(user, workspace, 'deal'),
        },
    }
