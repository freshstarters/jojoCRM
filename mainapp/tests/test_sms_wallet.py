import hashlib
import hmac
import json
import time
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from mainapp.models import (
    Activity,
    AuditLog,
    Contact,
    Lead,
    SmsMessage,
    SmsWallet,
    SmsWalletTopUp,
    SmsWalletTransaction,
    User,
    Workspace,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.role_service import ensure_workspace_default_roles
from mainapp.tests.helpers import make_mock_urlopen


@override_settings(
    ARKESEL_API_KEY='test-arkesel-key',
    ARKESEL_SMS_BASE_URL='https://sms.arkesel.com',
    ARKESEL_SENDER_ID_REGISTER_URL='',
    ARKESEL_WEBHOOK_SECRET='test-arkesel-webhook-secret',
    ARKESEL_SANDBOX=False,
    PAYSTACK_SECRET_KEY='sk_test_paystack_secret',
    PAYSTACK_PUBLIC_KEY='pk_test_paystack_public',
    PAYSTACK_WEBHOOK_SECRET='whsec_test_paystack',
    SMS_RATE_PER_SEGMENT_GHS='0.20',
    SMS_WALLET_MIN_TOPUP_GHS='5.00',
    SMS_OPT_OUT_TEXT='Reply STOP to opt out.',
)
class S63SmsWalletTests(TestCase):
    def _create_workspace_and_users(
        self,
        *,
        slug: str = 'makola-retail',
        name: str = 'Makola Retail Ltd',
        business_type: str = 'retail_trading',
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

    def _login(self, user: User) -> Client:
        client = Client()
        resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': user.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return client

    def _arkesel_sig(self, raw_body: bytes, secret: str = 'test-arkesel-webhook-secret') -> str:
        digest = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
        return f'v1={digest}'

    def _paystack_sig(self, raw_body: bytes, secret: str = 'whsec_test_paystack') -> str:
        return hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha512).hexdigest()

    def test_unapproved_sender_id_cannot_send_and_staff_cannot_manage_wallet(self):
        ws, owner, staff, _or, _sr = self._create_workspace_and_users()
        owner_client = self._login(owner)
        staff_client = self._login(staff)

        contact = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Akua Mensah',
            phone='0243118801',
            sms_consent=True,
        )
        SmsWallet.objects.create(workspace=ws, balance_ghs=Decimal('25.00'))

        # Staff cannot submit Sender ID or top up
        staff_sender = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/sms-wallet/sender-id/',
            data=json.dumps({'sender_id': 'MAKOLA'}),
            content_type='application/json',
        )
        self.assertEqual(staff_sender.status_code, 403)

        staff_topup = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/sms-wallet/top-ups/',
            data=json.dumps({'amount_ghs': '50.00'}),
            content_type='application/json',
        )
        self.assertEqual(staff_topup.status_code, 403)

        # Sender ID > 11 chars rejected
        too_long = owner_client.post(
            f'/api/v1/workspaces/{ws.slug}/sms-wallet/sender-id/',
            data=json.dumps({'sender_id': 'MAKOLARETAIL'}),
            content_type='application/json',
        )
        self.assertEqual(too_long.status_code, 400)

        # Send blocked when not submitted
        with patch('mainapp.integrations.arkesel.urllib.request.urlopen') as mock_open:
            blocked_1 = owner_client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/send/',
                data=json.dumps({
                    'recipients': [{'object_type': 'contact', 'object_id': contact.id}],
                    'message': 'Weekend sale starts today.',
                }),
                content_type='application/json',
            )
            self.assertEqual(blocked_1.status_code, 409)
            mock_open.assert_not_called()

        # Submit Sender ID -> stays pending, still blocked
        with patch('mainapp.integrations.arkesel.urllib.request.urlopen', side_effect=OSError('offline')):
            sub_resp = owner_client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/sender-id/',
                data=json.dumps({'sender_id': 'MAKOLA'}),
                content_type='application/json',
            )
        self.assertEqual(sub_resp.status_code, 200)
        self.assertEqual(sub_resp.json()['wallet']['sender_status'], 'pending')
        self.assertEqual(sub_resp.json()['wallet']['approved_sender_id'], '')

        with patch('mainapp.integrations.arkesel.urllib.request.urlopen') as mock_open:
            blocked_2 = owner_client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/send/',
                data=json.dumps({
                    'recipients': [{'object_type': 'contact', 'object_id': contact.id}],
                    'message': 'Weekend sale starts today.',
                }),
                content_type='application/json',
            )
            self.assertEqual(blocked_2.status_code, 409)
            mock_open.assert_not_called()

        wallet = SmsWallet.objects.get(workspace=ws)
        self.assertEqual(wallet.balance_ghs, Decimal('25.00'))

    def test_dual_track_sender_id_keeps_approved_active_until_replacement_approved(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login(owner)

        with patch('mainapp.integrations.arkesel.urllib.request.urlopen', side_effect=OSError('offline')):
            client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/sender-id/',
                data=json.dumps({'sender_id': 'MAKOLA'}),
                content_type='application/json',
            )
        call_command('approve_sms_sender_id', ws.slug, stdout=StringIO())

        wallet = SmsWallet.objects.get(workspace=ws)
        self.assertEqual(wallet.approved_sender_id, 'MAKOLA')

        # Submit replacement -> MAKOLA remains approved while MAKOLASHOP is pending
        with patch('mainapp.integrations.arkesel.urllib.request.urlopen', side_effect=OSError('offline')):
            replace_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/sender-id/',
                data=json.dumps({'sender_id': 'MAKOLASHOP'}),
                content_type='application/json',
            )
        self.assertEqual(replace_resp.status_code, 200)
        self.assertEqual(replace_resp.json()['wallet']['approved_sender_id'], 'MAKOLA')
        self.assertEqual(replace_resp.json()['wallet']['pending_sender_id'], 'MAKOLASHOP')
        self.assertEqual(replace_resp.json()['wallet']['pending_sender_id_status'], 'pending')

        # Arkesel webhook approves replacement
        hook_body = json.dumps({
            'event': 'sender_id.approved',
            'workspace_slug': ws.slug,
            'sender_id': 'MAKOLASHOP',
        }).encode('utf-8')
        hook_resp = client.post(
            '/api/v1/webhooks/arkesel/sms/',
            data=hook_body,
            content_type='application/json',
            HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=self._arkesel_sig(hook_body),
        )
        self.assertEqual(hook_resp.status_code, 200)
        wallet.refresh_from_db()
        self.assertEqual(wallet.approved_sender_id, 'MAKOLASHOP')
        self.assertEqual(wallet.pending_sender_id, '')
        self.assertEqual(wallet.pending_sender_id_status, SmsWallet.PENDING_STATUS_NONE)

    def test_paystack_topup_webhook_and_verify_are_idempotent(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login(owner)

        # Below min GHS 5.00 fails validation
        bad_amt = client.post(
            f'/api/v1/workspaces/{ws.slug}/sms-wallet/top-ups/',
            data=json.dumps({'amount_ghs': '2.00'}),
            content_type='application/json',
        )
        self.assertEqual(bad_amt.status_code, 400)

        init_body = json.dumps({
            'status': True,
            'message': 'Authorization URL created',
            'data': {
                'authorization_url': 'https://checkout.paystack.com/test123',
                'access_code': 'acc_test123',
                'reference': 'sms_ref_override_from_paystack',
            },
        }).encode('utf-8')
        with patch('mainapp.integrations.paystack.urllib.request.urlopen', return_value=make_mock_urlopen(init_body)):
            init_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/top-ups/',
                data=json.dumps({'amount_ghs': '50.00', 'channels': ['card', 'mobile_money']}),
                content_type='application/json',
            )
        self.assertEqual(init_resp.status_code, 201, init_resp.content)
        ref = init_resp.json()['reference']
        self.assertEqual(ref, 'sms_ref_override_from_paystack')

        # Invalid Paystack webhook signature fails 401
        webhook_payload = json.dumps({
            'event': 'charge.success',
            'data': {
                'id': 98765,
                'reference': ref,
                'amount': 5000,
                'currency': 'GHS',
                'channel': 'mobile_money',
            },
        }).encode('utf-8')
        bad_sig = client.post(
            '/api/v1/webhooks/paystack/',
            data=webhook_payload,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE='deadbeef',
        )
        self.assertEqual(bad_sig.status_code, 401)

        # Valid Paystack webhook credits wallet once
        ok_hook = client.post(
            '/api/v1/webhooks/paystack/',
            data=webhook_payload,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE=self._paystack_sig(webhook_payload),
        )
        self.assertEqual(ok_hook.status_code, 200)
        self.assertTrue(ok_hook.json()['credited'])

        # Duplicate webhook & redirect verify must be idempotent
        dup_hook = client.post(
            '/api/v1/webhooks/paystack/',
            data=webhook_payload,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE=self._paystack_sig(webhook_payload),
        )
        self.assertEqual(dup_hook.status_code, 200)
        self.assertFalse(dup_hook.json()['credited'])

        verify_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/sms-wallet/top-ups/verify/',
            data=json.dumps({'reference': ref}),
            content_type='application/json',
        )
        self.assertEqual(verify_resp.status_code, 200)
        self.assertFalse(verify_resp.json()['credited'])

        wallet = SmsWallet.objects.get(workspace=ws)
        self.assertEqual(wallet.balance_ghs, Decimal('50.00'))
        self.assertEqual(SmsWalletTransaction.objects.filter(workspace=ws, kind=SmsWalletTransaction.KIND_TOP_UP).count(), 1)
        self.assertEqual(SmsWalletTopUp.objects.get(reference=ref).payment_channel, 'mobile_money')

        # Also verify modern Paystack-Signature header (t=...,v1=whk_...:<hmac_sha512>)
        topup_v2 = SmsWalletTopUp.objects.create(
            workspace=ws,
            wallet=wallet,
            initiated_by=owner,
            reference='sms_v2_sig_test',
            amount_ghs=Decimal('10.00'),
            currency='GHS',
            channels=['card'],
        )
        v2_body = json.dumps({
            'event': 'charge.success',
            'data': {
                'id': 98766,
                'reference': topup_v2.reference,
                'amount': 1000,
                'currency': 'GHS',
                'channel': 'card',
            },
        }).encode('utf-8')
        ts = str(int(time.time()))
        v2_digest = hmac.new(
            b'whsec_test_paystack',
            ts.encode('utf-8') + b'.' + v2_body,
            hashlib.sha512,
        ).hexdigest()
        v2_resp = client.post(
            '/api/v1/webhooks/paystack/',
            data=v2_body,
            content_type='application/json',
            HTTP_PAYSTACK_SIGNATURE=f't={ts},v1=whk_test123:{v2_digest}',
        )
        self.assertEqual(v2_resp.status_code, 200)
        self.assertTrue(v2_resp.json()['credited'])
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance_ghs, Decimal('60.00'))

    def test_consented_charged_unconsented_skipped_opt_out_written_to_audit(self):
        ws, owner, staff, _or, _sr = self._create_workspace_and_users()
        other_ws, other_owner, _other_staff, _oor, _osr = self._create_workspace_and_users(
            slug='kumasi-shop',
            name='Kumasi Shop',
        )
        owner_client = self._login(owner)
        staff_client = self._login(staff)

        SmsWallet.objects.create(
            workspace=ws,
            balance_ghs=Decimal('1.00'),
            approved_sender_id='MAKOLA',
        )
        SmsWallet.objects.create(
            workspace=other_ws,
            balance_ghs=Decimal('10.00'),
            approved_sender_id='KUMASI',
        )

        contact_yes = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Ama Serwaa',
            phone='0243118801',
            sms_consent=True,
        )
        contact_no = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Yaw Mensah',
            phone='0205551234',
            sms_consent=False,
        )
        lead_yes = Lead.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Kojo Boateng',
            phone='+233551234567',
            sms_consent=True,
        )
        # Same phone in another workspace must NOT be touched by ws opt-out webhook
        other_contact = Contact.objects.create(
            workspace=other_ws,
            owner=other_owner,
            created_by=other_owner,
            name='Ama CrossTenant',
            phone='+233243118801',
            sms_consent=True,
        )

        # Update custom opt-out instruction as Owner
        opt_resp = owner_client.patch(
            f'/api/v1/workspaces/{ws.slug}/sms-wallet/settings/',
            data=json.dumps({'opt_out_text': 'Text STOP to 1234 to opt out.'}),
            content_type='application/json',
        )
        self.assertEqual(opt_resp.status_code, 200)

        captured_payloads = []

        def fake_urlopen(req, timeout=15):
            captured_payloads.append(json.loads(req.data.decode('utf-8')))
            idx = len(captured_payloads)
            return make_mock_urlopen(
                json.dumps({'status': 'success', 'data': [{'id': f'ark_msg_{idx}'}]}).encode('utf-8')
            )

        # Send via Staff user to consented Contact + unconsented Contact + consented Lead
        with patch('mainapp.integrations.arkesel.urllib.request.urlopen', side_effect=fake_urlopen):
            send_resp = staff_client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/send/',
                data=json.dumps({
                    'recipients': [
                        {'object_type': 'contact', 'object_id': contact_yes.id},
                        {'object_type': 'contact', 'object_id': contact_no.id},
                        {'object_type': 'lead', 'object_id': lead_yes.id},
                    ],
                    'message': 'New stock has arrived in Accra.',
                }),
                content_type='application/json',
            )

        self.assertEqual(send_resp.status_code, 200, send_resp.content)
        body = send_resp.json()
        self.assertEqual(body['sent_count'], 2)
        self.assertEqual(body['skipped_count'], 1)
        self.assertEqual(body['net_charged_ghs'], '0.40')  # 2 consented * 1 segment * 0.20

        # Verify Arkesel payload used approved sender ID and appended opt-out text
        self.assertEqual(len(captured_payloads), 2)
        self.assertEqual(captured_payloads[0]['sender'], 'MAKOLA')
        self.assertEqual(captured_payloads[0]['recipients'], ['+233243118801'])
        self.assertIn('Text STOP to 1234 to opt out.', captured_payloads[0]['message'])
        self.assertEqual(captured_payloads[1]['recipients'], ['+233551234567'])

        wallet = SmsWallet.objects.get(workspace=ws)
        self.assertEqual(wallet.balance_ghs, Decimal('0.60'))

        # Verify immutable SMS Activity created on Contact and Lead
        sms_act = Activity.objects.get(
            workspace=ws,
            activity_type=Activity.TYPE_SMS,
            target_object_type='contact',
            target_object_id=contact_yes.id,
        )
        self.assertEqual(sms_act.sms_sender_id, 'MAKOLA')
        self.assertEqual(sms_act.sms_cost_ghs, Decimal('0.20'))

        patch_act = owner_client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/activity/{sms_act.id}/',
            data=json.dumps({'summary': 'Tampered'}),
            content_type='application/json',
        )
        self.assertEqual(patch_act.status_code, 400)

        # Arkesel opt-out webhook flips consent on ws Contact only, leaving other_ws untouched
        optout_payload = json.dumps({
            'event': 'opt_out',
            'phone': '0243118801',
            'sender_id': 'MAKOLA',
        }).encode('utf-8')
        # Missing/bad signature fails closed (401)
        bad_optout = owner_client.post(
            '/api/v1/webhooks/arkesel/sms/',
            data=optout_payload,
            content_type='application/json',
            HTTP_X_ARKESEL_WEBHOOK_SIGNATURE='v1=bad',
        )
        self.assertEqual(bad_optout.status_code, 401)

        ok_optout = owner_client.post(
            '/api/v1/webhooks/arkesel/sms/',
            data=optout_payload,
            content_type='application/json',
            HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=self._arkesel_sig(optout_payload),
        )
        self.assertEqual(ok_optout.status_code, 200)
        self.assertEqual(ok_optout.json()['updated_count'], 1)

        contact_yes.refresh_from_db()
        other_contact.refresh_from_db()
        self.assertFalse(contact_yes.sms_consent)
        self.assertTrue(other_contact.sms_consent)

        audit_entry = AuditLog.objects.filter(
            workspace=ws,
            object_type='contact',
            object_id=str(contact_yes.id),
            field_name='sms_consent',
        ).first()
        self.assertIsNotNone(audit_entry)
        self.assertIs(audit_entry.previous_value, True)
        self.assertIs(audit_entry.new_value, False)
        self.assertEqual(audit_entry.actor_kind, AuditLog.ACTOR_KIND_PROVIDER)
        self.assertIn('Arkesel', audit_entry.actor_label)

    def test_insufficient_balance_blocks_send_and_provider_error_refunds(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login(owner)
        SmsWallet.objects.create(
            workspace=ws,
            balance_ghs=Decimal('0.15'),
            approved_sender_id='MAKOLA',
        )
        c1 = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Efua Darko',
            phone='+233241112222',
            sms_consent=True,
        )

        # Balance 0.15 < 0.20 required -> 402, zero calls, zero debit, zero SmsMessage
        with patch('mainapp.integrations.arkesel.urllib.request.urlopen') as mock_open:
            resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/send/',
                data=json.dumps({
                    'recipients': [{'object_type': 'contact', 'object_id': c1.id}],
                    'message': 'Hello Efua',
                }),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 402)
            mock_open.assert_not_called()

        self.assertEqual(SmsWallet.objects.get(workspace=ws).balance_ghs, Decimal('0.15'))
        self.assertEqual(SmsMessage.objects.filter(workspace=ws).count(), 0)
        self.assertEqual(SmsWalletTransaction.objects.filter(workspace=ws).count(), 0)

        # Now fund 0.25 -> total 0.40, simulate Arkesel failure -> debit is explicitly refunded
        SmsWallet.objects.filter(workspace=ws).update(balance_ghs=Decimal('0.40'))
        with patch(
            'mainapp.integrations.arkesel.urllib.request.urlopen',
            side_effect=OSError('Arkesel timeout'),
        ):
            fail_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/send/',
                data=json.dumps({
                    'recipients': [{'object_type': 'contact', 'object_id': c1.id}],
                    'message': 'Hello Efua',
                }),
                content_type='application/json',
            )
        self.assertEqual(fail_resp.status_code, 200)
        fail_data = fail_resp.json()
        self.assertEqual(fail_data['sent_count'], 0)
        self.assertEqual(fail_data['failed_count'], 1)
        self.assertEqual(fail_data['refunded_ghs'], '0.20')
        self.assertEqual(fail_data['net_charged_ghs'], '0.00')
        self.assertEqual(SmsWallet.objects.get(workspace=ws).balance_ghs, Decimal('0.40'))
        self.assertEqual(
            SmsWalletTransaction.objects.filter(workspace=ws, kind=SmsWalletTransaction.KIND_SMS_REFUND).count(),
            1,
        )

    @override_settings(
        ARKESEL_API_KEY='',
        ARKESEL_WEBHOOK_SECRET='',
        PAYSTACK_SECRET_KEY='',
        PAYSTACK_WEBHOOK_SECRET='',
        SMS_RATE_PER_SEGMENT_GHS='',
    )
    def test_missing_keys_and_rate_fail_closed(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login(owner)
        SmsWallet.objects.create(
            workspace=ws,
            balance_ghs=Decimal('10.00'),
            approved_sender_id='MAKOLA',
        )
        c1 = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Kwame Nkrumah',
            phone='+233240000001',
            sms_consent=True,
        )

        self.assertEqual(
            client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/send/',
                data=json.dumps({
                    'recipients': [{'object_type': 'contact', 'object_id': c1.id}],
                    'message': 'Hi',
                }),
                content_type='application/json',
            ).status_code,
            503,
        )
        self.assertEqual(
            client.post(
                f'/api/v1/workspaces/{ws.slug}/sms-wallet/top-ups/',
                data=json.dumps({'amount_ghs': '20.00'}),
                content_type='application/json',
            ).status_code,
            503,
        )
        self.assertEqual(
            client.post(
                '/api/v1/webhooks/paystack/',
                data=b'{}',
                content_type='application/json',
            ).status_code,
            503,
        )
        self.assertEqual(
            client.post(
                '/api/v1/webhooks/arkesel/sms/',
                data=b'{}',
                content_type='application/json',
            ).status_code,
            503,
        )

    def test_resolve_sender_id_review_validates_sender_characters(self):
        from ..helpers.crm_errors import CrmDomainError
        from ..service.sms_wallet_service import resolve_sender_id_review

        ws = Workspace.objects.create(
            name='Validation Studio',
            slug='validation-studio',
            business_type='general_services',
        )
        with self.assertRaises(CrmDomainError) as ctx:
            resolve_sender_id_review(
                ws,
                approved=True,
                sender_id='BAD$ID!',
            )
        self.assertEqual(ctx.exception.status_code, 400)
