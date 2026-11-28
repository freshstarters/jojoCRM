from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    Activity,
    AuditLog,
    Contact,
    Contract,
    CustomerSubscription,
    Deal,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    Job,
    LineItem,
    Payment,
    Policy,
    Product,
    StockTransfer,
    Warehouse,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .catalog_service import ensure_workspace_catalog
from .inventory_service import (
    deduct_stock_for_invoice,
    is_inventory_enabled,
    restore_stock_for_invoice,
)
from .invoice_status_service import (
    ensure_workspace_invoice_statuses,
    resolve_invoice_status,
    resolve_status_for_category,
)
from .role_service import (
    build_record_visibility_q,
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

FORBIDDEN_PAYMENT_CARD_KEYS = frozenset(
    {
        'card',
        'card_number',
        'card_last4',
        'card_token',
        'cvv',
        'cvc',
        'expiry',
        'exp_month',
        'exp_year',
        'pan',
    }
)


def is_table_enabled(workspace, object_key: str) -> bool:
    if workspace is None:
        return False
    ensure_workspace_catalog(workspace)
    return WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key=object_key,
        is_enabled=True,
    ).exists()


def _parse_positive_decimal(raw, *, field_name: str, allow_zero: bool = False) -> Decimal:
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
    else:
        if value <= Decimal('0'):
            raise CrmDomainError(f'{field_name} must be greater than zero.', status_code=400)
    return value.quantize(Decimal('0.01'))


def _parse_date_required(raw, *, field_name: str):
    if raw is None or raw == '':
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    if hasattr(raw, 'year') and hasattr(raw, 'month') and hasattr(raw, 'day'):
        return raw
    if not isinstance(raw, str):
        raise CrmDomainError(f'{field_name} must be a YYYY-MM-DD date string.', status_code=400)
    parsed = parse_date(raw.strip())
    if parsed is None:
        raise CrmDomainError(f'{field_name} must be formatted as YYYY-MM-DD.', status_code=400)
    return parsed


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


def reject_forbidden_card_fields(payload: dict) -> None:
    """Refuse any customer credit/debit card details on payment payloads."""
    for key in payload.keys():
        if isinstance(key, str) and key.strip().lower() in FORBIDDEN_PAYMENT_CARD_KEYS:
            raise CrmDomainError(
                'jojoCRM does not accept or store customer card details. Record Bank Transfer, Mobile Money, Cash, or Cheque instead.',
                status_code=400,
            )


def generate_next_invoice_number(workspace, *, year: int | None = None) -> str:
    """Generate the next sequential INV-YYYY-0001 number for a workspace."""
    target_year = year or timezone.localdate().year
    prefix = f'INV-{target_year}-'
    existing_numbers = Invoice.objects.filter(
        workspace=workspace,
        invoice_number__istartswith=prefix,
    ).values_list('invoice_number', flat=True)
    max_seq = 0
    for num in existing_numbers:
        suffix = (num or '')[len(prefix):].strip()
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    candidate = f'{prefix}{max_seq + 1:04d}'
    while Invoice.objects.filter(workspace=workspace, invoice_number__iexact=candidate).exists():
        max_seq += 1
        candidate = f'{prefix}{max_seq + 1:04d}'
    return candidate


def _invoice_active_status_q() -> Q:
    return Q(invoice_status__category__in=ACTIVE_INVOICE_CATEGORIES) | (
        Q(invoice_status__isnull=True)
        & (
            Q(status__iexact='Issued')
            | Q(status__iexact='Partially paid')
            | Q(status__iexact='Paid')
        )
    )


def assert_invoice_editable_for_lines(invoice: Invoice, *, action_label: str = 'edit line items') -> None:
    """Refuse adding, editing, or deleting line items once an invoice leaves Draft."""
    if invoice.status_category != InvoiceStatus.CATEGORY_DRAFT:
        raise CrmDomainError(
            f'Cannot {action_label} on invoice {invoice.invoice_number} because its status is "{invoice.status}". '
            'Line items are locked once an invoice leaves Draft.',
            status_code=409,
        )


