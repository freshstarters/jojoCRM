from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from ..models import (
    AuditLog,
    Contract,
    CustomerSubscription,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    LineItem,
    Payment,
    Policy,
    Product,
    StockTransfer,
    Warehouse,
)
from .audit_service import record_audit_event
from .demo_seed_service import DemoSeedContext, register_demo_seed_extension
from .inventory_service import create_stock_transfer
from .invoice_status_service import ensure_workspace_invoice_statuses, resolve_status_for_category

EXTENSION_NAME = 'sprint3_commercial'

_RETAIL_PRODUCTS = (
    ('Solar Inverter 5kVA', 'SOL-5KVA', Decimal('6500.00'), 'Hybrid solar inverter for commercial backup power.'),
    ('Smart POS Terminal', 'POS-GH01', Decimal('1850.00'), 'Android point-of-sale terminal with receipt printer.'),
    ('CCTV 8-Channel Kit', 'CCTV-8CH', Decimal('3200.00'), 'Complete 8-camera commercial security bundle.'),
    ('Thermal Receipt Printer', 'PRT-TH80', Decimal('750.00'), '80mm high-speed USB/LAN receipt printer.'),
)

_PACK_PRODUCTS: dict[str, tuple[tuple[str, str, Decimal, str], ...]] = {
    'retail_trading': _RETAIL_PRODUCTS,
    'wholesale_distribution': (
        ('Industrial Flour (50kg Bag)', 'WHS-FLR50', Decimal('420.00'), 'Bulk bakery-grade flour sack.'),
        ('Refined Palm Oil (25L Jerrycan)', 'WHS-OIL25', Decimal('580.00'), 'Commercial kitchen palm oil drum.'),
        ('Carton Packaging Tape (36 Rolls)', 'WHS-TPE36', Decimal('240.00'), 'Heavy-duty carton sealing tape.'),
        ('Pallet Shrink Wrap Roll', 'WHS-WRP01', Decimal('195.00'), 'Stretch film for warehouse pallets.'),
    ),
    'healthcare_wellness': (
        ('Comprehensive Wellness Screening', 'HLT-WELL01', Decimal('650.00'), 'Annual preventive wellness consultation.'),
        ('Maternal Care Package', 'HLT-MAT01', Decimal('1400.00'), 'Scheduled antenatal follow-up package.'),
        ('Physiotherapy Session', 'HLT-PHY01', Decimal('320.00'), '60-minute outpatient rehabilitation session.'),
        ('Dental Checkup & Scaling', 'HLT-DEN01', Decimal('450.00'), 'Routine oral checkup and cleaning.'),
    ),
    'financial_services': (
        ('SME Advisory Retainer', 'FIN-ADV01', Decimal('4500.00'), 'Quarterly financial advisory retainer.'),
        ('Corporate Risk Audit', 'FIN-RSK01', Decimal('3200.00'), 'Commercial risk & compliance review.'),
        ('Payroll Structuring Setup', 'FIN-PAY01', Decimal('1900.00'), 'Monthly payroll & statutory setup.'),
        ('Treasury Cashflow Plan', 'FIN-TRS01', Decimal('2600.00'), 'Working capital forecasting package.'),
    ),
}

_DEFAULT_PRODUCTS = (
    ('Standard Service Package', 'SRV-STD01', Decimal('2200.00'), 'Core commercial delivery package.'),
    ('Implementation & Onboarding', 'SRV-IMP01', Decimal('3500.00'), 'Setup, training, and kickoff milestone.'),
    ('Priority Support Retainer', 'SRV-SUP01', Decimal('1400.00'), 'Monthly SLA support coverage.'),
    ('On-Site Field Assessment', 'SRV-FLD01', Decimal('950.00'), 'Scheduled Accra/Kumasi site visit.'),
)


