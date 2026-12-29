"""Idempotent demo QA seed extension for S7.7 catalog pack objects (Batch 1: supplier, purchase, shipment)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from ..models import (
    Account,
    Asset,
    Booking,
    Contact,
    Enrollment,
    Invoice,
    LineItem,
    Membership,
    Product,
    Program,
    Property,
    Purchase,
    Shipment,
    Supplier,
    Vehicle,
    Warehouse,
    WorkspaceRecordBase,
    WorkspaceTable,
)
from .demo_seed_service import DemoSeedContext, register_demo_seed_extension

EXTENSION_NAME = 's7_7_pack_objects_batch1'


def _enabled_tables(workspace) -> set[str]:
    return set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True).values_list(
            'object_key', flat=True
        )
    )


def seed_pack_objects_batch1(ctx: DemoSeedContext) -> dict:
    """Idempotently seed realistic Ghanaian Supplier, Purchase, and Shipment records."""
    workspace = ctx.workspace
    enabled = _enabled_tables(workspace)
    today = timezone.localdate()
    city = ctx.profile.city if getattr(ctx, 'profile', None) else 'Accra'
    counts = {
        'suppliers': 0,
        'purchases': 0,
        'shipments': 0,
        'programs': 0,
        'enrollments': 0,
        'memberships': 0,
        'bookings': 0,
        'vehicles': 0,
        'properties': 0,
        'assets': 0,
    }

    suppliers: list[Supplier] = []
    if 'supplier' in enabled:
        sup_specs = [
            (
                'Tema Port Imports Ltd',
                'Kwame Mensah',
                'Bulk stock & imported goods',
                'orders@temaportimports.gh',
                '+233 24 410 2201',
                'Tema',
                Supplier.STATUS_ACTIVE,
                'Primary regional supplier with net-30 settlement terms.',
            ),
            (
                'Ashanti Agro & Packaging',
                'Abena Osei',
                'Packaging, crates & raw supplies',
                'sales@ashantipackaging.gh',
                '+233 20 812 3304',
                'Kumasi',
                Supplier.STATUS_ACTIVE,
                'Delivers twice weekly along the Accra-Kumasi corridor.',
            ),
            (
                'Spintex Industrial Hardware',
                'Yaw Boateng',
                'Equipment spares & consumables',
                'supply@spintexhardware.gh',
                '+233 54 900 4412',
                city,
                Supplier.STATUS_INACTIVE,
                'Backup vendor used during peak seasonal restocks.',
            ),
        ]
        for name, contact_name, supplies, email, phone, s_city, status, notes in sup_specs:
            sup, created = Supplier.objects.get_or_create(
                workspace=workspace,
                name=name,
                defaults={
                    'owner': ctx.owner,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'contact_name': contact_name,
                    'supplies': supplies,
                    'email': email,
                    'phone': phone,
                    'city': s_city,
                    'status': status,
                    'notes': notes,
                },
            )
            suppliers.append(sup)
            if created:
                counts['suppliers'] += 1

    purchases: list[Purchase] = []
    if 'purchase' in enabled and suppliers:
        can_lines = 'line_item' in enabled or ('product' in enabled and 'inventory' in enabled)
        first_product = Product.objects.filter(workspace=workspace, is_active=True).order_by('id').first() if 'product' in enabled else None
        default_wh = Warehouse.objects.filter(workspace=workspace, is_active=True).order_by('-is_default', 'id').first() if 'inventory' in enabled else None
        pur_specs = [
            (
                'Q4 Restock — Tema Harbor Batch',
                suppliers[0],
                Purchase.STATUS_ORDERED,
                today - timedelta(days=5),
                today + timedelta(days=4),
                Decimal('18500.00'),
                'Priority sea-freight restock order scheduled for warehouse intake.',
            ),
            (
                'Monthly Packaging & Crates Order',
                suppliers[1] if len(suppliers) > 1 else suppliers[0],
                Purchase.STATUS_DRAFT,
                today,
                today + timedelta(days=10),
                Decimal('4250.00'),
                'Draft replenishment order awaiting manager approval.',
            ),
        ]
        for title, supplier, status, order_date, expected_date, amount, notes in pur_specs:
            pur, created = Purchase.objects.get_or_create(
                workspace=workspace,
                title=title,
                defaults={
                    'owner': ctx.staff,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'supplier': supplier,
                    'status': status,
                    'order_date': order_date,
                    'expected_date': expected_date,
                    'total_amount': amount,
                    'notes': notes,
                },
            )
            purchases.append(pur)
            if created:
                counts['purchases'] += 1
                if can_lines and first_product is not None:
                    qty = Decimal('10.00')
                    unit_price = (first_product.unit_price or Decimal('150.00')).quantize(Decimal('0.01'))
                    line_total = (qty * unit_price).quantize(Decimal('0.01'))
                    LineItem.objects.create(
                        workspace=workspace,
                        owner=ctx.owner,
                        created_by=ctx.owner,
                        visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                        purchase=pur,
                        product=first_product,
                        product_name=first_product.name,
                        product_sku=first_product.sku or '',
                        warehouse=default_wh,
                        warehouse_name=default_wh.name if default_wh else '',
                        quantity=qty,
                        unit_price=unit_price,
                        line_total=line_total,
                        position=1,
                    )
                    pur.total_amount = line_total
                    pur.save(update_fields=['total_amount', 'updated_at'])

    if 'shipment' in enabled:
        first_acc = Account.objects.filter(workspace=workspace).order_by('id').first()
        first_inv = Invoice.objects.filter(workspace=workspace).order_by('-id').first() if 'invoice' in enabled else None
        first_pur = purchases[0] if purchases else None
        shp_specs = [
            (
                'SHP-GH-1001',
                Shipment.STATUS_IN_TRANSIT,
                'Tema Port Terminal 3',
                f'{city} Central Depot',
                'Ghana Corridor Logistics',
                today - timedelta(days=2),
                today + timedelta(days=1),
                None,
                first_pur,
                None,
                first_acc,
                'Container cleared customs; driver checking in at Motorway toll.',
            ),
            (
                'SHP-GH-1002',
                Shipment.STATUS_DELIVERED,
                f'{city} Main Warehouse',
                'Kumasi Regional Hub',
                'Swift Freight GH',
                today - timedelta(days=7),
                today - timedelta(days=5),
                today - timedelta(days=5),
                None,
                first_inv,
                first_inv.account if first_inv and first_inv.account_id else first_acc,
                'Signed proof of delivery collected at receiving bay.',
            ),
        ]
        for ref, status, origin, dest, carrier, shipped_at, expected_date, delivered_at, pur, inv, acc, notes in shp_specs:
            _, created = Shipment.objects.get_or_create(
                workspace=workspace,
                reference=ref,
                defaults={
                    'owner': ctx.staff,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'status': status,
                    'origin': origin,
                    'destination': dest,
                    'carrier': carrier,
                    'shipped_at': shipped_at,
                    'expected_date': expected_date,
                    'delivered_at': delivered_at,
                    'purchase': pur,
                    'invoice': inv,
                    'account': acc,
                    'notes': notes,
                },
            )
            if created:
                counts['shipments'] += 1

    first_contact = Contact.objects.select_related('account').filter(workspace=workspace).order_by('id').first()
    second_contact = Contact.objects.select_related('account').filter(workspace=workspace).order_by('id')[1:2].first()

    programs: list[Program] = []
    if 'program' in enabled:
        prg_specs = [
            (
                'Foundations of Data Analytics',
                'DA-101',
                Program.STATUS_ACTIVE,
                today - timedelta(days=14),
                today + timedelta(days=76),
                20,
                Decimal('2400.00'),
                'Hands-on spreadsheet, SQL, and dashboard cohort.',
            ),
            (
                'Executive Leadership Workshop',
                'EL-202',
                Program.STATUS_ACTIVE,
                today + timedelta(days=10),
                today + timedelta(days=40),
                12,
                Decimal('3800.00'),
                'Four-week intensive for managers and team leads.',
            ),
        ]
        for name, code, status, start_date, end_date, capacity, fee, description in prg_specs:
            prg, created = Program.objects.get_or_create(
                workspace=workspace,
                name=name,
                defaults={
                    'owner': ctx.owner,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'code': code,
                    'status': status,
                    'start_date': start_date,
                    'end_date': end_date,
                    'capacity': capacity,
                    'fee': fee,
                    'description': description,
                },
            )
            programs.append(prg)
            if created:
                counts['programs'] += 1

    if 'enrollment' in enabled and programs and first_contact is not None:
        enr_specs = [
            (first_contact, programs[0], Enrollment.STATUS_ACTIVE, today - timedelta(days=10), programs[0].end_date),
        ]
        if second_contact is not None:
            enr_specs.append(
                (second_contact, programs[0], Enrollment.STATUS_PENDING, today, programs[0].end_date)
            )
        for contact, program, status, start_date, end_date in enr_specs:
            _, created = Enrollment.objects.get_or_create(
                workspace=workspace,
                contact=contact,
                program=program,
                start_date=start_date,
                defaults={
                    'owner': ctx.staff,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'status': status,
                    'end_date': end_date,
                },
            )
            if created:
                counts['enrollments'] += 1

    if 'membership' in enabled and first_contact is not None:
        mem_specs = [
            (first_contact, 'Annual Gold Member', Membership.STATUS_ACTIVE, today - timedelta(days=30), today + timedelta(days=335), Decimal('1200.00')),
        ]
        if second_contact is not None:
            mem_specs.append(
                (second_contact, 'Quarterly Standard Plan', Membership.STATUS_EXPIRED, today - timedelta(days=120), today - timedelta(days=30), Decimal('350.00'))
            )
        for contact, plan_name, status, start_date, end_date, fee in mem_specs:
            _, created = Membership.objects.get_or_create(
                workspace=workspace,
                contact=contact,
                plan_name=plan_name,
                defaults={
                    'owner': ctx.staff,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'account': contact.account,
                    'status': status,
                    'start_date': start_date,
                    'end_date': end_date,
                    'fee': fee,
                },
            )
            if created:
                counts['memberships'] += 1

    if 'booking' in enabled and first_contact is not None:
        bkg_specs = [
            (
                'Executive Suite Reservation',
                first_contact,
                'Labadi Suite 4',
                today,
                today + timedelta(days=2),
                Booking.STATUS_CONFIRMED,
                Decimal('3200.00'),
                'Airport pickup requested on arrival.',
            ),
            (
                'Boardroom Full-Day Booking',
                second_contact or first_contact,
                'Conference Hall B',
                today + timedelta(days=1),
                today + timedelta(days=1),
                Booking.STATUS_PENDING,
                Decimal('950.00'),
                'Includes projector and refreshments.',
            ),
        ]
        for title, contact, resource_name, start_date, end_date, status, amount, notes in bkg_specs:
            _, created = Booking.objects.get_or_create(
                workspace=workspace,
                title=title,
                defaults={
                    'owner': ctx.staff,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'contact': contact,
                    'account': contact.account,
                    'resource_name': resource_name,
                    'start_date': start_date,
                    'end_date': end_date,
                    'status': status,
                    'amount': amount,
                    'notes': notes,
                },
            )
            if created:
                counts['bookings'] += 1

    first_acc = Account.objects.filter(workspace=workspace).order_by('id').first()

    if 'vehicle' in enabled:
        veh_specs = [
            ('Isuzu NPR Delivery Truck', 'GT-4821-24', 'Truck', Vehicle.STATUS_ACTIVE, 'Assigned to Tema-Accra corridor deliveries.'),
            ('Toyota Hiace Service Van', 'GR-7310-23', 'Van', Vehicle.STATUS_IN_SERVICE, 'Regular technician dispatch van.'),
        ]
        for name, reg, v_type, status, notes in veh_specs:
            _, created = Vehicle.objects.get_or_create(
                workspace=workspace,
                name=name,
                defaults={
                    'owner': ctx.owner,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'registration_number': reg,
                    'vehicle_type': v_type,
                    'status': status,
                    'assignee': ctx.staff,
                    'account': first_acc,
                    'notes': notes,
                },
            )
            if created:
                counts['vehicles'] += 1

    if 'property' in enabled:
        prp_specs = [
            ('Airport City Block B — Unit 4', '12 Patrice Lumumba Rd', 'Accra', 'Commercial', Property.STATUS_OCCUPIED, 'Leased commercial suite.'),
            ('East Legon Phase 2 Plot', 'Plot 19, Boundary Rd', 'Accra', 'Residential', Property.STATUS_AVAILABLE, 'Ready for site viewings.'),
        ]
        for name, address, p_city, p_type, status, notes in prp_specs:
            _, created = Property.objects.get_or_create(
                workspace=workspace,
                name=name,
                defaults={
                    'owner': ctx.owner,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'address': address,
                    'city': p_city,
                    'property_type': p_type,
                    'status': status,
                    'assignee': ctx.staff,
                    'account': first_acc,
                    'notes': notes,
                },
            )
            if created:
                counts['properties'] += 1

    if 'asset' in enabled:
        ast_specs = [
            ('Perkins 60kVA Generator', 'PRK-2024-881', 'Power Equipment', Asset.STATUS_IN_USE, f'{city} Main Office', today - timedelta(days=240), Decimal('48000.00'), 'Scheduled for oil service next month.'),
            ('MacBook Pro 16" (Operations)', 'APPL-GH-402', 'IT Hardware', Asset.STATUS_ACTIVE, f'{city} HQ', today - timedelta(days=90), Decimal('28500.00'), 'Issued to operations lead.'),
        ]
        for name, serial, category, status, location, purchase_date, value, notes in ast_specs:
            _, created = Asset.objects.get_or_create(
                workspace=workspace,
                name=name,
                defaults={
                    'owner': ctx.owner,
                    'created_by': ctx.owner,
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'serial_number': serial,
                    'category': category,
                    'status': status,
                    'location': location,
                    'purchase_date': purchase_date,
                    'value': value,
                    'assignee': ctx.staff,
                    'account': first_acc,
                    'notes': notes,
                },
            )
            if created:
                counts['assets'] += 1

    return counts


def register_pack_objects_batch1_seed_extension() -> None:
    """Register the S7.7 Batch 1 demo seed extension."""
    register_demo_seed_extension(EXTENSION_NAME, seed_pack_objects_batch1)
