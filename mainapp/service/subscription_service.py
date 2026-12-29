"""Customer subscriptions: the tenant billing its own customer on a recurring interval."""

import calendar
import hashlib
from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    Activity,
    AuditLog,
    CustomerSubscription,
    Invoice,
    InvoiceStatus,
    LineItem,
    Product,
    Warehouse,
    Workspace,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_CATALOG,
    DOMAIN_RECORDS,
    DOMAIN_ROLES,
    build_caller_cache_scope,
    get_or_set_workspace_cache_bundle,
)
from .commercial_service import (
    _parse_date_required,
    _parse_fk_id,
    _parse_positive_decimal,
    generate_next_invoice_number,
    recalculate_invoice_totals_and_status,
    resolve_warehouse_for_line,
)
from .crm_service import _resolve_sharing_fields, ensure_object_permission
from .inventory_service import is_inventory_enabled
from .invoice_status_service import ensure_workspace_invoice_statuses, resolve_invoice_status
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    build_record_visibility_q,
    get_user_field_rights,
    user_can_manage_record_sharing,
    user_can_see_record,
)

OBJECT_KEY = 'customer_subscription'
DEFAULT_DUE_DAYS = 14
MAX_LIST_ROWS = 200

_SUBSCRIPTION_SERIALIZED_KEYS_BY_FIELD: dict[str, tuple[str, ...]] = {
    'account': ('account_id', 'account', 'account_name'),
    'product': ('product_id', 'product', 'product_name', 'product_sku'),
    'warehouse': ('warehouse_id', 'warehouse_name'),
    'quantity': ('quantity',),
    'amount': ('amount',),
    'interval': ('interval',),
    'status': ('status',),
    'next_billing_date': ('next_billing_date',),
    'cancellation_risk': ('cancellation_risk',),
    'notes': ('notes',),
}

_SUBSCRIPTION_PAYLOAD_KEYS_BY_FIELD: dict[str, tuple[str, ...]] = {
    'account': ('account_id', 'account'),
    'product': ('product_id', 'product'),
    'warehouse': ('warehouse_id', 'warehouse'),
    'quantity': ('quantity',),
    'amount': ('amount',),
    'interval': ('interval',),
    'status': ('status',),
    'next_billing_date': ('next_billing_date',),
    'cancellation_risk': ('cancellation_risk',),
    'notes': ('notes',),
}


def _assert_writable_subscription_fields(field_rights: dict[str, str], payload: dict) -> None:
    for field_key, payload_keys in _SUBSCRIPTION_PAYLOAD_KEYS_BY_FIELD.items():
        if any(key in payload for key in payload_keys):
            right = field_rights.get(field_key)
            if right in (FIELD_RIGHT_HIDDEN, FIELD_RIGHT_READ_ONLY):
                raise CrmDomainError(
                    f'Field "{field_key}" is read-only or hidden for your role.',
                    status_code=403,
                )


def subscription_code(subscription_id: int) -> str:
    return f'SUB-{subscription_id}'