def assert_product_can_be_deleted(workspace, product: Product) -> None:
    """Refuse deleting a Product referenced by issued invoices, contracts, non-zero stock, or stock transfers."""
    linked_items = LineItem.objects.filter(
        workspace=workspace,
        product=product,
        invoice__isnull=False,
    ).filter(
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
    if linked_items.exists():
        raise CrmDomainError(
            f'Cannot delete Product "{product.name}" because it is referenced by one or more issued invoices.',
            status_code=409,
        )
    if LineItem.objects.filter(
        workspace=workspace,
        product=product,
        contract__isnull=False,
    ).exists():
        raise CrmDomainError(
            f'Cannot delete Product "{product.name}" because it is referenced by one or more contracts.',
            status_code=409,
        )
    if CustomerSubscription.objects.filter(
        workspace=workspace,
        product=product,
        status=CustomerSubscription.STATUS_ACTIVE,
    ).exists():
        raise CrmDomainError(
            f'Cannot delete Product "{product.name}" because it is referenced by an active customer subscription.',
            status_code=409,
        )
    if Policy.objects.filter(workspace=workspace, product=product).exists():
        raise CrmDomainError(
            f'Cannot delete Product "{product.name}" because it is referenced by one or more policies.',
            status_code=409,
        )
    if InventoryStock.objects.filter(
        workspace=workspace,
        product=product,
        quantity_on_hand__gt=Decimal('0.00'),
    ).exists():
        raise CrmDomainError(
            f'Cannot delete Product "{product.name}" because it still holds warehouse stock on hand.',
            status_code=409,
        )
    if StockTransfer.objects.filter(workspace=workspace, product=product).exists():
        raise CrmDomainError(
            f'Cannot delete Product "{product.name}" because it has stock transfer history.',
            status_code=409,
        )


def assert_account_can_be_deleted(workspace, account: Account) -> None:
    """Refuse deleting an Account referenced by issued invoices or contracts."""
    if Invoice.objects.filter(workspace=workspace, account=account).filter(_invoice_active_status_q()).exists():
        raise CrmDomainError(
            f'Cannot delete Account "{account.name}" because it is referenced by one or more issued invoices.',
            status_code=409,
        )
    if Contract.objects.filter(workspace=workspace, account=account).exists():
        raise CrmDomainError(
            f'Cannot delete Account "{account.name}" because it is referenced by one or more contracts.',
            status_code=409,
        )
    if CustomerSubscription.objects.filter(
        workspace=workspace,
        account=account,
        status=CustomerSubscription.STATUS_ACTIVE,
    ).exists():
        raise CrmDomainError(
            f'Cannot delete Account "{account.name}" because it is referenced by an active customer subscription.',
            status_code=409,
        )
    if Policy.objects.filter(workspace=workspace, account=account).exists():
        raise CrmDomainError(
            f'Cannot delete Account "{account.name}" because it is referenced by one or more policies.',
            status_code=409,
        )


def resolve_product_for_line(workspace, raw_product, *, user=None) -> Product | None:
    pk = _parse_fk_id(raw_product, field_name='Product')
    if pk is None:
        return None
    qs = Product.objects.filter(workspace=workspace, id=pk)
    if user is not None:
        qs = qs.filter(build_record_visibility_q(user, workspace))
    product = qs.first()
    if product is None:
        raise CrmDomainError('Selected Product was not found in this workspace.', status_code=400)
    return product


def resolve_warehouse_for_line(workspace, raw_warehouse) -> Warehouse | None:
    pk = _parse_fk_id(raw_warehouse, field_name='Warehouse')
    if pk is None:
        return None
    wh = Warehouse.objects.filter(workspace=workspace, id=pk).first()
    if wh is None:
        raise CrmDomainError('Selected warehouse was not found in this workspace.', status_code=400)
    if not wh.is_active:
        raise CrmDomainError(f'Warehouse "{wh.name}" is inactive. Select an active warehouse.', status_code=400)
    return wh


def prepare_line_item_values(
    workspace,
    user,
    payload: dict,
    *,
    existing: LineItem | None = None,
    is_invoice_line: bool = False,
) -> dict:
    """Validate and compute normalized fields for a LineItem on a Deal or Draft Invoice."""
    product_required = (
        is_table_enabled(workspace, 'product')
        and is_table_enabled(workspace, 'line_item')
    )
    inventory_enabled = is_inventory_enabled(workspace)

    if 'product_id' in payload or 'product' in payload:
        raw_prod = payload['product_id'] if 'product_id' in payload else payload['product']
        product = resolve_product_for_line(workspace, raw_prod, user=user)
    elif existing is not None:
        product = existing.product
    else:
        product = None

    if product_required and product is None:
        raise CrmDomainError('Select a Product for each line item.', status_code=400)

    warehouse = None
    warehouse_name = ''
    has_wh_key = 'warehouse_id' in payload or 'warehouse' in payload
    if is_invoice_line and inventory_enabled and product is not None:
        if has_wh_key:
            raw_wh = payload['warehouse_id'] if 'warehouse_id' in payload else payload['warehouse']
            warehouse = resolve_warehouse_for_line(workspace, raw_wh)
        elif existing is not None:
            warehouse = existing.warehouse
            if warehouse is not None and not warehouse.is_active:
                raise CrmDomainError(
                    f'Warehouse "{warehouse.name}" is inactive. Select an active warehouse.',
                    status_code=400,
                )
        if warehouse is None:
            raise CrmDomainError(
                'Select an active warehouse for each product line item.',
                status_code=400,
            )
        warehouse_name = warehouse.name
    elif has_wh_key:
        raw_wh = payload['warehouse_id'] if 'warehouse_id' in payload else payload['warehouse']
        if raw_wh not in (None, '') and not inventory_enabled:
            raise CrmDomainError('Warehouses are not enabled in this workspace.', status_code=400)

    raw_desc = payload.get('description')
    if raw_desc is not None:
        if not isinstance(raw_desc, str):
            raise CrmDomainError('Line description must be text.', status_code=400)
        description = ' '.join(raw_desc.strip().split())
        if len(description) > 255:
            raise CrmDomainError('Line description must be 255 characters or fewer.', status_code=400)
    elif existing is not None:
        description = existing.description
    else:
        description = ''

    if product is not None:
        product_name = product.name
        product_sku = product.sku
        if not description and existing is None and product.description:
            description = product.description[:255]
    else:
        fallback_name = payload.get('product_name') or description
        if isinstance(fallback_name, str):
            fallback_name = ' '.join(fallback_name.strip().split())[:255]
        else:
            fallback_name = ''
        if not fallback_name and existing is not None:
            fallback_name = existing.product_name or existing.description
        if not fallback_name:
            raise CrmDomainError('Line description is required when no Product is linked.', status_code=400)
        product_name = fallback_name
        product_sku = ''

    if 'quantity' in payload:
        quantity = _parse_positive_decimal(payload.get('quantity'), field_name='Quantity', allow_zero=False)
    elif existing is not None:
        quantity = existing.quantity
    else:
        quantity = Decimal('1.00')

    if 'unit_price' in payload and payload.get('unit_price') not in (None, ''):
        unit_price = _parse_positive_decimal(
            payload.get('unit_price'),
            field_name='Unit price',
            allow_zero=True,
        )
    elif existing is not None and (product is None or existing.product_id == (product.id if product else None)):
        unit_price = existing.unit_price
    elif product is not None:
        unit_price = product.unit_price
    else:
        raise CrmDomainError('Unit price is required.', status_code=400)

    line_total = (quantity * unit_price).quantize(Decimal('0.01'))
    return {
        'product': product,
        'product_name': product_name,
        'product_sku': product_sku,
        'warehouse': warehouse,
        'warehouse_name': warehouse_name,
        'description': description,
        'quantity': quantity,
        'unit_price': unit_price,
        'line_total': line_total,
    }


def recalculate_deal_amount(deal: Deal, *, user=None) -> Decimal:
    """Auto-sync Deal.amount to the sum of its LineItems."""
    lines = list(LineItem.objects.filter(workspace=deal.workspace, deal=deal))
    next_amount = sum((li.line_total for li in lines), Decimal('0.00')).quantize(Decimal('0.01'))
    old_amount = deal.amount or Decimal('0.00')
    if old_amount != next_amount:
        deal.amount = next_amount
        deal.save(update_fields=['amount', 'updated_at'])
        if user is not None:
            record_audit_event(
                workspace=deal.workspace,
                object_type='deal',
                object_id=deal.id,
                record_label=deal.title,
                action=AuditLog.ACTION_UPDATE,
                field_name='amount',
                previous_value=f'{old_amount:.2f}',
                new_value=f'{next_amount:.2f}',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
                record=deal,
            )
    return next_amount


def recalculate_invoice_totals_and_status(
    invoice: Invoice,
    *,
    user=None,
    recompute_lines: bool = True,
    sync_payment_status: bool = True,
) -> Invoice:
    """Recompute Invoice subtotal/total/amount_paid and sync Issued/Partially paid/Paid status."""
    workspace = invoice.workspace
    lines = list(LineItem.objects.filter(workspace=workspace, invoice=invoice))
    update_fields: list[str] = []

    if recompute_lines and (lines or is_table_enabled(workspace, 'line_item')):
        line_sum = sum((li.line_total for li in lines), Decimal('0.00')).quantize(Decimal('0.01'))
        if invoice.subtotal != line_sum or invoice.total_amount != line_sum:
            invoice.subtotal = line_sum
            invoice.total_amount = line_sum
            update_fields.extend(['subtotal', 'total_amount'])

    recorded_paid = sum(
        (
            p.amount
            for p in Payment.objects.filter(
                workspace=workspace,
                invoice=invoice,
                status=Payment.STATUS_RECORDED,
            )
        ),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'))

    if invoice.amount_paid != recorded_paid:
        invoice.amount_paid = recorded_paid
        update_fields.append('amount_paid')

    if sync_payment_status and invoice.status_category in ACTIVE_INVOICE_CATEGORIES:
        total = invoice.total_amount or Decimal('0.00')
        if recorded_paid >= total and total > Decimal('0.00'):
            target_category = InvoiceStatus.CATEGORY_PAID
        elif recorded_paid > Decimal('0.00'):
            target_category = InvoiceStatus.CATEGORY_PARTIALLY_PAID
        else:
            target_category = InvoiceStatus.CATEGORY_ISSUED

        target_status = resolve_status_for_category(workspace, target_category)
        if target_status is not None and (
            invoice.invoice_status_id != target_status.id or invoice.status != target_status.name
        ):
            old_status = invoice.status
            invoice.invoice_status = target_status
            invoice.status = target_status.name
            update_fields.extend(['invoice_status', 'status'])
            if user is not None and old_status != target_status.name:
                record_audit_event(
                    workspace=workspace,
                    object_type='invoice',
                    object_id=invoice.id,
                    record_label=invoice.invoice_number,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value=old_status,
                    new_value=target_status.name,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                    record=invoice,
                )

    if update_fields:
        # Preserve unique update_fields
        deduped = list(dict.fromkeys([*update_fields, 'updated_at']))
        invoice.save(update_fields=deduped)
    return invoice


def replace_invoice_line_items(
    invoice: Invoice,
    workspace,
    user,
    raw_items: list,
    *,
    is_create: bool = False,
) -> None:
    """Replace all line items on a Draft invoice from an inline line_items payload."""
    if not isinstance(raw_items, list):
        raise CrmDomainError('line_items must be a list of line item objects.', status_code=400)
    if not is_create:
        assert_invoice_editable_for_lines(invoice, action_label='edit line items')

    if not is_create:
        LineItem.objects.filter(workspace=workspace, invoice=invoice).delete()

    created_items: list[LineItem] = []
    for position, raw_item in enumerate(raw_items, start=1):
        if not isinstance(raw_item, dict):
            raise CrmDomainError('Each line item must be a JSON object.', status_code=400)
        vals = prepare_line_item_values(workspace, user, raw_item, is_invoice_line=True)
        created_items.append(
            LineItem(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=invoice.visibility,
                shared_role=invoice.shared_role,
                invoice=invoice,
                position=position,
                **vals,
            )
        )
    if created_items:
        LineItem.objects.bulk_create(created_items)
    recalculate_invoice_totals_and_status(
        invoice,
        user=user,
        recompute_lines=True,
        sync_payment_status=False,
    )


def issue_invoice_record(workspace, user, invoice_id: int) -> dict:
    """Transition a Draft invoice to Issued and deduct stock from each line's chosen warehouse."""
    from .crm_service import ensure_object_permission, get_crm_record_detail

    ensure_object_permission(user, workspace, 'invoice', 'update')
    ensure_workspace_invoice_statuses(workspace, require_enabled=True)

    with transaction.atomic():
        invoice = (
            Invoice.objects.select_for_update()
            .filter(workspace=workspace, id=invoice_id)
            .first()
        )
        if invoice is None or not user_can_see_record(user, workspace, invoice):
            raise CrmDomainError('Invoice not found.', status_code=404)

        if invoice.status_category != InvoiceStatus.CATEGORY_DRAFT:
            raise CrmDomainError(
                f'Invoice {invoice.invoice_number} is already "{invoice.status}" and cannot be issued again.',
                status_code=409,
            )

        recalculate_invoice_totals_and_status(
            invoice,
            user=user,
            recompute_lines=bool(invoice.line_items.exists()),
            sync_payment_status=False,
        )
        has_lines = invoice.line_items.exists()
        if not has_lines and (invoice.total_amount or Decimal('0.00')) <= Decimal('0.00'):
            raise CrmDomainError(
                'Add at least one line item or positive total before issuing this invoice.',
                status_code=400,
            )

        issued_status = resolve_status_for_category(workspace, InvoiceStatus.CATEGORY_ISSUED)
        if issued_status is None:
            raise CrmDomainError(
                'No Issued-category invoice status is configured in this workspace.',
                status_code=400,
            )

        deduct_stock_for_invoice(invoice, user)

        old_status = invoice.status
        now = timezone.now()
        invoice.invoice_status = issued_status
        invoice.status = issued_status.name
        invoice.issued_at = invoice.issued_at or now
        invoice.save(update_fields=['invoice_status', 'status', 'issued_at', 'updated_at'])

        record_audit_event(
            workspace=workspace,
            object_type='invoice',
            object_id=invoice.id,
            record_label=invoice.invoice_number,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=old_status,
            new_value=issued_status.name,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=invoice,
            created_at=now,
        )

    detail = get_crm_record_detail(workspace, user, 'invoice', invoice_id)
    detail['message'] = f'Invoice {invoice.invoice_number} issued.'
    return detail


def void_invoice_record(workspace, user, invoice_id: int) -> dict:
    """Void a Draft or unpaid Issued invoice (restores deducted stock; refuses if active payments exist)."""
    from .crm_service import ensure_object_permission, get_crm_record_detail

    ensure_object_permission(user, workspace, 'invoice', 'update')
    ensure_workspace_invoice_statuses(workspace, require_enabled=True)

    with transaction.atomic():
        invoice = (
            Invoice.objects.select_for_update()
            .filter(workspace=workspace, id=invoice_id)
            .first()
        )
        if invoice is None or not user_can_see_record(user, workspace, invoice):
            raise CrmDomainError('Invoice not found.', status_code=404)

        if invoice.status_category == InvoiceStatus.CATEGORY_VOID:
            raise CrmDomainError(
                f'Invoice {invoice.invoice_number} is already void.',
                status_code=409,
            )

        has_active_payments = Payment.objects.filter(
            workspace=workspace,
            invoice=invoice,
            status=Payment.STATUS_RECORDED,
        ).exists()
        if (
            invoice.status_category in (
                InvoiceStatus.CATEGORY_PARTIALLY_PAID,
                InvoiceStatus.CATEGORY_PAID,
            )
            or has_active_payments
            or (invoice.amount_paid or Decimal('0.00')) > Decimal('0.00')
        ):
            raise CrmDomainError(
                f'Cannot void invoice {invoice.invoice_number} while active payments exist. Reverse recorded payments first.',
                status_code=409,
            )

        void_status = resolve_status_for_category(workspace, InvoiceStatus.CATEGORY_VOID)
        if void_status is None:
            raise CrmDomainError(
                'Configure a Void-category invoice status in Settings before voiding invoices.',
                status_code=400,
            )

        restore_stock_for_invoice(invoice, user)

        old_status = invoice.status
        now = timezone.now()
        invoice.invoice_status = void_status
        invoice.status = void_status.name
        invoice.voided_at = now
        invoice.save(update_fields=['invoice_status', 'status', 'voided_at', 'updated_at'])

        record_audit_event(
            workspace=workspace,
            object_type='invoice',
            object_id=invoice.id,
            record_label=invoice.invoice_number,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=old_status,
            new_value=void_status.name,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=invoice,
            created_at=now,
        )

    detail = get_crm_record_detail(workspace, user, 'invoice', invoice_id)
    detail['message'] = f'Invoice {invoice.invoice_number} voided.'
    return detail


def create_draft_invoice_from_deal(
    workspace,
    user,
    deal_id: int,
    payload: dict | None = None,
) -> dict:
    """Create a Draft Invoice pre-filled from a Deal (Account, Contact, and Deal line items)."""
    from .crm_service import ensure_object_permission, get_crm_record_detail

    payload = payload or {}
    ensure_object_permission(user, workspace, 'deal', 'read')
    ensure_object_permission(user, workspace, 'invoice', 'create')
    ensure_workspace_invoice_statuses(workspace, require_enabled=True)

    today = timezone.localdate()
    issue_date = (
        _parse_date_required(payload.get('issue_date'), field_name='Issue date')
        if payload.get('issue_date')
        else today
    )
    due_date = (
        _parse_date_required(payload.get('due_date'), field_name='Due date')
        if payload.get('due_date')
        else issue_date + timedelta(days=14)
    )
    if due_date < issue_date:
        raise CrmDomainError('Due date cannot be earlier than issue date.', status_code=400)

    with transaction.atomic():
        deal = (
            Deal.objects.select_related('account', 'contact')
            .filter(workspace=workspace, id=deal_id)
            .first()
        )
        if deal is None or not user_can_see_record(user, workspace, deal):
            raise CrmDomainError('Deal not found.', status_code=404)

        account = (
            deal.account
            if deal.account_id and deal.account and user_can_see_record(user, workspace, deal.account)
            else None
        )
        contact = (
            deal.contact
            if deal.contact_id and deal.contact and user_can_see_record(user, workspace, deal.contact)
            else None
        )
        draft_status = resolve_invoice_status(
            workspace,
            allow_default=True,
            prefer_category=InvoiceStatus.CATEGORY_DRAFT,
        )
        inv_number = generate_next_invoice_number(workspace, year=issue_date.year)

        deal_lines = list(
            LineItem.objects.select_related('product')
            .filter(workspace=workspace, deal=deal)
            .order_by('position', 'id')
        )
        initial_total = (
            sum((li.line_total for li in deal_lines), Decimal('0.00')).quantize(Decimal('0.01'))
            if deal_lines
            else (deal.amount or Decimal('0.00')).quantize(Decimal('0.01'))
        )

        notes = payload.get('notes')
        if not isinstance(notes, str):
            notes = deal.notes or f'Created from deal: {deal.title}'

        invoice = Invoice.objects.create(
            workspace=workspace,
            owner=user,
            created_by=user,
            visibility=deal.visibility,
            shared_role=deal.shared_role,
            invoice_number=inv_number,
            account=account,
            contact=contact,
            source_deal=deal,
            issue_date=issue_date,
            due_date=due_date,
            invoice_status=draft_status,
            status=draft_status.name,
            subtotal=initial_total,
            total_amount=initial_total,
            amount_paid=Decimal('0.00'),
            notes=notes.strip(),
        )

        if deal_lines:
            copied = [
                LineItem(
                    workspace=workspace,
                    owner=user,
                    created_by=user,
                    visibility=invoice.visibility,
                    shared_role=invoice.shared_role,
                    invoice=invoice,
                    product=li.product,
                    product_name=li.product_name,
                    product_sku=li.product_sku,
                    description=li.description,
                    quantity=li.quantity,
                    unit_price=li.unit_price,
                    line_total=li.line_total,
                    position=idx,
                )
                for idx, li in enumerate(deal_lines, start=1)
            ]
            LineItem.objects.bulk_create(copied)

        record_audit_event(
            workspace=workspace,
            object_type='invoice',
            object_id=invoice.id,
            record_label=invoice.invoice_number,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=invoice.invoice_number,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=invoice,
        )

    detail = get_crm_record_detail(workspace, user, 'invoice', invoice.id)
    detail['message'] = f'Draft invoice {invoice.invoice_number} created from deal "{deal.title}".'
    return detail


def create_job_from_deal(
    workspace,
    user,
    deal_id: int,
    payload: dict | None = None,
) -> dict:
    """Create a Job pre-filled directly from a Deal (Account, Contact, title, and notes)."""
    from .crm_service import ensure_object_permission, get_crm_record_detail

    payload = payload or {}
    ensure_object_permission(user, workspace, 'deal', 'read')
    ensure_object_permission(user, workspace, 'job', 'create')

    with transaction.atomic():
        deal = (
            Deal.objects.select_related('account', 'contact')
            .filter(workspace=workspace, id=deal_id)
            .first()
        )
        if deal is None or not user_can_see_record(user, workspace, deal):
            raise CrmDomainError('Deal not found.', status_code=404)

        account = (
            deal.account
            if deal.account_id and deal.account and user_can_see_record(user, workspace, deal.account)
            else None
        )
        contact = (
            deal.contact
            if deal.contact_id and deal.contact and user_can_see_record(user, workspace, deal.contact)
            else None
        )
        if account is None and contact is None:
            raise CrmDomainError(
                'Link an Account or Contact to this Deal before creating a Job from it.',
                status_code=400,
            )

        raw_title = payload.get('title')
        title = (
            ' '.join(raw_title.strip().split())[:255]
            if isinstance(raw_title, str) and raw_title.strip()
            else deal.title
        )
        due_date = (
            _parse_date_required(payload.get('due_date'), field_name='Due date')
            if payload.get('due_date')
            else deal.target_close_date
        )
        notes = payload.get('notes')
        if not isinstance(notes, str):
            notes = deal.notes or f'Created from deal: {deal.title}'

        job = Job.objects.create(
            workspace=workspace,
            owner=user,
            created_by=user,
            visibility=deal.visibility,
            shared_role=deal.shared_role,
            title=title,
            status='Pending',
            assignee=user,
            due_date=due_date,
            account=account,
            contact=contact,
            source_deal=deal,
            notes=notes.strip(),
        )

        record_audit_event(
            workspace=workspace,
            object_type='job',
            object_id=job.id,
            record_label=job.title,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=job.title,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=job,
        )

    detail = get_crm_record_detail(workspace, user, 'job', job.id)
    detail['message'] = f'Job "{job.title}" created from deal "{deal.title}".'
    return detail


def replace_contract_line_items(
    contract: Contract,
    workspace,
    user,
    raw_items: list,
    *,
    is_create: bool = False,
) -> None:
    """Replace line items on a Contract using Product rules without overwriting Contract.value."""
    if not isinstance(raw_items, list):
        raise CrmDomainError('line_items must be a list of line item objects.', status_code=400)

    if not is_create:
        LineItem.objects.filter(workspace=workspace, contract=contract).delete()

    created_items: list[LineItem] = []
    for position, raw_item in enumerate(raw_items, start=1):
        if not isinstance(raw_item, dict):
            raise CrmDomainError('Each line item must be a JSON object.', status_code=400)
        vals = prepare_line_item_values(workspace, user, raw_item, is_invoice_line=False)
        created_items.append(
            LineItem(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=contract.visibility,
                shared_role=contract.shared_role,
                contract=contract,
                position=position,
                **vals,
            )
        )
    if created_items:
        LineItem.objects.bulk_create(created_items)


def create_contract_from_deal(
    workspace,
    user,
    deal_id: int,
    payload: dict | None = None,
) -> dict:
    """Create a Contract pre-filled directly from a Deal (Account, Contact, value, and Deal line items)."""
    from .crm_service import (
        _ensure_writable_fields,
        _get_contact_screen_label,
        _parse_decimal,
        _parse_optional_date,
        _parse_optional_str,
        _parse_required_str,
        _resolve_account_and_contact_pair,
        _resolve_sharing_fields,
        _validate_choice,
        ensure_object_permission,
        get_crm_record_detail,
    )

    payload = payload or {}
    ensure_object_permission(user, workspace, 'deal', 'read')
    ensure_object_permission(user, workspace, 'contract', 'create')
    if payload:
        _ensure_writable_fields(user, workspace, 'contract', payload, is_create=True)

    today = timezone.localdate()

    with transaction.atomic():
        deal = (
            Deal.objects.select_related('account', 'contact')
            .filter(workspace=workspace, id=deal_id)
            .first()
        )
        if deal is None or not user_can_see_record(user, workspace, deal):
            raise CrmDomainError('Deal not found.', status_code=404)

        contact_label = _get_contact_screen_label(workspace)
        has_account_override = 'account_id' in payload or 'account' in payload
        has_contact_override = 'contact_id' in payload or 'contact' in payload

        if has_account_override or has_contact_override:
            account, contact = _resolve_account_and_contact_pair(
                workspace,
                {
                    **({'account_id': deal.account_id} if (not has_account_override and deal.account_id) else {}),
                    **({'contact_id': deal.contact_id} if (not has_contact_override and deal.contact_id) else {}),
                    **payload,
                },
                user=user,
            )
        else:
            account = (
                deal.account
                if deal.account_id and deal.account and user_can_see_record(user, workspace, deal.account)
                else None
            )
            contact = (
                deal.contact
                if deal.contact_id and deal.contact and user_can_see_record(user, workspace, deal.contact)
                else None
            )

        if account is None or contact is None:
            raise CrmDomainError(
                f'Link both an Account and a {contact_label} to this Deal before creating a Contract.',
                status_code=400,
            )
        if contact.account_id is not None and contact.account_id != account.id:
            raise CrmDomainError(
                f'Selected {contact_label} belongs to {contact.account.name}, not {account.name}.',
                status_code=400,
            )

        if 'title' in payload or 'name' in payload:
            title = _parse_required_str(payload, 'title', 'name', label='Title', max_length=255)
        else:
            title = (deal.title or f'Contract for {account.name}')[:255]

        status = (
            _validate_choice(payload.get('status'), Contract.DEFAULT_STATUSES, field_name='Status')
            if 'status' in payload and payload.get('status') not in (None, '')
            else Contract.STATUS_DRAFT
        )

        start_date = (
            _parse_optional_date(payload.get('start_date'), field_name='Start date')
            if payload.get('start_date')
            else today
        )
        if start_date is None:
            raise CrmDomainError('Start date is required.', status_code=400)

        end_date = (
            _parse_optional_date(payload.get('end_date'), field_name='End date')
            if payload.get('end_date')
            else (start_date + timedelta(days=365))
        )
        if end_date is None:
            raise CrmDomainError('End date is required.', status_code=400)
        if end_date < start_date:
            raise CrmDomainError('End date cannot be earlier than start date.', status_code=400)

        if 'renewal_date' in payload:
            renewal_date = _parse_optional_date(payload.get('renewal_date'), field_name='Renewal date')
        else:
            candidate_renewal = end_date - timedelta(days=30)
            renewal_date = candidate_renewal if candidate_renewal >= start_date else end_date

        deal_lines = list(
            LineItem.objects.select_related('product')
            .filter(workspace=workspace, deal=deal)
            .order_by('position', 'id')
        )
        if 'value' in payload and payload.get('value') not in (None, ''):
            value = _parse_decimal(payload.get('value'), field_name='Value (GHS)', allow_null=False)
        elif (deal.amount or Decimal('0.00')) > Decimal('0.00'):
            value = deal.amount.quantize(Decimal('0.01'))
        elif deal_lines:
            value = sum((li.line_total for li in deal_lines), Decimal('0.00')).quantize(Decimal('0.01'))
        else:
            value = Decimal('0.00')

        if 'notes' in payload:
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)
        else:
            notes = deal.notes or f'Created from deal: {deal.title}'

        if 'visibility' in payload or 'shared_role_id' in payload:
            visibility, shared_role, _ = _resolve_sharing_fields(
                workspace,
                payload,
                existing=None,
                user=user,
            )
        else:
            visibility = deal.visibility
            shared_role = deal.shared_role

        contract = Contract.objects.create(
            workspace=workspace,
            owner=user,
            created_by=user,
            visibility=visibility,
            shared_role=shared_role,
            title=title,
            account=account,
            contact=contact,
            source_deal=deal,
            status=status,
            start_date=start_date,
            end_date=end_date,
            renewal_date=renewal_date,
            value=value,
            notes=notes.strip(),
        )

        if deal_lines and is_table_enabled(workspace, 'line_item'):
            copied = [
                LineItem(
                    workspace=workspace,
                    owner=user,
                    created_by=user,
                    visibility=contract.visibility,
                    shared_role=contract.shared_role,
                    contract=contract,
                    product=li.product,
                    product_name=li.product_name,
                    product_sku=li.product_sku,
                    description=li.description,
                    quantity=li.quantity,
                    unit_price=li.unit_price,
                    line_total=li.line_total,
                    position=idx,
                )
                for idx, li in enumerate(deal_lines, start=1)
            ]
            LineItem.objects.bulk_create(copied)

        record_audit_event(
            workspace=workspace,
            object_type='contract',
            object_id=contract.id,
            record_label=contract.title,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=contract.title,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=contract,
        )

    detail = get_crm_record_detail(workspace, user, 'contract', contract.id)
    detail['message'] = f'Contract "{contract.title}" created from deal "{deal.title}".'
    return detail


def renew_contract_record(
    workspace,
    user,
    contract_id: int,
    payload: dict | None = None,
) -> dict:
    """Renew an existing Contract into a pre-filled successor, marking the prior Contract Renewed."""
    from .crm_service import (
        _ensure_writable_fields,
        _parse_decimal,
        _parse_optional_date,
        _parse_optional_str,
        _parse_required_str,
        _resolve_account_and_contact_pair,
        _resolve_sharing_fields,
        _validate_choice,
        ensure_object_permission,
        get_crm_record_detail,
    )

    payload = payload or {}
    ensure_object_permission(user, workspace, 'contract', 'read')
    ensure_object_permission(user, workspace, 'contract', 'create')
    ensure_object_permission(user, workspace, 'contract', 'update')
    if payload:
        _ensure_writable_fields(user, workspace, 'contract', payload, is_create=True)

    today = timezone.localdate()

    with transaction.atomic():
        prior = (
            Contract.objects.select_related('account', 'contact', 'source_deal', 'owner')
            .filter(workspace=workspace, id=contract_id)
            .first()
        )
        if prior is None or not user_can_see_record(user, workspace, prior):
            raise CrmDomainError('Contract not found.', status_code=404)
        if prior.status == Contract.STATUS_RENEWED:
            raise CrmDomainError('This contract has already been renewed.', status_code=400)

        if 'account_id' in payload or 'account' in payload or 'contact_id' in payload or 'contact' in payload:
            account, contact = _resolve_account_and_contact_pair(
                workspace,
                {
                    **({'account_id': prior.account_id} if prior.account_id and 'account_id' not in payload and 'account' not in payload else {}),
                    **({'contact_id': prior.contact_id} if prior.contact_id and 'contact_id' not in payload and 'contact' not in payload else {}),
                    **payload,
                },
                user=user,
            )
        else:
            account = prior.account
            contact = prior.contact

        if 'title' in payload or 'name' in payload:
            title = _parse_required_str(payload, 'title', 'name', label='Title', max_length=255)
        else:
            title = f'Renewal of {prior.title}'[:255]

        allowed_successor_statuses = tuple(
            s for s in Contract.DEFAULT_STATUSES if s != Contract.STATUS_RENEWED
        )
        if 'status' in payload and payload.get('status') not in (None, ''):
            status = _validate_choice(payload.get('status'), allowed_successor_statuses, field_name='Status')
        else:
            status = Contract.STATUS_DRAFT

        default_start = (prior.end_date + timedelta(days=1)) if prior.end_date else today
        if 'start_date' in payload and payload.get('start_date'):
            start_date = _parse_optional_date(payload.get('start_date'), field_name='Start date')
        else:
            start_date = default_start
        if start_date is None:
            raise CrmDomainError('Start date is required.', status_code=400)

        prior_duration = (
            (prior.end_date - prior.start_date)
            if (prior.start_date and prior.end_date and prior.end_date >= prior.start_date)
            else timedelta(days=365)
        )
        default_end = start_date + prior_duration
        if 'end_date' in payload and payload.get('end_date'):
            end_date = _parse_optional_date(payload.get('end_date'), field_name='End date')
        else:
            end_date = default_end
        if end_date is None:
            raise CrmDomainError('End date is required.', status_code=400)
        if end_date < start_date:
            raise CrmDomainError('End date cannot be earlier than start date.', status_code=400)

        if 'renewal_date' in payload:
            renewal_date = _parse_optional_date(payload.get('renewal_date'), field_name='Renewal date')
        else:
            candidate_renewal = end_date - timedelta(days=30)
            renewal_date = candidate_renewal if candidate_renewal >= start_date else end_date

        if 'value' in payload and payload.get('value') not in (None, ''):
            value = _parse_decimal(payload.get('value'), field_name='Value (GHS)', allow_null=False)
        else:
            value = prior.value or Decimal('0.00')

        prior_ref = f'CTR-{prior.id}: {prior.title}'
        if 'notes' in payload:
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)
        else:
            notes = f'Renewed from {prior_ref}'

        if 'visibility' in payload or 'shared_role_id' in payload:
            visibility, shared_role, _ = _resolve_sharing_fields(
                workspace,
                payload,
                existing=None,
                user=user,
            )
        else:
            visibility = prior.visibility
            shared_role = prior.shared_role

        owner = prior.owner or user

        successor = Contract.objects.create(
            workspace=workspace,
            owner=owner,
            created_by=user,
            visibility=visibility,
            shared_role=shared_role,
            title=title,
            account=account,
            contact=contact,
            source_deal=prior.source_deal,
            status=status,
            start_date=start_date,
            end_date=end_date,
            renewal_date=renewal_date,
            value=value,
            notes=notes.strip(),
        )

        prior_lines = list(
            LineItem.objects.select_related('product')
            .filter(workspace=workspace, contract=prior)
            .order_by('position', 'id')
        )
        if prior_lines and is_table_enabled(workspace, 'line_item'):
            copied = [
                LineItem(
                    workspace=workspace,
                    owner=owner,
                    created_by=user,
                    visibility=successor.visibility,
                    shared_role=successor.shared_role,
                    contract=successor,
                    product=li.product,
                    product_name=li.product_name,
                    product_sku=li.product_sku,
                    description=li.description,
                    quantity=li.quantity,
                    unit_price=li.unit_price,
                    line_total=li.line_total,
                    position=idx,
                )
                for idx, li in enumerate(prior_lines, start=1)
            ]
            LineItem.objects.bulk_create(copied)

        previous_status = prior.status
        prior.status = Contract.STATUS_RENEWED
        prior.save(update_fields=['status', 'updated_at'])

        record_audit_event(
            workspace=workspace,
            object_type='contract',
            object_id=prior.id,
            record_label=prior.title,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=previous_status,
            new_value=Contract.STATUS_RENEWED,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=prior,
        )
        record_audit_event(
            workspace=workspace,
            object_type='contract',
            object_id=successor.id,
            record_label=successor.title,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=successor.title,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=successor,
        )

        if is_table_enabled(workspace, 'activity'):
            Activity.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=prior.visibility,
                shared_role=prior.shared_role,
                activity_type=Activity.TYPE_NOTE,
                target_object_type='contract',
                target_object_id=prior.id,
                summary=f'Renewed into CTR-{successor.id}: {successor.title}',
                assignee=user,
            )
            Activity.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=successor.visibility,
                shared_role=successor.shared_role,
                activity_type=Activity.TYPE_NOTE,
                target_object_type='contract',
                target_object_id=successor.id,
                summary=f'Renewed from CTR-{prior.id}: {prior.title}',
                assignee=user,
            )

    detail = get_crm_record_detail(workspace, user, 'contract', successor.id)
    detail['prior_record_id'] = prior.id
    detail['message'] = f'Contract "{prior.title}" renewed into "{successor.title}".'
    return detail


