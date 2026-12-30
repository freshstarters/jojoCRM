import io
import json
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from mainapp.models import (
    AuditLog,
    InventoryStock,
    Invoice,
    LineItem,
    Product,
    Role,
    StockTransfer,
    User,
    Warehouse,
    Workspace,
)
from mainapp.tests.helpers import CLEAR_GH_PAYLOAD, make_mock_urlopen


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@jojocrm.example',
    EMAIL_HOST_USER='noreply@jojocrm.example',
    IPINFO_TOKEN='test-token',
    GEO_LOOKUP_IP='',
    TRUSTED_PROXY_IPS=[],
    BYPASS_GEO_CHECK=False,
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
)
class WarehouseStoryTests(TestCase):
    def _signup_workspace(
        self,
        *,
        slug: str,
        workspace_name: str,
        email: str,
        business_type: str = 'retail_trading',
    ) -> tuple[Client, Workspace, User]:
        client = Client()
        with patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')),
        ):
            resp = client.post(
                '/api/v1/signup/',
                data=json.dumps(
                    {
                        'workspace_name': workspace_name,
                        'privacy_terms_accepted': True,
                        'slug': slug,
                        'business_type': business_type,
                        'email': email,
                        'password': 'StrongPassword123!',
                    }
                ),
                content_type='application/json',
                REMOTE_ADDR='154.160.1.1',
            )
        self.assertEqual(resp.status_code, 201, resp.content)
        ws = Workspace.objects.get(slug=slug)
        user = User.objects.get(email=email)
        user.email_verified = True
        user.save(update_fields=['email_verified'])
        login_resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(login_resp.status_code, 200)
        return client, ws, user

    def _create_record(self, client: Client, slug: str, object_key: str, payload: dict):
        return client.post(
            f'/api/v1/workspaces/{slug}/records/{object_key}/',
            data=json.dumps(payload),
            content_type='application/json',
        )

    def _create_warehouse(self, client: Client, slug: str, payload: dict):
        return client.post(
            f'/api/v1/workspaces/{slug}/warehouses/',
            data=json.dumps(payload),
            content_type='application/json',
        )

    def _set_stock(self, client: Client, slug: str, wh_id: int, prod_id: int, qty: str, reorder: str = '5.00'):
        return client.put(
            f'/api/v1/workspaces/{slug}/inventory/stock/',
            data=json.dumps(
                {
                    'warehouse_id': wh_id,
                    'product_id': prod_id,
                    'quantity_on_hand': qty,
                    'reorder_level': reorder,
                }
            ),
            content_type='application/json',
        )

    def test_warehouse_crud_zero_start_default_and_delete_deactivate_lifecycle(self):
        client, ws, _owner = self._signup_workspace(
            slug='osu-mart',
            workspace_name='Osu Mart Ltd',
            email='owner@osumart.gh',
        )
        # Starts with zero warehouses on real Inventory workspace
        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/warehouses/')
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()['warehouses'], [])

        prod_id = self._create_record(
            client, ws.slug, 'product', {'name': 'LED Floodlight', 'sku': 'LED-50', 'unit_price': '350.00'}
        ).json()['record']['id']

        # Creating invoice line without warehouse on Inventory workspace is refused (400)
        no_wh_inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'issue_date': '2026-11-20',
                'due_date': '2026-12-04',
                'line_items': [{'product_id': prod_id, 'quantity': '2'}],
            },
        )
        self.assertEqual(no_wh_inv.status_code, 400)

        # First warehouse automatically becomes default
        w1_resp = self._create_warehouse(
            client, ws.slug, {'name': 'Accra Central', 'code': 'WH-ACC', 'location': 'Accra'}
        )
        self.assertEqual(w1_resp.status_code, 201)
        w1 = w1_resp.json()['warehouse']
        self.assertTrue(w1['is_default'])

        w2_resp = self._create_warehouse(
            client, ws.slug, {'name': 'Tema Port Depot', 'code': 'WH-TEM', 'location': 'Tema'}
        )
        self.assertEqual(w2_resp.status_code, 201)
        w2 = w2_resp.json()['warehouse']
        self.assertFalse(w2['is_default'])

        w3_resp = self._create_warehouse(
            client, ws.slug, {'name': 'Kumasi Hub', 'code': 'WH-KUM', 'location': 'Kumasi'}
        )
        self.assertEqual(w3_resp.status_code, 201)
        w3 = w3_resp.json()['warehouse']

        # Cannot unset default or deactivate current default
        unset_def = client.patch(
            f'/api/v1/workspaces/{ws.slug}/warehouses/{w1["id"]}/',
            data=json.dumps({'is_default': False}),
            content_type='application/json',
        )
        self.assertEqual(unset_def.status_code, 409)
        deact_def = client.patch(
            f'/api/v1/workspaces/{ws.slug}/warehouses/{w1["id"]}/',
            data=json.dumps({'is_active': False}),
            content_type='application/json',
        )
        self.assertEqual(deact_def.status_code, 409)

        # Promote w2 to default -> w1 loses default
        switch_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/warehouses/{w2["id"]}/',
            data=json.dumps({'is_default': True}),
            content_type='application/json',
        )
        self.assertEqual(switch_resp.status_code, 200)
        self.assertTrue(Warehouse.objects.get(pk=w2['id']).is_default)
        self.assertFalse(Warehouse.objects.get(pk=w1['id']).is_default)

        # Warehouse with stock cannot be deleted (409)
        self.assertEqual(self._set_stock(client, ws.slug, w1['id'], prod_id, '10.00').status_code, 200)
        del_with_stock = client.delete(f'/api/v1/workspaces/{ws.slug}/warehouses/{w1["id"]}/')
        self.assertEqual(del_with_stock.status_code, 409)

        # Transfer stock away to w2 -> w1 now has 0 stock, but has transfer history -> delete refused (409)
        tr_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/inventory/transfers/',
            data=json.dumps(
                {
                    'product_id': prod_id,
                    'from_warehouse_id': w1['id'],
                    'to_warehouse_id': w2['id'],
                    'quantity': '10.00',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(tr_resp.status_code, 201)
        del_with_history = client.delete(f'/api/v1/workspaces/{ws.slug}/warehouses/{w1["id"]}/')
        self.assertEqual(del_with_history.status_code, 409)

        # Deactivating non-default w1 succeeds and prevents new invoice lines using it
        deact_w1 = client.patch(
            f'/api/v1/workspaces/{ws.slug}/warehouses/{w1["id"]}/',
            data=json.dumps({'is_active': False}),
            content_type='application/json',
        )
        self.assertEqual(deact_w1.status_code, 200)
        self.assertFalse(deact_w1.json()['warehouse']['is_active'])

        inv_inactive_wh = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'issue_date': '2026-11-20',
                'due_date': '2026-12-04',
                'line_items': [{'product_id': prod_id, 'warehouse_id': w1['id'], 'quantity': '1'}],
            },
        )
        self.assertEqual(inv_inactive_wh.status_code, 400)

        # Clean unused w3 can be hard-deleted
        del_w3 = client.delete(f'/api/v1/workspaces/{ws.slug}/warehouses/{w3["id"]}/')
        self.assertEqual(del_w3.status_code, 200)
        self.assertFalse(Warehouse.objects.filter(pk=w3['id']).exists())

    def test_issue_deducts_chosen_warehouse_payment_unchanged_void_restores(self):
        client, ws, _owner = self._signup_workspace(
            slug='kora-warehouse-inv',
            workspace_name='Kora Trading Ltd',
            email='owner@korawarehouse.gh',
        )
        acc_id = self._create_record(client, ws.slug, 'account', {'name': 'Spintex Depot Ltd'}).json()['record']['id']
        prod_id = self._create_record(
            client, ws.slug, 'product', {'name': 'Solar Inverter 5kVA', 'sku': 'SOL-5K', 'unit_price': '5000.00'}
        ).json()['record']['id']

        w_acc = self._create_warehouse(client, ws.slug, {'name': 'Accra Central', 'code': 'WH-ACC'}).json()['warehouse']['id']
        w_tem = self._create_warehouse(client, ws.slug, {'name': 'Tema Port Depot', 'code': 'WH-TEM'}).json()['warehouse']['id']

        self._set_stock(client, ws.slug, w_acc, prod_id, '10.00', '4.00')
        self._set_stock(client, ws.slug, w_tem, prod_id, '25.00', '5.00')

        # Draft invoice does NOT change stock
        inv_resp = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'account_id': acc_id,
                'issue_date': '2026-11-20',
                'due_date': '2026-12-04',
                'line_items': [{'product_id': prod_id, 'warehouse_id': w_tem, 'quantity': '6'}],
            },
        )
        self.assertEqual(inv_resp.status_code, 201)
        inv = inv_resp.json()['record']
        self.assertEqual(inv['warehouse_summary'], 'Tema Port Depot')
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_acc, product_id=prod_id).quantity_on_hand,
            Decimal('10.00'),
        )
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_tem, product_id=prod_id).quantity_on_hand,
            Decimal('25.00'),
        )

        # Insufficient stock on issue is strictly refused with 409
        over_inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'account_id': acc_id,
                'issue_date': '2026-11-20',
                'due_date': '2026-12-04',
                'line_items': [{'product_id': prod_id, 'warehouse_id': w_acc, 'quantity': '15'}],
            },
        ).json()['record']
        over_issue = client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{over_inv["id"]}/issue/')
        self.assertEqual(over_issue.status_code, 409)
        self.assertEqual(Invoice.objects.get(pk=over_inv['id']).status, 'Draft')
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_acc, product_id=prod_id).quantity_on_hand,
            Decimal('10.00'),
        )

        # Voiding a Draft invoice leaves stock unchanged
        void_draft = client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{over_inv["id"]}/void/')
        self.assertEqual(void_draft.status_code, 200)
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_acc, product_id=prod_id).quantity_on_hand,
            Decimal('10.00'),
        )

        # Issue valid invoice -> decreases ONLY Tema Port Depot (25 -> 19); Accra stays 10
        issue_ok = client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/')
        self.assertEqual(issue_ok.status_code, 200)
        self.assertTrue(issue_ok.json()['record']['stock_deducted'])
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_tem, product_id=prod_id).quantity_on_hand,
            Decimal('19.00'),
        )
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_acc, product_id=prod_id).quantity_on_hand,
            Decimal('10.00'),
        )

        # Partial payment leaves quantities unchanged and blocks voiding (409)
        p1 = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv['id'],
                'amount': '10000.00',
                'payment_date': '2026-11-21',
                'method': 'MTN Mobile Money',
            },
        )
        self.assertEqual(p1.status_code, 201)
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_tem, product_id=prod_id).quantity_on_hand,
            Decimal('19.00'),
        )
        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/void/').status_code,
            409,
        )

        # Full payment leaves quantities unchanged and blocks voiding (409)
        p2 = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv['id'],
                'amount': '20000.00',
                'payment_date': '2026-11-22',
                'method': 'Bank Transfer',
            },
        )
        self.assertEqual(p2.status_code, 201)
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_tem, product_id=prod_id).quantity_on_hand,
            Decimal('19.00'),
        )
        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/void/').status_code,
            409,
        )

        # Reverse payments -> unpaid Issued -> void restores Tema Port Depot (19 -> 25)
        p1_id = p1.json()['record']['id']
        p2_id = p2.json()['record']['id']
        client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/payment/{p1_id}/',
            data=json.dumps({'status': 'Reversed'}),
            content_type='application/json',
        )
        client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/payment/{p2_id}/',
            data=json.dumps({'status': 'Reversed'}),
            content_type='application/json',
        )
        void_issued = client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/void/')
        self.assertEqual(void_issued.status_code, 200)
        self.assertFalse(void_issued.json()['record']['stock_deducted'])
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_tem, product_id=prod_id).quantity_on_hand,
            Decimal('25.00'),
        )
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_acc, product_id=prod_id).quantity_on_hand,
            Decimal('10.00'),
        )

        # PDF includes warehouse label
        pdf_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/pdf/')
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertIn('Tema Port Depot', pdf_resp.content.decode('latin-1', errors='replace'))

        # Product inspector includes read-only warehouse_stocks breakdown
        prod_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/product/{prod_id}/').json()['record']
        self.assertTrue(prod_detail['inventory_readable'])
        self.assertEqual(len(prod_detail['warehouse_stocks']), 2)

    def test_deal_handoff_requires_warehouse_selection_before_issuing(self):
        client, ws, _owner = self._signup_workspace(
            slug='deal-wh-handoff',
            workspace_name='Deal WH Handoff',
            email='owner@dealwh.gh',
        )
        acc_id = self._create_record(client, ws.slug, 'account', {'name': 'Cantonments Co'}).json()['record']['id']
        prod_id = self._create_record(
            client, ws.slug, 'product', {'name': 'POS Terminal', 'sku': 'POS-1', 'unit_price': '1500.00'}
        ).json()['record']['id']
        wh_id = self._create_warehouse(client, ws.slug, {'name': 'Accra Central'}).json()['warehouse']['id']
        self._set_stock(client, ws.slug, wh_id, prod_id, '12.00')

        deal_id = self._create_record(
            client, ws.slug, 'deal', {'title': 'POS Rollout', 'account_id': acc_id}
        ).json()['record']['id']
        self._create_record(
            client, ws.slug, 'line_item', {'deal_id': deal_id, 'product_id': prod_id, 'quantity': '3'}
        )

        inv_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/deal/{deal_id}/create-invoice/',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(inv_resp.status_code, 201)
        inv = inv_resp.json()['record']
        line_id = inv['line_items'][0]['id']
        self.assertIsNone(inv['line_items'][0]['warehouse_id'])

        # Issuing before selecting a warehouse is refused (400)
        blocked_issue = client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/')
        self.assertEqual(blocked_issue.status_code, 400)

        # Assign warehouse to line item, then issue succeeds and deducts stock
        patch_line = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/line_item/{line_id}/',
            data=json.dumps({'warehouse_id': wh_id}),
            content_type='application/json',
        )
        self.assertEqual(patch_line.status_code, 200)
        ok_issue = client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/')
        self.assertEqual(ok_issue.status_code, 200)
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=wh_id, product_id=prod_id).quantity_on_hand,
            Decimal('9.00'),
        )

    def test_stock_transfer_updates_both_warehouses_and_writes_both_audit_sides(self):
        client, ws, owner = self._signup_workspace(
            slug='kumasi-transfer',
            workspace_name='Kumasi Transfer Ltd',
            email='owner@kumasixfer.gh',
        )
        prod_id = self._create_record(
            client, ws.slug, 'product', {'name': 'CCTV Kit', 'sku': 'CCTV-8', 'unit_price': '3200.00'}
        ).json()['record']['id']
        w_src = self._create_warehouse(client, ws.slug, {'name': 'Tema Port Depot', 'code': 'WH-TEM'}).json()['warehouse']['id']
        w_dst = self._create_warehouse(client, ws.slug, {'name': 'Kumasi Hub', 'code': 'WH-KUM'}).json()['warehouse']['id']

        self._set_stock(client, ws.slug, w_src, prod_id, '15.00', '5.00')
        self._set_stock(client, ws.slug, w_dst, prod_id, '4.00', '5.00')

        # Exceeding source quantity is refused (400)
        too_much = client.post(
            f'/api/v1/workspaces/{ws.slug}/inventory/transfers/',
            data=json.dumps(
                {
                    'product_id': prod_id,
                    'from_warehouse_id': w_src,
                    'to_warehouse_id': w_dst,
                    'quantity': '16.00',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(too_much.status_code, 400)
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_src, product_id=prod_id).quantity_on_hand,
            Decimal('15.00'),
        )
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_dst, product_id=prod_id).quantity_on_hand,
            Decimal('4.00'),
        )

        # Valid transfer updates both warehouses, records actor, and logs both sides in AuditLog
        ok_xfer = client.post(
            f'/api/v1/workspaces/{ws.slug}/inventory/transfers/',
            data=json.dumps(
                {
                    'product_id': prod_id,
                    'from_warehouse_id': w_src,
                    'to_warehouse_id': w_dst,
                    'quantity': '6.00',
                    'notes': 'Weekly Kumasi restock',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(ok_xfer.status_code, 201, ok_xfer.content)
        transfer = ok_xfer.json()['transfer']
        self.assertEqual(transfer['transferred_by_email'], owner.email)
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_src, product_id=prod_id).quantity_on_hand,
            Decimal('9.00'),
        )
        self.assertEqual(
            InventoryStock.objects.get(workspace=ws, warehouse_id=w_dst, product_id=prod_id).quantity_on_hand,
            Decimal('10.00'),
        )

        # Both sides appear in AuditLog naming the actor
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='inventory',
                record_label='CCTV Kit @ Tema Port Depot',
                previous_value='15.00',
                new_value='9.00',
                actor_user=owner,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='inventory',
                record_label='CCTV Kit @ Kumasi Hub',
                previous_value='4.00',
                new_value='10.00',
                actor_user=owner,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='stock_transfer',
                object_id=str(transfer['id']),
                actor_user=owner,
            ).exists()
        )

    def test_general_services_does_not_offer_inventory_and_permissions_enforced(self):
        gs_client, gs_ws, _ = self._signup_workspace(
            slug='general-consult',
            workspace_name='General Consult GH',
            email='owner@genconsult.gh',
            business_type='general_services',
        )
        self.assertEqual(Warehouse.objects.filter(workspace=gs_ws).count(), 0)
        self.assertEqual(gs_client.get(f'/api/v1/workspaces/{gs_ws.slug}/warehouses/').status_code, 404)
        self.assertEqual(gs_client.get(f'/api/v1/workspaces/{gs_ws.slug}/inventory/').status_code, 404)
        self.assertEqual(
            gs_client.post(
                f'/api/v1/workspaces/{gs_ws.slug}/warehouses/',
                data=json.dumps({'name': 'Should Fail'}),
                content_type='application/json',
            ).status_code,
            404,
        )
        opts = gs_client.get(f'/api/v1/workspaces/{gs_ws.slug}/crm/options/').json()
        self.assertFalse(opts['inventory_enabled'])
        self.assertEqual(opts['warehouses'], [])

        # General services can still create and issue product invoices without warehouses
        gs_prod_id = self._create_record(
            gs_client, gs_ws.slug, 'product', {'name': 'Advisory Retainer', 'unit_price': '2500.00'}
        ).json()['record']['id']
        gs_inv = self._create_record(
            gs_client,
            gs_ws.slug,
            'invoice',
            {
                'issue_date': '2026-11-20',
                'due_date': '2026-12-04',
                'line_items': [{'product_id': gs_prod_id, 'quantity': '1'}],
            },
        ).json()['record']
        self.assertEqual(
            gs_client.post(f'/api/v1/workspaces/{gs_ws.slug}/records/invoice/{gs_inv["id"]}/issue/').status_code,
            200,
        )

        # S2.4 permission gating on Retail and trading workspace
        rt_client, rt_ws, _ = self._signup_workspace(
            slug='perm-retail',
            workspace_name='Perm Retail',
            email='owner@permretail.gh',
        )
        wh_id = self._create_warehouse(rt_client, rt_ws.slug, {'name': 'Accra Central'}).json()['warehouse']['id']
        wh2_id = self._create_warehouse(rt_client, rt_ws.slug, {'name': 'Tema Depot'}).json()['warehouse']['id']
        prod_id = self._create_record(
            rt_client, rt_ws.slug, 'product', {'name': 'Item A', 'unit_price': '100.00'}
        ).json()['record']['id']
        self._set_stock(rt_client, rt_ws.slug, wh_id, prod_id, '10.00')

        read_only_role = Role.objects.create(
            workspace=rt_ws,
            name='Inventory Reader',
            object_rights={
                'inventory': {'create': False, 'read': True, 'update': False, 'delete': False},
            },
        )
        staff = User.objects.create_user(
            email='reader@permretail.gh',
            workspace=rt_ws,
            password='StrongPassword123!',
            role=read_only_role,
            email_verified=True,
        )
        staff_client = Client()
        staff_client.post(
            '/api/v1/login/',
            data=json.dumps({'email': staff.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(staff_client.get(f'/api/v1/workspaces/{rt_ws.slug}/inventory/').status_code, 200)
        self.assertEqual(
            staff_client.post(
                f'/api/v1/workspaces/{rt_ws.slug}/warehouses/',
                data=json.dumps({'name': 'Blocked'}),
                content_type='application/json',
            ).status_code,
            403,
        )
        self.assertEqual(
            staff_client.put(
                f'/api/v1/workspaces/{rt_ws.slug}/inventory/stock/',
                data=json.dumps({'warehouse_id': wh_id, 'product_id': prod_id, 'quantity_on_hand': '20.00'}),
                content_type='application/json',
            ).status_code,
            403,
        )
        self.assertEqual(
            staff_client.post(
                f'/api/v1/workspaces/{rt_ws.slug}/inventory/transfers/',
                data=json.dumps(
                    {
                        'product_id': prod_id,
                        'from_warehouse_id': wh_id,
                        'to_warehouse_id': wh2_id,
                        'quantity': '2.00',
                    }
                ),
                content_type='application/json',
            ).status_code,
            403,
        )

    @override_settings(DEBUG=True)
    def test_seed_demo_data_populates_warehouses_and_transfers_idempotently(self):
        call_command('seed_demo_data', '--only', 'retail_trading', stdout=io.StringIO())
        call_command('seed_demo_data', '--only', 'general_services', stdout=io.StringIO())

        rt_ws = Workspace.objects.get(slug='demo-retail-trading')
        gs_ws = Workspace.objects.get(slug='demo-general-services')

        self.assertEqual(Warehouse.objects.filter(workspace=rt_ws).count(), 3)
        self.assertTrue(Warehouse.objects.filter(workspace=rt_ws, name='Accra Central', is_default=True).exists())
        self.assertGreaterEqual(InventoryStock.objects.filter(workspace=rt_ws).count(), 12)
        self.assertGreaterEqual(StockTransfer.objects.filter(workspace=rt_ws).count(), 2)
        self.assertTrue(
            LineItem.objects.filter(workspace=rt_ws, invoice__isnull=False, warehouse__isnull=False).exists()
        )
        self.assertTrue(Invoice.objects.filter(workspace=rt_ws, stock_deducted=True).exists())

        # General services demo tenant has 0 warehouses / stock / transfers
        self.assertEqual(Warehouse.objects.filter(workspace=gs_ws).count(), 0)
        self.assertEqual(InventoryStock.objects.filter(workspace=gs_ws).count(), 0)
        self.assertEqual(StockTransfer.objects.filter(workspace=gs_ws).count(), 0)

        snap_before = (
            Warehouse.objects.filter(workspace=rt_ws).count(),
            InventoryStock.objects.filter(workspace=rt_ws).count(),
            StockTransfer.objects.filter(workspace=rt_ws).count(),
        )
        call_command('seed_demo_data', '--only', 'retail_trading', stdout=io.StringIO())
        snap_after = (
            Warehouse.objects.filter(workspace=rt_ws).count(),
            InventoryStock.objects.filter(workspace=rt_ws).count(),
            StockTransfer.objects.filter(workspace=rt_ws).count(),
        )
        self.assertEqual(snap_before, snap_after)

        # --reset cleanly deletes and recreates demo tenant despite StockTransfer rows
        call_command('seed_demo_data', '--only', 'retail_trading', '--reset', stdout=io.StringIO())
        rt_ws_reset = Workspace.objects.get(slug='demo-retail-trading')
        self.assertEqual(Warehouse.objects.filter(workspace=rt_ws_reset).count(), 3)
        self.assertGreaterEqual(StockTransfer.objects.filter(workspace=rt_ws_reset).count(), 2)