def _add_months(source: date, months: int) -> date:
    month_index = source.month - 1 + months
    year = source.year + month_index // 12
    month = month_index % 12 + 1
    day = min(source.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def advance_billing_date(current: date, interval: str) -> date:
    """Move a billing date forward by exactly one week, calendar month, or calendar year."""
    if interval == CustomerSubscription.INTERVAL_WEEK:
        return current + timedelta(days=7)
    if interval == CustomerSubscription.INTERVAL_MONTH:
        return _add_months(current, 1)
    if interval == CustomerSubscription.INTERVAL_YEAR:
        return _add_months(current, 12)
    raise CrmDomainError('Interval must be week, month, or year.', status_code=400)


def _parse_interval(raw) -> str:
    value = (raw or '').strip().lower() if isinstance(raw, str) else ''
    if value not in CustomerSubscription.VALID_INTERVALS:
        raise CrmDomainError('Interval must be one of: week, month, year.', status_code=400)
    return value


def _parse_status(raw) -> str:
    cleaned = ' '.join(raw.strip().split()) if isinstance(raw, str) else ''
    for choice in CustomerSubscription.DEFAULT_STATUSES:
        if choice.lower() == cleaned.lower():
            return choice
    raise CrmDomainError(
        f'Status must be one of: {", ".join(CustomerSubscription.DEFAULT_STATUSES)}.',
        status_code=400,
    )


def _parse_cancellation_risk(raw) -> str:
    if raw is None:
        return ''
    cleaned = ' '.join(str(raw).strip().split())
    if not cleaned:
        return ''
    for choice in CustomerSubscription.CANCELLATION_RISK_CHOICES:
        if choice.lower() == cleaned.lower():
            return choice
    raise CrmDomainError(
        f'Cancellation risk must be one of: {", ".join(CustomerSubscription.CANCELLATION_RISK_CHOICES)}.',
        status_code=400,
    )


def _resolve_account(workspace, user, raw) -> Account:
    pk = _parse_fk_id(raw, field_name='Account')
    if pk is None:
        raise CrmDomainError('Account is required for a customer subscription.', status_code=400)
    account = (
        Account.objects.filter(workspace=workspace, id=pk)
        .filter(build_record_visibility_q(user, workspace))
        .first()
    )
    if account is None:
        raise CrmDomainError('Selected Account was not found in this workspace.', status_code=400)
    return account


def _resolve_product(workspace, user, raw) -> Product:
    pk = _parse_fk_id(raw, field_name='Product')
    if pk is None:
        raise CrmDomainError('Product is required for a customer subscription.', status_code=400)
    product = (
        Product.objects.filter(workspace=workspace, id=pk)
        .filter(build_record_visibility_q(user, workspace))
        .first()
    )
    if product is None:
        raise CrmDomainError('Selected Product was not found in this workspace.', status_code=400)
    return product


def _default_warehouse(workspace) -> Warehouse | None:
    return Warehouse.objects.filter(workspace=workspace, is_default=True, is_active=True).first()


def serialize_subscription(
    subscription: CustomerSubscription,
    *,
    user=None,
    workspace=None,
    field_rights: dict[str, str] | None = None,
    include_invoices: bool = False,
) -> dict:
    rights = field_rights
    if rights is None and user is not None and workspace is not None:
        rights = get_user_field_rights(user, workspace, OBJECT_KEY)
    rights = rights or {}

    code = subscription_code(subscription.id)
    account_hidden = rights.get('account') == FIELD_RIGHT_HIDDEN
    product_hidden = rights.get('product') == FIELD_RIGHT_HIDDEN
    visible_account_name = (
        None
        if account_hidden
        else (subscription.account.name if subscription.account_id else subscription.account_name)
    )
    visible_product_name = (
        None
        if product_hidden
        else (subscription.product.name if subscription.product_id else subscription.product_name)
    )
    label_parts = [part for part in (visible_product_name, visible_account_name) if part]
    display_label = f'{code} · {" / ".join(label_parts)}' if label_parts else code

    data = {
        'id': subscription.id,
        'code': code,
        'record_code': code,
        'display_label': display_label,
        'account_id': subscription.account_id,
        'account': (
            {'id': subscription.account_id, 'name': subscription.account.name}
            if subscription.account_id
            else None
        ),
        'account_name': (
            subscription.account.name if subscription.account_id else subscription.account_name
        ),
        'product_id': subscription.product_id,
        'product': (
            {
                'id': subscription.product_id,
                'name': subscription.product.name,
                'sku': subscription.product.sku,
                'unit_price': f'{subscription.product.unit_price:.2f}',
            }
            if subscription.product_id
            else None
        ),
        'product_name': (
            subscription.product.name if subscription.product_id else subscription.product_name
        ),
        'product_sku': (
            subscription.product.sku if subscription.product_id else subscription.product_sku
        ),
        'warehouse_id': subscription.warehouse_id,
        'warehouse_name': (
            subscription.warehouse.name if subscription.warehouse_id else subscription.warehouse_name
        ),
        'quantity': f'{subscription.quantity:.2f}',
        'amount': f'{subscription.amount:.2f}',
        'interval': subscription.interval,
        'status': subscription.status,
        'start_date': subscription.start_date.isoformat() if subscription.start_date else None,
        'next_billing_date': (
            subscription.next_billing_date.isoformat() if subscription.next_billing_date else None
        ),
        'last_billed_date': (
            subscription.last_billed_date.isoformat() if subscription.last_billed_date else None
        ),
        'cancellation_risk': subscription.cancellation_risk or '',
        'notes': subscription.notes,
        'visibility': subscription.visibility,
        'shared_role_id': subscription.shared_role_id,
        'owner_id': subscription.owner_id,
        'created_at': subscription.created_at.isoformat() if subscription.created_at else None,
        'updated_at': subscription.updated_at.isoformat() if subscription.updated_at else None,
    }
    if user is not None and workspace is not None:
        data['can_manage_sharing'] = user_can_manage_record_sharing(user, workspace, subscription)

    for field_key, serialized_keys in _SUBSCRIPTION_SERIALIZED_KEYS_BY_FIELD.items():
        if rights.get(field_key) == FIELD_RIGHT_HIDDEN:
            for key in serialized_keys:
                data.pop(key, None)

    if include_invoices:
        data['invoices'] = [
            {
                'id': inv.id,
                'invoice_number': inv.invoice_number,
                'status': inv.status,
                'status_category': inv.status_category,
                'issue_date': inv.issue_date.isoformat() if inv.issue_date else None,
                'total_amount': f'{inv.total_amount:.2f}',
                'stock_deducted': bool(inv.stock_deducted),
            }
            for inv in subscription.invoices.select_related('invoice_status').order_by('-issue_date', '-id')[:50]
        ]
        if user is not None and workspace is not None:
            from .crm_service import (
                _is_enabled_and_readable,
                _serialize_linked_records,
                serialize_crm_record,
            )

            data['linked_records'] = _serialize_linked_records(
                subscription, OBJECT_KEY, user=user, workspace=workspace
            )
            can_read_activities = _is_enabled_and_readable(user, workspace, 'activity')
            data['activities_readable'] = can_read_activities
            if can_read_activities:
                activities_qs = (
                    Activity.objects.filter(
                        workspace=workspace,
                        target_object_type=OBJECT_KEY,
                        target_object_id=subscription.id,
                    )
                    .filter(build_record_visibility_q(user, workspace))
                    .select_related('owner', 'created_by', 'assignee', 'shared_role')
                    .order_by('-created_at', '-id')
                )
                activities_total_count = activities_qs.count()
                activities = list(activities_qs[:100])
                data['activities'] = [
                    serialize_crm_record(act, 'activity', user=user, workspace=workspace)
                    for act in activities
                ]
                data['activities_total_count'] = activities_total_count
                data['has_more_activities'] = activities_total_count > len(activities)
            else:
                data['activities'] = []
                data['activities_total_count'] = 0
                data['has_more_activities'] = False
    return data


def _visible_queryset(workspace, user):
    return (
        CustomerSubscription.objects.filter(workspace=workspace)
        .filter(build_record_visibility_q(user, workspace))
        .select_related('account', 'product', 'warehouse')
    )


def list_subscriptions(workspace, user, params) -> dict:
    ensure_object_permission(user, workspace, OBJECT_KEY, 'read')
    field_rights = get_user_field_rights(user, workspace, OBJECT_KEY)
    base_qs = _visible_queryset(workspace, user)
    qs = base_qs

    status = (params.get('status') or '').strip()
    if status and status.upper() != 'ALL' and field_rights.get('status') != FIELD_RIGHT_HIDDEN:
        qs = qs.filter(status__iexact=status)
    interval = (params.get('interval') or '').strip().lower()
    if interval and interval != 'all' and field_rights.get('interval') != FIELD_RIGHT_HIDDEN:
        qs = qs.filter(interval=interval)
    if params.get('account_id') and field_rights.get('account') != FIELD_RIGHT_HIDDEN:
        qs = qs.filter(account_id=_parse_fk_id(params.get('account_id'), field_name='Account'))
    if params.get('product_id') and field_rights.get('product') != FIELD_RIGHT_HIDDEN:
        qs = qs.filter(product_id=_parse_fk_id(params.get('product_id'), field_name='Product'))
    if (params.get('visibility') or '').strip() not in ('', 'ALL', 'all'):
        qs = qs.filter(visibility=params.get('visibility').strip().lower())
    query = (params.get('q') or '').strip()
    if query:
        cond = Q()
        has_cond = False
        if field_rights.get('account') != FIELD_RIGHT_HIDDEN:
            cond |= Q(account__name__icontains=query) | Q(account_name__icontains=query)
            has_cond = True
        if field_rights.get('product') != FIELD_RIGHT_HIDDEN:
            cond |= Q(product__name__icontains=query) | Q(product_name__icontains=query)
            has_cond = True
        if field_rights.get('notes') != FIELD_RIGHT_HIDDEN:
            cond |= Q(notes__icontains=query)
            has_cond = True
        stripped = query.upper().removeprefix('SUB-')
        if stripped.isdigit():
            cond |= Q(id=int(stripped))
            has_cond = True
        if has_cond:
            qs = qs.filter(cond)
        else:
            qs = qs.none()

    rows = list(qs.order_by('next_billing_date', '-id')[:MAX_LIST_ROWS])

    today = timezone.localdate()
    status_visible = field_rights.get('status') != FIELD_RIGHT_HIDDEN
    amount_visible = field_rights.get('amount') != FIELD_RIGHT_HIDDEN
    interval_visible = field_rights.get('interval') != FIELD_RIGHT_HIDDEN
    next_billing_visible = field_rights.get('next_billing_date') != FIELD_RIGHT_HIDDEN

    active_qs = base_qs.filter(status=CustomerSubscription.STATUS_ACTIVE)
    active_amount = (
        (active_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'))
        if (status_visible and amount_visible)
        else None
    )
    summary = {
        'total_count': base_qs.count(),
        'active_count': active_qs.count() if status_visible else None,
        'active_amount': f'{active_amount:.2f}' if active_amount is not None else None,
        'due_count': (
            active_qs.filter(next_billing_date__lte=today).count()
            if (status_visible and next_billing_visible)
            else None
        ),
        'interval_counts': (
            {
                key: base_qs.filter(interval=key, status=CustomerSubscription.STATUS_ACTIVE).count()
                for key in CustomerSubscription.VALID_INTERVALS
            }
            if (status_visible and interval_visible)
            else {}
        ),
        'status_counts': (
            {s: base_qs.filter(status=s).count() for s in CustomerSubscription.DEFAULT_STATUSES}
            if status_visible
            else {}
        ),
    }
    return {
        'results': [
            serialize_subscription(row, user=user, workspace=workspace, field_rights=field_rights)
            for row in rows
        ],
        'summary': summary,
        'permissions': {
            'can_read': True,
            'can_create': _has_right(user, workspace, 'create'),
            'can_update': _has_right(user, workspace, 'update'),
            'can_delete': _has_right(user, workspace, 'delete'),
            'can_create_invoice': _has_right(user, workspace, 'create', 'invoice'),
            'field_rights': field_rights,
        },
        'constants': {
            'intervals': [
                {'value': v, 'label': label} for v, label in CustomerSubscription.INTERVAL_CHOICES
            ],
            'statuses': list(CustomerSubscription.DEFAULT_STATUSES),
            'inventory_enabled': is_inventory_enabled(workspace),
        },
    }


def get_cached_customer_subscriptions_bundle(workspace, user, params) -> dict:
    """Return cached serialized customer subscriptions list bundle scoped by workspace, caller, and query."""
    ensure_object_permission(user, workspace, OBJECT_KEY, 'read')
    caller_scope = build_caller_cache_scope(user, workspace)
    query_parts = [
        ('status', (params.get('status') or '').strip().lower()),
        ('interval', (params.get('interval') or '').strip().lower()),
        ('account_id', (params.get('account_id') or '').strip()),
        ('product_id', (params.get('product_id') or '').strip()),
        ('visibility', (params.get('visibility') or '').strip().lower()),
        ('q', (params.get('q') or '').strip()),
    ]
    query_sig = '|'.join(f'{k}={v}' for k, v in query_parts)
    query_hash = hashlib.sha256(query_sig.encode('utf-8')).hexdigest()[:16]
    return get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_ROLES),
        key_suffix=f'customer_subscriptions:{caller_scope}:{query_hash}',
        scope=f'customer_subscriptions:{caller_scope}:{query_hash}',
        loader=lambda: list_subscriptions(workspace, user, params),
    )


