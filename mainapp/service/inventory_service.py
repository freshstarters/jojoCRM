from decimal import Decimal, InvalidOperation
import hashlib

from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    AuditLog,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    LineItem,
    Product,
    StockTransfer,
    Warehouse,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_CATALOG,
    DOMAIN_RECORDS,
    DOMAIN_ROLES,
    build_caller_cache_scope,
    get_or_set_workspace_cache_bundle,
)
from .catalog_service import ensure_workspace_catalog
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    build_record_visibility_q,
    get_field_right,
    user_can_see_record,
    user_has_object_right,
)

ACTIVE_INVOICE_CATEGORIES = frozenset(
    {
        InvoiceStatus.CATEGORY_ISSUED,
        InvoiceStatus.CATEGORY_PARTIALLY_PAID,
        InvoiceStatus.CATEGORY_PAID,
    }
)


def is_inventory_enabled(workspace) -> bool:
    if workspace is None:
        return False
    ensure_workspace_catalog(workspace)
    return WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key='inventory',
        is_enabled=True,
    ).exists()


def _ensure_inventory_permission(user, workspace, action: str) -> None:
    if not is_inventory_enabled(workspace):
        raise CrmDomainError('Inventory table is not enabled in this workspace.', status_code=404)
    if not user_has_object_right(user, workspace, 'inventory', action):
        raise CrmDomainError(
            f'Your role does not have {action} permission for Inventory.',
            status_code=403,
        )


def _parse_non_negative_decimal(raw, *, field_name: str, allow_zero: bool = True) -> Decimal:
    if raw is None or raw == '':
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise CrmDomainError(f'{field_name} must be a valid number.', status_code=400) from exc
    if not value.is_finite():
        raise CrmDomainError(f'{field_name} must be a finite number.', status_code=400)
    if allow_zero:
        if value < Decimal('0'):
            raise CrmDomainError(f'{field_name} must be zero or greater.', status_code=400)
    elif value <= Decimal('0'):
        raise CrmDomainError(f'{field_name} must be greater than zero.', status_code=400)
    return value.quantize(Decimal('0.01'))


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


def _parse_required_str(payload: dict, key: str, *, label: str, max_length: int) -> str:
    raw = payload.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise CrmDomainError(f'{label} is required.', status_code=400)
    cleaned = ' '.join(raw.strip().split())
    if len(cleaned) > max_length:
        raise CrmDomainError(f'{label} must be {max_length} characters or fewer.', status_code=400)
    return cleaned


def _parse_optional_str(payload: dict, key: str, *, label: str, max_length: int) -> str:
    raw = payload.get(key)
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise CrmDomainError(f'{label} must be text.', status_code=400)
    cleaned = ' '.join(raw.strip().split())
    if len(cleaned) > max_length:
        raise CrmDomainError(f'{label} must be {max_length} characters or fewer.', status_code=400)
    return cleaned


def _parse_bool(raw, *, field_name: str, default: bool | None = None) -> bool:
    if raw is None:
        if default is not None:
            return default
        raise CrmDomainError(f'{field_name} must be a boolean.', status_code=400)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in ('true', '1', 'yes', 'on'):
            return True
        if norm in ('false', '0', 'no', 'off'):
            return False
    raise CrmDomainError(f'{field_name} must be true or false.', status_code=400)


def _cell_status(qty: Decimal, reorder_level: Decimal) -> str:
    if qty <= Decimal('0.00'):
        return 'Out of Stock'
    if reorder_level > Decimal('0.00') and qty <= reorder_level:
        return 'Low Stock'
    return 'In Stock'


def serialize_warehouse(
    wh: Warehouse,
    *,
    total_units: Decimal | None = None,
    low_stock_count: int | None = None,
    sku_count: int | None = None,
) -> dict:
    data = {
        'id': wh.id,
        'name': wh.name,
        'code': wh.code,
        'location': wh.location,
        'is_default': bool(wh.is_default),
        'is_active': bool(wh.is_active),
        'created_at': wh.created_at.isoformat() if wh.created_at else None,
        'updated_at': wh.updated_at.isoformat() if wh.updated_at else None,
    }
    if total_units is not None:
        data['total_units'] = f'{total_units:.2f}'
    if low_stock_count is not None:
        data['low_stock_count'] = int(low_stock_count)
    if sku_count is not None:
        data['sku_count'] = int(sku_count)
    return data


def serialize_warehouse_ref(wh: Warehouse | None) -> dict | None:
    if wh is None:
        return None
    return {
        'id': wh.id,
        'name': wh.name,
        'code': wh.code,
        'location': wh.location,
        'is_default': bool(wh.is_default),
        'is_active': bool(wh.is_active),
    }


def serialize_stock_transfer(transfer: StockTransfer, *, user=None, workspace=None) -> dict:
    product_name = transfer.product.name if transfer.product_id and transfer.product else ''
    product_sku = transfer.product.sku if transfer.product_id and transfer.product else ''
    if user is not None and workspace is not None:
        if get_field_right(user, workspace, 'product', 'name') == FIELD_RIGHT_HIDDEN:
            product_name = f'PRD-{transfer.product_id}'
        if get_field_right(user, workspace, 'product', 'sku') == FIELD_RIGHT_HIDDEN:
            product_sku = ''

    actor_email = transfer.transferred_by.email if transfer.transferred_by_id and transfer.transferred_by else ''
    return {
        'id': transfer.id,
        'product_id': transfer.product_id,
        'product_name': product_name,
        'product_sku': product_sku,
        'from_warehouse_id': transfer.from_warehouse_id,
        'from_warehouse_name': transfer.from_warehouse.name if transfer.from_warehouse_id else '',
        'to_warehouse_id': transfer.to_warehouse_id,
        'to_warehouse_name': transfer.to_warehouse.name if transfer.to_warehouse_id else '',
        'quantity': f'{transfer.quantity:.2f}',
        'notes': transfer.notes,
        'transferred_by_id': transfer.transferred_by_id,
        'transferred_by_email': actor_email,
        'transferred_by_name': actor_email or 'System',
        'created_at': transfer.created_at.isoformat() if transfer.created_at else None,
    }


