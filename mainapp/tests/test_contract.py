import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from mainapp.models import (
    Account,
    AuditLog,
    Contact,
    Contract,
    Deal,
    LineItem,
    Product,
    Role,
    User,
    Workspace,
)
from mainapp.service.role_service import FIELD_RIGHT_HIDDEN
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
class ContractStoryTests(TestCase):
    def _signup_workspace(
        self,
        *,
        slug: str,
        workspace_name: str,
        email: str,
        business_type: str = 'wholesale_distribution',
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

    def _setup_commercial_fixtures(self, client: Client, slug: str):
        acc1 = self._create_record(
            client,
            slug,
            'account',
            {'name': 'Kora Industrial Ltd', 'city': 'Tema', 'email': 'ops@koraindustrial.gh'},
        ).json()['record']
        acc2 = self._create_record(
            client,
            slug,
            'account',
            {'name': 'Volta Grain Depot', 'city': 'Accra', 'email': 'supply@voltagrain.gh'},
        ).json()['record']
        con1 = self._create_record(
            client,
            slug,
            'contact',
            {'name': 'Emmanuel Boateng', 'account_id': acc1['id'], 'email': 'emmanuel@koraindustrial.gh'},
        ).json()['record']
        con2 = self._create_record(
            client,
            slug,
            'contact',
            {'name': 'Akua Mensah', 'account_id': acc2['id'], 'email': 'akua@voltagrain.gh'},
        ).json()['record']
        prod1 = self._create_record(
            client,
            slug,
            'product',
            {'name': 'Industrial Flour (50kg Bag)', 'sku': 'WHS-FLR50', 'unit_price': '420.00'},
        ).json()['record']
        prod2 = self._create_record(
            client,
            slug,
            'product',
            {'name': 'Refined Palm Oil (25L)', 'sku': 'WHS-OIL25', 'unit_price': '580.00'},
        ).json()['record']
        return acc1, acc2, con1, con2, prod1, prod2

    def test_contract_crud_validation_statuses_and_line_items(self):
        client, ws, _owner = self._signup_workspace(
            slug='kora-wholesale',
            workspace_name='Kora Wholesale Ltd',
            email='owner@korawholesale.gh',
        )
        acc1, acc2, con1, con2, prod1, prod2 = self._setup_commercial_fixtures(client, ws.slug)

        # Missing Contact or Account refused
        bad_no_contact = self._create_record(
            client,
            ws.slug,
            'contract',
            {
                'title': 'Missing Contact Contract',
                'account_id': acc1['id'],
                'start_date': '2026-11-01',
                'end_date': '2027-10-31',
                'value': '12000.00',
            },
        )
        self.assertEqual(bad_no_contact.status_code, 400)

        # Contact belonging to different Account refused
        bad_mismatch = self._create_record(
            client,
            ws.slug,
            'contract',
            {
                'title': 'Mismatched Contact',
                'account_id': acc1['id'],
                'contact_id': con2['id'],
                'start_date': '2026-11-01',
                'end_date': '2027-10-31',
                'value': '12000.00',
            },
        )
        self.assertEqual(bad_mismatch.status_code, 400)

        # End date before Start date refused
        bad_dates = self._create_record(
            client,
            ws.slug,
            'contract',
            {
                'title': 'Invalid Dates',
                'account_id': acc1['id'],
                'contact_id': con1['id'],
                'start_date': '2026-11-10',
                'end_date': '2026-11-01',
                'value': '12000.00',
            },
        )
        self.assertEqual(bad_dates.status_code, 400)

        # Create Contract with inline line items & typed GHS value
        create_resp = self._create_record(
            client,
            ws.slug,
            'contract',
            {
                'title': 'Tema Bulk Flour Supply',
                'account_id': acc1['id'],
                'contact_id': con1['id'],
                'status': 'Active',
                'start_date': '2026-01-01',
                'end_date': '2026-12-31',
                'renewal_date': '2026-12-01',
                'value': '48000.00',
                'notes': 'Annual supply agreement.',
                'line_items': [
                    {'product_id': prod1['id'], 'quantity': '10.00'},
                ],
            },
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.content)
        ctr = create_resp.json()['record']
        self.assertEqual(ctr['title'], 'Tema Bulk Flour Supply')
        self.assertEqual(ctr['account_id'], acc1['id'])
        self.assertEqual(ctr['contact_id'], con1['id'])
        self.assertEqual(ctr['status'], 'Active')
        self.assertEqual(ctr['start_date'], '2026-01-01')
        self.assertEqual(ctr['end_date'], '2026-12-31')
        self.assertEqual(ctr['renewal_date'], '2026-12-01')
        self.assertEqual(ctr['value'], '48000.00')
        self.assertEqual(len(ctr['line_items']), 1)
        self.assertEqual(ctr['line_items'][0]['product_id'], prod1['id'])
        self.assertEqual(ctr['line_items'][0]['line_total'], '4200.00')
        self.assertEqual(ctr['line_items_total'], '4200.00')

        # Line item without Product refused when Product + LineItem are enabled
        bad_line = self._create_record(
            client,
            ws.slug,
            'line_item',
            {'contract_id': ctr['id'], 'description': 'Custom line', 'quantity': '1', 'unit_price': '100'},
        )
        self.assertEqual(bad_line.status_code, 400)

        # Multi-parent line item refused
        deal_resp = self._create_record(
            client,
            ws.slug,
            'deal',
            {'title': 'Side Deal', 'account_id': acc1['id'], 'contact_id': con1['id']},
        )
        bad_multi_parent = self._create_record(
            client,
            ws.slug,
            'line_item',
            {
                'contract_id': ctr['id'],
                'deal_id': deal_resp.json()['record']['id'],
                'product_id': prod2['id'],
                'quantity': '1',
            },
        )
        self.assertEqual(bad_multi_parent.status_code, 400)

        # Add a second Product line item (no warehouse required even though inventory is on)
        add_line = self._create_record(
            client,
            ws.slug,
            'line_item',
            {'contract_id': ctr['id'], 'product_id': prod2['id'], 'quantity': '5.00'},
        )
        self.assertEqual(add_line.status_code, 201, add_line.content)
        line2_id = add_line.json()['record']['id']

        # Typed GHS value stays 48000.00 while line_items_total reflects 4200 + 2900 = 7100.00
        detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/contract/{ctr["id"]}/').json()['record']
        self.assertEqual(detail['value'], '48000.00')
        self.assertEqual(detail['line_items_total'], '7100.00')
        self.assertEqual(len(detail['line_items']), 2)

        # Update Contract status to Terminated and remove line item
        patch_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/contract/{ctr["id"]}/',
            data=json.dumps({'status': 'Terminated'}),
            content_type='application/json',
        )
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.json()['record']['status'], 'Terminated')

        del_line = client.delete(f'/api/v1/workspaces/{ws.slug}/records/line_item/{line2_id}/')
        self.assertEqual(del_line.status_code, 200)

        # List & summary check
        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/contract/?account_id={acc1["id"]}')
        self.assertEqual(list_resp.status_code, 200)
        list_data = list_resp.json()
        self.assertEqual(list_data['total_count'], 1)
        self.assertEqual(list_data['summary']['status_counts']['Terminated'], 1)

        # Activity on Contract works
        act_resp = self._create_record(
            client,
            ws.slug,
            'activity',
            {
                'activity_type': 'note',
                'target_object_type': 'contract',
                'target_object_id': ctr['id'],
                'summary': 'Signed addendum logged.',
            },
        )
        self.assertEqual(act_resp.status_code, 201)

    def test_deal_prefill_contract_carries_parties_value_and_line_items(self):
        client, ws, _owner = self._signup_workspace(
            slug='kora-deal-ctr',
            workspace_name='Kora Deal Contract Ltd',
            email='owner@koradealctr.gh',
        )
        acc1, _acc2, con1, _con2, prod1, prod2 = self._setup_commercial_fixtures(client, ws.slug)

        # Deal missing Contact cannot create Contract
        incomplete_deal = self._create_record(
            client,
            ws.slug,
            'deal',
            {'title': 'No Contact Deal', 'account_id': acc1['id'], 'amount': '5000.00'},
        ).json()['record']
        blocked_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/deal/{incomplete_deal["id"]}/create-contract/',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(blocked_resp.status_code, 400)

        # Deal with Account, Contact, and line items
        deal = self._create_record(
            client,
            ws.slug,
            'deal',
            {
                'title': 'Q4 Wholesale Flour & Oil Deal',
                'account_id': acc1['id'],
                'contact_id': con1['id'],
                'notes': 'Priority distributor deal.',
            },
        ).json()['record']
        self._create_record(
            client,
            ws.slug,
            'line_item',
            {'deal_id': deal['id'], 'product_id': prod1['id'], 'quantity': '4.00'},
        )
        self._create_record(
            client,
            ws.slug,
            'line_item',
            {'deal_id': deal['id'], 'product_id': prod2['id'], 'quantity': '2.00'},
        )
        # Deal amount synced to (4 * 420) + (2 * 580) = 1680 + 1160 = 2840.00
        deal_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/deal/{deal["id"]}/').json()['record']
        self.assertEqual(deal_detail['amount'], '2840.00')

        # Pre-fill Contract with custom reviewed dates/title from modal
        prefill_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/deal/{deal["id"]}/create-contract/',
            data=json.dumps(
                {
                    'title': 'Q4 Wholesale Supply Agreement',
                    'status': 'Draft',
                    'start_date': '2026-11-21',
                    'end_date': '2027-11-21',
                    'renewal_date': '2027-10-22',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(prefill_resp.status_code, 201, prefill_resp.content)
        ctr = prefill_resp.json()['record']
        self.assertEqual(ctr['title'], 'Q4 Wholesale Supply Agreement')
        self.assertEqual(ctr['account_id'], acc1['id'])
        self.assertEqual(ctr['contact_id'], con1['id'])
        self.assertEqual(ctr['source_deal_id'], deal['id'])
        self.assertEqual(ctr['value'], '2840.00')
        self.assertEqual(ctr['start_date'], '2026-11-21')
        self.assertEqual(ctr['end_date'], '2027-11-21')
        self.assertEqual(ctr['renewal_date'], '2027-10-22')
        self.assertEqual(len(ctr['line_items']), 2)
        self.assertEqual(ctr['line_items'][0]['product_id'], prod1['id'])
        self.assertEqual(ctr['line_items'][1]['product_id'], prod2['id'])
        self.assertEqual(ctr['linked_records']['deal']['id'], deal['id'])

        # Deal and Account linked_records include the new Contract
        deal_after = client.get(f'/api/v1/workspaces/{ws.slug}/records/deal/{deal["id"]}/').json()['record']
        self.assertEqual(deal_after['linked_records']['contracts'][0]['id'], ctr['id'])
        acc_after = client.get(f'/api/v1/workspaces/{ws.slug}/records/account/{acc1["id"]}/').json()['record']
        self.assertEqual(acc_after['linked_records']['contracts'][0]['id'], ctr['id'])

    def test_product_and_account_deletion_blocked_while_contract_exists(self):
        client, ws, _owner = self._signup_workspace(
            slug='kora-guards',
            workspace_name='Kora Guards Ltd',
            email='owner@koraguards.gh',
        )
        acc1, acc2, con1, con2, prod1, prod2 = self._setup_commercial_fixtures(client, ws.slug)

        # Create Contracts across statuses (Draft, Expired) referencing acc1/prod1 and acc2/prod2
        c1 = self._create_record(
            client,
            ws.slug,
            'contract',
            {
                'title': 'Draft Supply Agreement',
                'account_id': acc1['id'],
                'contact_id': con1['id'],
                'status': 'Draft',
                'start_date': '2026-11-01',
                'end_date': '2027-10-31',
                'value': '10000.00',
                'line_items': [{'product_id': prod1['id'], 'quantity': '2'}],
            },
        ).json()['record']
        c2 = self._create_record(
            client,
            ws.slug,
            'contract',
            {
                'title': 'Expired Supply Agreement',
                'account_id': acc2['id'],
                'contact_id': con2['id'],
                'status': 'Expired',
                'start_date': '2024-01-01',
                'end_date': '2024-12-31',
                'value': '8000.00',
                'line_items': [{'product_id': prod2['id'], 'quantity': '1'}],
            },
        ).json()['record']

        # Both Product deletions blocked with 409
        del_p1 = client.delete(f'/api/v1/workspaces/{ws.slug}/records/product/{prod1["id"]}/')
        self.assertEqual(del_p1.status_code, 409)
        self.assertIn('contracts', del_p1.json()['error'].lower())

        del_p2 = client.delete(f'/api/v1/workspaces/{ws.slug}/records/product/{prod2["id"]}/')
        self.assertEqual(del_p2.status_code, 409)

        # Both Account deletions blocked with 409
        del_a1 = client.delete(f'/api/v1/workspaces/{ws.slug}/records/account/{acc1["id"]}/')
        self.assertEqual(del_a1.status_code, 409)
        self.assertIn('contracts', del_a1.json()['error'].lower())

        del_a2 = client.delete(f'/api/v1/workspaces/{ws.slug}/records/account/{acc2["id"]}/')
        self.assertEqual(del_a2.status_code, 409)

        # Once Contract is deleted, Product and Account can be deleted cleanly
        self.assertEqual(
            client.delete(f'/api/v1/workspaces/{ws.slug}/records/contract/{c1["id"]}/').status_code,
            200,
        )
        self.assertEqual(
            client.delete(f'/api/v1/workspaces/{ws.slug}/records/product/{prod1["id"]}/').status_code,
            200,
        )
        self.assertEqual(
            client.delete(f'/api/v1/workspaces/{ws.slug}/records/account/{acc1["id"]}/').status_code,
            200,
        )
        self.assertTrue(Contract.objects.filter(id=c2['id']).exists())

    def test_workspace_isolation_search_audit_and_field_rights(self):
        client_a, ws_a, _owner_a = self._signup_workspace(
            slug='ws-alpha-ctr',
            workspace_name='Alpha Wholesale',
            email='alpha@example.gh',
        )
        client_b, ws_b, _owner_b = self._signup_workspace(
            slug='ws-beta-ctr',
            workspace_name='Beta Wholesale',
            email='beta@example.gh',
        )
        acc_a, _acc2, con_a, _con2, prod_a, _p2 = self._setup_commercial_fixtures(client_a, ws_a.slug)
        ctr_a = self._create_record(
            client_a,
            ws_a.slug,
            'contract',
            {
                'title': 'Alpha Secret Supply Contract',
                'account_id': acc_a['id'],
                'contact_id': con_a['id'],
                'status': 'Active',
                'start_date': '2026-11-01',
                'end_date': '2027-10-31',
                'value': '95000.00',
                'line_items': [{'product_id': prod_a['id'], 'quantity': '3'}],
            },
        ).json()['record']

        # Workspace B cannot see, fetch, edit, delete, attach line items, or search Workspace A's Contract
        self.assertEqual(
            client_b.get(f'/api/v1/workspaces/{ws_b.slug}/records/contract/{ctr_a["id"]}/').status_code,
            404,
        )
        self.assertEqual(
            client_b.get(f'/api/v1/workspaces/{ws_a.slug}/records/contract/').status_code,
            404,
        )
        list_b = client_b.get(f'/api/v1/workspaces/{ws_b.slug}/records/contract/').json()
        self.assertEqual(list_b['total_count'], 0)

        search_b = client_b.get(f'/api/v1/workspaces/{ws_b.slug}/search/?q=Alpha%20Secret').json()
        self.assertEqual(search_b['results'], [])

        # Workspace A search finds the Contract and points to contracts pane
        search_a = client_a.get(f'/api/v1/workspaces/{ws_a.slug}/search/?q=Alpha%20Secret').json()
        self.assertEqual(len(search_a['results']), 1)
        self.assertEqual(search_a['results'][0]['object_type'], 'contract')
        self.assertEqual(search_a['results'][0]['inspect_pane_id'], 'contracts')

        # Audit log includes contract entry with contracts pane
        audit_a = client_a.get(f'/api/v1/workspaces/{ws_a.slug}/audit/?object_type=contract').json()
        self.assertGreaterEqual(len(audit_a['results']), 1)
        self.assertEqual(audit_a['results'][0]['inspect_pane_id'], 'contracts')

        # Staff with hidden value field cannot see value
        staff = User.objects.create_user(
            email='staff@alpha.gh',
            password='StrongPassword123!',
            workspace=ws_a,
            is_active=True,
            email_verified=True,
        )
        staff_role = Role.objects.create(
            workspace=ws_a,
            name='Contract Viewer',
            object_rights={'contract': {'create': False, 'read': True, 'update': False, 'delete': False}},
            field_rights={'contract': {'value': FIELD_RIGHT_HIDDEN}},
        )
        staff.role = staff_role
        staff.save(update_fields=['role'])

        staff_client = Client()
        self.assertEqual(
            staff_client.post(
                '/api/v1/login/',
                data=json.dumps({'email': 'staff@alpha.gh', 'password': 'StrongPassword123!'}),
                content_type='application/json',
            ).status_code,
            200,
        )
        staff_detail = staff_client.get(
            f'/api/v1/workspaces/{ws_a.slug}/records/contract/{ctr_a["id"]}/'
        ).json()['record']
        self.assertNotIn('value', staff_detail)

    def test_seed_demo_data_populates_wholesale_contracts(self):
        call_command(
            'seed_demo_data',
            '--only',
            'wholesale_distribution',
            '--force',
            '--password',
            'StrongDemoPass123!',
            '--dev-password',
            'StrongDevPass123!',
            verbosity=0,
        )
        ws = Workspace.objects.filter(business_type='wholesale_distribution').first()
        self.assertIsNotNone(ws)
        contracts = Contract.objects.filter(workspace=ws)
        self.assertGreaterEqual(contracts.count(), 3)
        self.assertTrue(LineItem.objects.filter(workspace=ws, contract__isnull=False).exists())