def _has_right(user, workspace, action: str, object_key: str = OBJECT_KEY) -> bool:
    from .role_service import user_has_object_right

    return user_has_object_right(user, workspace, object_key, action)


def _get_visible_subscription(workspace, user, subscription_id: int, *, lock: bool = False):
    qs = CustomerSubscription.objects.filter(workspace=workspace, id=subscription_id)
    if lock:
        qs = qs.select_for_update(of=('self',))
    qs = qs.select_related('account', 'product', 'warehouse')
    subscription = qs.first()
    if subscription is None or not user_can_see_record(user, workspace, subscription):
        raise CrmDomainError('Customer subscription not found.', status_code=404)
    return subscription


def get_subscription(workspace, user, subscription_id: int) -> dict:
    ensure_object_permission(user, workspace, OBJECT_KEY, 'read')
    field_rights = get_user_field_rights(user, workspace, OBJECT_KEY)
    subscription = _get_visible_subscription(workspace, user, subscription_id)
    return {
        'record': serialize_subscription(
            subscription,
            user=user,
            workspace=workspace,
            field_rights=field_rights,
            include_invoices=True,
        ),
        'field_rights': field_rights,
    }


def _snapshot_links(subscription: CustomerSubscription) -> None:
    if subscription.account_id:
        subscription.account_name = subscription.account.name
    if subscription.product_id:
        subscription.product_name = subscription.product.name
        subscription.product_sku = subscription.product.sku
    subscription.warehouse_name = subscription.warehouse.name if subscription.warehouse_id else ''


