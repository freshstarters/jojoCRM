import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase, override_settings

from mainapp.models import (
    Account,
    Contact,
    Contract,
    FileAttachment,
    LineItem,
    Policy,
    Product,
    User,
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
class ContractAndPolicyPdfTests(TestCase):
    def _signup_workspace(self, *, slug='s43-pdf-ws', email='pdf@s43.example') -> tuple[Client, Workspace, User]:
        client = Client()
        with patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')),
        ):
            resp = client.post(
                '/api/v1/signup/',
                data=json.dumps(
                    {
                        'workspace_name': 'Kora Commercial Partners',
                        'privacy_terms_accepted': True,
                        'slug': slug,
                        'business_type': 'financial_services',
                        'email': email,
                        'password': 'StrongPassword123!',
                    }
                ),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 201)
        ws = Workspace.objects.get(slug=slug)
        user = User.objects.get(email=email)
        user.email_verified = True
        user.save(update_fields=['email_verified'])
        client.force_login(user)
        # Ensure contract table is enabled for testing both Contract and Policy
        client.post(
            f'/api/v1/workspaces/{ws.slug}/packs/',
            data=json.dumps({'pack_key': 'general_services', 'enable': True}),
            content_type='application/json',
        )
        return client, ws, user

    def test_contract_pdf_export_and_save_to_files(self):
        client, ws, user = self._signup_workspace(slug='s43-ctr-pdf', email='ctrpdf@s43.example')
        account = Account.objects.create(workspace=ws, owner=user, created_by=user, name='Tema Port Authority')
        contact = Contact.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            account=account,
            name='Kwame Mensah',
            email='kwame@temaport.gh',
        )
        product = Product.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            name='Annual Fleet Maintenance',
            sku='SVC-FLEET-01',
            unit_price=Decimal('15000.00'),
        )
        contract = Contract.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            title='2026 Fleet Maintenance SLA',
            account=account,
            contact=contact,
            status=Contract.STATUS_ACTIVE,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            renewal_date=date(2026, 11, 15),
            value=Decimal('30000.00'),
            notes='Includes quarterly preventive servicing.',
        )
        LineItem.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            contract=contract,
            product=product,
            product_name=product.name,
            product_sku=product.sku,
            quantity=Decimal('2.00'),
            unit_price=Decimal('15000.00'),
            line_total=Decimal('30000.00'),
            position=1,
        )

        pdf_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/contract/{contract.id}/pdf/')
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-1.4'))
        self.assertIn(b'2026 Fleet Maintenance SLA', pdf_resp.content)
        self.assertIn(b'Tema Port Authority', pdf_resp.content)
        self.assertIn(b'GHS 30,000.00', pdf_resp.content)
        self.assertIn(b'Annual Fleet Maintenance', pdf_resp.content)

        # Save to Files
        stored = {}

        def fake_put(key, data, content_type='application/octet-stream'):
            stored[key] = (bytes(data), content_type)

        with patch('mainapp.service.file_service.put_object', side_effect=fake_put):
            save_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/contract/{contract.id}/save-pdf-to-files/'
            )
        self.assertEqual(save_resp.status_code, 201)
        self.assertEqual(len(stored), 1)
        self.assertEqual(
            FileAttachment.objects.filter(
                workspace=ws, target_object_type='contract', target_object_id=contract.id
            ).count(),
            1,
        )

    def test_policy_schedule_fields_pdf_and_zero_bank_kyc_guard(self):
        client, ws, user = self._signup_workspace(slug='s43-pol-pdf', email='polpdf@s43.example')
        account = Account.objects.create(workspace=ws, owner=user, created_by=user, name='Osu Retail Group')
        contact = Contact.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            account=account,
            name='Abena Boateng',
            email='abena@osuretail.gh',
        )
        product = Product.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            name='Commercial Fire & Theft Cover',
            sku='INS-FIRE-01',
            unit_price=Decimal('4500.00'),
        )

        # Bank / KYC fields must still be rejected
        bad_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps(
                {
                    'product_id': product.id,
                    'account_id': account.id,
                    'premium': '4500.00',
                    'renewal_date': (date.today() + timedelta(days=30)).isoformat(),
                    'bank_account_number': '1234567890',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(bad_resp.status_code, 400)

        # Create Policy with schedule/certificate fields
        create_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/policy/',
            data=json.dumps(
                {
                    'policy_number': 'POL-GH-2026-008',
                    'title': 'Osu Flagship Warehouse Cover',
                    'product_id': product.id,
                    'carrier': 'Star Assurance Ghana',
                    'account_id': account.id,
                    'contact_id': contact.id,
                    'premium': '4500.00',
                    'billing_frequency': 'Annual',
                    'coverage_amount': '250000.00',
                    'effective_date': '2026-01-01',
                    'expiry_date': '2026-12-31',
                    'renewal_date': '2026-12-15',
                    'status': Policy.STATUS_ACTIVE,
                    'beneficiary_summary': 'Osu Retail Group (Primary Insured)',
                    'claims_notes': '24h incident hotline: +233-30-000-0000',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 201)
        policy_id = create_resp.json()['record']['id']

        pdf_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/policy/{policy_id}/pdf/')
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-1.4'))
        self.assertIn(b'POL-GH-2026-008', pdf_resp.content)
        self.assertIn(b'Star Assurance Ghana', pdf_resp.content)
        self.assertIn(b'GHS 250,000.00', pdf_resp.content)
        self.assertIn(b'Osu Retail Group \\(Primary Insured\\)', pdf_resp.content)