def _inventory_rights_payload(user, workspace) -> dict:
    return {
        'can_create': user_has_object_right(user, workspace, 'inventory', 'create'),
        'can_read': user_has_object_right(user, workspace, 'inventory', 'read'),
        'can_update': user_has_object_right(user, workspace, 'inventory', 'update'),
        'can_delete': user_has_object_right(user, workspace, 'inventory', 'delete'),
    }


def _compute_warehouse_metrics(workspace) -> dict[int, dict]:
    metrics: dict[int, dict] = {}
    rows = (
        InventoryStock.objects.filter(workspace=workspace)
        .values('warehouse_id')
        .annotate(
            total_units=Coalesce(Sum('quantity_on_hand'), Decimal('0.00')),
            sku_count=Count('id', filter=Q(quantity_on_hand__gt=Decimal('0.00'))),
            low_stock_count=Count(
                'id',
                filter=Q(reorder_level__gt=Decimal('0.00'), quantity_on_hand__lte=F('reorder_level'))
                | Q(quantity_on_hand__lte=Decimal('0.00')),
            ),
        )
    )
    for row in rows:
        metrics[row['warehouse_id']] = {
            'total_units': row['total_units'] or Decimal('0.00'),
            'sku_count': int(row['sku_count'] or 0),
            'low_stock_count': int(row['low_stock_count'] or 0),
        }
    return metrics


def list_warehouses(workspace, user, *, include_inactive: bool = True) -> dict:
    """List workspace warehouses (starts empty on new real workspaces)."""
    _ensure_inventory_permission(user, workspace, 'read')
    qs = Warehouse.objects.filter(workspace=workspace)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    warehouses = list(qs.order_by('-is_default', 'name', 'id'))
    metrics = _compute_warehouse_metrics(workspace)
    return {
        'warehouses': [
            serialize_warehouse(
                wh,
                total_units=metrics.get(wh.id, {}).get('total_units', Decimal('0.00')),
                low_stock_count=metrics.get(wh.id, {}).get('low_stock_count', 0),
                sku_count=metrics.get(wh.id, {}).get('sku_count', 0),
            )
            for wh in warehouses
        ],
        'permissions': _inventory_rights_payload(user, workspace),
    }


def get_cached_warehouses_bundle(workspace, user, *, include_inactive: bool = True) -> dict:
    """Return cached serialized warehouse list bundle scoped by workspace and caller."""
    _ensure_inventory_permission(user, workspace, 'read')
    caller_scope = build_caller_cache_scope(user, workspace)
    inc_flag = 1 if include_inactive else 0
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_ROLES),
        key_suffix=f'warehouses:{inc_flag}:{caller_scope}',
        scope=f'warehouses:{inc_flag}:{caller_scope}',
        loader=lambda: list_warehouses(workspace, user, include_inactive=include_inactive),
    )


def create_warehouse(workspace, user, payload: dict) -> dict:
    """Create a warehouse; first warehouse automatically becomes default."""
    _ensure_inventory_permission(user, workspace, 'create')
    name = _parse_required_str(payload, 'name', label='Warehouse name', max_length=120)
    code = _parse_optional_str(payload, 'code', label='Warehouse code', max_length=40)
    location = _parse_optional_str(payload, 'location', label='Location', max_length=160)
    is_active = _parse_bool(payload.get('is_active'), field_name='Active', default=True)
    requested_default = _parse_bool(payload.get('is_default'), field_name='Default warehouse', default=False)

    if Warehouse.objects.filter(workspace=workspace, name__iexact=name).exists():
        raise CrmDomainError(f'A warehouse named "{name}" already exists.', status_code=400)
    if code and Warehouse.objects.filter(workspace=workspace, code__iexact=code).exists():
        raise CrmDomainError(f'A warehouse with code "{code}" already exists.', status_code=400)

    with transaction.atomic():
        existing_qs = list(Warehouse.objects.select_for_update().filter(workspace=workspace))
        is_first = len(existing_qs) == 0
        is_default = True if is_first else requested_default
        if is_first:
            is_active = True
        if is_default and not is_active:
            raise CrmDomainError('The default warehouse must be active.', status_code=400)

        if is_default:
            for prev_wh in existing_qs:
                if prev_wh.is_default:
                    prev_wh.is_default = False
                    prev_wh.save(update_fields=['is_default', 'updated_at'])
                    record_audit_event(
                        workspace=workspace,
                        object_type='warehouse',
                        object_id=prev_wh.id,
                        record_label=prev_wh.name,
                        action=AuditLog.ACTION_UPDATE,
                        field_name='is_default',
                        previous_value=True,
                        new_value=False,
                        actor_kind=AuditLog.ACTOR_KIND_PERSON,
                        actor_user=user,
                    )

        wh = Warehouse.objects.create(
            workspace=workspace,
            name=name,
            code=code,
            location=location,
            is_default=is_default,
            is_active=is_active,
            created_by=user,
        )
        record_audit_event(
            workspace=workspace,
            object_type='warehouse',
            object_id=wh.id,
            record_label=wh.name,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=f'{wh.name}{" (Default)" if wh.is_default else ""}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    return {
        'warehouse': serialize_warehouse(wh, total_units=Decimal('0.00'), low_stock_count=0, sku_count=0),
        'message': f'Warehouse "{wh.name}" created.',
    }