def _audit(workspace, user, subscription, *, action, field, previous, new):
    record_audit_event(
        workspace=workspace,
        object_type=OBJECT_KEY,
        object_id=subscription.id,
        record_label=subscription_code(subscription.id),
        action=action,
        field_name=field,
        previous_value=previous,
        new_value=new,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
        record=subscription,
    )


def create_subscription(workspace, user, payload: dict) -> dict:
    ensure_object_permission(user, workspace, OBJECT_KEY, 'create')
    field_rights = get_user_field_rights(user, workspace, OBJECT_KEY)
    _assert_writable_subscription_fields(field_rights, payload)
    account = _resolve_account(workspace, user, payload.get('account_id', payload.get('account')))
    product = _resolve_product(workspace, user, payload.get('product_id', payload.get('product')))

    quantity = (
        _parse_positive_decimal(payload.get('quantity'), field_name='Quantity')
        if payload.get('quantity') not in (None, '')
        else Decimal('1.00')
    )
    if payload.get('amount') in (None, ''):
        amount = (product.unit_price * quantity).quantize(Decimal('0.01'))
        if amount <= Decimal('0.00'):
            raise CrmDomainError('Amount is required (GHS).', status_code=400)
    else:
        amount = _parse_positive_decimal(payload.get('amount'), field_name='Amount')
    interval = _parse_interval(payload.get('interval', CustomerSubscription.INTERVAL_MONTH))
    status = _parse_status(payload.get('status', CustomerSubscription.STATUS_ACTIVE))
    today = timezone.localdate()
    start_date = (
        _parse_date_required(payload.get('start_date'), field_name='Start date')
        if payload.get('start_date')
        else today
    )
    next_billing_date = (
        _parse_date_required(payload.get('next_billing_date'), field_name='Next billing date')
        if payload.get('next_billing_date')
        else start_date
    )

    warehouse = None
    if is_inventory_enabled(workspace):
        if payload.get('warehouse_id') not in (None, '') or payload.get('warehouse') not in (None, ''):
            warehouse = resolve_warehouse_for_line(
                workspace, payload.get('warehouse_id', payload.get('warehouse'))
            )
        else:
            warehouse = _default_warehouse(workspace)

    visibility, shared_role, _changed = _resolve_sharing_fields(workspace, payload, user=user)
    notes = payload.get('notes') if isinstance(payload.get('notes'), str) else ''

    wants_invoice = bool(payload.get('generate_first_invoice'))
    if wants_invoice:
        if status != CustomerSubscription.STATUS_ACTIVE:
            raise CrmDomainError(
                'Only an Active subscription can generate a Draft invoice.', status_code=400
            )
        ensure_object_permission(user, workspace, 'invoice', 'create')
        ensure_workspace_invoice_statuses(workspace, require_enabled=True)

    with transaction.atomic():
        subscription = CustomerSubscription.objects.create(
            workspace=workspace,
            owner=user,
            created_by=user,
            visibility=visibility,
            shared_role=shared_role,
            account=account,
            product=product,
            warehouse=warehouse,
            quantity=quantity,
            amount=amount,
            interval=interval,
            status=status,
            start_date=start_date,
            next_billing_date=next_billing_date,
            cancellation_risk=_parse_cancellation_risk(payload.get('cancellation_risk')),
            notes=notes.strip(),
        )
        _snapshot_links(subscription)
        subscription.save(update_fields=['account_name', 'product_name', 'product_sku', 'warehouse_name'])
        _audit(
            workspace,
            user,
            subscription,
            action=AuditLog.ACTION_CREATE,
            field='record',
            previous=None,
            new=f'{subscription_code(subscription.id)} {account.name} / {product.name}',
        )
        generated = None
        if wants_invoice:
            generated = _generate_invoice_locked(workspace, user, subscription, {})

    result = {
        'record': serialize_subscription(
            subscription,
            user=user,
            workspace=workspace,
            field_rights=field_rights,
            include_invoices=True,
        ),
        'message': f'Customer subscription {subscription_code(subscription.id)} created.',
    }
    if generated is not None:
        result['generated_invoice'] = generated
        result['message'] += f' Draft invoice {generated["invoice_number"]} generated.'
    return result


