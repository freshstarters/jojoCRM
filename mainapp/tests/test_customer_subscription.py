import json
from datetime import date
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from mainapp.models import (
    CustomerSubscription,
    InventoryStock,
    Invoice,
    LineItem,
    User,
    Workspace,
)
from mainapp.service.subscription_service import advance_billing_date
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
class CustomerSubscriptionStoryTests(TestCase):
    def _signup(self, *, slug, email, business_type='healthcare_wellness'):
        client = Client()
        with patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')),
        ):
            resp = client.post(
                '/api/v1/signup/',
                data=json.dumps(
                    {
                        'workspace_name': f'{slug} Clinic',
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
        user = User.objects.get(email=email)
        user.email_verified = True
        user.save(update_fields=['email_verified'])
        login = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(login.status_code, 200)
        return client, Workspace.objects.get(slug=slug), user

    def _post(self, client, path, payload=None):
        return client.post(path, data=json.dumps(payload or {}), content_type='application/json')

    def _setup_clinic(self, slug='cura-clinic', email='owner@cura.gh'):
        client, ws, user = self._signup(slug=slug, email=email)
        base = f'/api/v1/workspaces/{slug}'
        account = self._post(client, f'{base}/records/account/', {'name': 'Mensah Family'}).json()['record']
        product = self._post(
            client,
            f'{base}/records/product/',
            {'name': 'Care Plan Kit', 'sku': 'KIT-1', 'unit_price': '100.00'},
        ).json()['record']
        wh = self._post(client, f'{base}/warehouses/', {'name': 'Clinic Store', 'code': 'CS'}).json()['warehouse']
        stock = client.put(
            f'{base}/inventory/stock/',
            data=json.dumps(
                {
                    'warehouse_id': wh['id'],
                    'product_id': product['id'],
                    'quantity_on_hand': '10.00',
                    'reorder_level': '1.00',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(stock.status_code, 200, stock.content)
        return client, ws, base, account, product, wh

    def _qty(self, ws, product_id, wh_id):
        return InventoryStock.objects.get(
            workspace=ws, product_id=product_id, warehouse_id=wh_id
        ).quantity_on_hand

    def _create_sub(self, client, base, account, product, **extra):
        payload = {
            'account_id': account['id'],
            'product_id': product['id'],
            'interval': 'month',
            'quantity': '2',
            'amount': '180.00',
            'next_billing_date': '2026-11-01',
            **extra,
        }
        return self._post(client, f'{base}/customer-subscriptions/', payload)

    def test_advance_billing_date_week_month_year_with_clamping(self):
        self.assertEqual(advance_billing_date(date(2026, 11, 1), 'week'), date(2026, 11, 8))
        self.assertEqual(advance_billing_date(date(2026, 1, 31), 'month'), date(2026, 2, 28))
        self.assertEqual(advance_billing_date(date(2028, 2, 29), 'year'), date(2029, 2, 28))

    def test_interval_creates_one_draft_invoice_and_stock_moves_only_on_issue(self):
        client, ws, base, account, product, wh = self._setup_clinic()
        created = self._create_sub(client, base, account, product)
        self.assertEqual(created.status_code, 201, created.content)
        sub = created.json()['record']
        self.assertEqual(sub['code'], f'SUB-{sub["id"]}')
        self.assertEqual(sub['warehouse_id'], wh['id'])

        gen = self._post(client, f'{base}/customer-subscriptions/{sub["id"]}/generate-invoice/')
        self.assertEqual(gen.status_code, 201, gen.content)
        inv_payload = gen.json()['invoice']
        self.assertEqual(inv_payload['status_category'], 'draft')
        self.assertEqual(inv_payload['total_amount'], '180.00')
        self.assertEqual(Invoice.objects.filter(workspace=ws, source_subscription_id=sub['id']).count(), 1)

        # Draft does not touch warehouse quantities.
        self.assertEqual(self._qty(ws, product['id'], wh['id']), Decimal('10.00'))
        line = LineItem.objects.get(invoice_id=inv_payload['id'])
        self.assertEqual(line.quantity, Decimal('2.00'))
        self.assertEqual(line.warehouse_id, wh['id'])

        advanced = CustomerSubscription.objects.get(id=sub['id'])
        self.assertEqual(advanced.next_billing_date, date(2026, 12, 1))
        self.assertEqual(advanced.last_billed_date, date(2026, 11, 1))

        # Issuing uses S3.2 stock rules and moves stock.
        issued = self._post(client, f'{base}/records/invoice/{inv_payload["id"]}/issue/')
        self.assertEqual(issued.status_code, 200, issued.content)
        self.assertEqual(self._qty(ws, product['id'], wh['id']), Decimal('8.00'))

        # Invoice detail exposes the subscription link and its line for warehouse selection.
        detail = client.get(f'{base}/records/invoice/{inv_payload["id"]}/').json()['record']
        self.assertEqual(detail['source_subscription_id'], sub['id'])
        self.assertEqual(len(detail['subscription_lines']), 1)

    def test_same_interval_never_produces_two_drafts(self):
        client, ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(client, base, account, product).json()['record']
        first = self._post(client, f'{base}/customer-subscriptions/{sub["id"]}/generate-invoice/')
        self.assertEqual(first.status_code, 201)
        # Resetting the date back to the billed interval must not create a duplicate.
        client.patch(
            f'{base}/customer-subscriptions/{sub["id"]}/',
            data=json.dumps({'next_billing_date': '2026-11-01'}),
            content_type='application/json',
        )
        dup = self._post(client, f'{base}/customer-subscriptions/{sub["id"]}/generate-invoice/')
        self.assertEqual(dup.status_code, 409, dup.content)
        self.assertEqual(Invoice.objects.filter(workspace=ws, source_subscription_id=sub['id']).count(), 1)

    def test_paused_subscription_does_not_bill(self):
        client, _ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(client, base, account, product, status='Paused').json()['record']
        resp = self._post(client, f'{base}/customer-subscriptions/{sub["id"]}/generate-invoice/')
        self.assertEqual(resp.status_code, 409)

    def test_deleting_product_or_account_refused_while_subscription_active(self):
        client, _ws, base, account, product, wh = self._setup_clinic()
        # Zero out stock so only the subscription guard can refuse the Product.
        client.put(
            f'{base}/inventory/stock/',
            data=json.dumps(
                {
                    'warehouse_id': wh['id'],
                    'product_id': product['id'],
                    'quantity_on_hand': '0.00',
                    'reorder_level': '0.00',
                }
            ),
            content_type='application/json',
        )
        sub = self._create_sub(client, base, account, product).json()['record']

        prod_del = client.delete(f'{base}/records/product/{product["id"]}/')
        self.assertEqual(prod_del.status_code, 409, prod_del.content)
        self.assertIn('active customer subscription', prod_del.json()['error'])
        acc_del = client.delete(f'{base}/records/account/{account["id"]}/')
        self.assertEqual(acc_del.status_code, 409, acc_del.content)
        self.assertIn('active customer subscription', acc_del.json()['error'])

        # An Active subscription cannot itself be deleted.
        self.assertEqual(client.delete(f'{base}/customer-subscriptions/{sub["id"]}/').status_code, 409)

        # Cancelling releases the Account.
        cancel = client.patch(
            f'{base}/customer-subscriptions/{sub["id"]}/',
            data=json.dumps({'status': 'Cancelled'}),
            content_type='application/json',
        )
        self.assertEqual(cancel.status_code, 200)
        self.assertEqual(client.delete(f'{base}/records/account/{account["id"]}/').status_code, 200)

    def test_generate_first_invoice_toggle_and_run_due(self):
        client, ws, base, account, product, _wh = self._setup_clinic()
        first = self._create_sub(client, base, account, product, generate_first_invoice=True)
        self.assertEqual(first.status_code, 201, first.content)
        self.assertIn('generated_invoice', first.json())

        due = self._create_sub(client, base, account, product, next_billing_date='2026-01-05')
        future = self._create_sub(client, base, account, product, next_billing_date='2999-01-01')
        self.assertEqual(due.status_code, 201)
        self.assertEqual(future.status_code, 201)

        run = self._post(client, f'{base}/customer-subscriptions/run-due/', {'as_of': '2026-06-01'})
        self.assertEqual(run.status_code, 200, run.content)
        self.assertEqual(run.json()['generated_count'], 1)
        self.assertEqual(
            Invoice.objects.filter(workspace=ws, source_subscription_id=due.json()['record']['id']).count(),
            1,
        )
        self.assertEqual(
            Invoice.objects.filter(workspace=ws, source_subscription_id=future.json()['record']['id']).count(),
            0,
        )

    def test_management_command_generates_due_drafts(self):
        client, ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(client, base, account, product, next_billing_date='2026-01-05').json()['record']
        out = StringIO()
        call_command('process_due_subscriptions', workspace=ws.slug, as_of='2026-06-01', stdout=out)
        self.assertIn('generated: 1', out.getvalue())
        self.assertEqual(Invoice.objects.filter(workspace=ws, source_subscription_id=sub['id']).count(), 1)

    def test_draft_line_warehouse_can_be_changed_before_issue_only(self):
        client, ws, base, account, product, wh = self._setup_clinic()
        wh2 = self._post(client, f'{base}/warehouses/', {'name': 'Overflow', 'code': 'OV'}).json()['warehouse']
        sub = self._create_sub(client, base, account, product).json()['record']
        inv = self._post(client, f'{base}/customer-subscriptions/{sub["id"]}/generate-invoice/').json()['invoice']
        line = LineItem.objects.get(invoice_id=inv['id'])
        path = f'{base}/records/invoice/{inv["id"]}/lines/{line.id}/warehouse/'
        resp = client.patch(path, data=json.dumps({'warehouse_id': wh2['id']}), content_type='application/json')
        self.assertEqual(resp.status_code, 200, resp.content)
        line.refresh_from_db()
        self.assertEqual(line.warehouse_id, wh2['id'])

        # Overflow has no stock, so issuing is refused and stock stays put.
        refused = self._post(client, f'{base}/records/invoice/{inv["id"]}/issue/')
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self._qty(ws, product['id'], wh['id']), Decimal('10.00'))

    def test_subscription_is_invisible_across_workspaces(self):
        client, _ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(client, base, account, product).json()['record']
        other, _w2, _u2 = self._signup(slug='other-clinic', email='owner@other.gh')
        resp = other.get(f'/api/v1/workspaces/other-clinic/customer-subscriptions/{sub["id"]}/')
        self.assertEqual(resp.status_code, 404)
        listed = other.get('/api/v1/workspaces/other-clinic/customer-subscriptions/').json()
        self.assertEqual(listed['results'], [])

    def test_validation_rejects_bad_interval_and_amount(self):
        client, _ws, base, account, product, _wh = self._setup_clinic()
        self.assertEqual(self._create_sub(client, base, account, product, interval='day').status_code, 400)
        self.assertEqual(self._create_sub(client, base, account, product, amount='0').status_code, 400)

    def test_table_disabled_workspace_is_404(self):
        client, _ws, base, _a, _p, _wh = self._setup_clinic()
        retail, _w, _u = self._signup(
            slug='retail-shop', email='owner@retail.gh', business_type='retail_trading'
        )
        resp = retail.get('/api/v1/workspaces/retail-shop/customer-subscriptions/')
        self.assertEqual(resp.status_code, 404)

    def test_search_audit_and_linked_records_include_subscription(self):
        client, ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(
            client, base, account, product, generate_first_invoice=True
        ).json()['record']

        search_resp = client.get(f'{base}/search/?q=SUB-{sub["id"]}')
        self.assertEqual(search_resp.status_code, 200, search_resp.content)
        hits = search_resp.json()['results']
        self.assertTrue(
            any(
                h['object_type'] == 'customer_subscription'
                and h['inspect_pane_id'] == 'invoicing'
                and h['inspect_subtab_id'] == 'subscriptions'
                and h['inspect_record_id'] == sub['id']
                for h in hits
            )
        )

        audit_resp = client.get(f'{base}/audit/?object_type=customer_subscription')
        self.assertEqual(audit_resp.status_code, 200, audit_resp.content)
        entries = audit_resp.json()['results']
        self.assertTrue(
            any(
                e['object_type'] == 'customer_subscription'
                and e['inspect_pane_id'] == 'invoicing'
                and e['inspect_subtab_id'] == 'subscriptions'
                for e in entries
            )
        )

        acc_detail = client.get(f'{base}/records/account/{account["id"]}/').json()['record']
        self.assertEqual(len(acc_detail['linked_records']['customer_subscriptions']), 1)

        prod_detail = client.get(f'{base}/records/product/{product["id"]}/').json()['record']
        self.assertEqual(len(prod_detail['linked_records']['customer_subscriptions']), 1)

        packs = client.get(f'{base}/packs/').json()['tables']
        sub_table = next(t for t in packs if t['key'] == 'customer_subscription')
        self.assertEqual(sub_table['record_count'], 1)
        self.assertFalse(sub_table['can_disable'])

    def test_dashboard_recent_records_includes_subscription(self):
        client, _ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(client, base, account, product).json()['record']
        dash = client.get(f'{base}/dashboard/').json()
        self.assertIn('customer_subscription', dash['readable_object_keys'])
        self.assertTrue(
            any(
                r['object_key'] == 'customer_subscription'
                and r['id'] == sub['id']
                and r['pane_id'] == 'invoicing'
                for r in dash['recent_records']
            )
        )

    def test_field_rights_and_inspector_metadata(self):
        import json
        from ..models import Role, User

        client, ws, base, account, product, _wh = self._setup_clinic()
        sub = self._create_sub(client, base, account, product, notes='Original note').json()['record']

        role = Role.objects.create(
            workspace=ws,
            name='Billing Viewer',
            object_rights={
                'customer_subscription': {'read': True, 'create': True, 'update': True, 'delete': False},
                'account': {'read': True, 'create': False, 'update': False, 'delete': False},
                'product': {'read': True, 'create': False, 'update': False, 'delete': False},
                'activity': {'read': True, 'create': True, 'update': True, 'delete': False},
            },
            field_rights={
                'customer_subscription': {
                    'amount': 'hidden',
                    'account': 'hidden',
                    'notes': 'read_only',
                }
            },
        )
        staff = User.objects.create_user(
            email='sub_staff@clinic.gh',
            password='Password123!',
            workspace=ws,
            role=role,
            is_active=True,
            email_verified=True,
        )
        staff_client = self.client_class()
        staff_client.force_login(staff)

        listed = staff_client.get(f'{base}/customer-subscriptions/').json()
        self.assertIsNone(listed['summary']['active_amount'])
        self.assertEqual(listed['permissions']['field_rights']['amount'], 'hidden')
        self.assertEqual(listed['permissions']['field_rights']['notes'], 'read_only')
        row = listed['results'][0]
        self.assertNotIn('amount', row)
        self.assertNotIn('account_name', row)
        self.assertEqual(row['notes'], 'Original note')
        self.assertNotIn(account['name'], row['display_label'])

        detail = staff_client.get(f'{base}/customer-subscriptions/{sub["id"]}/').json()['record']
        self.assertFalse(detail['can_manage_sharing'])
        self.assertIn('linked_records', detail)
        self.assertTrue(detail['activities_readable'])
        self.assertNotIn('amount', detail)

        ro_patch = staff_client.patch(
            f'{base}/customer-subscriptions/{sub["id"]}/',
            data=json.dumps({'notes': 'Tampered'}),
            content_type='application/json',
        )
        self.assertEqual(ro_patch.status_code, 403)

        hidden_patch = staff_client.patch(
            f'{base}/customer-subscriptions/{sub["id"]}/',
            data=json.dumps({'amount': '999.00'}),
            content_type='application/json',
        )
        self.assertEqual(hidden_patch.status_code, 403)

        ok_patch = staff_client.patch(
            f'{base}/customer-subscriptions/{sub["id"]}/',
            data=json.dumps({'status': 'Paused'}),
            content_type='application/json',
        )
        self.assertEqual(ok_patch.status_code, 200)
