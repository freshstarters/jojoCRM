from decimal import Decimal
import json

from django.test import TestCase
from django.urls import reverse

from ..models import (
    Account,
    InventoryStock,
    Invoice,
    LineItem,
    Product,
    Purchase,
    Role,
    Shipment,
    Supplier,
    User,
    Warehouse,
    Workspace,
    WorkspaceTable,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.demo_seed_service import DemoSeedContext
from ..service.duplicate_service import merge_crm_records
from ..service.pack_objects_seed_service import seed_pack_objects_batch1
from ..service.role_service import ensure_workspace_default_roles


def _create_workspace_and_owner(business_type='retail_trading', slug='retail-s77'):
    ws = Workspace.objects.create(
        name=f'Test {slug}',
        slug=slug,
        business_type=business_type,
        contact_label='Contact',
    )
    owner_role, staff_role = ensure_workspace_default_roles(ws)
    initialize_workspace_catalog(ws, business_type)
    owner = User.objects.create_user(
        email=f'owner@{slug}.gh',
        password='Password123!',
        workspace=ws,
        role=owner_role,
        email_verified=True,
    )
    staff = User.objects.create_user(
        email=f'staff@{slug}.gh',
        password='Password123!',
        workspace=ws,
        role=staff_role,
        email_verified=True,
    )
    return ws, owner, staff, owner_role, staff_role


class S77Batch1SupplyTests(TestCase):
    def setUp(self):
        self.ws, self.owner, self.staff, self.owner_role, self.staff_role = _create_workspace_and_owner()
        self.client.force_login(self.owner)
        self.product = Product.objects.create(
            workspace=self.ws,
            owner=self.owner,
            created_by=self.owner,
            name='Portland Cement 50kg',
            sku='CEM-50',
            unit_price=Decimal('120.00'),
        )
        self.warehouse = Warehouse.objects.create(
            workspace=self.ws,
            name='Tema Main Depot',
            code='TEMA',
            is_default=True,
            is_active=True,
            created_by=self.owner,
        )

    def _post_json(self, path, data):
        return self.client.post(path, data=json.dumps(data), content_type='application/json')

    def _patch_json(self, path, data):
        return self.client.patch(path, data=json.dumps(data), content_type='application/json')

    def test_supplier_purchase_shipment_crud_and_guards(self):
        # Create Supplier
        res = self._post_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/supplier/',
            {
                'name': 'Tema Port Imports Ltd',
                'contact_name': 'Kwame Mensah',
                'supplies': 'Cement & steel',
                'email': 'orders@temaport.gh',
                'city': 'Tema',
            },
        )
        self.assertEqual(res.status_code, 201, res.content)
        sup = res.json()['record']
        self.assertEqual(sup['contact_name'], 'Kwame Mensah')
        sup_id = sup['id']

        # Create Purchase with line items (omitting warehouse to test default warehouse persistence at receipt)
        pur_res = self._post_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/',
            {
                'title': 'October Cement Restock',
                'supplier_id': sup_id,
                'status': 'Ordered',
                'line_items': [
                    {
                        'product_id': self.product.id,
                        'quantity': '10.00',
                        'unit_price': '100.00',
                    }
                ],
            },
        )
        self.assertEqual(pur_res.status_code, 201, pur_res.content)
        pur = pur_res.json()['record']
        pur_id = pur['id']
        self.assertEqual(pur['total_amount'], '1000.00')
        self.assertFalse(pur['inventory_received'])

        # Deleting Supplier referenced by Purchase -> 409
        del_sup = self.client.delete(f'/api/v1/workspaces/{self.ws.slug}/records/supplier/{sup_id}/')
        self.assertEqual(del_sup.status_code, 409)

        # Receive Purchase into Inventory via POST .../receive/
        recv_res = self._post_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/receive/',
            {},
        )
        self.assertEqual(recv_res.status_code, 200, recv_res.content)
        recv_body = recv_res.json()
        self.assertTrue(recv_body['inventory_updated'])
        self.assertTrue(recv_body['record']['inventory_received'])
        self.assertEqual(recv_body['record']['status'], 'Received')
        # Default warehouse persisted on LineItem
        li = LineItem.objects.get(purchase_id=pur_id)
        self.assertEqual(li.warehouse_id, self.warehouse.id)
        # Stock incremented to 10.00
        stock = InventoryStock.objects.get(workspace=self.ws, warehouse=self.warehouse, product=self.product)
        self.assertEqual(stock.quantity_on_hand, Decimal('10.00'))

        # Double-receive blocked -> 409
        recv_again = self._post_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/receive/',
            {},
        )
        self.assertEqual(recv_again.status_code, 409)

        # Line edit locked -> 409
        lock_edit = self._patch_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/',
            {'line_items': [{'product_id': self.product.id, 'quantity': '5', 'unit_price': '100'}]},
        )
        self.assertEqual(lock_edit.status_code, 409)

        # Revert Received -> Ordered blocked -> 409
        revert_res = self._patch_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/',
            {'status': 'Ordered'},
        )
        self.assertEqual(revert_res.status_code, 409)

        # Delete while inventory_received=True blocked -> 409
        del_pur = self.client.delete(f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/')
        self.assertEqual(del_pur.status_code, 409)

        # If stock is consumed below received qty, cancel reversal MUST block with 409
        stock.quantity_on_hand = Decimal('4.00')
        stock.save(update_fields=['quantity_on_hand'])
        cancel_blocked = self._patch_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/',
            {'status': 'Cancelled'},
        )
        self.assertEqual(cancel_blocked.status_code, 409)

        # Restore stock to 12.00 -> cancel reverses 10.00 leaving 2.00
        stock.quantity_on_hand = Decimal('12.00')
        stock.save(update_fields=['quantity_on_hand'])
        cancel_ok = self._patch_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/',
            {'status': 'Cancelled'},
        )
        self.assertEqual(cancel_ok.status_code, 200, cancel_ok.content)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity_on_hand, Decimal('2.00'))
        self.assertFalse(cancel_ok.json()['record']['inventory_received'])

        # Cancelled is terminal -> cannot reopen
        reopen = self._patch_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/purchase/{pur_id}/',
            {'status': 'Ordered'},
        )
        self.assertEqual(reopen.status_code, 409)

        # Shipment with optional links, duplicate refs allowed, invoice->account auto-fill, date auto-stamps
        acc = Account.objects.create(workspace=self.ws, owner=self.owner, created_by=self.owner, name='Accra Build Ltd')
        inv = Invoice.objects.create(
            workspace=self.ws,
            owner=self.owner,
            created_by=self.owner,
            invoice_number='INV-S77-001',
            account=acc,
            issue_date='2026-12-01',
            due_date='2026-12-31',
        )
        s1 = self._post_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/shipment/',
            {'reference': 'SHP-SPLIT-1', 'invoice_id': inv.id, 'status': 'In Transit'},
        )
        self.assertEqual(s1.status_code, 201, s1.content)
        s1_rec = s1.json()['record']
        self.assertEqual(s1_rec['account_id'], acc.id)
        self.assertIsNotNone(s1_rec['shipped_at'])

        # Duplicate reference allowed
        s2 = self._post_json(
            f'/api/v1/workspaces/{self.ws.slug}/records/shipment/',
            {'reference': 'SHP-SPLIT-1', 'status': 'Delivered'},
        )
        self.assertEqual(s2.status_code, 201, s2.content)
        self.assertIsNotNone(s2.json()['record']['delivered_at'])

        # Global Search includes supplier, purchase, shipment
        search_res = self.client.get(f'/api/v1/workspaces/{self.ws.slug}/search/?q=Tema')
        self.assertEqual(search_res.status_code, 200)
        types = {h['object_type'] for h in search_res.json().get('results', [])}
        self.assertIn('supplier', types)

        # Dashboard counts include supplier/purchase/shipment
        dash = self.client.get(f'/api/v1/workspaces/{self.ws.slug}/dashboard/')
        self.assertEqual(dash.status_code, 200)
        counts = dash.json()['counts_by_object']
        self.assertEqual(counts['supplier'], 1)
        self.assertEqual(counts['purchase'], 1)
        self.assertEqual(counts['shipment'], 2)

        # CSV export works
        csv_res = self.client.get(f'/api/v1/workspaces/{self.ws.slug}/records/supplier/export/')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('Tema Port Imports Ltd', csv_res.content.decode('utf-8'))

        # Account duplicate merge reparents Shipment.account
        acc2 = Account.objects.create(workspace=self.ws, owner=self.owner, created_by=self.owner, name='Accra Build Duplicate')
        merge_crm_records(
            self.ws,
            self.owner,
            'account',
            acc2,
            [acc],
            match_reasons=['exact_name'],
            mode='manual',
        )
        self.assertEqual(Shipment.objects.get(id=s1_rec['id']).account_id, acc2.id)

    def test_energy_and_fuel_allows_purchase_lines_without_line_item_table(self):
        ws, owner, _, _, _ = _create_workspace_and_owner(business_type='energy_fuel', slug='energy-s77')
        self.assertFalse(WorkspaceTable.objects.filter(workspace=ws, object_key='line_item', is_enabled=True).exists())
        self.client.force_login(owner)
        sup = Supplier.objects.create(workspace=ws, owner=owner, created_by=owner, name='Tema Refinery')
        prod = Product.objects.create(workspace=ws, owner=owner, created_by=owner, name='Diesel (Litres)', unit_price=Decimal('15.00'))
        res = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/purchase/',
            {
                'title': 'Bulk Diesel Order',
                'supplier_id': sup.id,
                'status': 'Received',
                'line_items': [{'product_id': prod.id, 'quantity': '20.00', 'unit_price': '14.00'}],
            },
        )
        self.assertEqual(res.status_code, 201, res.content)
        rec = res.json()['record']
        self.assertTrue(rec['inventory_received'])
        self.assertEqual(rec['total_amount'], '280.00')
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, product=prod).quantity_on_hand,
            Decimal('20.00'),
        )

    def test_pack_objects_seed_is_idempotent(self):
        ctx = DemoSeedContext(
            workspace=self.ws,
            business_type=None,
            owner=self.owner,
            staff=self.staff,
            coordinator=None,
            owner_role=self.owner_role,
            staff_role=self.staff_role,
            custom_role=None,
            enabled_tables={'supplier', 'purchase', 'shipment', 'product', 'inventory', 'line_item'},
            accounts=[],
            contacts=[],
            leads=[],
            deals=[],
            jobs=[],
            appointments=[],
            visits=[],
            tickets=[],
            reset=False,
        )
        first = seed_pack_objects_batch1(ctx)
        self.assertGreater(first['suppliers'], 0)
        self.assertGreater(first['purchases'], 0)
        self.assertGreater(first['shipments'], 0)
        second = seed_pack_objects_batch1(ctx)
        self.assertEqual(second['suppliers'], 0)
        self.assertEqual(second['purchases'], 0)
        self.assertEqual(second['shipments'], 0)

    def test_disabled_pack_returns_404(self):
        ws, owner, _, _, _ = _create_workspace_and_owner(business_type='education', slug='edu-s77')
        self.client.force_login(owner)
        res = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/supplier/')
        self.assertEqual(res.status_code, 404)