def update_subscription(workspace, user, subscription_id: int, payload: dict) -> dict:
    ensure_object_permission(user, workspace, OBJECT_KEY, 'update')
    field_rights = get_user_field_rights(user, workspace, OBJECT_KEY)
    _assert_writable_subscription_fields(field_rights, payload)
    changes: list[tuple[str, object, object]] = []
    with transaction.atomic():
        subscription = _get_visible_subscription(workspace, user, subscription_id, lock=True)

        if 'account_id' in payload or 'account' in payload:
            account = _resolve_account(workspace, user, payload.get('account_id', payload.get('account')))
            if account.id != subscription.account_id:
                changes.append(('account', subscription.account_name, account.name))
                subscription.account = account
        if 'product_id' in payload or 'product' in payload:
            product = _resolve_product(workspace, user, payload.get('product_id', payload.get('product')))
            if product.id != subscription.product_id:
                changes.append(('product', subscription.product_name, product.name))
                subscription.product = product
        if 'quantity' in payload:
            quantity = _parse_positive_decimal(payload.get('quantity'), field_name='Quantity')
            if quantity != subscription.quantity:
                changes.append(('quantity', f'{subscription.quantity:.2f}', f'{quantity:.2f}'))
                subscription.quantity = quantity
        if 'amount' in payload:
            amount = _parse_positive_decimal(payload.get('amount'), field_name='Amount')
            if amount != subscription.amount:
                changes.append(('amount', f'{subscription.amount:.2f}', f'{amount:.2f}'))
                subscription.amount = amount
        if 'interval' in payload:
            interval = _parse_interval(payload.get('interval'))
            if interval != subscription.interval:
                changes.append(('interval', subscription.interval, interval))
                subscription.interval = interval
        if 'status' in payload:
            status = _parse_status(payload.get('status'))
            if status != subscription.status:
                changes.append(('status', subscription.status, status))
                subscription.status = status
        if 'start_date' in payload:
            start_date = _parse_date_required(payload.get('start_date'), field_name='Start date')
            if start_date != subscription.start_date:
                changes.append(('start_date', subscription.start_date.isoformat(), start_date.isoformat()))
                subscription.start_date = start_date
        if 'next_billing_date' in payload:
            nbd = _parse_date_required(payload.get('next_billing_date'), field_name='Next billing date')
            if nbd != subscription.next_billing_date:
                changes.append(
                    ('next_billing_date', subscription.next_billing_date.isoformat(), nbd.isoformat())
                )
                subscription.next_billing_date = nbd
        if 'cancellation_risk' in payload:
            risk = _parse_cancellation_risk(payload.get('cancellation_risk'))
            if risk != (subscription.cancellation_risk or ''):
                changes.append(('cancellation_risk', subscription.cancellation_risk or '', risk))
                subscription.cancellation_risk = risk
        if 'warehouse_id' in payload or 'warehouse' in payload:
            raw_wh = payload.get('warehouse_id', payload.get('warehouse'))
            if raw_wh in (None, ''):
                new_wh = None
            else:
                if not is_inventory_enabled(workspace):
                    raise CrmDomainError('Inventory is not enabled in this workspace.', status_code=400)
                new_wh = resolve_warehouse_for_line(workspace, raw_wh)
            if (new_wh.id if new_wh else None) != subscription.warehouse_id:
                changes.append(('warehouse', subscription.warehouse_name, new_wh.name if new_wh else ''))
                subscription.warehouse = new_wh
        if 'notes' in payload:
            notes = payload.get('notes')
            if not isinstance(notes, str):
                raise CrmDomainError('Notes must be text.', status_code=400)
            if notes.strip() != subscription.notes:
                changes.append(('notes', subscription.notes, notes.strip()))
                subscription.notes = notes.strip()

        visibility, shared_role, sharing_changed = _resolve_sharing_fields(
            workspace, payload, existing=subscription, user=user
        )
        if sharing_changed and (
            visibility != subscription.visibility
            or (shared_role.id if shared_role else None) != subscription.shared_role_id
        ):
            from .role_service import user_can_manage_record_sharing

            if not user_can_manage_record_sharing(user, workspace, subscription):
                raise CrmDomainError('You cannot change sharing on this record.', status_code=403)
            changes.append(('visibility', subscription.visibility, visibility))
            subscription.visibility = visibility
            subscription.shared_role = shared_role

        if subscription.status == CustomerSubscription.STATUS_ACTIVE and (
            subscription.account_id is None or subscription.product_id is None
        ):
            raise CrmDomainError(
                'An Active subscription needs an Account and a Product.', status_code=400
            )

        if changes:
            _snapshot_links(subscription)
            subscription.save()
            for field, previous, new in changes:
                _audit(
                    workspace,
                    user,
                    subscription,
                    action=AuditLog.ACTION_UPDATE,
                    field=field,
                    previous=previous,
                    new=new,
                )
    return {
        'record': serialize_subscription(
            subscription,
            user=user,
            workspace=workspace,
            field_rights=field_rights,
            include_invoices=True,
        ),
        'message': (
            f'Customer subscription {subscription_code(subscription.id)} updated.'
            if changes
            else 'No changes made to Customer subscription.'
        ),
    }


