import json
from datetime import date, timedelta
from decimal import Decimal

from django.test import Client, TestCase

from mainapp.models import (
    Account,
    Activity,
    Contact,
    Policy,
    Product,
    Role,
    User,
    Workspace,
    WorkspaceTable,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.demo_seed_service import seed_demo_workspaces
from mainapp.service.role_service import clone_role_from_source, ensure_workspace_default_roles


class S35PolicyTests(TestCase):
    def _create_workspace_and_users(
        self,
        *,
        slug: str = 'accra-finance',
        name: str = 'Accra Capital Partners',
        business_type: str = 'financial_services',
    ):
        ws = Workspace.objects.create(
            name=name,
            slug=slug,
            business_type=business_type,
        )
        bt = initialize_workspace_catalog(ws, business_type)
        ws.business_type_label = bt.label
        ws.contact_label = bt.default_contact_label
        ws.save(update_fields=['business_type_label', 'contact_label'])

        owner_role, staff_role = ensure_workspace_default_roles(ws)
        owner = User.objects.create_user(
            email=f'owner@{slug}.example',
            password='StrongPassword123!',
            workspace=ws,
            role=owner_role,
            email_verified=True,
        )
        staff = User.objects.create_user(
            email=f'staff@{slug}.example',
            password='StrongPassword123!',
            workspace=ws,
            role=staff_role,
            email_verified=True,
        )
        return ws, owner, staff, owner_role, staff_role

    def _login_client(self, user: User) -> Client:
        client = Client()
        resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': user.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return client

    def test_financial_services_policy_crud_filters_and_linked_records(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login_client(owner)

        account = Account.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Kumasi Credit Union',
            city='Kumasi',
        )
        contact = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            account=account,
            name='Efua Owusu',
            email='efua@kumasi.example',
        )
        other_account = Account.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Harbour Brokers',
        )
        other_contact = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            account=other_account,
            name='Kofi Mensah',
        )
        product = Product.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='SME Advisory Retainer',
            sku='FIN-ADV01',
            unit_price=Decimal('4500.00'),
        )

        renewal_iso = (date.today() + timedelta(days=120)).isoformat()

        # 1. Create Policy linked to Product, Account, and Contact
        create_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps(
                {
                    'product_id': product.id,
                    'account_id': account.id,
                    'contact_id': contact.id,
                    'premium': '4500.00',
                    'status': 'Active',
                    'renewal_date': renewal_iso,
                    'notes': 'Annual advisory policy.',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.content)
        pol = create_resp.json()['record']
        self.assertEqual(pol['record_code'], f'POL-{pol["id"]}')
        self.assertEqual(pol['product_id'], product.id)
        self.assertEqual(pol['product_name'], 'SME Advisory Retainer')
        self.assertEqual(pol['product_sku'], 'FIN-ADV01')
        self.assertEqual(pol['account_id'], account.id)
        self.assertEqual(pol['contact_id'], contact.id)
        self.assertEqual(pol['premium'], '4500.00')
        self.assertEqual(pol['status'], 'Active')
        self.assertEqual(pol['renewal_date'], renewal_iso)
        self.assertNotIn('bank_account', pol)
        self.assertNotIn('kyc', pol)

        # 2. Create bespoke Policy with product_name only and Contact only (using 'renewal' alias)
        bespoke_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policies/',
            data=json.dumps(
                {
                    'product_name': 'Motor Comprehensive Cover',
                    'contact_id': other_contact.id,
                    'premium': '1850.50',
                    'status': 'Pending Renewal',
                    'renewal': renewal_iso,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(bespoke_resp.status_code, 201, bespoke_resp.content)
        bespoke = bespoke_resp.json()['record']
        self.assertEqual(bespoke['product_name'], 'Motor Comprehensive Cover')
        # Account auto-fills from Contact when Contact belongs to an Account
        self.assertEqual(bespoke['account_id'], other_account.id)
        self.assertEqual(bespoke['status'], 'Pending Renewal')

        # 3. Require at least Account or Contact
        no_link_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps(
                {
                    'product_name': 'Orphan Policy',
                    'premium': '500.00',
                    'renewal_date': renewal_iso,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(no_link_resp.status_code, 400)

        # 4. Reject mismatched Account + Contact
        mismatch_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps(
                {
                    'product_name': 'Mismatch Policy',
                    'account_id': account.id,
                    'contact_id': other_contact.id,
                    'premium': '500.00',
                    'renewal_date': renewal_iso,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(mismatch_resp.status_code, 400)

        # 5. List & filter
        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/policy/?status=Active')
        self.assertEqual(list_resp.status_code, 200)
        list_data = list_resp.json()
        self.assertEqual(list_data['total_count'], 1)
        self.assertEqual(list_data['summary']['active_premium'], '4500.00')

        # 6. Update & Activity
        patch_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/policy/{pol["id"]}/',
            data=json.dumps({'status': 'Pending Renewal', 'premium': '4750.00'}),
            content_type='application/json',
        )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.content)
        self.assertEqual(patch_resp.json()['record']['status'], 'Pending Renewal')
        self.assertEqual(patch_resp.json()['record']['premium'], '4750.00')

        act_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/{pol["id"]}/activities/',
            data=json.dumps({'activity_type': 'note', 'summary': 'Sent renewal reminder'}),
            content_type='application/json',
        )
        self.assertEqual(act_resp.status_code, 201, act_resp.content)

        # 7. Bidirectional linked_records on Account, Contact, Product, and Policy
        acc_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/').json()['record']
        self.assertEqual(len(acc_detail['linked_records']['policies']), 1)
        con_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/{contact.id}/').json()['record']
        self.assertEqual(len(con_detail['linked_records']['policies']), 1)
        prod_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/product/{product.id}/').json()['record']
        self.assertEqual(len(prod_detail['linked_records']['policies']), 1)

        # 8. Delete Policy cleans up activities
        del_resp = client.delete(f'/api/v1/workspaces/{ws.slug}/records/policy/{pol["id"]}/')
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(
            Activity.objects.filter(
                workspace=ws, target_object_type='policy', target_object_id=pol['id']
            ).exists()
        )

    def test_refuses_bank_account_and_kyc_fields(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login_client(owner)
        account = Account.objects.create(workspace=ws, owner=owner, created_by=owner, name='Accra Corp')
        renewal_iso = (date.today() + timedelta(days=90)).isoformat()

        for forbidden_key in ('bank_account_number', 'iban', 'kyc_document', 'ghana_card_number'):
            resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/policy/',
                data=json.dumps(
                    {
                        'product_name': 'Life Cover',
                        'account_id': account.id,
                        'premium': '1200.00',
                        'renewal_date': renewal_iso,
                        forbidden_key: 'SENSITIVE-VALUE',
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 400, f'{forbidden_key} should be rejected')

        created = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps(
                {
                    'product_name': 'Life Cover',
                    'account_id': account.id,
                    'premium': '1200.00',
                    'renewal_date': renewal_iso,
                }
            ),
            content_type='application/json',
        ).json()['record']

        patch_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/policy/{created["id"]}/',
            data=json.dumps({'kyc_file': 'id.pdf'}),
            content_type='application/json',
        )
        self.assertEqual(patch_resp.status_code, 400)

    def test_retail_and_trading_excludes_policy(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users(
            slug='accra-retail',
            name='Accra Retail Mart',
            business_type='retail_trading',
        )
        self.assertFalse(
            WorkspaceTable.objects.filter(workspace=ws, object_key='policy', is_enabled=True).exists()
        )
        client = self._login_client(owner)

        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/policy/')
        self.assertEqual(list_resp.status_code, 404)

        create_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps({'product_name': 'Test', 'premium': '100.00', 'renewal_date': '2027-01-01'}),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 404)

        summaries = seed_demo_workspaces(
            only_packs=['retail_trading'],
            force=True,
            password='DemoPassword123!',
            dev_password='DevPassword1234!',
        )
        retail_demo = Workspace.objects.get(slug=summaries[0].workspace_slug)
        self.assertEqual(Policy.objects.filter(workspace=retail_demo).count(), 0)
        self.assertEqual(Policy.objects.filter(workspace=ws).count(), 0)

    def test_delete_guards_and_table_disable_protection(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login_client(owner)

        account = Account.objects.create(workspace=ws, owner=owner, created_by=owner, name='Guard Account')
        contact = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner, account=account, name='Guard Contact'
        )
        product = Product.objects.create(
            workspace=ws, owner=owner, created_by=owner, name='Guard Product', unit_price=Decimal('900.00')
        )
        Policy.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            product=product,
            product_name=product.name,
            account=account,
            contact=contact,
            premium=Decimal('900.00'),
            renewal_date=date.today() + timedelta(days=60),
        )

        self.assertEqual(
            client.delete(f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/').status_code,
            409,
        )
        self.assertEqual(
            client.delete(f'/api/v1/workspaces/{ws.slug}/records/contact/{contact.id}/').status_code,
            409,
        )
        self.assertEqual(
            client.delete(f'/api/v1/workspaces/{ws.slug}/records/product/{product.id}/').status_code,
            409,
        )

        # Disabling policy table in Settings -> Packs must fail with 409 while records exist
        pack_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/tables/policy/',
            data=json.dumps({'is_enabled': False}),
            content_type='application/json',
        )
        self.assertEqual(pack_resp.status_code, 409)

    def test_roles_sharing_search_audit_and_demo_seed(self):
        summaries = seed_demo_workspaces(
            only_packs=['financial_services'],
            force=True,
            password='DemoPassword123!',
            dev_password='DevPassword1234!',
        )
        pack_summaries = [s for s in summaries if s.workspace_slug != 'demo-platform-dev']
        self.assertEqual(len(pack_summaries), 1)
        ws = Workspace.objects.get(slug=pack_summaries[0].workspace_slug)
        owner = User.objects.get(email=pack_summaries[0].owner_email)
        staff = User.objects.get(email=pack_summaries[0].staff_email)
        staff_role = staff.role
        seeded_pol = Policy.objects.filter(workspace=ws).first()
        self.assertIsNotNone(seeded_pol)
        self.assertGreater(pack_summaries[0].extension_counts.get('sprint3_commercial', {}).get('policies', 0), 0)

        # Owner global search finds POL-<id>
        owner_client = Client()
        login_resp = owner_client.post(
            '/api/v1/login/',
            data=json.dumps({'email': owner.email, 'password': 'DemoPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(login_resp.status_code, 200, login_resp.content)
        search_resp = owner_client.get(
            f'/api/v1/workspaces/{ws.slug}/search/?q=POL-{seeded_pol.id}'
        )
        self.assertEqual(search_resp.status_code, 200)
        results = search_resp.json()['results']
        self.assertTrue(any(r['object_type'] == 'policy' and r['id'] == seeded_pol.id for r in results))

        # Audit log includes policy
        audit_resp = owner_client.get(
            f'/api/v1/workspaces/{ws.slug}/records/policy/{seeded_pol.id}/audit/'
        )
        self.assertEqual(audit_resp.status_code, 200)
        self.assertGreaterEqual(len(audit_resp.json()['results']), 1)

        # Starter Financial services "Client Support Desk" role is read-only on policy
        support_role = Role.objects.get(workspace=ws, name='Client Support Desk')
        staff.role = support_role
        staff.save(update_fields=['role'])
        staff_client = Client()
        staff_login = staff_client.post(
            '/api/v1/login/',
            data=json.dumps({'email': staff.email, 'password': 'DemoPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(staff_login.status_code, 200, staff_login.content)

        self.assertEqual(
            staff_client.get(f'/api/v1/workspaces/{ws.slug}/records/policy/').status_code,
            200,
        )
        self.assertEqual(
            staff_client.post(
                f'/api/v1/workspaces/{ws.slug}/records/policy/',
                data=json.dumps({'product_name': 'Blocked', 'premium': '100.00', 'renewal_date': '2027-01-01'}),
                content_type='application/json',
            ).status_code,
            403,
        )

        # Cloned role with hidden premium hides premium in API response
        hidden_role = clone_role_from_source(
            ws,
            name='Policy Viewer',
            description='Hides premium',
            source_role=staff_role,
        )
        hidden_role.field_rights = {'policy': {'premium': 'hidden'}}
        hidden_role.save(update_fields=['field_rights'])
        staff.role = hidden_role
        staff.save(update_fields=['role'])

        detail_resp = staff_client.get(
            f'/api/v1/workspaces/{ws.slug}/records/policy/{seeded_pol.id}/'
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertNotIn('premium', detail_resp.json()['record'])
