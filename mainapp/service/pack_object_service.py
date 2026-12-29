"""Domain service for S7.7 catalog pack objects (Batch 1: supplier, purchase, shipment)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    Asset,
    AuditLog,
    Booking,
    Contact,
    Enrollment,
    Invoice,
    LineItem,
    Membership,
    Program,
    Property,
    Purchase,
    Shipment,
    Supplier,
    User,
    Vehicle,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import DOMAIN_LOOKUP_RECORDS, DOMAIN_RECORDS, invalidate_workspace_cache
from .commercial_service import prepare_line_item_values, resolve_warehouse_for_line
from .inventory_service import (
    is_inventory_enabled,
    receive_stock_for_purchase,
    reverse_stock_for_purchase,
)
from .role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    get_field_right,
    get_user_field_rights,
    user_can_see_record,
    user_has_object_right,
)

BATCH1_PACK_OBJECT_KEYS: tuple[str, ...] = ('supplier', 'purchase', 'shipment')
BATCH2_PACK_OBJECT_KEYS: tuple[str, ...] = ('program', 'enrollment', 'membership', 'booking')
BATCH3_PACK_OBJECT_KEYS: tuple[str, ...] = ('vehicle', 'property', 'asset')
PACK_OBJECT_KEYS: tuple[str, ...] = BATCH1_PACK_OBJECT_KEYS + BATCH2_PACK_OBJECT_KEYS + BATCH3_PACK_OBJECT_KEYS

VEHICLE_STATUS_TONES: dict[str, str] = {
    'Active': 'success',
    'In Service': 'info',
    'Maintenance': 'warn',
    'Inactive': 'neutral',
}

PROPERTY_STATUS_TONES: dict[str, str] = {
    'Available': 'success',
    'Occupied': 'info',
    'Under Construction': 'warn',
    'Maintenance': 'warn',
    'Sold': 'neutral',
}

ASSET_STATUS_TONES: dict[str, str] = {
    'Active': 'success',
    'In Use': 'info',
    'Maintenance': 'warn',
    'Retired': 'neutral',
}

SUPPLIER_STATUS_TONES: dict[str, str] = {
    'Active': 'success',
    'Inactive': 'neutral',
}

PURCHASE_STATUS_TONES: dict[str, str] = {
    'Draft': 'neutral',
    'Ordered': 'info',
    'Received': 'success',
    'Cancelled': 'danger',
}

SHIPMENT_STATUS_TONES: dict[str, str] = {
    'Pending': 'neutral',
    'In Transit': 'info',
    'Delivered': 'success',
    'Delayed': 'warn',
    'Cancelled': 'danger',
}

PROGRAM_STATUS_TONES: dict[str, str] = {
    'Draft': 'neutral',
    'Active': 'success',
    'Completed': 'info',
    'Archived': 'neutral',
}

ENROLLMENT_STATUS_TONES: dict[str, str] = {
    'Pending': 'warn',
    'Active': 'success',
    'Completed': 'info',
    'Withdrawn': 'danger',
}

MEMBERSHIP_STATUS_TONES: dict[str, str] = {
    'Active': 'success',
    'Pending': 'warn',
    'Expired': 'danger',
    'Renewed': 'info',
    'Cancelled': 'danger',
}

BOOKING_STATUS_TONES: dict[str, str] = {
    'Pending': 'warn',
    'Confirmed': 'info',
    'Checked In': 'success',
    'Completed': 'neutral',
    'Cancelled': 'danger',
}


def can_use_purchase_line_items(workspace) -> bool:
    """Allow Purchase line items when line_item is enabled OR (product AND inventory) are enabled."""
    enabled = set(
        WorkspaceTable.objects.filter(
            workspace=workspace,
            object_key__in=('line_item', 'product', 'inventory'),
            is_enabled=True,
        ).values_list('object_key', flat=True)
    )
    return 'line_item' in enabled or ('product' in enabled and 'inventory' in enabled)


def _normalize_choice(raw_value, *, allowed: tuple[str, ...], field_label: str, default: str | None = None) -> str:
    if raw_value is None or str(raw_value).strip() == '':
        if default is not None:
            return default
        raise CrmDomainError(f'{field_label} is required.', status_code=400)
    cleaned = str(raw_value).strip()
    by_lower = {item.lower(): item for item in allowed}
    matched = by_lower.get(cleaned.lower())
    if matched is None:
        raise CrmDomainError(
            f'Invalid {field_label}. Choose one of: {", ".join(allowed)}.',
            status_code=400,
        )
    return matched


def _parse_optional_date(raw_value, *, field_label: str):
    if raw_value is None or str(raw_value).strip() == '':
        return None
    if hasattr(raw_value, 'year') and hasattr(raw_value, 'month') and hasattr(raw_value, 'day'):
        return raw_value
    parsed = parse_date(str(raw_value).strip()[:10])
    if parsed is None:
        raise CrmDomainError(f'{field_label} must be a valid YYYY-MM-DD date.', status_code=400)
    return parsed


def _parse_decimal(raw_value, *, field_label: str, default: Decimal | None = Decimal('0.00')) -> Decimal:
    if raw_value is None or str(raw_value).strip() == '':
        if default is None:
            raise CrmDomainError(f'{field_label} is required.', status_code=400)
        return default
    try:
        val = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise CrmDomainError(f'{field_label} must be a valid amount.', status_code=400) from exc
    if not val.is_finite() or val < Decimal('0.00'):
        raise CrmDomainError(f'{field_label} must be zero or greater.', status_code=400)
    return val.quantize(Decimal('0.01'))


def _extract_fk_id(raw_value, *, field_label: str) -> int | None:
    if raw_value is None or raw_value == '':
        return None
    if isinstance(raw_value, dict):
        raw_value = raw_value.get('id')
        if raw_value is None or raw_value == '':
            return None
    if isinstance(raw_value, bool):
        raise CrmDomainError(f'{field_label} must be a valid ID.', status_code=400)
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError(f'{field_label} must be a valid ID.', status_code=400) from exc
    if parsed < 1:
        raise CrmDomainError(f'{field_label} must be a valid ID.', status_code=400)
    return parsed


def _resolve_supplier(workspace, user, raw_value, *, required: bool = False) -> Supplier | None:
    sup_id = _extract_fk_id(raw_value, field_label='Supplier')
    if sup_id is None:
        if required:
            raise CrmDomainError('Supplier is required.', status_code=400)
        return None
    supplier = Supplier.objects.filter(workspace=workspace, id=sup_id).first()
    if supplier is None or not user_can_see_record(user, workspace, supplier):
        raise CrmDomainError('Supplier not found in this workspace.', status_code=404)
    return supplier


def _resolve_invoice(workspace, user, raw_value) -> Invoice | None:
    inv_id = _extract_fk_id(raw_value, field_label='Invoice')
    if inv_id is None:
        return None
    invoice = Invoice.objects.filter(workspace=workspace, id=inv_id).first()
    if invoice is None or not user_can_see_record(user, workspace, invoice):
        raise CrmDomainError('Invoice not found in this workspace.', status_code=404)
    return invoice


def _resolve_purchase(workspace, user, raw_value) -> Purchase | None:
    pur_id = _extract_fk_id(raw_value, field_label='Purchase')
    if pur_id is None:
        return None
    purchase = Purchase.objects.filter(workspace=workspace, id=pur_id).first()
    if purchase is None or not user_can_see_record(user, workspace, purchase):
        raise CrmDomainError('Purchase not found in this workspace.', status_code=404)
    return purchase


def _resolve_account(workspace, user, raw_value) -> Account | None:
    acc_id = _extract_fk_id(raw_value, field_label='Account')
    if acc_id is None:
        return None
    account = Account.objects.filter(workspace=workspace, id=acc_id).first()
    if account is None or not user_can_see_record(user, workspace, account):
        raise CrmDomainError('Account not found in this workspace.', status_code=404)
    return account


def _resolve_contact(workspace, user, raw_value, *, required: bool = False) -> Contact | None:
    con_id = _extract_fk_id(raw_value, field_label='Contact')
    if con_id is None:
        if required:
            label = getattr(workspace, 'contact_label', '') or 'Contact'
            raise CrmDomainError(f'{label} is required.', status_code=400)
        return None
    contact = Contact.objects.select_related('account').filter(workspace=workspace, id=con_id).first()
    if contact is None or not user_can_see_record(user, workspace, contact):
        raise CrmDomainError('Contact not found in this workspace.', status_code=404)
    return contact


def _resolve_program(workspace, user, raw_value, *, required: bool = False) -> Program | None:
    prg_id = _extract_fk_id(raw_value, field_label='Program')
    if prg_id is None:
        if required:
            raise CrmDomainError('Program is required.', status_code=400)
        return None
    program = Program.objects.filter(workspace=workspace, id=prg_id).first()
    if program is None or not user_can_see_record(user, workspace, program):
        raise CrmDomainError('Program not found in this workspace.', status_code=404)
    return program


def _resolve_positive_int(raw_value, *, field_label: str) -> int | None:
    if raw_value is None or str(raw_value).strip() == '':
        return None
    try:
        val = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError(f'{field_label} must be a whole number.', status_code=400) from exc
    if val < 1:
        raise CrmDomainError(f'{field_label} must be at least 1.', status_code=400)
    return val


def _validate_contact_account_pair(contact: Contact | None, account: Account | None, workspace) -> Account | None:
    """Auto-link Contact.account when account is omitted, or reject mismatched pairs with 400."""
    if account is None:
        return contact.account if (contact is not None and contact.account_id is not None) else None
    if contact is not None and contact.account_id is not None and contact.account_id != account.id:
        contact_label = getattr(workspace, 'contact_label', '') or 'Contact'
        raise CrmDomainError(
            f'Selected {contact_label} belongs to {contact.account.name}, not {account.name}.',
            status_code=400,
        )
    return account


def _validate_date_order(start_date, end_date, *, start_label: str = 'Start date', end_label: str = 'End date') -> None:
    if start_date is not None and end_date is not None and end_date < start_date:
        raise CrmDomainError(f'{end_label} cannot be earlier than {start_label}.', status_code=400)


def _serialize_contact_ref_simple(workspace, user, contact: Contact | None) -> dict | None:
    if contact is None:
        return None
    can_read = user_has_object_right(user, workspace, 'contact', 'read') and user_can_see_record(
        user, workspace, contact
    )
    return {
        'id': contact.id,
        'code': f'CON-{contact.id}',
        'name': contact.name if can_read else f'CON-{contact.id}',
    }


def _serialize_program_ref(workspace, user, program: Program | None) -> dict | None:
    if program is None:
        return None
    can_read = user_has_object_right(user, workspace, 'program', 'read') and user_can_see_record(
        user, workspace, program
    )
    return {
        'id': program.id,
        'code': f'PRG-{program.id}',
        'name': program.name if can_read else f'PRG-{program.id}',
    }


def _resolve_assignee(workspace, raw_value) -> User | None:
    uid = _extract_fk_id(raw_value, field_label='Assignee')
    if uid is None:
        return None
    member = User.objects.filter(workspace=workspace, id=uid, is_active=True).first()
    if member is None:
        raise CrmDomainError('Assignee not found in this workspace.', status_code=404)
    return member


def _serialize_assignee_ref(member: User | None) -> dict | None:
    if member is None:
        return None
    full_name = ''
    if hasattr(member, 'get_full_name'):
        full_name = (member.get_full_name() or '').strip()
    return {
        'id': member.id,
        'email': getattr(member, 'email', ''),
        'display_name': full_name or getattr(member, 'email', ''),
    }


def serialize_purchase_line_item(item: LineItem) -> dict:
    return {
        'id': item.id,
        'product_id': item.product_id,
        'product_name': item.product_name,
        'product_sku': item.product_sku,
        'description': item.description,
        'warehouse_id': item.warehouse_id,
        'warehouse_name': item.warehouse_name or (item.warehouse.name if item.warehouse_id and item.warehouse else ''),
        'quantity': f'{(item.quantity or Decimal("0.00")):.2f}',
        'unit_price': f'{(item.unit_price or Decimal("0.00")):.2f}',
        'line_total': f'{(item.line_total or Decimal("0.00")):.2f}',
        'position': item.position,
    }


def replace_purchase_line_items(
    purchase: Purchase,
    workspace,
    user,
    raw_items: list,
    *,
    is_create: bool = False,
) -> Decimal:
    """Replace Purchase line items and return the summed total_amount."""
    if not isinstance(raw_items, list):
        raise CrmDomainError('line_items must be a list of line item objects.', status_code=400)
    if purchase.inventory_received:
        raise CrmDomainError(
            'Line items are locked after a Purchase has been received into Inventory.',
            status_code=409,
        )
    if raw_items and not can_use_purchase_line_items(workspace):
        raise CrmDomainError(
            'Enable Line item (or Product and Inventory) in Settings -> Packs to attach Purchase line items.',
            status_code=400,
        )

    if not is_create:
        LineItem.objects.filter(workspace=workspace, purchase=purchase).delete()

    created: list[LineItem] = []
    running_total = Decimal('0.00')
    inv_enabled = is_inventory_enabled(workspace)
    for position, raw_item in enumerate(raw_items, start=1):
        if not isinstance(raw_item, dict):
            raise CrmDomainError('Each line item must be an object.', status_code=400)
        vals = prepare_line_item_values(workspace, user, raw_item, is_invoice_line=False)
        if inv_enabled and ('warehouse_id' in raw_item or 'warehouse' in raw_item):
            raw_wh = raw_item.get('warehouse_id') if 'warehouse_id' in raw_item else raw_item.get('warehouse')
            wh = resolve_warehouse_for_line(workspace, raw_wh)
            vals['warehouse'] = wh
            vals['warehouse_name'] = wh.name if wh is not None else ''
        running_total += vals['line_total'] or Decimal('0.00')
        created.append(
            LineItem(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=purchase.visibility,
                shared_role=purchase.shared_role,
                purchase=purchase,
                position=position,
                **vals,
            )
        )
    if created:
        LineItem.objects.bulk_create(created)
    return running_total.quantize(Decimal('0.01'))


def _serialize_supplier_ref(workspace, user, supplier: Supplier | None) -> dict | None:
    if supplier is None:
        return None
    can_read = user_has_object_right(user, workspace, 'supplier', 'read') and user_can_see_record(
        user, workspace, supplier
    )
    return {
        'id': supplier.id,
        'code': f'SUP-{supplier.id}',
        'name': supplier.name if can_read else f'SUP-{supplier.id}',
    }


def _serialize_purchase_ref(workspace, user, purchase: Purchase | None) -> dict | None:
    if purchase is None:
        return None
    can_read = user_has_object_right(user, workspace, 'purchase', 'read') and user_can_see_record(
        user, workspace, purchase
    )
    return {
        'id': purchase.id,
        'code': f'PUR-{purchase.id}',
        'title': purchase.title if can_read else f'PUR-{purchase.id}',
        'name': purchase.title if can_read else f'PUR-{purchase.id}',
    }


def _serialize_invoice_ref(workspace, user, invoice: Invoice | None) -> dict | None:
    if invoice is None:
        return None
    can_read = user_has_object_right(user, workspace, 'invoice', 'read') and user_can_see_record(
        user, workspace, invoice
    )
    return {
        'id': invoice.id,
        'code': f'INV-{invoice.id}',
        'invoice_number': invoice.invoice_number if can_read else f'INV-{invoice.id}',
        'name': invoice.invoice_number if can_read else f'INV-{invoice.id}',
    }


def _serialize_account_ref(workspace, user, account: Account | None) -> dict | None:
    if account is None:
        return None
    can_read = user_has_object_right(user, workspace, 'account', 'read') and user_can_see_record(
        user, workspace, account
    )
    return {
        'id': account.id,
        'code': f'ACC-{account.id}',
        'name': account.name if can_read else f'ACC-{account.id}',
    }


def serialize_pack_record(
    object_key: str,
    record,
    *,
    user,
    workspace,
    include_lines: bool = False,
) -> dict:
    """Serialize supplier, purchase, or shipment fields (caller adds base meta & strips hidden)."""
    if object_key == 'supplier':
        return {
            'name': record.name,
            'contact_name': record.contact_name,
            'supplies': record.supplies,
            'email': record.email,
            'phone': record.phone,
            'city': record.city,
            'status': record.status,
            'status_tone': SUPPLIER_STATUS_TONES.get(record.status, 'neutral'),
            'notes': record.notes,
        }
    if object_key == 'purchase':
        sup_ref = _serialize_supplier_ref(workspace, user, record.supplier)
        data = {
            'title': record.title,
            'supplier_id': sup_ref['id'] if sup_ref else None,
            'supplier': sup_ref,
            'status': record.status,
            'status_tone': PURCHASE_STATUS_TONES.get(record.status, 'neutral'),
            'order_date': record.order_date.isoformat() if record.order_date else None,
            'expected_date': record.expected_date.isoformat() if record.expected_date else None,
            'received_at': record.received_at.isoformat() if record.received_at else None,
            'total_amount': f'{(record.total_amount or Decimal("0.00")):.2f}',
            'inventory_received': bool(record.inventory_received),
            'can_use_line_items': can_use_purchase_line_items(workspace),
            'line_items_count': getattr(record, 'line_items_count_ann', None),
            'notes': record.notes,
        }
        if include_lines:
            lines = list(
                LineItem.objects.filter(workspace=workspace, purchase=record)
                .select_related('product', 'warehouse')
                .order_by('position', 'id')
            )
            data['line_items'] = [serialize_purchase_line_item(li) for li in lines]
            data['line_items_count'] = len(lines)
        return data
    if object_key == 'shipment':
        inv_ref = _serialize_invoice_ref(workspace, user, record.invoice)
        pur_ref = _serialize_purchase_ref(workspace, user, record.purchase)
        acc_ref = _serialize_account_ref(workspace, user, record.account)
        return {
            'reference': record.reference,
            'status': record.status,
            'status_tone': SHIPMENT_STATUS_TONES.get(record.status, 'neutral'),
            'origin': record.origin,
            'destination': record.destination,
            'carrier': record.carrier,
            'shipped_at': record.shipped_at.isoformat() if record.shipped_at else None,
            'expected_date': record.expected_date.isoformat() if record.expected_date else None,
            'delivered_at': record.delivered_at.isoformat() if record.delivered_at else None,
            'invoice_id': inv_ref['id'] if inv_ref else None,
            'invoice': inv_ref,
            'purchase_id': pur_ref['id'] if pur_ref else None,
            'purchase': pur_ref,
            'account_id': acc_ref['id'] if acc_ref else None,
            'account': acc_ref,
            'notes': record.notes,
        }
    if object_key == 'program':
        enrolled_count = getattr(record, 'enrolled_count_ann', None)
        active_enrolled_count = getattr(record, 'active_enrolled_count_ann', None)
        if enrolled_count is None:
            enrolled_count = record.enrollments.count()
        if active_enrolled_count is None:
            active_enrolled_count = record.enrollments.filter(status=Enrollment.STATUS_ACTIVE).count()
        capacity = record.capacity
        is_at_capacity = bool(capacity is not None and active_enrolled_count >= capacity)
        return {
            'name': record.name,
            'code': record.code,
            'status': record.status,
            'status_tone': PROGRAM_STATUS_TONES.get(record.status, 'neutral'),
            'start_date': record.start_date.isoformat() if record.start_date else None,
            'end_date': record.end_date.isoformat() if record.end_date else None,
            'capacity': capacity,
            'fee': f'{record.fee:.2f}' if record.fee is not None else None,
            'enrolled_count': int(enrolled_count or 0),
            'active_enrolled_count': int(active_enrolled_count or 0),
            'is_at_capacity': is_at_capacity,
            'description': record.description,
            'notes': record.notes,
        }
    if object_key == 'enrollment':
        con_ref = _serialize_contact_ref_simple(workspace, user, record.contact)
        prg_ref = _serialize_program_ref(workspace, user, record.program)
        return {
            'contact_id': con_ref['id'] if con_ref else None,
            'contact': con_ref,
            'program_id': prg_ref['id'] if prg_ref else None,
            'program': prg_ref,
            'status': record.status,
            'status_tone': ENROLLMENT_STATUS_TONES.get(record.status, 'neutral'),
            'start_date': record.start_date.isoformat() if record.start_date else None,
            'end_date': record.end_date.isoformat() if record.end_date else None,
            'notes': record.notes,
        }
    if object_key == 'membership':
        con_ref = _serialize_contact_ref_simple(workspace, user, record.contact)
        acc_ref = _serialize_account_ref(workspace, user, record.account)
        return {
            'plan_name': record.plan_name,
            'contact_id': con_ref['id'] if con_ref else None,
            'contact': con_ref,
            'account_id': acc_ref['id'] if acc_ref else None,
            'account': acc_ref,
            'renewed_from_id': record.renewed_from_id,
            'status': record.status,
            'status_tone': MEMBERSHIP_STATUS_TONES.get(record.status, 'neutral'),
            'start_date': record.start_date.isoformat() if record.start_date else None,
            'end_date': record.end_date.isoformat() if record.end_date else None,
            'fee': f'{record.fee:.2f}' if record.fee is not None else None,
            'notes': record.notes,
        }
    if object_key == 'booking':
        con_ref = _serialize_contact_ref_simple(workspace, user, record.contact)
        acc_ref = _serialize_account_ref(workspace, user, record.account)
        return {
            'title': record.title,
            'contact_id': con_ref['id'] if con_ref else None,
            'contact': con_ref,
            'account_id': acc_ref['id'] if acc_ref else None,
            'account': acc_ref,
            'resource_name': record.resource_name,
            'start_date': record.start_date.isoformat() if record.start_date else None,
            'end_date': record.end_date.isoformat() if record.end_date else None,
            'status': record.status,
            'status_tone': BOOKING_STATUS_TONES.get(record.status, 'neutral'),
            'amount': f'{record.amount:.2f}' if record.amount is not None else None,
            'notes': record.notes,
        }
    if object_key == 'vehicle':
        asg_ref = _serialize_assignee_ref(record.assignee)
        acc_ref = _serialize_account_ref(workspace, user, record.account)
        con_ref = _serialize_contact_ref_simple(workspace, user, record.contact)
        return {
            'name': record.name,
            'registration_number': record.registration_number,
            'vehicle_type': record.vehicle_type,
            'status': record.status,
            'status_tone': VEHICLE_STATUS_TONES.get(record.status, 'neutral'),
            'assignee_id': asg_ref['id'] if asg_ref else None,
            'assignee': asg_ref,
            'account_id': acc_ref['id'] if acc_ref else None,
            'account': acc_ref,
            'contact_id': con_ref['id'] if con_ref else None,
            'contact': con_ref,
            'notes': record.notes,
        }
    if object_key == 'property':
        asg_ref = _serialize_assignee_ref(record.assignee)
        acc_ref = _serialize_account_ref(workspace, user, record.account)
        con_ref = _serialize_contact_ref_simple(workspace, user, record.contact)
        return {
            'name': record.name,
            'address': record.address,
            'city': record.city,
            'property_type': record.property_type,
            'status': record.status,
            'status_tone': PROPERTY_STATUS_TONES.get(record.status, 'neutral'),
            'assignee_id': asg_ref['id'] if asg_ref else None,
            'assignee': asg_ref,
            'account_id': acc_ref['id'] if acc_ref else None,
            'account': acc_ref,
            'contact_id': con_ref['id'] if con_ref else None,
            'contact': con_ref,
            'notes': record.notes,
        }
    if object_key == 'asset':
        asg_ref = _serialize_assignee_ref(record.assignee)
        acc_ref = _serialize_account_ref(workspace, user, record.account)
        con_ref = _serialize_contact_ref_simple(workspace, user, record.contact)
        return {
            'name': record.name,
            'serial_number': record.serial_number,
            'category': record.category,
            'status': record.status,
            'status_tone': ASSET_STATUS_TONES.get(record.status, 'neutral'),
            'location': record.location,
            'purchase_date': record.purchase_date.isoformat() if record.purchase_date else None,
            'value': f'{record.value:.2f}' if record.value is not None else None,
            'assignee_id': asg_ref['id'] if asg_ref else None,
            'assignee': asg_ref,
            'account_id': acc_ref['id'] if acc_ref else None,
            'account': acc_ref,
            'contact_id': con_ref['id'] if con_ref else None,
            'contact': con_ref,
            'notes': record.notes,
        }
    raise CrmDomainError('Unsupported pack object.', status_code=404)


def compute_pack_list_summary(object_key: str, qs, *, user=None, workspace=None) -> dict:
    def _can_see(field_key: str) -> bool:
        if user is None or workspace is None:
            return True
        return get_field_right(user, workspace, object_key, field_key) != FIELD_RIGHT_HIDDEN

    summary: dict = {'status_counts': {}}
    if _can_see('status'):
        status_rows = qs.values('status').annotate(cnt=Count('id'))
        summary['status_counts'] = {row['status']: row['cnt'] for row in status_rows if row['status']}
    if object_key == 'purchase':
        if _can_see('total_amount'):
            totals = qs.aggregate(total_value=Sum('total_amount'))
            summary['total_amount'] = f'{(totals["total_value"] or Decimal("0.00")):.2f}'
        if _can_see('status'):
            summary['received_count'] = qs.filter(status=Purchase.STATUS_RECEIVED).count()
    elif object_key == 'shipment':
        if _can_see('status'):
            summary['in_transit_count'] = qs.filter(status=Shipment.STATUS_IN_TRANSIT).count()
            summary['delivered_count'] = qs.filter(status=Shipment.STATUS_DELIVERED).count()
    elif object_key == 'supplier':
        if _can_see('status'):
            summary['active_count'] = qs.filter(status=Supplier.STATUS_ACTIVE).count()
    elif object_key == 'program':
        if _can_see('status'):
            summary['active_count'] = qs.filter(status=Program.STATUS_ACTIVE).count()
            summary['completed_count'] = qs.filter(status=Program.STATUS_COMPLETED).count()
    elif object_key == 'enrollment':
        if _can_see('status'):
            summary['active_count'] = qs.filter(status=Enrollment.STATUS_ACTIVE).count()
            summary['pending_count'] = qs.filter(status=Enrollment.STATUS_PENDING).count()
    elif object_key == 'membership':
        if _can_see('status'):
            summary['active_count'] = qs.filter(status=Membership.STATUS_ACTIVE).count()
        if _can_see('fee'):
            totals = qs.aggregate(total_fee=Sum('fee'))
            summary['total_fee'] = f'{(totals["total_fee"] or Decimal("0.00")):.2f}'
    elif object_key == 'booking':
        if _can_see('status'):
            summary['confirmed_count'] = qs.filter(status=Booking.STATUS_CONFIRMED).count()
            summary['checked_in_count'] = qs.filter(status=Booking.STATUS_CHECKED_IN).count()
        if _can_see('amount'):
            totals = qs.aggregate(total_amount=Sum('amount'))
            summary['total_amount'] = f'{(totals["total_amount"] or Decimal("0.00")):.2f}'
    elif object_key == 'vehicle':
        if _can_see('status'):
            summary['active_count'] = qs.filter(status=Vehicle.STATUS_ACTIVE).count()
            summary['maintenance_count'] = qs.filter(status=Vehicle.STATUS_MAINTENANCE).count()
    elif object_key == 'property':
        if _can_see('status'):
            summary['available_count'] = qs.filter(status=Property.STATUS_AVAILABLE).count()
            summary['occupied_count'] = qs.filter(status=Property.STATUS_OCCUPIED).count()
    elif object_key == 'asset':
        if _can_see('status'):
            summary['active_count'] = qs.filter(status=Asset.STATUS_ACTIVE).count()
            summary['in_use_count'] = qs.filter(status=Asset.STATUS_IN_USE).count()
        if _can_see('value'):
            totals = qs.aggregate(total_value=Sum('value'))
            summary['total_value'] = f'{(totals["total_value"] or Decimal("0.00")):.2f}'
    return summary


def apply_pack_list_filters(object_key: str, qs, params: dict, *, user, workspace):
    status_filter = (params.get('status') or '').strip()
    if status_filter and get_field_right(user, workspace, object_key, 'status') != FIELD_RIGHT_HIDDEN:
        qs = qs.filter(status__iexact=status_filter)

    if object_key == 'purchase':
        qs = qs.select_related('supplier').annotate(line_items_count_ann=Count('line_items', distinct=True))
        sup_id = _extract_fk_id(params.get('supplier_id'), field_label='Supplier')
        if sup_id is not None and get_field_right(user, workspace, 'purchase', 'supplier') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(supplier_id=sup_id)
    elif object_key == 'shipment':
        qs = qs.select_related('invoice', 'purchase', 'account')
        inv_id = _extract_fk_id(params.get('invoice_id'), field_label='Invoice')
        if inv_id is not None and get_field_right(user, workspace, 'shipment', 'invoice') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(invoice_id=inv_id)
        pur_id = _extract_fk_id(params.get('purchase_id'), field_label='Purchase')
        if pur_id is not None and get_field_right(user, workspace, 'shipment', 'purchase') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(purchase_id=pur_id)
        acc_id = _extract_fk_id(params.get('account_id'), field_label='Account')
        if acc_id is not None and get_field_right(user, workspace, 'shipment', 'account') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(account_id=acc_id)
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
        prg_id = _extract_fk_id(params.get('program_id'), field_label='Program')
        if prg_id is not None and get_field_right(user, workspace, 'enrollment', 'program') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(program_id=prg_id)
        con_id = _extract_fk_id(params.get('contact_id'), field_label='Contact')
        if con_id is not None and get_field_right(user, workspace, 'enrollment', 'contact') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(contact_id=con_id)
    elif object_key == 'membership':
        qs = qs.select_related('contact', 'account', 'renewed_from')
        con_id = _extract_fk_id(params.get('contact_id'), field_label='Contact')
        if con_id is not None and get_field_right(user, workspace, 'membership', 'contact') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(contact_id=con_id)
        acc_id = _extract_fk_id(params.get('account_id'), field_label='Account')
        if acc_id is not None and get_field_right(user, workspace, 'membership', 'account') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(account_id=acc_id)
    elif object_key == 'booking':
        qs = qs.select_related('contact', 'account')
        con_id = _extract_fk_id(params.get('contact_id'), field_label='Contact')
        if con_id is not None and get_field_right(user, workspace, 'booking', 'contact') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(contact_id=con_id)
        acc_id = _extract_fk_id(params.get('account_id'), field_label='Account')
        if acc_id is not None and get_field_right(user, workspace, 'booking', 'account') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(account_id=acc_id)
        raw_from = params.get('date_from') or params.get('agenda_start')
        raw_to = params.get('date_to') or params.get('agenda_end')
        if (raw_from or raw_to) and get_field_right(user, workspace, 'booking', 'start_date') != FIELD_RIGHT_HIDDEN:
            range_start = _parse_optional_date(raw_from, field_label='Start date')
            range_end = _parse_optional_date(raw_to, field_label='End date')
            if range_end is not None:
                qs = qs.filter(start_date__lte=range_end)
            if range_start is not None:
                qs = qs.filter(Q(end_date__gte=range_start) | Q(end_date__isnull=True, start_date__gte=range_start))
    elif object_key in ('vehicle', 'property', 'asset'):
        qs = qs.select_related('assignee', 'account', 'contact')
        asg_id = _extract_fk_id(params.get('assignee_id'), field_label='Assignee')
        if asg_id is not None and get_field_right(user, workspace, object_key, 'assignee') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(assignee_id=asg_id)
        acc_id = _extract_fk_id(params.get('account_id'), field_label='Account')
        if acc_id is not None and get_field_right(user, workspace, object_key, 'account') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(account_id=acc_id)
        con_id = _extract_fk_id(params.get('contact_id'), field_label='Contact')
        if con_id is not None and get_field_right(user, workspace, object_key, 'contact') != FIELD_RIGHT_HIDDEN:
            qs = qs.filter(contact_id=con_id)
    return qs


def _serialize_linked_contact(contact, *, workspace, user) -> dict:
    c_rights = get_user_field_rights(user, workspace, 'contact')
    data = {'id': contact.id, 'name': contact.name}
    if c_rights.get('email') != FIELD_RIGHT_HIDDEN:
        data['email'] = contact.email
    if c_rights.get('phone') != FIELD_RIGHT_HIDDEN:
        data['phone'] = contact.phone
    return data


def build_pack_linked_records(object_key: str, record, *, workspace, user) -> dict:
    links: dict = {}
    parent_rights = get_user_field_rights(user, workspace, object_key)
    if object_key == 'supplier':
        if user_has_object_right(user, workspace, 'purchase', 'read'):
            purchases = list(
                Purchase.objects.filter(workspace=workspace, supplier=record)
                .order_by('-order_date', '-id')[:25]
            )
            visible = [p for p in purchases if user_can_see_record(user, workspace, p)]
            if visible:
                links['purchases'] = [
                    {
                        'id': p.id,
                        'title': p.title,
                        'status': p.status,
                        'total_amount': f'{(p.total_amount or Decimal("0.00")):.2f}',
                    }
                    for p in visible
                ]
    elif object_key == 'purchase':
        if (
            parent_rights.get('supplier') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'supplier', 'read')
            and record.supplier_id
            and record.supplier
            and user_can_see_record(user, workspace, record.supplier)
        ):
            links['supplier'] = {
                'id': record.supplier.id,
                'name': record.supplier.name,
                'city': record.supplier.city,
                'supplies': record.supplier.supplies,
            }
        if user_has_object_right(user, workspace, 'shipment', 'read'):
            shipments = list(
                Shipment.objects.filter(workspace=workspace, purchase=record)
                .order_by('-updated_at', '-id')[:25]
            )
            visible = [s for s in shipments if user_can_see_record(user, workspace, s)]
            if visible:
                links['shipments'] = [
                    {
                        'id': s.id,
                        'reference': s.reference,
                        'status': s.status,
                        'destination': s.destination,
                    }
                    for s in visible
                ]
    elif object_key == 'shipment':
        if (
            parent_rights.get('account') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'account', 'read')
            and record.account_id
            and record.account
            and user_can_see_record(user, workspace, record.account)
        ):
            links['account'] = {
                'id': record.account.id,
                'name': record.account.name,
                'city': record.account.city,
            }
        if (
            parent_rights.get('invoice') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'invoice', 'read')
            and record.invoice_id
            and record.invoice
            and user_can_see_record(user, workspace, record.invoice)
        ):
            links['invoice'] = {
                'id': record.invoice.id,
                'invoice_number': record.invoice.invoice_number,
                'status': record.invoice.status,
            }
        if (
            parent_rights.get('purchase') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'purchase', 'read')
            and record.purchase_id
            and record.purchase
            and user_can_see_record(user, workspace, record.purchase)
        ):
            links['purchase'] = {
                'id': record.purchase.id,
                'title': record.purchase.title,
                'status': record.purchase.status,
            }
    elif object_key == 'program':
        if user_has_object_right(user, workspace, 'enrollment', 'read'):
            enrs = list(
                Enrollment.objects.select_related('contact')
                .filter(workspace=workspace, program=record)
                .order_by('-start_date', '-id')[:25]
            )
            visible = [e for e in enrs if user_can_see_record(user, workspace, e)]
            if visible:
                links['enrollments'] = [
                    {
                        'id': e.id,
                        'label': e.contact.name if e.contact_id and e.contact else f'ENR-{e.id}',
                        'status': e.status,
                        'start_date': e.start_date.isoformat() if e.start_date else None,
                    }
                    for e in visible
                ]
    elif object_key == 'enrollment':
        if (
            parent_rights.get('contact') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'contact', 'read')
            and record.contact_id
            and record.contact
            and user_can_see_record(user, workspace, record.contact)
        ):
            links['contact'] = _serialize_linked_contact(record.contact, workspace=workspace, user=user)
        if (
            parent_rights.get('program') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'program', 'read')
            and record.program_id
            and record.program
            and user_can_see_record(user, workspace, record.program)
        ):
            links['program'] = {
                'id': record.program.id,
                'name': record.program.name,
                'code': record.program.code,
                'status': record.program.status,
            }
    elif object_key == 'membership':
        if (
            parent_rights.get('contact') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'contact', 'read')
            and record.contact_id
            and record.contact
            and user_can_see_record(user, workspace, record.contact)
        ):
            links['contact'] = _serialize_linked_contact(record.contact, workspace=workspace, user=user)
        if (
            parent_rights.get('account') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'account', 'read')
            and record.account_id
            and record.account
            and user_can_see_record(user, workspace, record.account)
        ):
            links['account'] = {
                'id': record.account.id,
                'name': record.account.name,
                'city': record.account.city,
            }
        if record.renewed_from_id and record.renewed_from and user_can_see_record(user, workspace, record.renewed_from):
            links['renewed_from'] = {
                'id': record.renewed_from.id,
                'plan_name': record.renewed_from.plan_name,
                'status': record.renewed_from.status,
            }
        renewals = list(
            Membership.objects.filter(workspace=workspace, renewed_from=record).order_by('-start_date', '-id')[:10]
        )
        visible_renewals = [r for r in renewals if user_can_see_record(user, workspace, r)]
        if visible_renewals:
            links['renewals'] = [
                {
                    'id': r.id,
                    'plan_name': r.plan_name,
                    'status': r.status,
                    'start_date': r.start_date.isoformat() if r.start_date else None,
                }
                for r in visible_renewals
            ]
    elif object_key in ('booking', 'vehicle', 'property', 'asset'):
        if (
            parent_rights.get('contact') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'contact', 'read')
            and record.contact_id
            and record.contact
            and user_can_see_record(user, workspace, record.contact)
        ):
            links['contact'] = _serialize_linked_contact(record.contact, workspace=workspace, user=user)
        if (
            parent_rights.get('account') != FIELD_RIGHT_HIDDEN
            and user_has_object_right(user, workspace, 'account', 'read')
            and record.account_id
            and record.account
            and user_can_see_record(user, workspace, record.account)
        ):
            links['account'] = {
                'id': record.account.id,
                'name': record.account.name,
                'city': record.account.city,
            }
    return links


def build_pack_record_values_for_create(object_key: str, workspace, user, payload: dict) -> tuple[dict, list | None]:
    """Validate and return (model_fields_dict, optional_line_items_list) for create."""
    if object_key == 'supplier':
        name = str(payload.get('name') or '').strip()
        if not name:
            raise CrmDomainError('Supplier name is required.', status_code=400)
        return (
            {
                'name': name[:255],
                'contact_name': str(payload.get('contact_name') or '').strip()[:150],
                'supplies': str(payload.get('supplies') or '').strip()[:255],
                'email': str(payload.get('email') or '').strip()[:254],
                'phone': str(payload.get('phone') or '').strip()[:64],
                'city': str(payload.get('city') or '').strip()[:120],
                'status': _normalize_choice(
                    payload.get('status'),
                    allowed=Supplier.DEFAULT_STATUSES,
                    field_label='Status',
                    default=Supplier.STATUS_ACTIVE,
                ),
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'purchase':
        title = str(payload.get('title') or '').strip()
        if not title:
            raise CrmDomainError('Purchase title is required.', status_code=400)
        supplier = _resolve_supplier(
            workspace,
            user,
            payload.get('supplier_id') if 'supplier_id' in payload else payload.get('supplier'),
            required=True,
        )
        status = _normalize_choice(
            payload.get('status'),
            allowed=Purchase.DEFAULT_STATUSES,
            field_label='Status',
            default=Purchase.STATUS_DRAFT,
        )
        order_date = _parse_optional_date(payload.get('order_date'), field_label='Order date') or timezone.localdate()
        expected_date = _parse_optional_date(payload.get('expected_date'), field_label='Expected date')
        total_amount = _parse_decimal(payload.get('total_amount'), field_label='Total amount', default=Decimal('0.00'))
        raw_lines = payload.get('line_items') if isinstance(payload.get('line_items'), list) else None
        if raw_lines and not can_use_purchase_line_items(workspace):
            raise CrmDomainError(
                'Enable Line item (or Product and Inventory) in Settings -> Packs to attach Purchase line items.',
                status_code=400,
            )
        return (
            {
                'title': title[:255],
                'supplier': supplier,
                'status': status,
                'order_date': order_date,
                'expected_date': expected_date,
                'total_amount': total_amount,
                'notes': str(payload.get('notes') or '').strip(),
            },
            raw_lines,
        )

    if object_key == 'shipment':
        reference = str(payload.get('reference') or '').strip()
        if not reference:
            raise CrmDomainError('Shipment reference is required.', status_code=400)
        status = _normalize_choice(
            payload.get('status'),
            allowed=Shipment.DEFAULT_STATUSES,
            field_label='Status',
            default=Shipment.STATUS_PENDING,
        )
        invoice = _resolve_invoice(
            workspace, user, payload.get('invoice_id') if 'invoice_id' in payload else payload.get('invoice')
        )
        purchase = _resolve_purchase(
            workspace, user, payload.get('purchase_id') if 'purchase_id' in payload else payload.get('purchase')
        )
        raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
        account = _resolve_account(workspace, user, raw_acc)
        if account is None and invoice is not None and invoice.account_id is not None:
            account = invoice.account
        shipped_at = _parse_optional_date(payload.get('shipped_at'), field_label='Shipped date')
        expected_date = _parse_optional_date(payload.get('expected_date'), field_label='Expected date')
        delivered_at = _parse_optional_date(payload.get('delivered_at'), field_label='Delivered date')
        today = timezone.localdate()
        if status == Shipment.STATUS_IN_TRANSIT and shipped_at is None:
            shipped_at = today
        if status == Shipment.STATUS_DELIVERED and delivered_at is None:
            delivered_at = today
        return (
            {
                'reference': reference[:120],
                'status': status,
                'origin': str(payload.get('origin') or '').strip()[:160],
                'destination': str(payload.get('destination') or '').strip()[:160],
                'carrier': str(payload.get('carrier') or '').strip()[:120],
                'shipped_at': shipped_at,
                'expected_date': expected_date,
                'delivered_at': delivered_at,
                'invoice': invoice,
                'purchase': purchase,
                'account': account,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'program':
        name = str(payload.get('name') or '').strip()
        if not name:
            raise CrmDomainError('Program name is required.', status_code=400)
        start_date = _parse_optional_date(payload.get('start_date'), field_label='Start date')
        end_date = _parse_optional_date(payload.get('end_date'), field_label='End date')
        _validate_date_order(start_date, end_date)
        fee_raw = payload.get('fee')
        fee = _parse_decimal(fee_raw, field_label='Fee', default=None) if fee_raw not in (None, '') else None
        return (
            {
                'name': name[:255],
                'code': str(payload.get('code') or '').strip()[:64],
                'status': _normalize_choice(
                    payload.get('status'),
                    allowed=Program.DEFAULT_STATUSES,
                    field_label='Status',
                    default=Program.STATUS_ACTIVE,
                ),
                'start_date': start_date,
                'end_date': end_date,
                'capacity': _resolve_positive_int(payload.get('capacity'), field_label='Capacity'),
                'fee': fee,
                'description': str(payload.get('description') or '').strip(),
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'enrollment':
        contact = _resolve_contact(
            workspace,
            user,
            payload.get('contact_id') if 'contact_id' in payload else payload.get('contact'),
            required=True,
        )
        program = _resolve_program(
            workspace,
            user,
            payload.get('program_id') if 'program_id' in payload else payload.get('program'),
            required=True,
        )
        start_date = _parse_optional_date(payload.get('start_date'), field_label='Start date') or timezone.localdate()
        end_date = _parse_optional_date(payload.get('end_date'), field_label='End date')
        _validate_date_order(start_date, end_date)
        return (
            {
                'contact': contact,
                'program': program,
                'status': _normalize_choice(
                    payload.get('status'),
                    allowed=Enrollment.DEFAULT_STATUSES,
                    field_label='Status',
                    default=Enrollment.STATUS_ACTIVE,
                ),
                'start_date': start_date,
                'end_date': end_date,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'membership':
        plan_name = str(payload.get('plan_name') or '').strip()
        if not plan_name:
            raise CrmDomainError('Plan name is required.', status_code=400)
        contact = _resolve_contact(
            workspace,
            user,
            payload.get('contact_id') if 'contact_id' in payload else payload.get('contact'),
            required=True,
        )
        raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
        account = _validate_contact_account_pair(contact, _resolve_account(workspace, user, raw_acc), workspace)
        start_date = _parse_optional_date(payload.get('start_date'), field_label='Start date') or timezone.localdate()
        end_date = _parse_optional_date(payload.get('end_date'), field_label='End date')
        _validate_date_order(start_date, end_date)
        fee_raw = payload.get('fee')
        fee = _parse_decimal(fee_raw, field_label='Fee', default=None) if fee_raw not in (None, '') else None
        return (
            {
                'plan_name': plan_name[:160],
                'contact': contact,
                'account': account,
                'status': _normalize_choice(
                    payload.get('status'),
                    allowed=Membership.DEFAULT_STATUSES,
                    field_label='Status',
                    default=Membership.STATUS_ACTIVE,
                ),
                'start_date': start_date,
                'end_date': end_date,
                'fee': fee,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'booking':
        title = str(payload.get('title') or '').strip()
        if not title:
            raise CrmDomainError('Booking title is required.', status_code=400)
        contact = _resolve_contact(
            workspace,
            user,
            payload.get('contact_id') if 'contact_id' in payload else payload.get('contact'),
            required=True,
        )
        raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
        account = _validate_contact_account_pair(contact, _resolve_account(workspace, user, raw_acc), workspace)
        start_date = _parse_optional_date(payload.get('start_date'), field_label='Start date')
        if start_date is None:
            raise CrmDomainError('Start date is required.', status_code=400)
        end_date = _parse_optional_date(payload.get('end_date'), field_label='End date')
        _validate_date_order(start_date, end_date)
        amt_raw = payload.get('amount')
        amount = _parse_decimal(amt_raw, field_label='Amount', default=None) if amt_raw not in (None, '') else None
        return (
            {
                'title': title[:255],
                'contact': contact,
                'account': account,
                'resource_name': str(payload.get('resource_name') or '').strip()[:160],
                'start_date': start_date,
                'end_date': end_date,
                'status': _normalize_choice(
                    payload.get('status'),
                    allowed=Booking.DEFAULT_STATUSES,
                    field_label='Status',
                    default=Booking.STATUS_CONFIRMED,
                ),
                'amount': amount,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'vehicle':
        name = str(payload.get('name') or '').strip()
        if not name:
            raise CrmDomainError('Vehicle name is required.', status_code=400)
        raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
        contact = _resolve_contact(workspace, user, raw_con, required=False)
        raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
        account = _validate_contact_account_pair(contact, _resolve_account(workspace, user, raw_acc), workspace)
        raw_asg = payload.get('assignee_id') if 'assignee_id' in payload else payload.get('assignee')
        return (
            {
                'name': name[:255],
                'registration_number': str(payload.get('registration_number') or '').strip()[:80],
                'vehicle_type': str(payload.get('vehicle_type') or '').strip()[:80],
                'status': _normalize_choice(payload.get('status'), allowed=Vehicle.DEFAULT_STATUSES, field_label='Status', default=Vehicle.STATUS_ACTIVE),
                'assignee': _resolve_assignee(workspace, raw_asg),
                'account': account,
                'contact': contact,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'property':
        name = str(payload.get('name') or '').strip()
        if not name:
            raise CrmDomainError('Property name is required.', status_code=400)
        raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
        contact = _resolve_contact(workspace, user, raw_con, required=False)
        raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
        account = _validate_contact_account_pair(contact, _resolve_account(workspace, user, raw_acc), workspace)
        raw_asg = payload.get('assignee_id') if 'assignee_id' in payload else payload.get('assignee')
        return (
            {
                'name': name[:255],
                'address': str(payload.get('address') or '').strip()[:255],
                'city': str(payload.get('city') or '').strip()[:120],
                'property_type': str(payload.get('property_type') or '').strip()[:80],
                'status': _normalize_choice(payload.get('status'), allowed=Property.DEFAULT_STATUSES, field_label='Status', default=Property.STATUS_AVAILABLE),
                'assignee': _resolve_assignee(workspace, raw_asg),
                'account': account,
                'contact': contact,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    if object_key == 'asset':
        name = str(payload.get('name') or '').strip()
        if not name:
            raise CrmDomainError('Asset name is required.', status_code=400)
        raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
        contact = _resolve_contact(workspace, user, raw_con, required=False)
        raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
        account = _validate_contact_account_pair(contact, _resolve_account(workspace, user, raw_acc), workspace)
        raw_asg = payload.get('assignee_id') if 'assignee_id' in payload else payload.get('assignee')
        val_raw = payload.get('value')
        value = _parse_decimal(val_raw, field_label='Value', default=None) if val_raw not in (None, '') else None
        return (
            {
                'name': name[:255],
                'serial_number': str(payload.get('serial_number') or '').strip()[:120],
                'category': str(payload.get('category') or '').strip()[:120],
                'status': _normalize_choice(payload.get('status'), allowed=Asset.DEFAULT_STATUSES, field_label='Status', default=Asset.STATUS_ACTIVE),
                'location': str(payload.get('location') or '').strip()[:160],
                'purchase_date': _parse_optional_date(payload.get('purchase_date'), field_label='Purchase date'),
                'value': value,
                'assignee': _resolve_assignee(workspace, raw_asg),
                'account': account,
                'contact': contact,
                'notes': str(payload.get('notes') or '').strip(),
            },
            None,
        )

    raise CrmDomainError('Unsupported pack object.', status_code=404)


def apply_pack_record_update(object_key: str, record, workspace, user, payload: dict) -> dict[str, tuple[object, object]]:
    """Apply validated updates to supplier, purchase, or shipment. Returns {field: (prev, new)} changes."""
    changes: dict[str, tuple[object, object]] = {}

    def _set_attr(field_name: str, new_val):
        old_val = getattr(record, field_name)
        if old_val != new_val:
            changes[field_name] = (old_val, new_val)
            setattr(record, field_name, new_val)

    if object_key == 'supplier':
        if 'name' in payload:
            name = str(payload.get('name') or '').strip()
            if not name:
                raise CrmDomainError('Supplier name is required.', status_code=400)
            _set_attr('name', name[:255])
        for field_name, max_len in (
            ('contact_name', 150),
            ('supplies', 255),
            ('email', 254),
            ('phone', 64),
            ('city', 120),
        ):
            if field_name in payload:
                _set_attr(field_name, str(payload.get(field_name) or '').strip()[:max_len])
        if 'status' in payload:
            _set_attr(
                'status',
                _normalize_choice(
                    payload.get('status'),
                    allowed=Supplier.DEFAULT_STATUSES,
                    field_label='Status',
                ),
            )
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    if object_key == 'purchase':
        prev_status = record.status
        target_status = prev_status
        if 'status' in payload:
            target_status = _normalize_choice(
                payload.get('status'),
                allowed=Purchase.DEFAULT_STATUSES,
                field_label='Status',
            )
            if prev_status == Purchase.STATUS_CANCELLED and target_status != Purchase.STATUS_CANCELLED:
                raise CrmDomainError(
                    'Cancelled purchases are terminal and cannot be reopened or received.',
                    status_code=409,
                )
            if prev_status == Purchase.STATUS_RECEIVED and target_status in (
                Purchase.STATUS_DRAFT,
                Purchase.STATUS_ORDERED,
            ):
                raise CrmDomainError(
                    'Received purchases cannot revert to Draft or Ordered. Cancel the purchase to reverse stock.',
                    status_code=409,
                )

        if 'line_items' in payload:
            if record.inventory_received:
                raise CrmDomainError(
                    'Line items are locked after a Purchase has been received into Inventory.',
                    status_code=409,
                )
            raw_lines = payload.get('line_items')
            if raw_lines is None:
                raw_lines = []
            lines_total = replace_purchase_line_items(record, workspace, user, raw_lines, is_create=False)
            if raw_lines:
                _set_attr('total_amount', lines_total)
            elif 'total_amount' in payload:
                _set_attr(
                    'total_amount',
                    _parse_decimal(payload.get('total_amount'), field_label='Total amount'),
                )
        elif 'total_amount' in payload:
            if record.line_items.exists():
                raise CrmDomainError(
                    'Total amount is calculated automatically from line items while lines are attached.',
                    status_code=400,
                )
            _set_attr(
                'total_amount',
                _parse_decimal(payload.get('total_amount'), field_label='Total amount'),
            )

        if 'title' in payload:
            title = str(payload.get('title') or '').strip()
            if not title:
                raise CrmDomainError('Purchase title is required.', status_code=400)
            _set_attr('title', title[:255])
        if 'supplier_id' in payload or 'supplier' in payload:
            raw_sup = payload.get('supplier_id') if 'supplier_id' in payload else payload.get('supplier')
            new_sup = _resolve_supplier(workspace, user, raw_sup, required=True)
            if record.supplier_id != new_sup.id:
                changes['supplier'] = (record.supplier_id, new_sup.id)
                record.supplier = new_sup
        if 'order_date' in payload:
            _set_attr('order_date', _parse_optional_date(payload.get('order_date'), field_label='Order date'))
        if 'expected_date' in payload:
            _set_attr('expected_date', _parse_optional_date(payload.get('expected_date'), field_label='Expected date'))
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())

        if target_status != prev_status:
            if target_status == Purchase.STATUS_RECEIVED:
                record.save()
                _receive_purchase_locked(record, workspace, user)
                changes['status'] = (prev_status, Purchase.STATUS_RECEIVED)
            elif target_status == Purchase.STATUS_CANCELLED:
                if record.inventory_received:
                    reverse_stock_for_purchase(record, user)
                _set_attr('status', Purchase.STATUS_CANCELLED)
            else:
                _set_attr('status', target_status)
        return changes

    if object_key == 'shipment':
        if 'reference' in payload:
            ref = str(payload.get('reference') or '').strip()
            if not ref:
                raise CrmDomainError('Shipment reference is required.', status_code=400)
            _set_attr('reference', ref[:120])
        for field_name, max_len in (('origin', 160), ('destination', 160), ('carrier', 120)):
            if field_name in payload:
                _set_attr(field_name, str(payload.get(field_name) or '').strip()[:max_len])
        if 'invoice_id' in payload or 'invoice' in payload:
            raw_inv = payload.get('invoice_id') if 'invoice_id' in payload else payload.get('invoice')
            new_inv = _resolve_invoice(workspace, user, raw_inv)
            if record.invoice_id != (new_inv.id if new_inv else None):
                changes['invoice'] = (record.invoice_id, new_inv.id if new_inv else None)
                record.invoice = new_inv
                if (
                    'account_id' not in payload
                    and 'account' not in payload
                    and record.account_id is None
                    and new_inv is not None
                    and new_inv.account_id is not None
                ):
                    changes['account'] = (None, new_inv.account_id)
                    record.account = new_inv.account
        if 'purchase_id' in payload or 'purchase' in payload:
            raw_pur = payload.get('purchase_id') if 'purchase_id' in payload else payload.get('purchase')
            new_pur = _resolve_purchase(workspace, user, raw_pur)
            if record.purchase_id != (new_pur.id if new_pur else None):
                changes['purchase'] = (record.purchase_id, new_pur.id if new_pur else None)
                record.purchase = new_pur
        if 'account_id' in payload or 'account' in payload:
            raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
            new_acc = _resolve_account(workspace, user, raw_acc)
            if record.account_id != (new_acc.id if new_acc else None):
                changes['account'] = (record.account_id, new_acc.id if new_acc else None)
                record.account = new_acc
        if 'shipped_at' in payload:
            _set_attr('shipped_at', _parse_optional_date(payload.get('shipped_at'), field_label='Shipped date'))
        if 'expected_date' in payload:
            _set_attr('expected_date', _parse_optional_date(payload.get('expected_date'), field_label='Expected date'))
        if 'delivered_at' in payload:
            _set_attr('delivered_at', _parse_optional_date(payload.get('delivered_at'), field_label='Delivered date'))
        if 'status' in payload:
            new_status = _normalize_choice(
                payload.get('status'),
                allowed=Shipment.DEFAULT_STATUSES,
                field_label='Status',
            )
            _set_attr('status', new_status)
            today = timezone.localdate()
            if new_status == Shipment.STATUS_IN_TRANSIT and record.shipped_at is None:
                _set_attr('shipped_at', today)
            if new_status == Shipment.STATUS_DELIVERED and record.delivered_at is None:
                _set_attr('delivered_at', today)
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    if object_key == 'program':
        if 'name' in payload:
            name = str(payload.get('name') or '').strip()
            if not name:
                raise CrmDomainError('Program name is required.', status_code=400)
            _set_attr('name', name[:255])
        if 'code' in payload:
            _set_attr('code', str(payload.get('code') or '').strip()[:64])
        if 'status' in payload:
            _set_attr('status', _normalize_choice(payload.get('status'), allowed=Program.DEFAULT_STATUSES, field_label='Status'))
        next_start = _parse_optional_date(payload.get('start_date'), field_label='Start date') if 'start_date' in payload else record.start_date
        next_end = _parse_optional_date(payload.get('end_date'), field_label='End date') if 'end_date' in payload else record.end_date
        _validate_date_order(next_start, next_end)
        if 'start_date' in payload:
            _set_attr('start_date', next_start)
        if 'end_date' in payload:
            _set_attr('end_date', next_end)
        if 'capacity' in payload:
            _set_attr('capacity', _resolve_positive_int(payload.get('capacity'), field_label='Capacity'))
        if 'fee' in payload:
            fee_raw = payload.get('fee')
            fee = _parse_decimal(fee_raw, field_label='Fee', default=None) if fee_raw not in (None, '') else None
            _set_attr('fee', fee)
        if 'description' in payload:
            _set_attr('description', str(payload.get('description') or '').strip())
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    if object_key == 'enrollment':
        if 'contact_id' in payload or 'contact' in payload:
            raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
            new_con = _resolve_contact(workspace, user, raw_con, required=True)
            if record.contact_id != new_con.id:
                changes['contact'] = (record.contact_id, new_con.id)
                record.contact = new_con
        if 'program_id' in payload or 'program' in payload:
            raw_prg = payload.get('program_id') if 'program_id' in payload else payload.get('program')
            new_prg = _resolve_program(workspace, user, raw_prg, required=True)
            if record.program_id != new_prg.id:
                changes['program'] = (record.program_id, new_prg.id)
                record.program = new_prg
        if 'status' in payload:
            _set_attr('status', _normalize_choice(payload.get('status'), allowed=Enrollment.DEFAULT_STATUSES, field_label='Status'))
        next_start = _parse_optional_date(payload.get('start_date'), field_label='Start date') if 'start_date' in payload else record.start_date
        next_end = _parse_optional_date(payload.get('end_date'), field_label='End date') if 'end_date' in payload else record.end_date
        _validate_date_order(next_start, next_end)
        if 'start_date' in payload:
            _set_attr('start_date', next_start)
        if 'end_date' in payload:
            _set_attr('end_date', next_end)
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    if object_key == 'membership':
        if 'plan_name' in payload:
            plan = str(payload.get('plan_name') or '').strip()
            if not plan:
                raise CrmDomainError('Plan name is required.', status_code=400)
            _set_attr('plan_name', plan[:160])
        new_con = record.contact
        if 'contact_id' in payload or 'contact' in payload:
            raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
            new_con = _resolve_contact(workspace, user, raw_con, required=True)
            if record.contact_id != new_con.id:
                changes['contact'] = (record.contact_id, new_con.id)
                record.contact = new_con
        if 'account_id' in payload or 'account' in payload:
            raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
            acc_obj = _resolve_account(workspace, user, raw_acc) if raw_acc not in (None, '') else None
            resolved_acc = _validate_contact_account_pair(new_con, acc_obj, workspace)
            if record.account_id != (resolved_acc.id if resolved_acc else None):
                changes['account'] = (record.account_id, resolved_acc.id if resolved_acc else None)
                record.account = resolved_acc
        elif 'contact_id' in payload or 'contact' in payload:
            resolved_acc = _validate_contact_account_pair(new_con, record.account, workspace)
            if record.account_id != (resolved_acc.id if resolved_acc else None):
                changes['account'] = (record.account_id, resolved_acc.id if resolved_acc else None)
                record.account = resolved_acc
        if 'status' in payload:
            _set_attr('status', _normalize_choice(payload.get('status'), allowed=Membership.DEFAULT_STATUSES, field_label='Status'))
        next_start = _parse_optional_date(payload.get('start_date'), field_label='Start date') if 'start_date' in payload else record.start_date
        if next_start is None:
            raise CrmDomainError('Start date is required.', status_code=400)
        next_end = _parse_optional_date(payload.get('end_date'), field_label='End date') if 'end_date' in payload else record.end_date
        _validate_date_order(next_start, next_end)
        if 'start_date' in payload:
            _set_attr('start_date', next_start)
        if 'end_date' in payload:
            _set_attr('end_date', next_end)
        if 'fee' in payload:
            fee_raw = payload.get('fee')
            fee = _parse_decimal(fee_raw, field_label='Fee', default=None) if fee_raw not in (None, '') else None
            _set_attr('fee', fee)
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    if object_key == 'booking':
        if 'title' in payload:
            title = str(payload.get('title') or '').strip()
            if not title:
                raise CrmDomainError('Booking title is required.', status_code=400)
            _set_attr('title', title[:255])
        new_con = record.contact
        if 'contact_id' in payload or 'contact' in payload:
            raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
            new_con = _resolve_contact(workspace, user, raw_con, required=True)
            if record.contact_id != new_con.id:
                changes['contact'] = (record.contact_id, new_con.id)
                record.contact = new_con
        if 'account_id' in payload or 'account' in payload:
            raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
            acc_obj = _resolve_account(workspace, user, raw_acc) if raw_acc not in (None, '') else None
            resolved_acc = _validate_contact_account_pair(new_con, acc_obj, workspace)
            if record.account_id != (resolved_acc.id if resolved_acc else None):
                changes['account'] = (record.account_id, resolved_acc.id if resolved_acc else None)
                record.account = resolved_acc
        elif 'contact_id' in payload or 'contact' in payload:
            resolved_acc = _validate_contact_account_pair(new_con, record.account, workspace)
            if record.account_id != (resolved_acc.id if resolved_acc else None):
                changes['account'] = (record.account_id, resolved_acc.id if resolved_acc else None)
                record.account = resolved_acc
        if 'resource_name' in payload:
            _set_attr('resource_name', str(payload.get('resource_name') or '').strip()[:160])
        next_start = _parse_optional_date(payload.get('start_date'), field_label='Start date') if 'start_date' in payload else record.start_date
        if next_start is None:
            raise CrmDomainError('Start date is required.', status_code=400)
        next_end = _parse_optional_date(payload.get('end_date'), field_label='End date') if 'end_date' in payload else record.end_date
        _validate_date_order(next_start, next_end)
        if 'start_date' in payload:
            _set_attr('start_date', next_start)
        if 'end_date' in payload:
            _set_attr('end_date', next_end)
        if 'status' in payload:
            _set_attr('status', _normalize_choice(payload.get('status'), allowed=Booking.DEFAULT_STATUSES, field_label='Status'))
        if 'amount' in payload:
            amt_raw = payload.get('amount')
            amount = _parse_decimal(amt_raw, field_label='Amount', default=None) if amt_raw not in (None, '') else None
            _set_attr('amount', amount)
        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    if object_key in ('vehicle', 'property', 'asset'):
        if 'name' in payload:
            name = str(payload.get('name') or '').strip()
            if not name:
                raise CrmDomainError(f'{object_key.title()} name is required.', status_code=400)
            _set_attr('name', name[:255])
        if object_key == 'vehicle':
            for fname, max_len in (('registration_number', 80), ('vehicle_type', 80)):
                if fname in payload:
                    _set_attr(fname, str(payload.get(fname) or '').strip()[:max_len])
            if 'status' in payload:
                _set_attr('status', _normalize_choice(payload.get('status'), allowed=Vehicle.DEFAULT_STATUSES, field_label='Status'))
        elif object_key == 'property':
            for fname, max_len in (('address', 255), ('city', 120), ('property_type', 80)):
                if fname in payload:
                    _set_attr(fname, str(payload.get(fname) or '').strip()[:max_len])
            if 'status' in payload:
                _set_attr('status', _normalize_choice(payload.get('status'), allowed=Property.DEFAULT_STATUSES, field_label='Status'))
        elif object_key == 'asset':
            for fname, max_len in (('serial_number', 120), ('category', 120), ('location', 160)):
                if fname in payload:
                    _set_attr(fname, str(payload.get(fname) or '').strip()[:max_len])
            if 'purchase_date' in payload:
                _set_attr('purchase_date', _parse_optional_date(payload.get('purchase_date'), field_label='Purchase date'))
            if 'value' in payload:
                val_raw = payload.get('value')
                value = _parse_decimal(val_raw, field_label='Value', default=None) if val_raw not in (None, '') else None
                _set_attr('value', value)
            if 'status' in payload:
                _set_attr('status', _normalize_choice(payload.get('status'), allowed=Asset.DEFAULT_STATUSES, field_label='Status'))

        if 'assignee_id' in payload or 'assignee' in payload:
            raw_asg = payload.get('assignee_id') if 'assignee_id' in payload else payload.get('assignee')
            new_asg = _resolve_assignee(workspace, raw_asg)
            if record.assignee_id != (new_asg.id if new_asg else None):
                changes['assignee'] = (record.assignee_id, new_asg.id if new_asg else None)
                record.assignee = new_asg

        new_con = record.contact
        if 'contact_id' in payload or 'contact' in payload:
            raw_con = payload.get('contact_id') if 'contact_id' in payload else payload.get('contact')
            new_con = _resolve_contact(workspace, user, raw_con, required=False)
            if record.contact_id != (new_con.id if new_con else None):
                changes['contact'] = (record.contact_id, new_con.id if new_con else None)
                record.contact = new_con

        if 'account_id' in payload or 'account' in payload:
            raw_acc = payload.get('account_id') if 'account_id' in payload else payload.get('account')
            acc_obj = _resolve_account(workspace, user, raw_acc) if raw_acc not in (None, '') else None
            resolved_acc = _validate_contact_account_pair(new_con, acc_obj, workspace)
            if record.account_id != (resolved_acc.id if resolved_acc else None):
                changes['account'] = (record.account_id, resolved_acc.id if resolved_acc else None)
                record.account = resolved_acc
        elif 'contact_id' in payload or 'contact' in payload:
            resolved_acc = _validate_contact_account_pair(new_con, record.account, workspace)
            if record.account_id != (resolved_acc.id if resolved_acc else None):
                changes['account'] = (record.account_id, resolved_acc.id if resolved_acc else None)
                record.account = resolved_acc

        if 'notes' in payload:
            _set_attr('notes', str(payload.get('notes') or '').strip())
        return changes

    raise CrmDomainError('Unsupported pack object.', status_code=404)


def _receive_purchase_locked(purchase: Purchase, workspace, user) -> bool:
    """Shared atomic transition into Received + stock receipt."""
    if purchase.status == Purchase.STATUS_CANCELLED:
        raise CrmDomainError('Cancelled purchases cannot be received.', status_code=409)
    if purchase.status == Purchase.STATUS_RECEIVED and purchase.inventory_received:
        raise CrmDomainError('This purchase has already been received into Inventory.', status_code=409)
    if purchase.status == Purchase.STATUS_RECEIVED and not purchase.inventory_received:
        stocked = receive_stock_for_purchase(purchase, user)
        if not stocked and purchase.received_at is None:
            purchase.received_at = timezone.now()
            purchase.save(update_fields=['received_at', 'updated_at'])
        return stocked

    stocked = receive_stock_for_purchase(purchase, user)
    purchase.status = Purchase.STATUS_RECEIVED
    purchase.received_at = purchase.received_at or timezone.now()
    purchase.save(update_fields=['status', 'received_at', 'updated_at'])
    return stocked


def receive_purchase_to_inventory(workspace, user, purchase_id: int) -> dict:
    """POST .../records/purchase/<id>/receive/ endpoint service."""
    from .crm_service import ensure_object_permission, get_crm_record_detail

    ensure_object_permission(user, workspace, 'purchase', 'update')
    with transaction.atomic():
        purchase = (
            Purchase.objects.select_for_update()
            .filter(workspace=workspace, id=purchase_id)
            .first()
        )
        if purchase is None or not user_can_see_record(user, workspace, purchase):
            raise CrmDomainError('Purchase not found.', status_code=404)
        if get_field_right(user, workspace, 'purchase', 'status') != FIELD_RIGHT_EDITABLE:
            raise CrmDomainError('Your role cannot update Purchase status.', status_code=403)
        prev_status = purchase.status
        stocked = _receive_purchase_locked(purchase, workspace, user)
        if prev_status != Purchase.STATUS_RECEIVED:
            record_audit_event(
                workspace=workspace,
                object_type='purchase',
                object_id=purchase.id,
                record_label=purchase.title,
                action=AuditLog.ACTION_UPDATE,
                field_name='status',
                previous_value=prev_status,
                new_value=Purchase.STATUS_RECEIVED,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
            )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    detail = get_crm_record_detail(workspace, user, 'purchase', purchase_id)
    detail['inventory_updated'] = bool(stocked)
    return detail


def assert_pack_record_can_be_deleted(object_key: str, record, workspace) -> None:
    if object_key == 'supplier':
        if Purchase.objects.filter(workspace=workspace, supplier=record).exists():
            raise CrmDomainError(
                f'Cannot delete supplier "{record.name}" while linked Purchases exist.',
                status_code=409,
            )
    elif object_key == 'purchase':
        if record.inventory_received:
            raise CrmDomainError(
                f'Cannot delete purchase "{record.title}" because stock was received into Inventory. '
                'Cancel the purchase first to reverse stock with an audit trail.',
                status_code=409,
            )
    elif object_key == 'program':
        if Enrollment.objects.filter(workspace=workspace, program=record).exists():
            raise CrmDomainError(
                f'Cannot delete program "{record.name}" while linked Enrollments exist.',
                status_code=409,
            )


def renew_membership_record(workspace, user, membership_id: int, payload: dict | None = None) -> dict:
    """Renew an Active, Expired, or Pending Membership into a linked successor."""
    from .crm_service import ensure_object_permission, get_crm_record_detail

    payload = payload or {}
    ensure_object_permission(user, workspace, 'membership', 'read')
    ensure_object_permission(user, workspace, 'membership', 'create')
    ensure_object_permission(user, workspace, 'membership', 'update')

    if get_field_right(user, workspace, 'membership', 'status') != FIELD_RIGHT_EDITABLE:
        raise CrmDomainError('Your role cannot update Membership status.', status_code=403)
    for override_key in ('plan_name', 'start_date', 'end_date', 'fee', 'notes'):
        if override_key in payload and get_field_right(user, workspace, 'membership', override_key) != FIELD_RIGHT_EDITABLE:
            raise CrmDomainError(f'Your role cannot edit Membership field "{override_key}".', status_code=403)

    today = timezone.localdate()
    with transaction.atomic():
        prior = (
            Membership.objects.select_for_update(of=('self',))
            .select_related('contact', 'account')
            .filter(workspace=workspace, id=membership_id)
            .first()
        )
        if prior is None or not user_can_see_record(user, workspace, prior):
            raise CrmDomainError('Membership not found.', status_code=404)
        if prior.status == Membership.STATUS_RENEWED:
            raise CrmDomainError('This membership has already been renewed.', status_code=400)
        if prior.status == Membership.STATUS_CANCELLED:
            raise CrmDomainError('Cancelled memberships cannot be renewed.', status_code=400)

        default_start = prior.end_date if prior.end_date is not None else today
        if prior.end_date is not None and prior.start_date is not None and prior.end_date > prior.start_date:
            default_end = default_start + (prior.end_date - prior.start_date)
        else:
            default_end = default_start + timedelta(days=365)

        plan_name = str(payload.get('plan_name') or prior.plan_name).strip()[:160]
        if not plan_name:
            raise CrmDomainError('Plan name is required.', status_code=400)
        start_date = (
            _parse_optional_date(payload.get('start_date'), field_label='Start date')
            if 'start_date' in payload and payload.get('start_date') not in (None, '')
            else default_start
        )
        end_date = (
            _parse_optional_date(payload.get('end_date'), field_label='End date')
            if 'end_date' in payload and payload.get('end_date') not in (None, '')
            else default_end
        )
        _validate_date_order(start_date, end_date)
        if 'fee' in payload:
            fee_raw = payload.get('fee')
            fee = _parse_decimal(fee_raw, field_label='Fee', default=None) if fee_raw not in (None, '') else None
        else:
            fee = prior.fee
        notes = str(payload.get('notes') if 'notes' in payload else prior.notes).strip()

        successor = Membership.objects.create(
            workspace=workspace,
            owner=user,
            created_by=user,
            visibility=prior.visibility,
            shared_role=prior.shared_role,
            contact=prior.contact,
            account=prior.account,
            renewed_from=prior,
            plan_name=plan_name,
            status=Membership.STATUS_ACTIVE,
            start_date=start_date,
            end_date=end_date,
            fee=fee,
            notes=notes,
        )
        prev_status = prior.status
        prior.status = Membership.STATUS_RENEWED
        prior.save(update_fields=['status', 'updated_at'])

        record_audit_event(
            workspace=workspace,
            object_type='membership',
            object_id=prior.id,
            record_label=prior.plan_name,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=prev_status,
            new_value=Membership.STATUS_RENEWED,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
        record_audit_event(
            workspace=workspace,
            object_type='membership',
            object_id=successor.id,
            record_label=successor.plan_name,
            action=AuditLog.ACTION_CREATE,
            field_name='renewed_from',
            previous_value=None,
            new_value=f'MEM-{prior.id}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS))
    detail = get_crm_record_detail(workspace, user, 'membership', successor.id)
    detail['prior_membership_id'] = prior.id
    return detail