def delete_subscription(workspace, user, subscription_id: int) -> dict:
    ensure_object_permission(user, workspace, OBJECT_KEY, 'delete')
    with transaction.atomic():
        subscription = _get_visible_subscription(workspace, user, subscription_id, lock=True)
        if subscription.status == CustomerSubscription.STATUS_ACTIVE:
            raise CrmDomainError(
                f'Cannot delete {subscription_code(subscription.id)} while it is Active. Pause or cancel it first.',
                status_code=409,
            )
        code = subscription_code(subscription.id)
        _audit(
            workspace,
            user,
            subscription,
            action=AuditLog.ACTION_DELETE,
            field='record',
            previous=code,
            new=None,
        )
        subscription.delete()
    return {'message': f'Customer subscription {code} deleted.'}


def _generate_invoice_locked(workspace, user, subscription: CustomerSubscription, payload: dict) -> dict:
    """Create the single Draft invoice for the current interval. Caller holds the row lock."""
    if subscription.status != CustomerSubscription.STATUS_ACTIVE:
        raise CrmDomainError(
            f'{subscription_code(subscription.id)} is {subscription.status}; only Active subscriptions bill.',
            status_code=409,
        )
    if subscription.account_id is None or subscription.product_id is None:
        raise CrmDomainError(
            'This subscription needs an Account and a Product before it can bill.', status_code=409
        )

    billing_date = subscription.next_billing_date
    if Invoice.objects.filter(
        workspace=workspace,
        source_subscription=subscription,
        subscription_period_date=billing_date,
    ).exists():
        raise CrmDomainError(
            f'A Draft invoice for the {billing_date.isoformat()} interval already exists.',
            status_code=409,
        )

    due_date = (
        _parse_date_required(payload.get('due_date'), field_name='Due date')
        if payload.get('due_date')
        else billing_date + timedelta(days=DEFAULT_DUE_DAYS)
    )
    if due_date < billing_date:
        raise CrmDomainError('Due date cannot be earlier than issue date.', status_code=400)

    draft_status = resolve_invoice_status(
        workspace, allow_default=True, prefer_category=InvoiceStatus.CATEGORY_DRAFT
    )
    if draft_status.category != InvoiceStatus.CATEGORY_DRAFT:
        raise CrmDomainError(
            'Configure a Draft-category invoice status before billing subscriptions.',
            status_code=400,
        )

    warehouse = None
    if is_inventory_enabled(workspace):
        warehouse = subscription.warehouse
        if warehouse is not None and not warehouse.is_active:
            warehouse = None
        if warehouse is None:
            warehouse = _default_warehouse(workspace)

    product = subscription.product
    quantity = subscription.quantity
    unit_price = (subscription.amount / quantity).quantize(Decimal('0.01'))
    try:
        with transaction.atomic():
            invoice = Invoice.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=subscription.visibility,
                shared_role=subscription.shared_role,
                invoice_number=generate_next_invoice_number(workspace, year=billing_date.year),
                account=subscription.account,
                source_subscription=subscription,
                subscription_period_date=billing_date,
                issue_date=billing_date,
                due_date=due_date,
                invoice_status=draft_status,
                status=draft_status.name,
                subtotal=subscription.amount,
                total_amount=subscription.amount,
                notes=(
                    f'Generated from {subscription_code(subscription.id)} '
                    f'({subscription.get_interval_display().lower()} billing).'
                ),
            )
            LineItem.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=invoice.visibility,
                shared_role=invoice.shared_role,
                invoice=invoice,
                product=product,
                product_name=product.name,
                product_sku=product.sku,
                description=(product.description or product.name)[:255],
                warehouse=warehouse,
                warehouse_name=warehouse.name if warehouse else '',
                quantity=quantity,
                unit_price=unit_price,
                line_total=subscription.amount,
                position=1,
            )
    except IntegrityError as exc:
        raise CrmDomainError(
            f'A Draft invoice for the {billing_date.isoformat()} interval already exists.',
            status_code=409,
        ) from exc

    recalculate_invoice_totals_and_status(
        invoice, user=user, recompute_lines=True, sync_payment_status=False
    )

    previous_next = subscription.next_billing_date
    subscription.last_billed_date = billing_date
    subscription.next_billing_date = advance_billing_date(billing_date, subscription.interval)
    subscription.save(update_fields=['last_billed_date', 'next_billing_date', 'updated_at'])

    record_audit_event(
        workspace=workspace,
        object_type='invoice',
        object_id=invoice.id,
        record_label=invoice.invoice_number,
        action=AuditLog.ACTION_CREATE,
        field_name='record',
        previous_value=None,
        new_value=f'{invoice.invoice_number} (Draft, from {subscription_code(subscription.id)})',
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
        record=invoice,
    )
    _audit(
        workspace,
        user,
        subscription,
        action=AuditLog.ACTION_UPDATE,
        field='next_billing_date',
        previous=previous_next.isoformat(),
        new=subscription.next_billing_date.isoformat(),
    )
    return {
        'id': invoice.id,
        'invoice_number': invoice.invoice_number,
        'status': invoice.status,
        'status_category': invoice.status_category,
        'issue_date': invoice.issue_date.isoformat(),
        'due_date': invoice.due_date.isoformat(),
        'total_amount': f'{invoice.total_amount:.2f}',
        'stock_deducted': bool(invoice.stock_deducted),
    }