def update_warehouse(workspace, user, warehouse_id: int, payload: dict) -> dict:
    """Update a warehouse's metadata, active flag, or default status."""
    _ensure_inventory_permission(user, workspace, 'update')

    with transaction.atomic():
        all_warehouses = list(Warehouse.objects.select_for_update().filter(workspace=workspace))
        wh = next((row for row in all_warehouses if row.id == warehouse_id), None)
        if wh is None:
            raise CrmDomainError('Warehouse not found.', status_code=404)

        changes: list[tuple[str, object, object]] = []
        if 'name' in payload:
            next_name = _parse_required_str(payload, 'name', label='Warehouse name', max_length=120)
            if (
                Warehouse.objects.filter(workspace=workspace, name__iexact=next_name)
                .exclude(pk=wh.pk)
                .exists()
            ):
                raise CrmDomainError(f'A warehouse named "{next_name}" already exists.', status_code=400)
            if next_name != wh.name:
                changes.append(('name', wh.name, next_name))
                wh.name = next_name

        if 'code' in payload:
            next_code = _parse_optional_str(payload, 'code', label='Warehouse code', max_length=40)
            if (
                next_code
                and Warehouse.objects.filter(workspace=workspace, code__iexact=next_code)
                .exclude(pk=wh.pk)
                .exists()
            ):
                raise CrmDomainError(f'A warehouse with code "{next_code}" already exists.', status_code=400)
            if next_code != wh.code:
                changes.append(('code', wh.code, next_code))
                wh.code = next_code

        if 'location' in payload:
            next_loc = _parse_optional_str(payload, 'location', label='Location', max_length=160)
            if next_loc != wh.location:
                changes.append(('location', wh.location, next_loc))
                wh.location = next_loc

        next_active = (
            _parse_bool(payload.get('is_active'), field_name='Active')
            if 'is_active' in payload
            else wh.is_active
        )
        next_default = (
            _parse_bool(payload.get('is_default'), field_name='Default warehouse')
            if 'is_default' in payload
            else wh.is_default
        )

        if wh.is_default and not next_default:
            raise CrmDomainError(
                'Select another warehouse as the default before unsetting this one.',
                status_code=409,
            )
        if next_default and not next_active:
            raise CrmDomainError(
                'Set another active warehouse as the default before deactivating this one.',
                status_code=409,
            )

        if next_default and not wh.is_default:
            for sibling in all_warehouses:
                if sibling.pk != wh.pk and sibling.is_default:
                    sibling.is_default = False
                    sibling.save(update_fields=['is_default', 'updated_at'])
                    record_audit_event(
                        workspace=workspace,
                        object_type='warehouse',
                        object_id=sibling.id,
                        record_label=sibling.name,
                        action=AuditLog.ACTION_UPDATE,
                        field_name='is_default',
                        previous_value=True,
                        new_value=False,
                        actor_kind=AuditLog.ACTOR_KIND_PERSON,
                        actor_user=user,
                    )
            changes.append(('is_default', wh.is_default, True))
            wh.is_default = True

        if next_active != wh.is_active:
            changes.append(('is_active', wh.is_active, next_active))
            wh.is_active = next_active

        if changes:
            wh.save()
            for field_name, prev_val, new_val in changes:
                record_audit_event(
                    workspace=workspace,
                    object_type='warehouse',
                    object_id=wh.id,
                    record_label=wh.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name=field_name,
                    previous_value=prev_val,
                    new_value=new_val,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                )

    metrics = _compute_warehouse_metrics(workspace)
    m = metrics.get(wh.id, {})
    return {
        'warehouse': serialize_warehouse(
            wh,
            total_units=m.get('total_units', Decimal('0.00')),
            low_stock_count=m.get('low_stock_count', 0),
            sku_count=m.get('sku_count', 0),
        ),
        'message': f'Warehouse "{wh.name}" updated.' if changes else 'No changes made to warehouse.',
    }