def _create_line_item_snapshot(
    *,
    workspace,
    owner,
    product: Product | None,
    fallback_desc: str,
    qty: Decimal,
    unit_price: Decimal,
    position: int,
    deal=None,
    invoice=None,
    contract=None,
    warehouse: Warehouse | None = None,
    visibility: str = 'workspace',
) -> LineItem:
    line_total = (qty * unit_price).quantize(Decimal('0.01'))
    return LineItem.objects.create(
        workspace=workspace,
        owner=owner,
        created_by=owner,
        visibility=visibility,
        deal=deal,
        invoice=invoice,
        contract=contract,
        product=product,
        product_name=product.name if product is not None else fallback_desc,
        product_sku=product.sku if product is not None else '',
        warehouse=warehouse,
        warehouse_name=warehouse.name if warehouse is not None else '',
        description=product.description[:255] if (product is not None and product.description) else fallback_desc,
        quantity=qty,
        unit_price=unit_price,
        line_total=line_total,
        position=position,
    )


_WAREHOUSE_SPECS = (
    ('Accra Central', 'WH-ACC', 'Accra Industrial Area', True),
    ('Tema Port Depot', 'WH-TEM', 'Tema Community 1', False),
    ('Kumasi Hub', 'WH-KUM', 'Adum, Kumasi', False),
)

_STOCK_MATRIX_SPECS = (
    # (accra_qty, accra_reorder, tema_qty, tema_reorder, kumasi_qty, kumasi_reorder)
    (Decimal('28.00'), Decimal('8.00'), Decimal('42.00'), Decimal('10.00'), Decimal('15.00'), Decimal('5.00')),
    (Decimal('14.00'), Decimal('15.00'), Decimal('35.00'), Decimal('10.00'), Decimal('9.00'), Decimal('8.00')),
    (Decimal('22.00'), Decimal('6.00'), Decimal('18.00'), Decimal('6.00'), Decimal('4.00'), Decimal('6.00')),
    (Decimal('40.00'), Decimal('12.00'), Decimal('25.00'), Decimal('10.00'), Decimal('16.00'), Decimal('8.00')),
)