def generate_subscription_draft_invoice(workspace, user, subscription_id: int, payload: dict | None = None) -> dict:
    """Create the Draft invoice for one subscription interval. Never moves stock."""
    payload = payload or {}
    ensure_object_permission(user, workspace, OBJECT_KEY, 'update')
    ensure_object_permission(user, workspace, 'invoice', 'create')
    ensure_workspace_invoice_statuses(workspace, require_enabled=True)
    with transaction.atomic():
        subscription = _get_visible_subscription(workspace, user, subscription_id, lock=True)
        generated = _generate_invoice_locked(workspace, user, subscription, payload)
    return {
        'invoice': generated,
        'record': serialize_subscription(
            subscription,
            user=user,
            workspace=workspace,
            include_invoices=True,
        ),
        'message': (
            f'Draft invoice {generated["invoice_number"]} generated for '
            f'{subscription_code(subscription.id)}. Stock moves only when it is issued.'
        ),
    }


def run_due_subscription_intervals(workspace, user, *, as_of: date | None = None) -> dict:
    """Generate one Draft invoice for every visible Active subscription due on or before as_of."""
    from .seat_billing_service import require_workspace_writable

    require_workspace_writable(workspace)
    ensure_object_permission(user, workspace, OBJECT_KEY, 'update')
    ensure_object_permission(user, workspace, 'invoice', 'create')
    ensure_workspace_invoice_statuses(workspace, require_enabled=True)
    cutoff = as_of or timezone.localdate()
    due_ids = list(
        _visible_queryset(workspace, user)
        .filter(status=CustomerSubscription.STATUS_ACTIVE, next_billing_date__lte=cutoff)
        .order_by('next_billing_date', 'id')
        .values_list('id', flat=True)
    )
    invoices: list[dict] = []
    skipped: list[dict] = []
    for sub_id in due_ids:
        try:
            with transaction.atomic():
                subscription = _get_visible_subscription(workspace, user, sub_id, lock=True)
                invoices.append(_generate_invoice_locked(workspace, user, subscription, {}))
        except CrmDomainError as exc:
            skipped.append({'id': sub_id, 'code': subscription_code(sub_id), 'reason': exc.message})
    return {
        'generated_count': len(invoices),
        'skipped_count': len(skipped),
        'invoices': invoices,
        'skipped': skipped,
        'message': f'{len(invoices)} Draft invoice(s) generated; {len(skipped)} skipped.',
    }


