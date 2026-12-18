import json
from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.test import Client, TestCase

from mainapp.models import (
    Activity,
    AuditLog,
    Campaign,
    CampaignMember,
    Contact,
    Lead,
    Role,
    User,
    Workspace,
    WorkspaceTable,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.demo_seed_service import seed_demo_workspaces
from mainapp.service.role_service import clone_role_from_source, ensure_workspace_default_roles


class S42CampaignTests(TestCase):
    def _create_workspace_and_users(
        self,
        *,
        slug: str = 'osu-retail',
        name: str = 'Osu Market & Trading Co.',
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

    def _login_client(self, user: User) -> Client:
        client = Client()
        resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': user.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return client

    def test_retail_saves_all_three_channels_without_sending_or_creating_call_activities(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login_client(owner)

        contact_consented = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Akua Appiah',
            email='akua@makola.gh',
            phone='+233243118801',
            sms_consent=True,
        )
        contact_unconsented = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Kofi Asante',
            email='kofi@kejetia.gh',
            phone='+233206551202',
            sms_consent=False,
        )
        lead_consented = Lead.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Daniel Ofori',
            company='Makola Wholesale Mart',
            email='daniel@makola.gh',
            phone='+233246127001',
            sms_consent=True,
        )

        start = date.today() + timedelta(days=1)
        end = date.today() + timedelta(days=14)

        with patch('mainapp.service.email_service.send_mail') as mock_send_mail:
            # 1. Email campaign with initial members
            email_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/campaign/',
                data=json.dumps(
                    {
                        'name': 'Weekend Showroom Showcase',
                        'channel': 'email',
                        'status': 'Planned',
                        'start_date': start.isoformat(),
                        'end_date': end.isoformat(),
                        'subject': 'Fresh stock arrivals in Accra',
                        'message_body': 'Explore our latest wholesale bundles.',
                        'members': [
                            {'member_type': 'contact', 'target_id': contact_consented.id},
                            {'member_type': 'lead', 'target_id': lead_consented.id},
                        ],
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(email_resp.status_code, 201, email_resp.content)
            email_rec = email_resp.json()['record']
            self.assertEqual(email_rec['channel'], 'email')
            self.assertEqual(email_rec['status'], 'Planned')
            self.assertEqual(email_rec['subject'], 'Fresh stock arrivals in Accra')
            self.assertEqual(email_rec['member_count'], 2)

            # 2. SMS campaign including unconsented Contact (allowed in S4.2, flagged for Sprint 6)
            sms_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/campaign/',
                data=json.dumps(
                    {
                        'name': 'Kumasi Restock SMS',
                        'channel': 'sms',
                        'status': 'Draft',
                        'start_date': start.isoformat(),
                        'end_date': end.isoformat(),
                        'message_body': 'Restock landed. Reply STOP to opt out.',
                        'members': [
                            {'contact_id': contact_consented.id},
                            {'contact_id': contact_unconsented.id},
                        ],
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(sms_resp.status_code, 201, sms_resp.content)
            sms_rec = sms_resp.json()['record']
            self.assertEqual(sms_rec['channel'], 'sms')
            consent_map = {m['contact_id']: m['sms_consent'] for m in sms_rec['members']}
            self.assertTrue(consent_map[contact_consented.id])
            self.assertFalse(consent_map[contact_unconsented.id])

            # 3. Phone-call tasks campaign
            call_resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/campaign/',
                data=json.dumps(
                    {
                        'name': 'VIP Follow-up Calls',
                        'channel': 'call',
                        'status': 'Draft',
                        'start_date': start.isoformat(),
                        'end_date': end.isoformat(),
                        'message_body': 'Call each buyer to confirm Q2 order quantities.',
                        'members': [
                            {'lead_id': lead_consented.id},
                        ],
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(call_resp.status_code, 201, call_resp.content)
            call_rec = call_resp.json()['record']
            self.assertEqual(call_rec['channel'], 'call')
            self.assertEqual(call_rec['channel_label'], 'Phone calls')

            # Confirm zero outbound emails and zero call/email Activities created
            mock_send_mail.assert_not_called()

        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Activity.objects.filter(workspace=ws).count(), 0)

        # Cannot set status to Sent in S4.2
        bad_status = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/',
            data=json.dumps(
                {
                    'name': 'Illegal Sent Campaign',
                    'channel': 'email',
                    'status': 'Sent',
                    'start_date': start.isoformat(),
                    'end_date': end.isoformat(),
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(bad_status.status_code, 400)

        # List filtering & summary counts
        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/campaign/?channel=sms')
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()['total_count'], 1)

        all_list = client.get(f'/api/v1/workspaces/{ws.slug}/records/campaign/')
        self.assertEqual(all_list.status_code, 200)
        summary = all_list.json()['summary']
        self.assertEqual(summary['draft_count'], 2)
        self.assertEqual(summary['planned_count'], 1)
        self.assertEqual(summary['channel_counts'], {'email': 1, 'sms': 1, 'call': 1})

    def test_add_and_remove_lead_and_contact_members_and_cascade_on_delete(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users()
        client = self._login_client(owner)

        contact = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Adwoa Tetteh',
            email='adwoa@eastlegon.gh',
            sms_consent=True,
        )
        lead = Lead.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Gifty Owusu',
            company='Madina Fresh',
            phone='+233207184502',
            sms_consent=False,
        )
        campaign = Campaign.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Q2 Retail Outreach',
            channel=Campaign.CHANNEL_CALL,
            status=Campaign.STATUS_DRAFT,
            start_date=date.today(),
            end_date=date.today() + timedelta(days=10),
        )

        # Add Contact
        add_c = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/{campaign.id}/members/',
            data=json.dumps({'member_type': 'contact', 'target_id': contact.id}),
            content_type='application/json',
        )
        self.assertEqual(add_c.status_code, 201, add_c.content)
        contact_member_id = add_c.json()['added'][0]['id']

        # Duplicate add returns 409
        dup_c = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/{campaign.id}/members/',
            data=json.dumps({'member_type': 'contact', 'target_id': contact.id}),
            content_type='application/json',
        )
        self.assertEqual(dup_c.status_code, 409)

        # Add Lead
        add_l = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/{campaign.id}/members/',
            data=json.dumps({'member_type': 'lead', 'target_id': lead.id}),
            content_type='application/json',
        )
        self.assertEqual(add_l.status_code, 201, add_l.content)
        lead_member_id = add_l.json()['added'][0]['id']

        # Linked campaigns appear on Contact and Lead detail
        contact_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/{contact.id}/')
        self.assertEqual(contact_detail.status_code, 200)
        self.assertEqual(
            [c['id'] for c in contact_detail.json()['record']['linked_records']['campaigns']],
            [campaign.id],
        )
        lead_detail = client.get(f'/api/v1/workspaces/{ws.slug}/records/lead/{lead.id}/')
        self.assertEqual(lead_detail.status_code, 200)
        self.assertEqual(
            [c['id'] for c in lead_detail.json()['record']['linked_records']['campaigns']],
            [campaign.id],
        )

        # Remove Lead from Campaign
        rem_l = client.delete(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/{campaign.id}/members/{lead_member_id}/'
        )
        self.assertEqual(rem_l.status_code, 200, rem_l.content)
        self.assertEqual(rem_l.json()['member_count'], 1)
        self.assertEqual(
            CampaignMember.objects.filter(campaign=campaign).count(),
            1,
        )

        # Deleting Contact cascade-removes remaining CampaignMember cleanly (no 409)
        del_c = client.delete(f'/api/v1/workspaces/{ws.slug}/records/contact/{contact.id}/')
        self.assertEqual(del_c.status_code, 200, del_c.content)
        self.assertEqual(CampaignMember.objects.filter(campaign=campaign).count(), 0)
        self.assertEqual(Activity.objects.filter(workspace=ws).count(), 0)

        # Audit log recorded add/remove events
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='campaign',
                object_id=campaign.id,
                field_name='member',
            ).exists()
        )
        # Keep flake8/unused happy
        self.assertGreater(contact_member_id, 0)

    def test_energy_and_fuel_does_not_offer_campaign(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users(
            slug='tema-fuel',
            name='Tema Energy & Fuel Ltd',
            business_type='energy_fuel',
        )
        client = self._login_client(owner)

        self.assertFalse(
            WorkspaceTable.objects.filter(
                workspace=ws,
                object_key='campaign',
                is_enabled=True,
            ).exists()
        )

        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/campaign/')
        self.assertEqual(list_resp.status_code, 404)

        create_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/',
            data=json.dumps(
                {
                    'name': 'Should Fail',
                    'channel': 'email',
                    'start_date': date.today().isoformat(),
                    'end_date': date.today().isoformat(),
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 404)

        search_resp = client.get(f'/api/v1/workspaces/{ws.slug}/search/')
        self.assertEqual(search_resp.status_code, 200)
        searchable_keys = {item['key'] for item in search_resp.json()['searchable_objects']}
        self.assertNotIn('campaign', searchable_keys)

    def test_campaign_rbac_field_rights_and_member_visibility(self):
        ws, owner, _staff, _or, staff_role = self._create_workspace_and_users()

        # Clone a restricted role with read-only members and hidden notes on campaign
        restricted_role = clone_role_from_source(
            ws,
            source_role=staff_role,
            name='Campaign Viewer',
            description='Can view campaigns, cannot edit members or see notes.',
        )
        restricted_role.field_rights = {
            **restricted_role.field_rights,
            'campaign': {'members': 'read_only', 'notes': 'hidden'},
        }
        restricted_role.save(update_fields=['field_rights', 'updated_at'])

        rep = User.objects.create_user(
            email='viewer@osu-retail.example',
            password='StrongPassword123!',
            workspace=ws,
            role=restricted_role,
            email_verified=True,
        )

        visible_contact = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            visibility='workspace',
            name='Visible Buyer',
            email='visible@makola.gh',
        )
        owner_only_contact = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            visibility='owner',
            name='Private VIP',
            email='private@makola.gh',
        )
        campaign = Campaign.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            visibility='workspace',
            name='RBAC Campaign',
            channel=Campaign.CHANNEL_EMAIL,
            status=Campaign.STATUS_DRAFT,
            start_date=date.today(),
            end_date=date.today() + timedelta(days=7),
            notes='Confidential internal brief',
        )
        CampaignMember.objects.create(
            workspace=ws,
            campaign=campaign,
            member_type=CampaignMember.MEMBER_TYPE_CONTACT,
            contact=visible_contact,
            added_by=owner,
        )
        CampaignMember.objects.create(
            workspace=ws,
            campaign=campaign,
            member_type=CampaignMember.MEMBER_TYPE_CONTACT,
            contact=owner_only_contact,
            added_by=owner,
        )

        rep_client = self._login_client(rep)
        detail = rep_client.get(f'/api/v1/workspaces/{ws.slug}/records/campaign/{campaign.id}/')
        self.assertEqual(detail.status_code, 200, detail.content)
        rec = detail.json()['record']
        self.assertNotIn('notes', rec)
        self.assertEqual(len(rec['members']), 1)
        self.assertEqual(rec['members'][0]['name'], 'Visible Buyer')
        self.assertEqual(rec['hidden_member_count'], 1)
        self.assertEqual(rec['total_member_count'], 2)

        # Read-only members field rejects member additions with 403
        blocked_add = rep_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/campaign/{campaign.id}/members/',
            data=json.dumps({'member_type': 'contact', 'target_id': visible_contact.id}),
            content_type='application/json',
        )
        self.assertEqual(blocked_add.status_code, 403)

    def test_seed_demo_data_idempotently_populates_campaigns_only_where_enabled(self):
        summaries = seed_demo_workspaces(
            only_packs=['retail_trading', 'energy_fuel'],
            force=True,
            password='DemoPassword123!',
            dev_password='DevPassword1234!',
        )
        by_pack = {s.pack_key: s for s in summaries}

        retail_ws = Workspace.objects.get(slug=by_pack['retail_trading'].workspace_slug)
        energy_ws = Workspace.objects.get(slug=by_pack['energy_fuel'].workspace_slug)

        retail_campaigns = Campaign.objects.filter(workspace=retail_ws)
        self.assertEqual(retail_campaigns.count(), 6)
        self.assertEqual(
            set(retail_campaigns.values_list('channel', flat=True)),
            {Campaign.CHANNEL_EMAIL, Campaign.CHANNEL_SMS, Campaign.CHANNEL_CALL},
        )
        self.assertTrue(
            set(retail_campaigns.values_list('status', flat=True)).issubset(
                {Campaign.STATUS_DRAFT, Campaign.STATUS_PLANNED, Campaign.STATUS_SENT}
            )
        )
        self.assertGreater(CampaignMember.objects.filter(workspace=retail_ws).count(), 0)
        self.assertTrue(
            CampaignMember.objects.filter(workspace=retail_ws, member_type='contact').exists()
        )
        self.assertTrue(
            CampaignMember.objects.filter(workspace=retail_ws, member_type='lead').exists()
        )
        # Seeding campaigns must not generate call activities
        self.assertFalse(
            Activity.objects.filter(workspace=retail_ws, target_object_type='campaign').exists()
        )

        # Energy and fuel has no Campaign
        self.assertEqual(Campaign.objects.filter(workspace=energy_ws).count(), 0)
        self.assertEqual(CampaignMember.objects.filter(workspace=energy_ws).count(), 0)

        # Re-running seed_demo_data is idempotent
        second_run = seed_demo_workspaces(
            only_packs=['retail_trading', 'energy_fuel'],
            force=True,
            password='DemoPassword123!',
            dev_password='DevPassword1234!',
        )
        second_by_pack = {s.pack_key: s for s in second_run}
        self.assertEqual(
            second_by_pack['retail_trading'].extension_counts['sprint4_campaigns']['campaigns'],
            0,
        )
        self.assertEqual(Campaign.objects.filter(workspace=retail_ws).count(), 6)