def seed_commercial_demo_data(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently populate Sprint 3 Products, Warehouses, Stock, Deal line items, Invoices, Payments, and Transfers."""
    ws = ctx.workspace
    owner = ctx.owner
    enabled = ctx.enabled_tables
    today = timezone.localdate()
    now = timezone.now()

    created_products = 0
    created_warehouses = 0
    created_stock_rows = 0
    created_transfers = 0
    created_invoices = 0
    created_payments = 0
    created_contracts = 0
    created_subscriptions = 0
    created_policies = 0
    created_line_items = 0

    products: list[Product] = []
    if 'product' in enabled:
        existing_products = list(Product.objects.filter(workspace=ws).order_by('id'))
        if existing_products:
            products = existing_products
        else:
            specs = _PACK_PRODUCTS.get(ctx.business_type.key, _DEFAULT_PRODUCTS)
            for name, sku, price, desc in specs:
                prod = Product.objects.create(
                    workspace=ws,
                    owner=owner,
                    created_by=owner,
                    name=name,
                    sku=sku,
                    unit_price=price,
                    description=desc,
                    is_active=True,
                )
                products.append(prod)
                created_products += 1

    warehouses: list[Warehouse] = []
    if 'inventory' in enabled:
        existing_whs = list(Warehouse.objects.filter(workspace=ws).order_by('-is_default', 'id'))
        if existing_whs:
            warehouses = existing_whs
        else:
            for wh_name, wh_code, wh_loc, is_def in _WAREHOUSE_SPECS:
                wh = Warehouse.objects.create(
                    workspace=ws,
                    name=wh_name,
                    code=wh_code,
                    location=wh_loc,
                    is_default=is_def,
                    is_active=True,
                    created_by=owner,
                )
                warehouses.append(wh)
                created_warehouses += 1

        if warehouses and products:
            for p_idx, prod in enumerate(products):
                row_spec = _STOCK_MATRIX_SPECS[p_idx % len(_STOCK_MATRIX_SPECS)]
                for w_idx, wh in enumerate(warehouses[:3]):
                    qty_val = row_spec[w_idx * 2]
                    reorder_val = row_spec[(w_idx * 2) + 1]
                    _, stk_created = InventoryStock.objects.get_or_create(
                        workspace=ws,
                        warehouse=wh,
                        product=prod,
                        defaults={
                            'quantity_on_hand': qty_val,
                            'reorder_level': reorder_val,
                        },
                    )
                    if stk_created:
                        created_stock_rows += 1

    accounts = ctx.accounts
    contacts = ctx.contacts

    def _acct(idx: int):
        return accounts[idx % len(accounts)] if accounts else None

    def _cont(idx: int):
        acc = _acct(idx)
        if acc is not None:
            for c in contacts:
                if c.account_id == acc.id:
                    return c
        return contacts[idx % len(contacts)] if contacts else None

    use_lines = 'line_item' in enabled

    if 'invoice' in enabled and not Invoice.objects.filter(workspace=ws).exists():
        ensure_workspace_invoice_statuses(ws, require_enabled=False)

        draft_status = resolve_status_for_category(ws, InvoiceStatus.CATEGORY_DRAFT)
        issued_status = resolve_status_for_category(ws, InvoiceStatus.CATEGORY_ISSUED)
        partial_status = resolve_status_for_category(ws, InvoiceStatus.CATEGORY_PARTIALLY_PAID)
        paid_status = resolve_status_for_category(ws, InvoiceStatus.CATEGORY_PAID)

        # Attach sample line items to first visible Deal when both deal and line_item are active
        if (
            'deal' in enabled
            and 'line_item' in enabled
            and products
            and ctx.deals
            and not LineItem.objects.filter(workspace=ws, deal__isnull=False).exists()
        ):
            target_deal = next(
                (d for d in ctx.deals if d.stage not in ('Won', 'Lost')),
                ctx.deals[0],
            )
            li1 = _create_line_item_snapshot(
                workspace=ws,
                owner=owner,
                product=products[0],
                fallback_desc=products[0].name,
                qty=Decimal('2.00'),
                unit_price=products[0].unit_price,
                position=1,
                deal=target_deal,
                visibility=target_deal.visibility,
            )
            li2 = _create_line_item_snapshot(
                workspace=ws,
                owner=owner,
                product=products[1],
                fallback_desc=products[1].name,
                qty=Decimal('3.00'),
                unit_price=products[1].unit_price,
                position=2,
                deal=target_deal,
                visibility=target_deal.visibility,
            )
            created_line_items += 2
            target_deal.amount = (li1.line_total + li2.line_total).quantize(Decimal('0.01'))
            target_deal.save(update_fields=['amount', 'updated_at'])

        year = today.year
        invoice_specs = [
            {
                'number': f'INV-{year}-0001',
                'status': draft_status,
                'issue_delta': -1,
                'due_delta': 13,
                'issued': False,
                'acc_idx': 0,
                'deal': ctx.deals[0] if ctx.deals else None,
                'lines': [
                    (0, Decimal('1.00'), 'Commercial order line 1'),
                    (1, Decimal('2.00'), 'Commercial order line 2'),
                ],
                'payment_ratio': Decimal('0.00'),
                'method': '',
                'ref': '',
            },
            {
                'number': f'INV-{year}-0002',
                'status': issued_status,
                'issue_delta': -5,
                'due_delta': 9,
                'issued': True,
                'acc_idx': 1,
                'deal': None,
                'lines': [
                    (2 % max(1, len(products)), Decimal('1.00'), 'Equipment & setup'),
                    (3 % max(1, len(products)), Decimal('2.00'), 'Additional units'),
                ],
                'payment_ratio': Decimal('0.00'),
                'method': '',
                'ref': '',
            },
            {
                'number': f'INV-{year}-0003',
                'status': partial_status,
                'issue_delta': -18,
                'due_delta': -4,
                'issued': True,
                'acc_idx': 2,
                'deal': None,
                'lines': [
                    (0, Decimal('2.00'), 'Primary supply delivery'),
                    (3 % max(1, len(products)), Decimal('1.00'), 'Accessories bundle'),
                ],
                'payment_ratio': Decimal('0.50'),
                'method': 'MTN Mobile Money',
                'ref': 'MOMO-GH-84210',
            },
            {
                'number': f'INV-{year}-0004',
                'status': paid_status,
                'issue_delta': -25,
                'due_delta': -11,
                'issued': True,
                'acc_idx': 0,
                'deal': ctx.deals[-1] if ctx.deals else None,
                'lines': [
                    (1 % max(1, len(products)), Decimal('2.00'), 'Completed engagement'),
                ],
                'payment_ratio': Decimal('1.00'),
                'method': 'Bank Transfer',
                'ref': 'ECO-GH-99104',
            },
        ]

        for spec_idx, spec in enumerate(invoice_specs):
            status_obj = spec['status']
            if status_obj is None:
                continue
            acc = _acct(spec['acc_idx'])
            con = _cont(spec['acc_idx'])
            issue_d = today + timedelta(days=spec['issue_delta'])
            due_d = today + timedelta(days=spec['due_delta'])
            line_wh = (
                warehouses[1 if spec_idx == 2 and len(warehouses) > 1 else 0]
                if warehouses
                else None
            )

            inv = Invoice.objects.create(
                workspace=ws,
                owner=owner,
                created_by=owner,
                visibility='workspace',
                invoice_number=spec['number'],
                account=acc,
                contact=con,
                source_deal=spec['deal'],
                issue_date=issue_d,
                due_date=due_d,
                invoice_status=status_obj,
                status=status_obj.name,
                subtotal=Decimal('0.00'),
                total_amount=Decimal('0.00'),
                amount_paid=Decimal('0.00'),
                notes=f'Seeded {status_obj.name.lower()} commercial invoice for QA review.',
                stock_deducted=bool(spec['issued'] and line_wh is not None and use_lines),
                issued_at=now + timedelta(days=spec['issue_delta']) if spec['issued'] else None,
            )
            created_invoices += 1

            total = Decimal('0.00')
            if use_lines:
                for pos, (prod_idx, qty, fallback_desc) in enumerate(spec['lines'], start=1):
                    prod = products[prod_idx] if products else None
                    unit_price = prod.unit_price if prod is not None else Decimal('1500.00')
                    li = _create_line_item_snapshot(
                        workspace=ws,
                        owner=owner,
                        product=prod,
                        fallback_desc=fallback_desc,
                        qty=qty,
                        unit_price=unit_price,
                        position=pos,
                        invoice=inv,
                        warehouse=line_wh if prod is not None else None,
                    )
                    total += li.line_total
                    created_line_items += 1
            else:
                total = Decimal('2500.00')

            inv.subtotal = total.quantize(Decimal('0.01'))
            inv.total_amount = total.quantize(Decimal('0.01'))

            paid_amount = Decimal('0.00')
            if 'payment' in enabled and spec['payment_ratio'] > Decimal('0.00') and inv.total_amount > Decimal('0.00'):
                paid_amount = (inv.total_amount * spec['payment_ratio']).quantize(Decimal('0.01'))
                Payment.objects.create(
                    workspace=ws,
                    owner=owner,
                    created_by=owner,
                    visibility='workspace',
                    invoice=inv,
                    amount=paid_amount,
                    payment_date=today + timedelta(days=max(spec['issue_delta'] + 2, -10)),
                    method=spec['method'],
                    status=Payment.STATUS_RECORDED,
                    reference=spec['ref'],
                    notes='Seeded customer payment record.',
                )
                created_payments += 1

            inv.amount_paid = paid_amount
            inv.save(update_fields=['subtotal', 'total_amount', 'amount_paid', 'updated_at'])

            record_audit_event(
                workspace=ws,
                object_type='invoice',
                object_id=inv.id,
                record_label=inv.invoice_number,
                action=AuditLog.ACTION_CREATE,
                field_name='record',
                previous_value=None,
                new_value=inv.invoice_number,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=owner,
                record=inv,
                created_at=now + timedelta(days=spec['issue_delta']),
            )

    if (
        'contract' in enabled
        and accounts
        and contacts
        and not Contract.objects.filter(workspace=ws).exists()
    ):
        contract_specs = [
            {
                'title': 'Annual Bulk Distribution Supply Agreement',
                'acc_idx': 0,
                'status': Contract.STATUS_ACTIVE,
                'start_delta': -60,
                'end_delta': 305,
                'renewal_delta': 275,
                'value': Decimal('48000.00'),
                'deal': ctx.deals[0] if ctx.deals else None,
                'lines': [(0, Decimal('20.00'), 'Quarterly bulk allocation'), (1, Decimal('10.00'), 'Secondary depot lot')],
            },
            {
                'title': 'Tema Regional Depot Retainer',
                'acc_idx': 1,
                'status': Contract.STATUS_ACTIVE,
                'start_delta': -300,
                'end_delta': 30,
                'renewal_delta': 14,
                'value': Decimal('24500.00'),
                'deal': None,
                'lines': [(2 % max(1, len(products)), Decimal('15.00'), 'Packaging supply schedule')],
            },
            {
                'title': 'Q1 Commercial Framework Draft',
                'acc_idx': 2,
                'status': Contract.STATUS_DRAFT,
                'start_delta': 5,
                'end_delta': 370,
                'renewal_delta': 340,
                'value': Decimal('18500.00'),
                'deal': None,
                'lines': [(0, Decimal('10.00'), 'Draft line allocation')],
            },
            {
                'title': 'Prior Year Seasonal Supply Contract',
                'acc_idx': 0,
                'status': Contract.STATUS_EXPIRED,
                'start_delta': -400,
                'end_delta': -35,
                'renewal_delta': -65,
                'value': Decimal('15000.00'),
                'deal': None,
                'lines': [],
            },
        ]
        for spec in contract_specs:
            acc = _acct(spec['acc_idx'])
            con = _cont(spec['acc_idx'])
            if acc is None or con is None:
                continue
            ctr = Contract.objects.create(
                workspace=ws,
                owner=owner,
                created_by=owner,
                visibility='workspace',
                title=spec['title'],
                account=acc,
                contact=con,
                source_deal=spec['deal'],
                status=spec['status'],
                start_date=today + timedelta(days=spec['start_delta']),
                end_date=today + timedelta(days=spec['end_delta']),
                renewal_date=today + timedelta(days=spec['renewal_delta']),
                value=spec['value'],
                notes=f'Seeded {spec["status"].lower()} commercial contract.',
            )
            created_contracts += 1
            if use_lines and spec['lines'] and (products or 'product' not in enabled):
                for pos, (prod_idx, qty, fallback_desc) in enumerate(spec['lines'], start=1):
                    prod = products[prod_idx] if products else None
                    unit_price = prod.unit_price if prod is not None else Decimal('1200.00')
                    _create_line_item_snapshot(
                        workspace=ws,
                        owner=owner,
                        product=prod,
                        fallback_desc=fallback_desc,
                        qty=qty,
                        unit_price=unit_price,
                        position=pos,
                        contract=ctr,
                    )
                    created_line_items += 1
            record_audit_event(
                workspace=ws,
                object_type='contract',
                object_id=ctr.id,
                record_label=ctr.title,
                action=AuditLog.ACTION_CREATE,
                field_name='record',
                previous_value=None,
                new_value=ctr.title,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=owner,
                record=ctr,
                created_at=now + timedelta(days=max(spec['start_delta'], -30)),
            )

    if (
        'inventory' in enabled
        and len(warehouses) >= 2
        and len(products) >= 2
        and not StockTransfer.objects.filter(workspace=ws).exists()
    ):
        create_stock_transfer(
            ws,
            owner,
            {
                'product_id': products[0].id,
                'from_warehouse_id': warehouses[1].id,
                'to_warehouse_id': warehouses[0].id,
                'quantity': '5.00',
                'notes': 'Port clearance restock to Accra Central.',
            },
        )
        create_stock_transfer(
            ws,
            owner,
            {
                'product_id': products[1].id,
                'from_warehouse_id': warehouses[1].id,
                'to_warehouse_id': warehouses[min(2, len(warehouses) - 1)].id,
                'quantity': '4.00',
                'notes': 'Regional Kumasi replenishment.',
            },
        )
        created_transfers += 2

    if (
        'customer_subscription' in enabled
        and accounts
        and products
        and not CustomerSubscription.objects.filter(workspace=ws).exists()
    ):
        default_wh = warehouses[0] if warehouses else None
        sub_specs = [
            ('week', Decimal('1.00'), CustomerSubscription.STATUS_ACTIVE, 3, 'Weekly care & supply schedule.'),
            ('month', Decimal('2.00'), CustomerSubscription.STATUS_ACTIVE, 7, 'Monthly recurring wellness plan.'),
            ('year', Decimal('1.00'), CustomerSubscription.STATUS_PAUSED, 45, 'Annual preventive screening plan.'),
        ]
        for idx, (interval, qty, status_val, next_delta, note_text) in enumerate(sub_specs):
            acc = _acct(idx)
            prod = products[idx % len(products)]
            if acc is None:
                continue
            amount = (prod.unit_price * qty).quantize(Decimal('0.01'))
            sub = CustomerSubscription.objects.create(
                workspace=ws,
                owner=owner,
                created_by=owner,
                visibility='workspace',
                account=acc,
                account_name=acc.name,
                product=prod,
                product_name=prod.name,
                product_sku=prod.sku,
                warehouse=default_wh,
                warehouse_name=default_wh.name if default_wh else '',
                quantity=qty,
                amount=amount,
                interval=interval,
                status=status_val,
                start_date=today - timedelta(days=14),
                next_billing_date=today + timedelta(days=next_delta),
                notes=note_text,
            )
            created_subscriptions += 1
            record_audit_event(
                workspace=ws,
                object_type='customer_subscription',
                object_id=sub.id,
                record_label=f'SUB-{sub.id}',
                action=AuditLog.ACTION_CREATE,
                field_name='record',
                previous_value=None,
                new_value=f'SUB-{sub.id} {acc.name} / {prod.name}',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=owner,
                record=sub,
                created_at=now - timedelta(days=7),
            )

    if (
        'policy' in enabled
        and (accounts or contacts)
        and not Policy.objects.filter(workspace=ws).exists()
    ):
        policy_specs = [
            {
                'policy_number': f'GH-POL-{today.year}-001',
                'title': 'Corporate Advisory & Risk Protection',
                'carrier': 'Enterprise Life Assurance Ghana',
                'billing_frequency': 'Annual',
                'coverage_amount': Decimal('250000.00'),
                'effective_delta': -185,
                'prod_idx': 0,
                'fallback_name': 'SME Advisory Retainer',
                'fallback_sku': 'FIN-ADV01',
                'acc_idx': 0,
                'con_idx': 0,
                'premium': Decimal('4500.00'),
                'status': Policy.STATUS_ACTIVE,
                'renewal_delta': 180,
                'beneficiary_summary': 'Primary corporate trust & key executive beneficiaries on file.',
                'claims_notes': 'Zero claims filed in current policy year; annual review scheduled.',
                'notes': 'Annual commercial policy with active renewal schedule.',
            },
            {
                'policy_number': f'GH-POL-{today.year}-002',
                'title': 'Commercial Liability & Credit Shield',
                'carrier': 'SIC Insurance Company Ltd',
                'billing_frequency': 'Quarterly',
                'coverage_amount': Decimal('180000.00'),
                'effective_delta': -344,
                'prod_idx': 1,
                'fallback_name': 'Corporate Risk Audit',
                'fallback_sku': 'FIN-RSK01',
                'acc_idx': 1,
                'con_idx': 1,
                'premium': Decimal('3200.00'),
                'status': Policy.STATUS_PENDING_RENEWAL,
                'renewal_delta': 21,
                'beneficiary_summary': 'Kumasi Cooperative Credit Union board-designated reserve.',
                'claims_notes': 'Renewal endorsement review in progress with underwriting.',
                'notes': 'Upcoming policy renewal review with client.',
            },
            {
                'policy_number': f'GH-POL-{today.year}-003',
                'title': 'Executive Income & Key-Person Plan',
                'carrier': 'StarLife Assurance Ghana',
                'billing_frequency': 'Annual',
                'coverage_amount': Decimal('120000.00'),
                'effective_delta': -35,
                'prod_idx': 2,
                'fallback_name': 'Payroll Structuring Setup',
                'fallback_sku': 'FIN-PAY01',
                'acc_idx': None,
                'con_idx': 2,
                'premium': Decimal('1900.00'),
                'status': Policy.STATUS_DRAFT,
                'renewal_delta': 330,
                'beneficiary_summary': 'Named individual beneficiary on signed proposal form.',
                'claims_notes': 'Awaiting final policy schedule sign-off.',
                'notes': 'Draft individual policy awaiting activation.',
            },
        ]
        for spec in policy_specs:
            acc = _acct(spec['acc_idx']) if spec['acc_idx'] is not None else None
            con = _cont(spec['con_idx']) if spec['con_idx'] is not None else None
            if acc is None and con is None:
                continue
            prod = products[spec['prod_idx'] % len(products)] if products else None
            eff_date = today + timedelta(days=spec['effective_delta'])
            ren_date = today + timedelta(days=spec['renewal_delta'])
            pol = Policy.objects.create(
                workspace=ws,
                owner=owner,
                created_by=owner,
                visibility='workspace',
                policy_number=spec['policy_number'],
                title=spec['title'],
                product=prod,
                product_name=prod.name if prod is not None else spec['fallback_name'],
                product_sku=prod.sku if prod is not None else spec['fallback_sku'],
                carrier=spec['carrier'],
                account=acc,
                contact=con,
                premium=spec['premium'],
                billing_frequency=spec['billing_frequency'],
                coverage_amount=spec['coverage_amount'],
                effective_date=eff_date,
                expiry_date=ren_date,
                status=spec['status'],
                renewal_date=ren_date,
                beneficiary_summary=spec['beneficiary_summary'],
                claims_notes=spec['claims_notes'],
                notes=spec['notes'],
            )
            created_policies += 1
            record_audit_event(
                workspace=ws,
                object_type='policy',
                object_id=pol.id,
                record_label=pol.product_name,
                action=AuditLog.ACTION_CREATE,
                field_name='record',
                previous_value=None,
                new_value=f'POL-{pol.id} {pol.product_name}',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=owner,
                record=pol,
                created_at=now - timedelta(days=5),
            )

    return {
        'products': created_products,
        'warehouses': created_warehouses,
        'stock_rows': created_stock_rows,
        'transfers': created_transfers,
        'invoices': created_invoices,
        'payments': created_payments,
        'contracts': created_contracts,
        'customer_subscriptions': created_subscriptions,
        'policies': created_policies,
        'line_items': created_line_items,
    }


def register_commercial_seed_extension() -> None:
    """Register the Sprint 3 commercial demo seed extension idempotently."""
    register_demo_seed_extension(EXTENSION_NAME, seed_commercial_demo_data)