def run_due_for_all_workspaces(*, as_of: date | None = None, workspace_slug: str | None = None) -> dict:
    """System entry point (management command): bill due subscriptions without a request user."""
    cutoff = as_of or timezone.localdate()
    qs = Workspace.objects.all()
    if workspace_slug:
        qs = qs.filter(slug=workspace_slug)
    summary = {'workspaces': 0, 'generated': 0, 'skipped': 0}
    for workspace in qs:
        from .commercial_service import is_table_enabled
        from .seat_billing_service import is_workspace_unpaid

        if is_workspace_unpaid(workspace):
            summary['skipped'] += 1
            continue

        if not (
            is_table_enabled(workspace, OBJECT_KEY) and is_table_enabled(workspace, 'invoice')
        ):
            continue
        ensure_workspace_invoice_statuses(workspace, require_enabled=True)
        due_ids = list(
            CustomerSubscription.objects.filter(
                workspace=workspace,
                status=CustomerSubscription.STATUS_ACTIVE,
                next_billing_date__lte=cutoff,
            ).values_list('id', flat=True)
        )
        if not due_ids:
            continue
        summary['workspaces'] += 1
        for sub_id in due_ids:
            try:
                with transaction.atomic():
                    subscription = (
                        CustomerSubscription.objects.select_for_update(of=('self',))
                        .select_related('account', 'product', 'warehouse', 'owner')
                        .get(id=sub_id)
                    )
                    _generate_invoice_locked(workspace, subscription.owner, subscription, {})
                summary['generated'] += 1
            except CrmDomainError:
                summary['skipped'] += 1
    return summary


def set_invoice_line_warehouse(workspace, user, invoice_id: int, line_id: int, raw_warehouse) -> dict:
    """Choose the fulfillment warehouse on a Draft invoice line (works when Line item is off)."""
    ensure_object_permission(user, workspace, 'invoice', 'update')
    if not is_inventory_enabled(workspace):
        raise CrmDomainError('Inventory is not enabled in this workspace.', status_code=400)
    if raw_warehouse in (None, ''):
        raise CrmDomainError('Warehouse is required.', status_code=400)
    with transaction.atomic():
        invoice = (
            Invoice.objects.select_for_update(of=('self',))
            .filter(workspace=workspace, id=invoice_id)
            .first()
        )
        if invoice is None or not user_can_see_record(user, workspace, invoice):
            raise CrmDomainError('Invoice not found.', status_code=404)
        if invoice.status_category != InvoiceStatus.CATEGORY_DRAFT:
            raise CrmDomainError(
                f'Invoice {invoice.invoice_number} is "{invoice.status}"; the warehouse is locked.',
                status_code=409,
            )
        line = LineItem.objects.filter(workspace=workspace, invoice=invoice, id=line_id).first()
        if line is None:
            raise CrmDomainError('Line item not found on this invoice.', status_code=404)
        warehouse = resolve_warehouse_for_line(workspace, raw_warehouse)
        previous = line.warehouse_name
        line.warehouse = warehouse
        line.warehouse_name = warehouse.name
        line.save(update_fields=['warehouse', 'warehouse_name', 'updated_at'])
        record_audit_event(
            workspace=workspace,
            object_type='invoice',
            object_id=invoice.id,
            record_label=invoice.invoice_number,
            action=AuditLog.ACTION_UPDATE,
            field_name='warehouse',
            previous_value=previous,
            new_value=warehouse.name,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=invoice,
        )
    return {
        'line': {
            'id': line.id,
            'warehouse_id': warehouse.id,
            'warehouse_name': warehouse.name,
        },
        'message': f'Warehouse set to {warehouse.name}.',
    }