def delete_warehouse(workspace, user, warehouse_id: int) -> dict:
    """Hard-delete a warehouse only if it holds zero stock, zero transfers, and zero issued invoice lines."""
    _ensure_inventory_permission(user, workspace, 'delete')

    with transaction.atomic():
        all_warehouses = list(Warehouse.objects.select_for_update().filter(workspace=workspace))
        wh = next((row for row in all_warehouses if row.id == warehouse_id), None)
        if wh is None:
            raise CrmDomainError('Warehouse not found.', status_code=404)

        if wh.is_default and len(all_warehouses) > 1:
            raise CrmDomainError(
                'Set another warehouse as the default before deleting this warehouse.',
                status_code=409,
            )

        if InventoryStock.objects.filter(
            workspace=workspace,
            warehouse=wh,
            quantity_on_hand__gt=Decimal('0.00'),
        ).exists():
            raise CrmDomainError(
                f'Cannot delete "{wh.name}" while it holds stock on hand. Transfer or adjust stock to zero first.',
                status_code=409,
            )

        if StockTransfer.objects.filter(workspace=workspace).filter(
            Q(from_warehouse=wh) | Q(to_warehouse=wh)
        ).exists():
            raise CrmDomainError(
                f'Cannot delete "{wh.name}" because it has stock transfer history. Deactivate it instead.',
                status_code=409,
            )

        has_issued_lines = (
            LineItem.objects.filter(workspace=workspace, warehouse=wh, invoice__isnull=False)
            .filter(
                Q(invoice__invoice_status__category__in=ACTIVE_INVOICE_CATEGORIES)
                | (
                    Q(invoice__invoice_status__isnull=True)
                    & (
                        Q(invoice__status__iexact='Issued')
                        | Q(invoice__status__iexact='Partially paid')
                        | Q(invoice__status__iexact='Paid')
                    )
                )
            )
            .exists()
        )
        if has_issued_lines:
            raise CrmDomainError(
                f'Cannot delete "{wh.name}" because it is referenced by issued invoices. Deactivate it instead.',
                status_code=409,
            )

        if LineItem.objects.filter(workspace=workspace, warehouse=wh, invoice__isnull=False).exists():
            raise CrmDomainError(
                f'Cannot delete "{wh.name}" while invoice lines reference it. Update those Draft lines or deactivate it instead.',
                status_code=409,
            )

        wh_id = wh.id
        wh_name = wh.name
        wh.delete()
        record_audit_event(
            workspace=workspace,
            object_type='warehouse',
            object_id=wh_id,
            record_label=wh_name,
            action=AuditLog.ACTION_DELETE,
            field_name='record',
            previous_value=wh_name,
            new_value=None,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    return {
        'ok': True,
        'deleted_id': wh_id,
        'message': f'Warehouse "{wh_name}" deleted.',
    }


def get_product_warehouse_stocks(workspace, product: Product) -> list[dict]:
    """Return per-warehouse stock rows for one Product (for Product inspector drawer)."""
    if not is_inventory_enabled(workspace):
        return []
    warehouses = list(Warehouse.objects.filter(workspace=workspace).order_by('-is_default', 'name', 'id'))
    stocks_by_wh = {
        s.warehouse_id: s
        for s in InventoryStock.objects.filter(workspace=workspace, product=product)
    }
    rows: list[dict] = []
    for wh in warehouses:
        stock = stocks_by_wh.get(wh.id)
        if not wh.is_active and (stock is None or stock.quantity_on_hand <= Decimal('0.00')):
            continue
        qty = stock.quantity_on_hand if stock else Decimal('0.00')
        reorder = stock.reorder_level if stock else Decimal('0.00')
        rows.append(
            {
                'warehouse_id': wh.id,
                'warehouse_name': wh.name,
                'warehouse_code': wh.code,
                'is_default': bool(wh.is_default),
                'is_active': bool(wh.is_active),
                'quantity_on_hand': f'{qty:.2f}',
                'reorder_level': f'{reorder:.2f}',
                'status': _cell_status(qty, reorder),
                'is_low_stock': _cell_status(qty, reorder) in ('Low Stock', 'Out of Stock'),
            }
        )
    return rows


def get_inventory_overview(
    workspace,
    user,
    *,
    warehouse_id: int | None = None,
    q: str = '',
    low_stock_only: bool = False,
    include_inactive: bool = False,
) -> dict:
    """Return multi-warehouse stock matrix, capacity metrics, and recent transfers."""
    _ensure_inventory_permission(user, workspace, 'read')

    wh_qs = Warehouse.objects.filter(workspace=workspace)
    if not include_inactive:
        wh_qs = wh_qs.filter(is_active=True)
    warehouses = list(wh_qs.order_by('-is_default', 'name', 'id'))
    metrics = _compute_warehouse_metrics(workspace)

    selected_wh = None
    if warehouse_id is not None:
        selected_wh = Warehouse.objects.filter(workspace=workspace, id=warehouse_id).first()
        if selected_wh is None:
            raise CrmDomainError('Selected warehouse not found.', status_code=404)
        if selected_wh not in warehouses:
            warehouses.append(selected_wh)

    prod_qs = Product.objects.filter(workspace=workspace).filter(build_record_visibility_q(user, workspace))
    search_text = (q or '').strip()
    if search_text:
        search_q = Q()
        if get_field_right(user, workspace, 'product', 'name') != FIELD_RIGHT_HIDDEN:
            search_q |= Q(name__icontains=search_text)
        if get_field_right(user, workspace, 'product', 'sku') != FIELD_RIGHT_HIDDEN:
            search_q |= Q(sku__icontains=search_text)
        prod_qs = prod_qs.filter(search_q) if search_q else prod_qs.none()
    products = list(prod_qs.order_by('name', 'id')[:250])

    stock_rows = InventoryStock.objects.filter(
        workspace=workspace,
        product__in=products,
        warehouse__in=warehouses,
    )
    stock_map: dict[tuple[int, int], InventoryStock] = {
        (row.product_id, row.warehouse_id): row for row in stock_rows
    }

    show_name = get_field_right(user, workspace, 'product', 'name') != FIELD_RIGHT_HIDDEN
    show_sku = get_field_right(user, workspace, 'product', 'sku') != FIELD_RIGHT_HIDDEN
    show_price = get_field_right(user, workspace, 'product', 'unit_price') != FIELD_RIGHT_HIDDEN

    target_whs = [selected_wh] if selected_wh is not None else [w for w in warehouses if w.is_active]

    matrix_rows: list[dict] = []
    low_stock_sku_count = 0
    total_units_all = Decimal('0.00')

    for prod in products:
        stocks_by_warehouse: dict[str, dict] = {}
        prod_total = Decimal('0.00')
        any_low = False
        all_zero = True

        for wh in warehouses:
            cell = stock_map.get((prod.id, wh.id))
            qty = cell.quantity_on_hand if cell else Decimal('0.00')
            reorder = cell.reorder_level if cell else Decimal('0.00')
            status_label = _cell_status(qty, reorder)
            if wh in target_whs:
                prod_total += qty
                if qty > Decimal('0.00'):
                    all_zero = False
                if status_label in ('Low Stock', 'Out of Stock'):
                    any_low = True
            stocks_by_warehouse[str(wh.id)] = {
                'warehouse_id': wh.id,
                'quantity_on_hand': f'{qty:.2f}',
                'reorder_level': f'{reorder:.2f}',
                'status': status_label,
                'is_low_stock': status_label in ('Low Stock', 'Out of Stock'),
            }

        if target_whs:
            total_units_all += prod_total
            if any_low:
                low_stock_sku_count += 1
            overall_status = 'Out of Stock' if all_zero else ('Low Stock' if any_low else 'In Stock')
        else:
            overall_status = 'No Warehouses'

        if low_stock_only and not any_low:
            continue

        matrix_rows.append(
            {
                'product_id': prod.id,
                'product_code': f'PRD-{prod.id}',
                'product_name': prod.name if show_name else f'PRD-{prod.id}',
                'product_sku': prod.sku if show_sku else '',
                'unit_price': f'{prod.unit_price:.2f}' if show_price else None,
                'is_active': bool(prod.is_active),
                'total_quantity': f'{prod_total:.2f}',
                'stock_status': overall_status,
                'stocks_by_warehouse': stocks_by_warehouse,
            }
        )

    transfers_qs = (
        StockTransfer.objects.filter(workspace=workspace)
        .filter(build_record_visibility_q(user, workspace, prefix='product__'))
        .select_related('product', 'from_warehouse', 'to_warehouse', 'transferred_by')
        .order_by('-created_at', '-id')
    )
    if selected_wh is not None:
        transfers_qs = transfers_qs.filter(Q(from_warehouse=selected_wh) | Q(to_warehouse=selected_wh))
    recent_transfers = [
        serialize_stock_transfer(tr, user=user, workspace=workspace)
        for tr in transfers_qs[:20]
    ]

    serialized_warehouses = [
        serialize_warehouse(
            wh,
            total_units=metrics.get(wh.id, {}).get('total_units', Decimal('0.00')),
            low_stock_count=metrics.get(wh.id, {}).get('low_stock_count', 0),
            sku_count=metrics.get(wh.id, {}).get('sku_count', 0),
        )
        for wh in warehouses
    ]

    return {
        'warehouses': serialized_warehouses,
        'products': matrix_rows,
        'recent_transfers': recent_transfers,
        'summary': {
            'sku_count': len(products),
            'low_stock_count': low_stock_sku_count,
            'warehouse_count': sum(1 for wh in warehouses if wh.is_active),
            'total_units': f'{total_units_all:.2f}',
        },
        'permissions': _inventory_rights_payload(user, workspace),
    }


def get_cached_inventory_overview_bundle(
    workspace,
    user,
    *,
    warehouse_id: int | None = None,
    q: str = '',
    low_stock_only: bool = False,
    include_inactive: bool = False,
) -> dict:
    """Return cached serialized inventory overview bundle scoped by workspace, caller, and query."""
    _ensure_inventory_permission(user, workspace, 'read')
    caller_scope = build_caller_cache_scope(user, workspace)
    query_sig = f'{warehouse_id or "all"}|{(q or "").strip()}|{int(low_stock_only)}|{int(include_inactive)}'
    query_hash = hashlib.sha256(query_sig.encode('utf-8')).hexdigest()[:16]
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_ROLES),
        key_suffix=f'inventory_overview:{caller_scope}:{query_hash}',
        scope=f'inventory_overview:{caller_scope}:{query_hash}',
        loader=lambda: get_inventory_overview(
            workspace,
            user,
            warehouse_id=warehouse_id,
            q=q,
            low_stock_only=low_stock_only,
            include_inactive=include_inactive,
        ),
    )