def renew_policy_record(
    workspace,
    user,
    policy_id: int,
    payload: dict | None = None,
) -> dict:
    """Renew an existing Policy into a pre-filled successor, marking the prior Policy Renewed."""
    from .crm_service import (
        _ensure_writable_fields,
        _parse_decimal,
        _parse_optional_date,
        _parse_optional_str,
        _resolve_account_and_contact_pair,
        _resolve_sharing_fields,
        _validate_choice,
        ensure_object_permission,
        get_crm_record_detail,
    )

    payload = payload or {}
    ensure_object_permission(user, workspace, 'policy', 'read')
    ensure_object_permission(user, workspace, 'policy', 'create')
    ensure_object_permission(user, workspace, 'policy', 'update')
    if payload:
        _ensure_writable_fields(user, workspace, 'policy', payload, is_create=True)

    today = timezone.localdate()

    with transaction.atomic():
        prior = (
            Policy.objects.select_related('product', 'account', 'contact', 'owner')
            .filter(workspace=workspace, id=policy_id)
            .first()
        )
        if prior is None or not user_can_see_record(user, workspace, prior):
            raise CrmDomainError('Policy not found.', status_code=404)
        if prior.status == Policy.STATUS_RENEWED:
            raise CrmDomainError('This policy has already been renewed.', status_code=400)

        if 'account_id' in payload or 'account' in payload or 'contact_id' in payload or 'contact' in payload:
            account, contact = _resolve_account_and_contact_pair(
                workspace,
                {
                    **({'account_id': prior.account_id} if prior.account_id and 'account_id' not in payload and 'account' not in payload else {}),
                    **({'contact_id': prior.contact_id} if prior.contact_id and 'contact_id' not in payload and 'contact' not in payload else {}),
                    **payload,
                },
                user=user,
            )
        else:
            account = prior.account
            contact = prior.contact

        allowed_successor_statuses = tuple(
            s for s in Policy.DEFAULT_STATUSES if s != Policy.STATUS_RENEWED
        )
        if 'status' in payload and payload.get('status') not in (None, ''):
            status = _validate_choice(payload.get('status'), allowed_successor_statuses, field_name='Status')
        else:
            status = Policy.STATUS_ACTIVE

        default_effective = (prior.expiry_date + timedelta(days=1)) if prior.expiry_date else today
        if 'effective_date' in payload:
            effective_date = _parse_optional_date(payload.get('effective_date'), field_name='Effective date')
        else:
            effective_date = default_effective

        prior_duration = (
            (prior.expiry_date - prior.effective_date)
            if (prior.effective_date and prior.expiry_date and prior.expiry_date >= prior.effective_date)
            else timedelta(days=365)
        )
        default_expiry = (effective_date + prior_duration) if effective_date else (today + timedelta(days=365))
        if 'expiry_date' in payload:
            expiry_date = _parse_optional_date(payload.get('expiry_date'), field_name='Expiry date')
        else:
            expiry_date = default_expiry

        if 'renewal_date' in payload and payload.get('renewal_date'):
            renewal_date = _parse_optional_date(payload.get('renewal_date'), field_name='Renewal date')
        elif expiry_date is not None:
            renewal_date = expiry_date
        else:
            renewal_date = prior.renewal_date + timedelta(days=365)

        if renewal_date is None:
            raise CrmDomainError('Renewal date is required.', status_code=400)

        if 'title' in payload:
            title = _parse_optional_str(payload, 'title', label='Title', max_length=255)
        else:
            title = (prior.title or f'Renewal of {prior.policy_number or prior.product_name}')[:255]

        if 'policy_number' in payload:
            policy_number = _parse_optional_str(payload, 'policy_number', label='Policy number', max_length=80)
        else:
            policy_number = ''

        if 'premium' in payload and payload.get('premium') not in (None, ''):
            premium = _parse_decimal(payload.get('premium'), field_name='Premium (GHS)', allow_null=False)
        else:
            premium = prior.premium or Decimal('0.00')

        if 'coverage_amount' in payload:
            coverage_amount = _parse_decimal(payload.get('coverage_amount'), field_name='Coverage amount', allow_null=True)
        else:
            coverage_amount = prior.coverage_amount

        if 'billing_frequency' in payload and payload.get('billing_frequency') not in (None, ''):
            billing_frequency = _validate_choice(
                payload.get('billing_frequency'),
                Policy.BILLING_FREQUENCIES,
                field_name='Billing frequency',
            )
        else:
            billing_frequency = prior.billing_frequency

        if 'beneficiary_summary' in payload:
            beneficiary_summary = _parse_optional_str(payload, 'beneficiary_summary', label='Beneficiary summary', preserve_newlines=True)
        else:
            beneficiary_summary = prior.beneficiary_summary

        prior_label = prior.policy_number or prior.title or prior.product_name or f'POL-{prior.id}'
        if 'notes' in payload:
            notes = _parse_optional_str(payload, 'notes', label='Notes', preserve_newlines=True)
        else:
            notes = f'Renewed from POL-{prior.id}: {prior_label}'

        if 'visibility' in payload or 'shared_role_id' in payload:
            visibility, shared_role, _ = _resolve_sharing_fields(
                workspace,
                payload,
                existing=None,
                user=user,
            )
        else:
            visibility = prior.visibility
            shared_role = prior.shared_role

        owner = prior.owner or user

        successor = Policy.objects.create(
            workspace=workspace,
            owner=owner,
            created_by=user,
            visibility=visibility,
            shared_role=shared_role,
            policy_number=policy_number,
            title=title,
            product=prior.product,
            product_name=prior.product_name,
            product_sku=prior.product_sku,
            carrier=prior.carrier,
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
            notes=notes.strip(),
        )

        previous_status = prior.status
        prior.status = Policy.STATUS_RENEWED
        prior.save(update_fields=['status', 'updated_at'])

        record_audit_event(
            workspace=workspace,
            object_type='policy',
            object_id=prior.id,
            record_label=prior_label,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=previous_status,
            new_value=Policy.STATUS_RENEWED,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=prior,
        )
        successor_label = successor.policy_number or successor.title or successor.product_name or f'POL-{successor.id}'
        record_audit_event(
            workspace=workspace,
            object_type='policy',
            object_id=successor.id,
            record_label=successor_label,
            action=AuditLog.ACTION_CREATE,
            field_name='record',
            previous_value=None,
            new_value=successor_label,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=successor,
        )

        if is_table_enabled(workspace, 'activity'):
            Activity.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=prior.visibility,
                shared_role=prior.shared_role,
                activity_type=Activity.TYPE_NOTE,
                target_object_type='policy',
                target_object_id=prior.id,
                summary=f'Renewed into POL-{successor.id}: {successor_label}',
                assignee=user,
            )
            Activity.objects.create(
                workspace=workspace,
                owner=user,
                created_by=user,
                visibility=successor.visibility,
                shared_role=successor.shared_role,
                activity_type=Activity.TYPE_NOTE,
                target_object_type='policy',
                target_object_id=successor.id,
                summary=f'Renewed from POL-{prior.id}: {prior_label}',
                assignee=user,
            )

    detail = get_crm_record_detail(workspace, user, 'policy', successor.id)
    detail['prior_record_id'] = prior.id
    detail['message'] = f'Policy "{prior_label}" renewed into "{successor_label}".'
    return detail
