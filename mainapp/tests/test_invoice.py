import io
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
    Deal,
    Invoice,
    InvoiceStatus,
    Job,
    LineItem,
    Payment,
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
class InvoiceStoryTests(TestCase):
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

    def _setup_warehouse_and_stock(
        self,
        client: Client,
        slug: str,
        product_ids: list[int],
        *,
        qty: str = '50.00',
    ) -> int:
        wh_resp = client.post(
            f'/api/v1/workspaces/{slug}/warehouses/',
            data=json.dumps({'name': 'Accra Central', 'code': 'WH-ACC', 'location': 'Accra'}),
            content_type='application/json',
        )
        self.assertEqual(wh_resp.status_code, 201, wh_resp.content)
        wh_id = wh_resp.json()['warehouse']['id']
        for pid in product_ids:
            stk_resp = client.put(
                f'/api/v1/workspaces/{slug}/inventory/stock/',
                data=json.dumps(
                    {
                        'warehouse_id': wh_id,
                        'product_id': pid,
                        'quantity_on_hand': qty,
                        'reorder_level': '5.00',
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(stk_resp.status_code, 200, stk_resp.content)
        return wh_id

    def test_retail_invoice_pdf_and_deal_prefill(self):
        client, ws, _owner = self._signup_workspace(
            slug='kora-retail',
            workspace_name='Kora Retail Ltd',
            email='owner@koraretail.gh',
            business_type='retail_trading',
        )

        acc_resp = self._create_record(
            client,
            ws.slug,
            'account',
            {'name': 'Tema Harbour Logistics', 'city': 'Tema', 'email': 'ap@temaharbour.gh'},
        )
        self.assertEqual(acc_resp.status_code, 201)
        account_id = acc_resp.json()['record']['id']

        con_resp = self._create_record(
            client,
            ws.slug,
            'contact',
            {
                'name': 'Abena Mensah',
                'account_id': account_id,
                'email': 'abena@temaharbour.gh',
            },
        )
        self.assertEqual(con_resp.status_code, 201)
        contact_id = con_resp.json()['record']['id']

        p1_resp = self._create_record(
            client,
            ws.slug,
            'product',
            {'name': 'Solar Inverter 5kVA', 'sku': 'SOL-5KVA', 'unit_price': '4500.00'},
        )
        p2_resp = self._create_record(
            client,
            ws.slug,
            'product',
            {'name': 'Smart POS Terminal', 'sku': 'POS-GH01', 'unit_price': '1200.00'},
        )
        self.assertEqual(p1_resp.status_code, 201)
        self.assertEqual(p2_resp.status_code, 201)
        p1_id = p1_resp.json()['record']['id']
        p2_id = p2_resp.json()['record']['id']
        wh_id = self._setup_warehouse_and_stock(client, ws.slug, [p1_id, p2_id])

        issue_date = date(2026, 11, 20)
        due_date = date(2026, 12, 4)

        # Create a retail invoice with issue date, due date, and two products
        inv_resp = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'account_id': account_id,
                'contact_id': contact_id,
                'issue_date': issue_date.isoformat(),
                'due_date': due_date.isoformat(),
                'notes': 'Deliver to Tema Community 1.',
                'line_items': [
                    {'product_id': p1_id, 'warehouse_id': wh_id, 'quantity': '2', 'unit_price': '4500.00'},
                    {'product_id': p2_id, 'warehouse_id': wh_id, 'quantity': '1', 'unit_price': '1200.00'},
                ],
            },
        )
        self.assertEqual(inv_resp.status_code, 201, inv_resp.content)
        inv = inv_resp.json()['record']
        self.assertEqual(inv['status'], 'Draft')
        self.assertEqual(inv['issue_date'], issue_date.isoformat())
        self.assertEqual(inv['due_date'], due_date.isoformat())
        self.assertEqual(inv['total_amount'], '10200.00')
        self.assertEqual(len(inv['line_items']), 2)

        # Issue and download PDF
        issue_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/'
        )
        self.assertEqual(issue_resp.status_code, 200, issue_resp.content)
        self.assertEqual(issue_resp.json()['record']['status'], 'Issued')

        pdf_resp = client.get(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/pdf/'
        )
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertIn('.pdf', pdf_resp['Content-Disposition'])
        pdf_bytes = pdf_resp.content
        self.assertTrue(pdf_bytes.startswith(b'%PDF-1.4'))
        pdf_text = pdf_bytes.decode('latin-1', errors='replace')
        self.assertIn(inv['invoice_number'], pdf_text)
        self.assertIn('Tema Harbour Logistics', pdf_text)
        self.assertIn(issue_date.isoformat(), pdf_text)
        self.assertIn(due_date.isoformat(), pdf_text)
        self.assertIn('Solar Inverter 5kVA', pdf_text)
        self.assertIn('Smart POS Terminal', pdf_text)
        self.assertIn('10,200.00', pdf_text)
        self.assertIn('Issued', pdf_text)

        # Deal with Product line items -> auto-updates Deal.amount -> creates pre-filled Draft Invoice & Job
        deal_resp = self._create_record(
            client,
            ws.slug,
            'deal',
            {
                'title': 'Harbour POS Rollout',
                'account_id': account_id,
                'contact_id': contact_id,
                'amount': '0.00',
            },
        )
        self.assertEqual(deal_resp.status_code, 201)
        deal_id = deal_resp.json()['record']['id']

        dl1 = self._create_record(
            client,
            ws.slug,
            'line_item',
            {'deal_id': deal_id, 'product_id': p1_id, 'quantity': '1'},
        )
        dl2 = self._create_record(
            client,
            ws.slug,
            'line_item',
            {'deal_id': deal_id, 'product_id': p2_id, 'quantity': '3'},
        )
        self.assertEqual(dl1.status_code, 201)
        self.assertEqual(dl2.status_code, 201)

        deal_obj = Deal.objects.get(pk=deal_id)
        self.assertEqual(deal_obj.amount, Decimal('8100.00'))

        prefill_inv_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/deal/{deal_id}/create-invoice/',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(prefill_inv_resp.status_code, 201, prefill_inv_resp.content)
        prefill_inv = prefill_inv_resp.json()['record']
        self.assertEqual(prefill_inv['status'], 'Draft')
        self.assertEqual(prefill_inv['account_id'], account_id)
        self.assertEqual(prefill_inv['contact_id'], contact_id)
        self.assertEqual(prefill_inv['source_deal_id'], deal_id)
        self.assertEqual(prefill_inv['total_amount'], '8100.00')
        self.assertEqual(len(prefill_inv['line_items']), 2)

        prefill_job_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/deal/{deal_id}/create-job/',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(prefill_job_resp.status_code, 201, prefill_job_resp.content)
        job_rec = prefill_job_resp.json()['record']
        self.assertEqual(job_rec['account_id'], account_id)
        self.assertEqual(job_rec['contact_id'], contact_id)
        self.assertEqual(Job.objects.get(pk=job_rec['id']).source_deal_id, deal_id)

    def test_payments_partial_full_overpayment_reversal_and_void_guard(self):
        client, ws, _owner = self._signup_workspace(
            slug='accra-pay-shop',
            workspace_name='Accra Pay Shop',
            email='owner@accrapay.gh',
        )
        acc_id = self._create_record(
            client, ws.slug, 'account', {'name': 'Osu Minimart'}
        ).json()['record']['id']
        prod_id = self._create_record(
            client,
            ws.slug,
            'product',
            {'name': 'CCTV 8-Channel Kit', 'sku': 'CCTV-8', 'unit_price': '1000.00'},
        ).json()['record']['id']
        wh_id = self._setup_warehouse_and_stock(client, ws.slug, [prod_id])

        inv_resp = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'account_id': acc_id,
                'issue_date': '2026-11-10',
                'due_date': '2026-11-24',
                'line_items': [{'product_id': prod_id, 'warehouse_id': wh_id, 'quantity': '2', 'unit_price': '1000.00'}],
            },
        )
        inv_id = inv_resp.json()['record']['id']

        # Recording payment on Draft is refused
        draft_pay = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv_id,
                'amount': '500.00',
                'payment_date': '2026-11-11',
                'method': 'MTN Mobile Money',
            },
        )
        self.assertEqual(draft_pay.status_code, 409)

        # Issue invoice
        issue_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/issue/'
        )
        self.assertEqual(issue_resp.status_code, 200)

        # Card fields are explicitly refused
        card_pay = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv_id,
                'amount': '500.00',
                'payment_date': '2026-11-11',
                'method': 'Card',
                'card_number': '4242424242424242',
            },
        )
        self.assertEqual(card_pay.status_code, 400)

        # Overpayment above total is refused
        over_pay = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv_id,
                'amount': '2500.00',
                'payment_date': '2026-11-11',
                'method': 'Bank Transfer',
            },
        )
        self.assertEqual(over_pay.status_code, 400)

        # Partial payment -> Partially paid
        p1_resp = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv_id,
                'amount': '750.00',
                'payment_date': '2026-11-11',
                'method': 'MTN Mobile Money',
                'reference': 'MOMO-001',
            },
        )
        self.assertEqual(p1_resp.status_code, 201, p1_resp.content)
        p1_id = p1_resp.json()['record']['id']

        inv_after_p1 = client.get(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/'
        ).json()['record']
        self.assertEqual(inv_after_p1['status'], 'Partially paid')
        self.assertEqual(inv_after_p1['amount_paid'], '750.00')
        self.assertEqual(inv_after_p1['balance_due'], '1250.00')

        # Overpayment above remaining balance (1250.00) is refused
        over_rem = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv_id,
                'amount': '1300.00',
                'payment_date': '2026-11-12',
                'method': 'Cash (GHS)',
            },
        )
        self.assertEqual(over_rem.status_code, 400)

        # Editing amount of Recorded payment is refused
        edit_amt_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/payment/{p1_id}/',
            data=json.dumps({'amount': '800.00'}),
            content_type='application/json',
        )
        self.assertEqual(edit_amt_resp.status_code, 409)

        # Voiding while active payment exists is refused
        void_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/void/'
        )
        self.assertEqual(void_resp.status_code, 409)

        # Second payment meeting remaining balance -> Paid
        p2_resp = self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv_id,
                'amount': '1250.00',
                'payment_date': '2026-11-12',
                'method': 'Bank Transfer',
                'reference': 'ECO-002',
            },
        )
        self.assertEqual(p2_resp.status_code, 201)
        p2_id = p2_resp.json()['record']['id']

        inv_after_p2 = client.get(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/'
        ).json()['record']
        self.assertEqual(inv_after_p2['status'], 'Paid')
        self.assertEqual(inv_after_p2['amount_paid'], '2000.00')
        self.assertEqual(inv_after_p2['balance_due'], '0.00')

        # Reversing p2 reverts status to Partially paid; reversing p1 reverts to Issued, then void succeeds
        rev2 = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/payment/{p2_id}/',
            data=json.dumps({'status': 'Reversed'}),
            content_type='application/json',
        )
        self.assertEqual(rev2.status_code, 200)
        inv_rev2 = client.get(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/'
        ).json()['record']
        self.assertEqual(inv_rev2['status'], 'Partially paid')
        self.assertEqual(inv_rev2['amount_paid'], '750.00')

        rev1 = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/payment/{p1_id}/',
            data=json.dumps({'status': 'Reversed'}),
            content_type='application/json',
        )
        self.assertEqual(rev1.status_code, 200)
        inv_rev1 = client.get(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/'
        ).json()['record']
        self.assertEqual(inv_rev1['status'], 'Issued')
        self.assertEqual(inv_rev1['amount_paid'], '0.00')

        void_ok = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv_id}/void/'
        )
        self.assertEqual(void_ok.status_code, 200)
        self.assertEqual(void_ok.json()['record']['status'], 'Void')

    def test_line_item_locking_and_product_account_deletion_guards(self):
        client, ws, _owner = self._signup_workspace(
            slug='kumasi-merchants',
            workspace_name='Kumasi Merchants',
            email='owner@kumasimerch.gh',
        )
        acc_id = self._create_record(
            client, ws.slug, 'account', {'name': 'Adum Wholesale'}
        ).json()['record']['id']
        prod_issued_id = self._create_record(
            client,
            ws.slug,
            'product',
            {'name': 'Thermal Printer', 'sku': 'PRT-01', 'unit_price': '800.00'},
        ).json()['record']['id']
        prod_draft_only_id = self._create_record(
            client,
            ws.slug,
            'product',
            {'name': 'Receipt Paper Roll', 'sku': 'ROL-01', 'unit_price': '50.00'},
        ).json()['record']['id']
        wh_id = self._setup_warehouse_and_stock(client, ws.slug, [prod_issued_id])

        # Draft invoice with prod_draft_only can have product deleted cleanly (not issued)
        draft_inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'issue_date': '2026-11-10',
                'due_date': '2026-11-24',
                'line_items': [{'product_id': prod_draft_only_id, 'warehouse_id': wh_id, 'quantity': '2'}],
            },
        ).json()['record']
        del_draft_prod = client.delete(
            f'/api/v1/workspaces/{ws.slug}/records/product/{prod_draft_only_id}/'
        )
        self.assertEqual(del_draft_prod.status_code, 200)

        # Issued invoice locks line items and protects Product & Account deletion
        inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'account_id': acc_id,
                'issue_date': '2026-11-10',
                'due_date': '2026-11-24',
                'line_items': [{'product_id': prod_issued_id, 'warehouse_id': wh_id, 'quantity': '2'}],
            },
        ).json()['record']
        line_id = inv['line_items'][0]['id']

        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/').status_code,
            200,
        )

        # Adding, editing, or deleting line items on Issued invoice is refused
        self.assertEqual(
            self._create_record(
                client,
                ws.slug,
                'line_item',
                {'invoice_id': inv['id'], 'product_id': prod_issued_id, 'warehouse_id': wh_id, 'quantity': '1'},
            ).status_code,
            409,
        )
        self.assertEqual(
            client.patch(
                f'/api/v1/workspaces/{ws.slug}/records/line_item/{line_id}/',
                data=json.dumps({'quantity': '5'}),
                content_type='application/json',
            ).status_code,
            409,
        )
        self.assertEqual(
            client.delete(
                f'/api/v1/workspaces/{ws.slug}/records/line_item/{line_id}/'
            ).status_code,
            409,
        )

        # Partially paid & Paid invoices also refuse line item edits
        self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv['id'],
                'amount': '400.00',
                'payment_date': '2026-11-12',
                'method': 'Cash (GHS)',
            },
        )
        self.assertEqual(
            client.patch(
                f'/api/v1/workspaces/{ws.slug}/records/line_item/{line_id}/',
                data=json.dumps({'quantity': '3'}),
                content_type='application/json',
            ).status_code,
            409,
        )

        # Deleting Product or Account referenced by issued/partially paid invoice is refused
        del_prod_resp = client.delete(
            f'/api/v1/workspaces/{ws.slug}/records/product/{prod_issued_id}/'
        )
        self.assertEqual(del_prod_resp.status_code, 409)
        self.assertIn('issued invoice', del_prod_resp.json()['error'].lower())

        del_acc_resp = client.delete(
            f'/api/v1/workspaces/{ws.slug}/records/account/{acc_id}/'
        )
        self.assertEqual(del_acc_resp.status_code, 409)
        self.assertIn('issued invoice', del_acc_resp.json()['error'].lower())

        # Pay in full and confirm line-item edit still refused
        self._create_record(
            client,
            ws.slug,
            'payment',
            {
                'invoice_id': inv['id'],
                'amount': '1200.00',
                'payment_date': '2026-11-13',
                'method': 'Bank Transfer',
            },
        )
        self.assertEqual(
            client.delete(
                f'/api/v1/workspaces/{ws.slug}/records/line_item/{line_id}/'
            ).status_code,
            409,
        )
        # Clean check on draft invoice count
        self.assertTrue(Invoice.objects.filter(pk=draft_inv['id']).exists())

    def test_customizable_invoice_statuses_rename_and_replacement_guard(self):
        client, ws, _owner = self._signup_workspace(
            slug='takoradi-trade',
            workspace_name='Takoradi Trade Co',
            email='owner@takoraditrade.gh',
        )
        prod_id = self._create_record(
            client,
            ws.slug,
            'product',
            {'name': 'Marine Pump', 'sku': 'MP-10', 'unit_price': '3000.00'},
        ).json()['record']['id']
        wh_id = self._setup_warehouse_and_stock(client, ws.slug, [prod_id])

        inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'issue_date': '2026-11-10',
                'due_date': '2026-11-24',
                'line_items': [{'product_id': prod_id, 'warehouse_id': wh_id, 'quantity': '1'}],
            },
        ).json()['record']
        client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/')

        statuses_resp = client.get(f'/api/v1/workspaces/{ws.slug}/invoice-statuses/')
        self.assertEqual(statuses_resp.status_code, 200)
        statuses = statuses_resp.json()['statuses']
        issued_status = next(s for s in statuses if s['category'] == 'issued')
        draft_status = next(s for s in statuses if s['category'] == 'draft')

        # Rename Issued -> Sent and verify existing invoice syncs
        rename_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/invoice-statuses/{issued_status["id"]}/',
            data=json.dumps({'name': 'Sent'}),
            content_type='application/json',
        )
        self.assertEqual(rename_resp.status_code, 200)
        self.assertEqual(Invoice.objects.get(pk=inv['id']).status, 'Sent')

        # Deleting Sent without replacement_status_id is blocked (409)
        del_blocked = client.delete(
            f'/api/v1/workspaces/{ws.slug}/invoice-statuses/{issued_status["id"]}/'
        )
        self.assertEqual(del_blocked.status_code, 409)
        self.assertIn('replacement status', del_blocked.json()['error'].lower())

        # Create a replacement custom status and delete Sent with reassignment
        custom_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/invoice-statuses/',
            data=json.dumps({'name': 'Awaiting Remittance', 'tone': 'indigo', 'category': 'issued'}),
            content_type='application/json',
        )
        self.assertEqual(custom_resp.status_code, 201)
        custom_id = custom_resp.json()['status']['id']

        del_ok = client.delete(
            f'/api/v1/workspaces/{ws.slug}/invoice-statuses/{issued_status["id"]}/',
            data=json.dumps({'replacement_status_id': custom_id}),
            content_type='application/json',
        )
        self.assertEqual(del_ok.status_code, 200)
        self.assertEqual(Invoice.objects.get(pk=inv['id']).status, 'Awaiting Remittance')
        self.assertFalse(InvoiceStatus.objects.filter(pk=issued_status['id']).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='invoice',
                object_id=str(inv['id']),
                field_name='status',
                new_value='Awaiting Remittance',
            ).exists()
        )
        self.assertTrue(InvoiceStatus.objects.filter(pk=draft_status['id']).exists())

    def test_workspace_isolation_and_role_permissions(self):
        c1, ws1, _ = self._signup_workspace(
            slug='alpha-retail',
            workspace_name='Alpha Retail',
            email='owner@alpha.gh',
        )
        c2, ws2, _ = self._signup_workspace(
            slug='beta-retail',
            workspace_name='Beta Retail',
            email='owner@beta.gh',
        )

        p1 = self._create_record(
            c1, ws1.slug, 'product', {'name': 'Alpha Exclusive', 'unit_price': '500.00'}
        ).json()['record']
        wh_id = self._setup_warehouse_and_stock(c1, ws1.slug, [p1['id']])
        inv1 = self._create_record(
            c1,
            ws1.slug,
            'invoice',
            {
                'issue_date': '2026-11-10',
                'due_date': '2026-11-24',
                'line_items': [{'product_id': p1['id'], 'warehouse_id': wh_id, 'quantity': '1'}],
            },
        ).json()['record']

        # Beta cannot view Alpha's invoice or PDF
        self.assertEqual(
            c2.get(f'/api/v1/workspaces/{ws1.slug}/records/invoice/{inv1["id"]}/').status_code,
            404,
        )
        self.assertEqual(
            c2.get(f'/api/v1/workspaces/{ws2.slug}/records/invoice/{inv1["id"]}/').status_code,
            404,
        )
        self.assertEqual(
            c2.get(f'/api/v1/workspaces/{ws2.slug}/records/invoice/{inv1["id"]}/pdf/').status_code,
            404,
        )

        # Hidden total_amount field on role is stripped from invoice & PDF
        restricted_role = Role.objects.create(
            workspace=ws1,
            name='Warehouse Viewer',
            field_rights={
                'invoice': {'total_amount': FIELD_RIGHT_HIDDEN},
            },
        )
        staff = User.objects.create_user(
            email='viewer@alpha.gh',
            workspace=ws1,
            password='StrongPassword123!',
            role=restricted_role,
            email_verified=True,
        )
        staff_client = Client()
        staff_client.post(
            '/api/v1/login/',
            data=json.dumps({'email': staff.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        detail = staff_client.get(
            f'/api/v1/workspaces/{ws1.slug}/records/invoice/{inv1["id"]}/'
        )
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn('total_amount', detail.json()['record'])
        pdf_staff = staff_client.get(
            f'/api/v1/workspaces/{ws1.slug}/records/invoice/{inv1["id"]}/pdf/'
        )
        self.assertEqual(pdf_staff.status_code, 200)
        self.assertNotIn('500.00', pdf_staff.content.decode('latin-1', errors='replace'))

    def test_pack_without_product_or_line_item_supports_invoices(self):
        client, ws, _ = self._signup_workspace(
            slug='cape-academy',
            workspace_name='Cape Academy',
            email='owner@capeacademy.gh',
            business_type='education',
        )
        inv_resp = self._create_record(
            client,
            ws.slug,
            'invoice',
            {
                'issue_date': '2026-11-10',
                'due_date': '2026-11-30',
                'total_amount': '3200.00',
                'notes': 'Term 1 tuition fee',
            },
        )
        self.assertEqual(inv_resp.status_code, 201, inv_resp.content)
        inv = inv_resp.json()['record']
        self.assertEqual(inv['total_amount'], '3200.00')
        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv["id"]}/issue/').status_code,
            200,
        )

    @override_settings(DEBUG=True)
    def test_seed_demo_data_populates_commercial_records_idempotently(self):
        out = io.StringIO()
        call_command('seed_demo_data', '--only', 'retail_trading', stdout=out)
        ws = Workspace.objects.get(slug='demo-retail-trading')
        self.assertGreaterEqual(Product.objects.filter(workspace=ws).count(), 4)
        self.assertGreaterEqual(Invoice.objects.filter(workspace=ws).count(), 4)
        self.assertGreaterEqual(Payment.objects.filter(workspace=ws).count(), 2)
        self.assertGreaterEqual(LineItem.objects.filter(workspace=ws, invoice__isnull=False).count(), 4)
        self.assertGreaterEqual(LineItem.objects.filter(workspace=ws, deal__isnull=False).count(), 2)
        statuses = set(Invoice.objects.filter(workspace=ws).values_list('status', flat=True))
        self.assertTrue({'Draft', 'Issued', 'Partially paid', 'Paid'} <= statuses)

        snap_before = (
            Product.objects.filter(workspace=ws).count(),
            Invoice.objects.filter(workspace=ws).count(),
            Payment.objects.filter(workspace=ws).count(),
            LineItem.objects.filter(workspace=ws).count(),
        )
        call_command('seed_demo_data', '--only', 'retail_trading', stdout=io.StringIO())
        snap_after = (
            Product.objects.filter(workspace=ws).count(),
            Invoice.objects.filter(workspace=ws).count(),
            Payment.objects.filter(workspace=ws).count(),
            LineItem.objects.filter(workspace=ws).count(),
        )
        self.assertEqual(snap_before, snap_after)

    def test_invoice_summary_excludes_draft_and_void_by_default_with_opt_in_toggle(self):
        client, ws, _ = self._signup_workspace(
            slug='kumasi-rec',
            workspace_name='Kumasi Receivables',
            email='owner@kumasirec.gh',
            business_type='education',
        )
        draft_inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {'issue_date': '2026-11-10', 'due_date': '2026-11-30', 'total_amount': '500.00'},
        ).json()['record']
        issued_inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {'issue_date': '2026-11-10', 'due_date': '2026-11-30', 'total_amount': '1000.00'},
        ).json()['record']
        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{issued_inv["id"]}/issue/').status_code,
            200,
        )
        void_inv = self._create_record(
            client,
            ws.slug,
            'invoice',
            {'issue_date': '2026-11-10', 'due_date': '2026-11-30', 'total_amount': '300.00'},
        ).json()['record']
        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{void_inv["id"]}/issue/').status_code,
            200,
        )
        self.assertEqual(
            client.post(f'/api/v1/workspaces/{ws.slug}/records/invoice/{void_inv["id"]}/void/').status_code,
            200,
        )

        rec_res = client.get(f'/api/v1/workspaces/{ws.slug}/records/invoice/')
        self.assertEqual(rec_res.status_code, 200)
        rec_summary = rec_res.json()['summary']
        self.assertFalse(rec_summary['include_draft_void'])
        self.assertEqual(rec_summary['total_invoiced'], '1000.00')
        self.assertEqual(rec_summary['total_outstanding'], '1000.00')
        self.assertEqual(rec_summary['all_total_invoiced'], '1800.00')
        self.assertEqual(draft_inv['total_amount'], '500.00')

        all_res = client.get(f'/api/v1/workspaces/{ws.slug}/records/invoice/?include_draft_void=1')
        self.assertEqual(all_res.status_code, 200)
        all_summary = all_res.json()['summary']
        self.assertTrue(all_summary['include_draft_void'])
        self.assertEqual(all_summary['total_invoiced'], '1800.00')
        self.assertEqual(all_summary['receivable_total_invoiced'], '1000.00')

        dash_res = client.get(f'/api/v1/workspaces/{ws.slug}/dashboard/')
        self.assertEqual(dash_res.status_code, 200)
        dash_inv = dash_res.json()['invoice_summary']
        self.assertEqual(dash_inv['total_invoiced'], '1000.00')
        self.assertEqual(dash_inv['all_total_invoiced'], '1800.00')
