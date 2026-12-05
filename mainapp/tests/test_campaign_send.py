import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from mainapp.models import (
    Activity,
    AuditLog,
    Campaign,
    CampaignMember,
    Contact,
    Lead,
    MailboxConnection,
    Role,
    SmsMessage,
    SmsWallet,
    SmsWalletTransaction,
    User,
    Workspace,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.mailbox_service import encrypt_mailbox_token
from mainapp.service.role_service import clone_role_from_source, ensure_workspace_default_roles


class S64CampaignSendTests(TestCase):
    def _create_workspace_and_users(self, *, slug: str = 'makola-retail'):
        ws = Workspace.objects.create(
            name='Makola Retail & Trading',
            slug=slug,
            business_type='retail_trading',
        )
        bt = initialize_workspace_catalog(ws, 'retail_trading')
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

    def _connect_mailbox(self, user: User, workspace: Workspace, *, provider: str = 'google'):
        return MailboxConnection.objects.create(
            user=user,
            workspace=workspace,
            provider=provider,
            mode=MailboxConnection.MODE_SEND_ONLY,
            status=MailboxConnection.STATUS_CONNECTED,
            email=f'sales@{workspace.slug}.example',
            provider_account_id='acct-123',
            granted_scopes='gmail.send',
            encrypted_access_token=encrypt_mailbox_token('access-tok'),
            encrypted_refresh_token=encrypt_mailbox_token('refresh-tok'),
            token_expires_at=timezone.now() + timedelta(hours=1),
        )

    def test_bulk_add_to_campaign_from_contacts_and_leads_respects_permissions_and_duplicates(self):
        ws, owner, staff, _or, staff_role = self._create_workspace_and_users()
        c1 = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Akua One', email='akua1@makola.gh', phone='+233241111111', sms_consent=True,
        )
        c2 = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Akua Two', email='akua2@makola.gh', phone='+233242222222', sms_consent=True,
        )
        c_private = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            visibility=Contact.VISIBILITY_OWNER,
            name='Private Contact', email='priv@makola.gh',
        )
        l1 = Lead.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Lead One', company='Accra Mart', email='lead1@makola.gh',
            phone='+233243333333', sms_consent=True,
        )

        cmp = Campaign.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Weekend Promo', channel='email', status='Draft',
            start_date=date.today(), end_date=date.today() + timedelta(days=7),
            subject='Promo', message_body='Hello!',
        )
        CampaignMember.objects.create(
            workspace=ws, campaign=cmp, member_type='contact', contact=c1, added_by=owner,
        )
        cancelled_cmp = Campaign.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Cancelled Promo', channel='email', status='Cancelled',
            start_date=date.today(), end_date=date.today() + timedelta(days=7),
        )

        # Staff with contact.read + campaign.update (but NO contact.update) can enroll visible contacts
        enroller_role = clone_role_from_source(
            workspace=ws,
            source_role=staff_role,
            name='Campaign Enroller',
        )
        enroller_role.object_rights['contact'] = {
            'read': True, 'create': False, 'update': False, 'delete': False,
        }
        enroller_role.object_rights['campaign'] = {
            'read': True, 'create': True, 'update': True, 'delete': False,
        }
        enroller_role.save(update_fields=['object_rights'])
        staff.role = enroller_role
        staff.save(update_fields=['role'])

        staff_client = self._login(staff)

        # Enroll c1 (duplicate), c2 (new), and c_private (invisible -> skipped)
        resp = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/bulk-action/',
            data=json.dumps({
                'action': 'add_to_campaign',
                'record_ids': [c1.id, c2.id, c_private.id],
                'payload': {'campaign_id': cmp.id},
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body['added_count'], 1)
        self.assertEqual(body['already_member_count'], 1)
        self.assertEqual(body['skipped_count'], 1)
        self.assertEqual(CampaignMember.objects.filter(campaign=cmp).count(), 2)

        # Enroll Lead via lead bulk action
        owner_client = self._login(owner)
        lead_resp = owner_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/lead/bulk-action/',
            data=json.dumps({
                'action': 'add_to_campaign',
                'record_ids': [l1.id],
                'payload': {'campaign_id': cmp.id},
            }),
            content_type='application/json',
        )
        self.assertEqual(lead_resp.status_code, 200, lead_resp.content)
        self.assertEqual(lead_resp.json()['added_count'], 1)

        # Reject Cancelled campaign with 409
        bad_resp = owner_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/bulk-action/',
            data=json.dumps({
                'action': 'add_to_campaign',
                'record_ids': [c2.id],
                'payload': {'campaign_id': cancelled_cmp.id},
            }),
            content_type='application/json',
        )
        self.assertEqual(bad_resp.status_code, 409)

        # Staff without campaign.update is rejected with 403
        no_cmp_role = clone_role_from_source(
            workspace=ws,
            source_role=staff_role,
            name='Read Only Staff',
        )
        no_cmp_role.object_rights['campaign'] = {
            'read': True, 'create': False, 'update': False, 'delete': False,
        }
        no_cmp_role.save(update_fields=['object_rights'])
        staff.role = no_cmp_role
        staff.save(update_fields=['role'])

        denied = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/bulk-action/',
            data=json.dumps({
                'action': 'add_to_campaign',
                'record_ids': [c2.id],
                'payload': {'campaign_id': cmp.id},
            }),
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)

    @override_settings(GOOGLE_MAILBOX_CLIENT_ID='g-id', GOOGLE_MAILBOX_CLIENT_SECRET='g-sec')
    def test_email_campaign_send_logs_activities_deduplicates_and_skips_missing_email(self):
        ws, owner, staff, _or, staff_role = self._create_workspace_and_users()
        self._connect_mailbox(owner, ws, provider='google')

        c1 = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Esi One', email='esi@makola.gh',
        )
        l_dup = Lead.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Esi Duplicate', email='ESI@makola.gh',
        )
        c_no_email = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='No Email Contact', email='',
        )
        c_hidden = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            visibility=Contact.VISIBILITY_OWNER,
            name='Owner Only Contact', email='hidden@makola.gh',
        )

        cmp = Campaign.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Email Blast', channel='email', status='Planned',
            start_date=date.today(), end_date=date.today() + timedelta(days=5),
            subject='New Arrivals', message_body='Fresh stock is in.',
        )
        m1 = CampaignMember.objects.create(workspace=ws, campaign=cmp, member_type='contact', contact=c1)
        m_dup = CampaignMember.objects.create(workspace=ws, campaign=cmp, member_type='lead', lead=l_dup)
        m_missing = CampaignMember.objects.create(workspace=ws, campaign=cmp, member_type='contact', contact=c_no_email)
        m_hidden = CampaignMember.objects.create(workspace=ws, campaign=cmp, member_type='contact', contact=c_hidden)

        # Grant staff campaign.update + activity.create so we also test silent skip of hidden member
        self._connect_mailbox(staff, ws, provider='google')
        staff_role.object_rights['campaign'] = {'read': True, 'create': True, 'update': True, 'delete': False}
        staff_role.object_rights['activity'] = {'read': True, 'create': True, 'update': True, 'delete': False}
        staff_role.save(update_fields=['object_rights'])

        client = self._login(staff)

        with patch('mainapp.service.campaign_service.send_mailbox_email', return_value='msg-ext-1') as mock_send:
            preview = client.get(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp.id}/send-preview/')
            self.assertEqual(preview.status_code, 200, preview.content)
            pdata = preview.json()
            self.assertTrue(pdata['can_send'])
            self.assertEqual(pdata['visible_member_count'], 3)
            self.assertEqual(pdata['eligible_count'], 1)
            self.assertEqual(pdata['skipped_missing_email_count'], 1)
            self.assertEqual(pdata['skipped_duplicate_email_count'], 1)

            resp = client.post(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp.id}/send/')
            self.assertEqual(resp.status_code, 200, resp.content)
            mock_send.assert_called_once()

        cmp.refresh_from_db()
        self.assertEqual(cmp.status, Campaign.STATUS_SENT)
        self.assertIsNotNone(cmp.sent_at)
        self.assertIsNone(cmp.sending_started_at)
        self.assertEqual(cmp.send_summary['sent_count'], 1)
        self.assertEqual(cmp.send_summary['skipped_count'], 2)

        m1.refresh_from_db()
        m_dup.refresh_from_db()
        m_missing.refresh_from_db()
        m_hidden.refresh_from_db()
        self.assertEqual(m1.delivery_status, CampaignMember.DELIVERY_SENT)
        self.assertIsNotNone(m1.activity_id)
        self.assertEqual(m_dup.delivery_status, CampaignMember.DELIVERY_SKIPPED)
        self.assertEqual(m_missing.delivery_status, CampaignMember.DELIVERY_SKIPPED)
        self.assertEqual(m_hidden.delivery_status, CampaignMember.DELIVERY_PENDING)

        act = Activity.objects.get(pk=m1.activity_id)
        self.assertEqual(act.activity_type, Activity.TYPE_EMAIL)
        self.assertEqual(act.target_object_type, 'contact')
        self.assertEqual(act.target_object_id, c1.id)

        # Second send is rejected with 409
        again = client.post(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp.id}/send/')
        self.assertEqual(again.status_code, 409)

    @override_settings(
        ARKESEL_API_KEY='ark-test-key',
        SMS_RATE_PER_SEGMENT_GHS='0.20',
    )
    def test_sms_campaign_enforces_sender_id_consent_wallet_balance_and_debits(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        wallet = SmsWallet.objects.create(
            workspace=ws,
            balance_ghs=Decimal('0.10'),
            approved_sender_id='',
        )
        c_consented = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Consented', phone='0243118801', sms_consent=True,
        )
        c_no_consent = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='No Consent', phone='0243118802', sms_consent=False,
        )
        cmp = Campaign.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='SMS Restock', channel='sms', status='Draft',
            start_date=date.today(), end_date=date.today() + timedelta(days=3),
            message_body='New stock arrived in Accra.',
        )
        m_yes = CampaignMember.objects.create(workspace=ws, campaign=cmp, member_type='contact', contact=c_consented)
        m_no = CampaignMember.objects.create(workspace=ws, campaign=cmp, member_type='contact', contact=c_no_consent)

        client = self._login(owner)

        # 1. Unapproved sender ID blocks send (409)
        r_no_sender = client.post(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp.id}/send/')
        self.assertEqual(r_no_sender.status_code, 409)

        # Approve sender ID, but balance (0.10) < 0.20 -> blocks with 402 and zero debit
        wallet.approved_sender_id = 'MAKOLA'
        wallet.save(update_fields=['approved_sender_id'])

        with patch('mainapp.service.sms_wallet_service.send_arkesel_sms') as mock_arkesel:
            r_low_bal = client.post(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp.id}/send/')
            self.assertEqual(r_low_bal.status_code, 402)
            mock_arkesel.assert_not_called()

        wallet.refresh_from_db()
        cmp.refresh_from_db()
        self.assertEqual(wallet.balance_ghs, Decimal('0.10'))
        self.assertEqual(cmp.status, Campaign.STATUS_DRAFT)
        self.assertIsNone(cmp.sending_started_at)
        self.assertEqual(SmsWalletTransaction.objects.filter(workspace=ws).count(), 0)

        # 2. Top up wallet to GHS 1.00 and send -> consented charged 0.20, unconsented skipped
        wallet.balance_ghs = Decimal('1.00')
        wallet.save(update_fields=['balance_ghs'])

        with patch(
            'mainapp.service.sms_wallet_service.send_arkesel_sms',
            return_value={'provider_message_id': 'ark-msg-99'},
        ) as mock_arkesel:
            r_ok = client.post(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp.id}/send/')
            self.assertEqual(r_ok.status_code, 200, r_ok.content)
            mock_arkesel.assert_called_once()

        wallet.refresh_from_db()
        cmp.refresh_from_db()
        m_yes.refresh_from_db()
        m_no.refresh_from_db()

        self.assertEqual(wallet.balance_ghs, Decimal('0.80'))
        self.assertEqual(cmp.status, Campaign.STATUS_SENT)
        self.assertEqual(cmp.send_summary['sent_count'], 1)
        self.assertEqual(cmp.send_summary['skipped_count'], 1)
        self.assertEqual(m_yes.delivery_status, CampaignMember.DELIVERY_SENT)
        self.assertIsNotNone(m_yes.activity_id)
        self.assertEqual(m_no.delivery_status, CampaignMember.DELIVERY_SKIPPED)
        self.assertEqual(
            SmsMessage.objects.filter(campaign=cmp, status=SmsMessage.STATUS_SENT).count(),
            1,
        )
        self.assertEqual(
            SmsMessage.objects.filter(campaign=cmp, status=SmsMessage.STATUS_SKIPPED_NO_CONSENT).count(),
            1,
        )

    def test_call_campaign_creates_call_activities_for_campaign_owner_and_sends_nothing(self):
        ws, owner, staff, _or, _sr = self._create_workspace_and_users()
        c1 = Contact.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Call Contact', email='call1@makola.gh', phone='+233245550001',
        )
        l1 = Lead.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            name='Call Lead', email='call2@makola.gh', phone='+233245550002',
        )

        client = self._login(owner)
        end_d = date.today() + timedelta(days=4)
        create_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/',
            data=json.dumps({
                'name': 'VIP Follow-up Calls',
                'channel': 'call',
                'status': 'Planned',
                'owner_id': staff.id,
                'start_date': date.today().isoformat(),
                'end_date': end_d.isoformat(),
                'message_body': 'Confirm wholesale Q4 order.',
                'members': [
                    {'member_type': 'contact', 'target_id': c1.id},
                    {'member_type': 'lead', 'target_id': l1.id},
                ],
            }),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.content)
        cmp_id = create_resp.json()['record']['id']

        with (
            patch('mainapp.service.campaign_service.send_mailbox_email') as mock_mail,
            patch('mainapp.service.sms_wallet_service.send_arkesel_sms') as mock_sms,
        ):
            send_resp = client.post(f'/api/v1/workspaces/{ws.slug}/records/campaign/{cmp_id}/send/')
            self.assertEqual(send_resp.status_code, 200, send_resp.content)
            mock_mail.assert_not_called()
            mock_sms.assert_not_called()

        cmp = Campaign.objects.get(pk=cmp_id)
        self.assertEqual(cmp.status, Campaign.STATUS_SENT)
        self.assertEqual(cmp.owner_id, staff.id)
        self.assertEqual(cmp.send_summary['activity_count'], 2)

        calls = Activity.objects.filter(workspace=ws, activity_type=Activity.TYPE_CALL)
        self.assertEqual(calls.count(), 2)
        for act in calls:
            self.assertEqual(act.assignee_id, staff.id)
            self.assertEqual(act.owner_id, staff.id)
            self.assertFalse(act.is_completed)
            self.assertIsNotNone(act.due_at)
            self.assertIn('VIP Follow-up Calls', act.summary)

        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws, object_type='campaign', object_id=cmp.id, new_value=Campaign.STATUS_SENT,
            ).exists()
        )