def upsert_inventory_stock(workspace, user, payload: dict) -> dict:
    """Create or update quantity_on_hand and reorder_level for (product, warehouse)."""
    _ensure_inventory_permission(user, workspace, 'update')

    product_id = _parse_fk_id(payload.get('product_id'), field_name='Product')
    warehouse_id = _parse_fk_id(payload.get('warehouse_id'), field_name='Warehouse')
    if product_id is None:
        raise CrmDomainError('Product is required.', status_code=400)
    if warehouse_id is None:
        raise CrmDomainError('Warehouse is required.', status_code=400)

    if 'quantity_on_hand' not in payload and 'reorder_level' not in payload:
        raise CrmDomainError('Provide quantity_on_hand or reorder_level to update.', status_code=400)

    next_qty = (
        _parse_non_negative_decimal(payload.get('quantity_on_hand'), field_name='Quantity on hand', allow_zero=True)
        if 'quantity_on_hand' in payload
        else None
    )
    next_reorder = (
        _parse_non_negative_decimal(payload.get('reorder_level'), field_name='Reorder level', allow_zero=True)
        if 'reorder_level' in payload
        else None
    )

    with transaction.atomic():
        product = Product.objects.filter(workspace=workspace, id=product_id).first()
        if product is None or not user_can_see_record(user, workspace, product):
            raise CrmDomainError('Product not found.', status_code=404)

        wh = Warehouse.objects.filter(workspace=workspace, id=warehouse_id).first()
        if wh is None:
            raise CrmDomainError('Warehouse not found.', status_code=404)
        if not wh.is_active:
            raise CrmDomainError(f'Warehouse "{wh.name}" is inactive.', status_code=400)

        stock = (
            InventoryStock.objects.select_for_update()
            .filter(workspace=workspace, warehouse=wh, product=product)
            .first()
        )
        created = False
        if stock is None:
            created = True
            stock = InventoryStock.objects.create(
                workspace=workspace,
                warehouse=wh,
                product=product,
                quantity_on_hand=next_qty if next_qty is not None else Decimal('0.00'),
                reorder_level=next_reorder if next_reorder is not None else Decimal('0.00'),
            )
            record_audit_event(
                workspace=workspace,
                object_type='inventory',
                object_id=stock.id,
                record_label=f'{product.name} @ {wh.name}',
                action=AuditLog.ACTION_CREATE,
                field_name='quantity_on_hand',
                previous_value=None,
                new_value=f'{stock.quantity_on_hand:.2f}',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
            )
            if stock.reorder_level > Decimal('0.00'):
                record_audit_event(
                    workspace=workspace,
                    object_type='inventory',
                    object_id=stock.id,
                    record_label=f'{product.name} @ {wh.name}',
                    action=AuditLog.ACTION_UPDATE,
                    field_name='reorder_level',
                    previous_value='0.00',
                    new_value=f'{stock.reorder_level:.2f}',
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                )
        else:
            prev_qty_for_auto = stock.quantity_on_hand
            changes: list[tuple[str, str, str]] = []
            if next_qty is not None and next_qty != stock.quantity_on_hand:
                changes.append(('quantity_on_hand', f'{stock.quantity_on_hand:.2f}', f'{next_qty:.2f}'))
                stock.quantity_on_hand = next_qty
            if next_reorder is not None and next_reorder != stock.reorder_level:
                changes.append(('reorder_level', f'{stock.reorder_level:.2f}', f'{next_reorder:.2f}'))
                stock.reorder_level = next_reorder
            if changes:
                stock.save()
                for field_name, prev_val, new_val in changes:
                    record_audit_event(
                        workspace=workspace,
                        object_type='inventory',
                        object_id=stock.id,
                        record_label=f'{product.name} @ {wh.name}',
                        action=AuditLog.ACTION_UPDATE,
                        field_name=field_name,
                        previous_value=prev_val,
                        new_value=new_val,
                        actor_kind=AuditLog.ACTOR_KIND_PERSON,
                        actor_user=user,
                    )
                if next_qty is not None and next_qty != prev_qty_for_auto:
                    from .automation_service import trigger_low_stock_automations

                    new_qty_val = stock.quantity_on_hand
                    stock_ref = stock
                    transaction.on_commit(
                        lambda: trigger_low_stock_automations(
                            workspace,
                            stock_ref,
                            prev_qty=prev_qty_for_auto,
                            new_qty=new_qty_val,
                        )
                    )

    return {
        'stock': {
            'id': stock.id,
            'product_id': product.id,
            'warehouse_id': wh.id,
            'quantity_on_hand': f'{stock.quantity_on_hand:.2f}',
            'reorder_level': f'{stock.reorder_level:.2f}',
            'status': _cell_status(stock.quantity_on_hand, stock.reorder_level),
        },
        'created': created,
        'message': f'Stock updated for {product.name} in {wh.name}.',
    }


def create_stock_transfer(workspace, user, payload: dict) -> dict:
    """Transfer quantity from one active warehouse to another and audit both sides."""
    _ensure_inventory_permission(user, workspace, 'create')

    product_id = _parse_fk_id(payload.get('product_id'), field_name='Product')
    from_wh_id = _parse_fk_id(payload.get('from_warehouse_id'), field_name='Source warehouse')
    to_wh_id = _parse_fk_id(payload.get('to_warehouse_id'), field_name='Destination warehouse')
    if product_id is None:
        raise CrmDomainError('Product is required.', status_code=400)
    if from_wh_id is None or to_wh_id is None:
        raise CrmDomainError('Both source and destination warehouses are required.', status_code=400)
    if from_wh_id == to_wh_id:
        raise CrmDomainError('Source and destination warehouses must be different.', status_code=400)

    quantity = _parse_non_negative_decimal(payload.get('quantity'), field_name='Quantity', allow_zero=False)
    notes = _parse_optional_str(payload, 'notes', label='Notes', max_length=500)

    with transaction.atomic():
        product = Product.objects.filter(workspace=workspace, id=product_id).first()
        if product is None or not user_can_see_record(user, workspace, product):
            raise CrmDomainError('Product not found.', status_code=404)

        wh_rows = {
            row.id: row
            for row in Warehouse.objects.select_for_update()
            .filter(workspace=workspace, id__in=sorted([from_wh_id, to_wh_id]))
            .order_by('id')
        }
        from_wh = wh_rows.get(from_wh_id)
        to_wh = wh_rows.get(to_wh_id)
        if from_wh is None or to_wh is None:
            raise CrmDomainError('Selected warehouse was not found in this workspace.', status_code=404)
        if not from_wh.is_active:
            raise CrmDomainError(f'Source warehouse "{from_wh.name}" is inactive.', status_code=400)
        if not to_wh.is_active:
            raise CrmDomainError(f'Destination warehouse "{to_wh.name}" is inactive.', status_code=400)

        # Lock existing stock rows in deterministic warehouse_id order to avoid deadlocks
        locked_stocks: dict[int, InventoryStock] = {}
        for wh_id in sorted([from_wh_id, to_wh_id]):
            stock = (
                InventoryStock.objects.select_for_update()
                .filter(workspace=workspace, warehouse_id=wh_id, product=product)
                .first()
            )
            if stock is None:
                stock = InventoryStock.objects.create(
                    workspace=workspace,
                    warehouse_id=wh_id,
                    product=product,
                    quantity_on_hand=Decimal('0.00'),
                    reorder_level=Decimal('0.00'),
                )
            locked_stocks[wh_id] = stock

        src_stock = locked_stocks[from_wh_id]
        dst_stock = locked_stocks[to_wh_id]

        if quantity > src_stock.quantity_on_hand:
            raise CrmDomainError(
                f'Cannot transfer {quantity:.2f} from {from_wh.name}: only {src_stock.quantity_on_hand:.2f} on hand.',
                status_code=400,
            )

        src_prev = src_stock.quantity_on_hand
        dst_prev = dst_stock.quantity_on_hand
        src_stock.quantity_on_hand = (src_prev - quantity).quantize(Decimal('0.01'))
        dst_stock.quantity_on_hand = (dst_prev + quantity).quantize(Decimal('0.01'))
        src_stock.save(update_fields=['quantity_on_hand', 'updated_at'])
        dst_stock.save(update_fields=['quantity_on_hand', 'updated_at'])

        transfer = StockTransfer.objects.create(
            workspace=workspace,
            product=product,
            from_warehouse=from_wh,
            to_warehouse=to_wh,
            quantity=quantity,
            notes=notes,
            transferred_by=user,
        )

        # Record both sides + transfer record in audit history
        record_audit_event(
            workspace=workspace,
            object_type='inventory',
            object_id=src_stock.id,
            record_label=f'{product.name} @ {from_wh.name}',
            action=AuditLog.ACTION_UPDATE,
            field_name='quantity_on_hand',
            previous_value=f'{src_prev:.2f}',
            new_value=f'{src_stock.quantity_on_hand:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
        from .automation_service import trigger_low_stock_automations

        transaction.on_commit(
            lambda s=src_stock, p=src_prev, n=src_stock.quantity_on_hand: trigger_low_stock_automations(
                workspace, s, prev_qty=p, new_qty=n
            )
        )
        record_audit_event(
            workspace=workspace,
            object_type='inventory',
            object_id=dst_stock.id,
            record_label=f'{product.name} @ {to_wh.name}',
            action=AuditLog.ACTION_UPDATE,
            field_name='quantity_on_hand',
            previous_value=f'{dst_prev:.2f}',
            new_value=f'{dst_stock.quantity_on_hand:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
        record_audit_event(
            workspace=workspace,
            object_type='stock_transfer',
            object_id=transfer.id,
            record_label=f'{product.name}: {from_wh.name} -> {to_wh.name}',
            action=AuditLog.ACTION_CREATE,
            field_name='quantity',
            previous_value=None,
            new_value=f'{quantity:.2f} ({from_wh.name} -> {to_wh.name})',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    return {
        'transfer': serialize_stock_transfer(transfer, user=user, workspace=workspace),
        'from_stock': {
            'warehouse_id': from_wh.id,
            'quantity_on_hand': f'{src_stock.quantity_on_hand:.2f}',
        },
        'to_stock': {
            'warehouse_id': to_wh.id,
            'quantity_on_hand': f'{dst_stock.quantity_on_hand:.2f}',
        },
        'message': f'Transferred {quantity:.2f} x {product.name} from {from_wh.name} to {to_wh.name}.',
    }


def list_stock_transfers(
    workspace,
    user,
    *,
    page: int = 1,
    page_size: int = 20,
    product_id: int | None = None,
    warehouse_id: int | None = None,
) -> dict:
    """List paginated stock transfers naming the person who executed each transfer."""
    _ensure_inventory_permission(user, workspace, 'read')
    qs = (
        StockTransfer.objects.filter(workspace=workspace)
        .filter(build_record_visibility_q(user, workspace, prefix='product__'))
        .select_related('product', 'from_warehouse', 'to_warehouse', 'transferred_by')
        .order_by('-created_at', '-id')
    )
    if product_id is not None:
        qs = qs.filter(product_id=product_id)
    if warehouse_id is not None:
        qs = qs.filter(Q(from_warehouse_id=warehouse_id) | Q(to_warehouse_id=warehouse_id))

    total_count = qs.count()
    total_pages = max(1, (total_count + page_size - 1) // page_size) if total_count else 1
    offset = (page - 1) * page_size
    rows = list(qs[offset : offset + page_size])
    return {
        'results': [serialize_stock_transfer(row, user=user, workspace=workspace) for row in rows],
        'total_count': total_count,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'has_next': page < total_pages,
        'has_previous': page > 1,
    }


def deduct_stock_for_invoice(invoice: Invoice, user) -> None:
    """Deduct line item quantities from each chosen warehouse on invoice issue."""
    workspace = invoice.workspace
    if not is_inventory_enabled(workspace) or invoice.stock_deducted:
        return

    lines = list(
        LineItem.objects.select_related('product', 'warehouse')
        .filter(workspace=workspace, invoice=invoice, product__isnull=False)
        .order_by('position', 'id')
    )
    if not lines:
        return

    grouped: dict[tuple[int, int], dict] = {}
    for li in lines:
        if li.warehouse_id is None or li.warehouse is None:
            prod_label = li.product_name or (li.product.name if li.product else 'Product')
            raise CrmDomainError(
                f'Select a warehouse for "{prod_label}" before issuing invoice {invoice.invoice_number}.',
                status_code=400,
            )
        if not li.warehouse.is_active:
            raise CrmDomainError(
                f'Warehouse "{li.warehouse.name}" is inactive. Choose an active warehouse before issuing.',
                status_code=400,
            )
        key = (li.product_id, li.warehouse_id)
        entry = grouped.setdefault(
            key,
            {'product': li.product, 'warehouse': li.warehouse, 'qty': Decimal('0.00')},
        )
        entry['qty'] += li.quantity or Decimal('0.00')

    sorted_keys = sorted(grouped.keys(), key=lambda pair: (pair[1], pair[0]))
    locked_stocks: dict[tuple[int, int], InventoryStock] = {}
    for prod_id, wh_id in sorted_keys:
        entry = grouped[(prod_id, wh_id)]
        stock = (
            InventoryStock.objects.select_for_update()
            .filter(workspace=workspace, warehouse_id=wh_id, product_id=prod_id)
            .first()
        )
        available = stock.quantity_on_hand if stock is not None else Decimal('0.00')
        required = entry['qty'].quantize(Decimal('0.01'))
        if available < required:
            raise CrmDomainError(
                f'Insufficient stock for {entry["product"].name} in {entry["warehouse"].name}: '
                f'available {available:.2f}, required {required:.2f}.',
                status_code=409,
            )
        locked_stocks[(prod_id, wh_id)] = stock

    for prod_id, wh_id in sorted_keys:
        entry = grouped[(prod_id, wh_id)]
        stock = locked_stocks[(prod_id, wh_id)]
        prev_qty = stock.quantity_on_hand
        stock.quantity_on_hand = (prev_qty - entry['qty']).quantize(Decimal('0.01'))
        stock.save(update_fields=['quantity_on_hand', 'updated_at'])
        record_audit_event(
            workspace=workspace,
            object_type='inventory',
            object_id=stock.id,
            record_label=f'{entry["product"].name} @ {entry["warehouse"].name}',
            action=AuditLog.ACTION_UPDATE,
            field_name='quantity_on_hand',
            previous_value=f'{prev_qty:.2f}',
            new_value=f'{stock.quantity_on_hand:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
        from .automation_service import trigger_low_stock_automations

        transaction.on_commit(
            lambda s=stock, p=prev_qty, n=stock.quantity_on_hand: trigger_low_stock_automations(
                workspace, s, prev_qty=p, new_qty=n
            )
        )

    invoice.stock_deducted = True
    invoice.save(update_fields=['stock_deducted', 'updated_at'])


def restore_stock_for_invoice(invoice: Invoice, user) -> None:
    """Restore deducted line item quantities back to each chosen warehouse when voiding an unpaid invoice."""
    workspace = invoice.workspace
    if not invoice.stock_deducted:
        return

    lines = list(
        LineItem.objects.select_related('product', 'warehouse')
        .filter(
            workspace=workspace,
            invoice=invoice,
            product__isnull=False,
            warehouse__isnull=False,
        )
        .order_by('position', 'id')
    )
    grouped: dict[tuple[int, int], dict] = {}
    for li in lines:
        key = (li.product_id, li.warehouse_id)
        entry = grouped.setdefault(
            key,
            {'product': li.product, 'warehouse': li.warehouse, 'qty': Decimal('0.00')},
        )
        entry['qty'] += li.quantity or Decimal('0.00')

    for prod_id, wh_id in sorted(grouped.keys(), key=lambda pair: (pair[1], pair[0])):
        entry = grouped[(prod_id, wh_id)]
        stock = (
            InventoryStock.objects.select_for_update()
            .filter(workspace=workspace, warehouse_id=wh_id, product_id=prod_id)
            .first()
        )
        if stock is None:
            stock = InventoryStock.objects.create(
                workspace=workspace,
                warehouse_id=wh_id,
                product_id=prod_id,
                quantity_on_hand=Decimal('0.00'),
                reorder_level=Decimal('0.00'),
            )
        prev_qty = stock.quantity_on_hand
        stock.quantity_on_hand = (prev_qty + entry['qty']).quantize(Decimal('0.01'))
        stock.save(update_fields=['quantity_on_hand', 'updated_at'])
        record_audit_event(
            workspace=workspace,
            object_type='inventory',
            object_id=stock.id,
            record_label=f'{entry["product"].name} @ {entry["warehouse"].name}',
            action=AuditLog.ACTION_UPDATE,
            field_name='quantity_on_hand',
            previous_value=f'{prev_qty:.2f}',
            new_value=f'{stock.quantity_on_hand:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
        from .automation_service import trigger_low_stock_automations

        transaction.on_commit(
            lambda s=stock, p=prev_qty, n=stock.quantity_on_hand: trigger_low_stock_automations(
                workspace, s, prev_qty=p, new_qty=n
            )
        )

    invoice.stock_deducted = False
    invoice.save(update_fields=['stock_deducted', 'updated_at'])


def get_or_ensure_default_active_warehouse(workspace, user=None) -> Warehouse:
    """Return the workspace's default active warehouse, or create/pick one when missing."""
    wh = (
        Warehouse.objects.filter(workspace=workspace, is_default=True, is_active=True)
        .order_by('id')
        .first()
    )
    if wh is not None:
        return wh
    wh = (
        Warehouse.objects.filter(workspace=workspace, is_active=True)
        .order_by('-is_default', 'name', 'id')
        .first()
    )
    if wh is not None:
        return wh
    has_any_default = Warehouse.objects.filter(workspace=workspace, is_default=True).exists()
    return Warehouse.objects.create(
        workspace=workspace,
        name='Main Warehouse',
        code='MAIN',
        location='',
        is_default=not has_any_default,
        is_active=True,
        created_by=user,
    )


def receive_stock_for_purchase(purchase, user) -> bool:
    """Atomically increment InventoryStock for product-linked Purchase line items.

    Returns True when inventory stock rows were updated and purchase.inventory_received was set.
    """
    workspace = purchase.workspace
    if purchase.inventory_received:
        return False
    if not is_inventory_enabled(workspace):
        return False

    lines = list(
        LineItem.objects.select_related('product', 'warehouse')
        .filter(workspace=workspace, purchase=purchase, product__isnull=False)
        .order_by('position', 'id')
    )
    if not lines:
        return False

    if not user_has_object_right(user, workspace, 'inventory', 'update'):
        raise CrmDomainError(
            'Your role does not have update permission for Inventory to receive purchase stock.',
            status_code=403,
        )

    default_wh = None
    grouped: dict[tuple[int, int], dict] = {}
    for li in lines:
        qty = (li.quantity or Decimal('0.00')).quantize(Decimal('0.01'))
        if qty <= Decimal('0.00'):
            continue
        wh = li.warehouse
        if wh is None or not wh.is_active:
            if default_wh is None:
                default_wh = get_or_ensure_default_active_warehouse(workspace, user=user)
            wh = default_wh
        if li.warehouse_id != wh.id or li.warehouse_name != wh.name:
            li.warehouse = wh
            li.warehouse_name = wh.name
            li.save(update_fields=['warehouse', 'warehouse_name', 'updated_at'])
        key = (li.product_id, wh.id)
        entry = grouped.setdefault(
            key,
            {'product': li.product, 'warehouse': wh, 'qty': Decimal('0.00')},
        )
        entry['qty'] += qty

    if not grouped:
        return False

    sorted_keys = sorted(grouped.keys(), key=lambda pair: (pair[1], pair[0]))
    for prod_id, wh_id in sorted_keys:
        entry = grouped[(prod_id, wh_id)]
        stock = (
            InventoryStock.objects.select_for_update()
            .filter(workspace=workspace, warehouse_id=wh_id, product_id=prod_id)
            .first()
        )
        if stock is None:
            stock = InventoryStock.objects.create(
                workspace=workspace,
                warehouse_id=wh_id,
                product_id=prod_id,
                quantity_on_hand=Decimal('0.00'),
                reorder_level=Decimal('0.00'),
            )
        prev_qty = stock.quantity_on_hand
        stock.quantity_on_hand = (prev_qty + entry['qty']).quantize(Decimal('0.01'))
        stock.save(update_fields=['quantity_on_hand', 'updated_at'])
        record_audit_event(
            workspace=workspace,
            object_type='inventory',
            object_id=stock.id,
            record_label=f'{entry["product"].name} @ {entry["warehouse"].name}',
            action=AuditLog.ACTION_UPDATE,
            field_name='quantity_on_hand',
            previous_value=f'{prev_qty:.2f}',
            new_value=f'{stock.quantity_on_hand:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    purchase.inventory_received = True
    purchase.save(update_fields=['inventory_received', 'updated_at'])
    return True


def reverse_stock_for_purchase(purchase, user) -> None:
    """Atomically reverse received Purchase line quantities from InventoryStock.

    Blocks with 409 Conflict if reversing would push any warehouse stock below zero.
    """
    workspace = purchase.workspace
    if not purchase.inventory_received:
        return

    if not user_has_object_right(user, workspace, 'inventory', 'update'):
        raise CrmDomainError(
            'Your role does not have update permission for Inventory to reverse received purchase stock.',
            status_code=403,
        )

    lines = list(
        LineItem.objects.select_related('product', 'warehouse')
        .filter(
            workspace=workspace,
            purchase=purchase,
            product__isnull=False,
            warehouse__isnull=False,
        )
        .order_by('position', 'id')
    )
    grouped: dict[tuple[int, int], dict] = {}
    for li in lines:
        qty = (li.quantity or Decimal('0.00')).quantize(Decimal('0.01'))
        if qty <= Decimal('0.00'):
            continue
        key = (li.product_id, li.warehouse_id)
        entry = grouped.setdefault(
            key,
            {'product': li.product, 'warehouse': li.warehouse, 'qty': Decimal('0.00')},
        )
        entry['qty'] += qty

    sorted_keys = sorted(grouped.keys(), key=lambda pair: (pair[1], pair[0]))
    locked_stocks: dict[tuple[int, int], InventoryStock] = {}
    for prod_id, wh_id in sorted_keys:
        entry = grouped[(prod_id, wh_id)]
        stock = (
            InventoryStock.objects.select_for_update()
            .filter(workspace=workspace, warehouse_id=wh_id, product_id=prod_id)
            .first()
        )
        available = stock.quantity_on_hand if stock is not None else Decimal('0.00')
        required = entry['qty'].quantize(Decimal('0.01'))
        if available < required:
            raise CrmDomainError(
                f'Cannot cancel purchase "{purchase.title}": reversing {required:.2f} of '
                f'{entry["product"].name} in {entry["warehouse"].name} would push stock below zero '
                f'(available {available:.2f}).',
                status_code=409,
            )
        locked_stocks[(prod_id, wh_id)] = stock

    for prod_id, wh_id in sorted_keys:
        entry = grouped[(prod_id, wh_id)]
        stock = locked_stocks[(prod_id, wh_id)]
        prev_qty = stock.quantity_on_hand
        stock.quantity_on_hand = (prev_qty - entry['qty']).quantize(Decimal('0.01'))
        stock.save(update_fields=['quantity_on_hand', 'updated_at'])
        record_audit_event(
            workspace=workspace,
            object_type='inventory',
            object_id=stock.id,
            record_label=f'{entry["product"].name} @ {entry["warehouse"].name}',
            action=AuditLog.ACTION_UPDATE,
            field_name='quantity_on_hand',
            previous_value=f'{prev_qty:.2f}',
            new_value=f'{stock.quantity_on_hand:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    purchase.inventory_received = False
    purchase.save(update_fields=['inventory_received', 'updated_at'])
