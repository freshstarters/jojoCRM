import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    AIAssistRun,
    Account,
    Activity,
    AuditLog,
    Campaign,
    Contact,
    Contract,
    CustomField,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    Lead,
    Product,
    Role,
    Ticket,
    User,
    Workspace,
    WorkspaceTable,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.role_service import (
    FIELD_RIGHT_EDITABLE,
    FIELD_RIGHT_HIDDEN,
    ensure_workspace_default_roles,
)


def _mock_ai_resp(data: dict, *, provider='gemini', model='gemini-3.5-flash-lite'):
    return {
        'data': data,
        'usage': {'prompt_tokens': 10, 'completion_tokens': 20, 'total_tokens': 30},
        'provider': provider,
        'model': model,
    }


@override_settings(
    AI_PROVIDER='gemini',
    AI_API_KEY='test-key-not-real',
    AI_MODEL='gemini-3.5-flash-lite',
    AI_ASSIST_RATE_LIMIT_PER_MINUTE=30,
)
class S71JojoAiAssistsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.workspace = Workspace.objects.create(
            name='Kora Test Ltd',
            slug='kora-test',
            business_type='general_services',
            contact_label='Contact',
        )
        initialize_workspace_catalog(self.workspace, 'general_services')
        # Ensure customer_subscription is enabled for tests covering all 13 assists
        WorkspaceTable.objects.update_or_create(
            workspace=self.workspace,
            object_key='customer_subscription',
            defaults={'is_enabled': True},
        )
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)

        self.owner = User.objects.create_user(
            email='owner@koratest.gh',
            password='Password123!',
            workspace=self.workspace,
            role=self.owner_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        self.restricted_role = Role.objects.create(
            workspace=self.workspace,
            name='Restricted Rep',
            object_rights={
                'account': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contact': {'create': True, 'read': True, 'update': True, 'delete': False},
                'lead': {'create': True, 'read': True, 'update': True, 'delete': False},
                'deal': {'create': False, 'read': True, 'update': True, 'delete': False},
                'ticket': {'create': False, 'read': True, 'update': True, 'delete': False},
                'activity': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contract': {'create': False, 'read': False, 'update': False, 'delete': False},
                'campaign': {'create': False, 'read': False, 'update': False, 'delete': False},
                'customer_subscription': {'create': False, 'read': False, 'update': False, 'delete': False},
            },
            field_rights={
                'deal': {'estimated_margin': FIELD_RIGHT_HIDDEN},
                'account': {'email': FIELD_RIGHT_HIDDEN},
            },
        )
        self.staff = User.objects.create_user(
            email='rep@koratest.gh',
            password='Password123!',
            workspace=self.workspace,
            role=self.restricted_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )

        self.account = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Tema Port Logistics',
            city='Tema',
            email='secret-acct@temaport.gh',
            phone='+233240001122',
            notes='VIP industrial client.',
        )
        self.account_dup = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Tema Port Logistics GH',
            city='Tema',
            email='ops@temaport.gh',
            phone='+233240001122',
        )
        self.contact = Contact.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            account=self.account,
            name='Ama Boateng',
            title='Procurement Manager',
            email='ama@temaport.gh',
            phone='+233240009988',
        )
        self.lead = Lead.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Kwame Mensah',
            company='Spintex Foods',
            email='kwame@spintexfoods.gh',
            phone='+233201112233',
            notes='Asked for bulk sensor quote next week.',
        )
        self.deal = Deal.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            title='Conveyor Retrofit',
            account=self.account,
            contact=self.contact,
            amount=Decimal('45000.00'),
            estimated_margin=Decimal('18765.43'),
            stage='Proposal',
            notes='Waiting on board approval.',
        )
        self.ticket = Ticket.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            title='Sensor calibration drift',
            account=self.account,
            contact=self.contact,
            status='Open',
            priority='Normal',
            description='Client reports readings off by 5% since Monday.',
        )
        self.product = Product.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Modbus Sensor Pro',
            sku='MSP-100',
            unit_price=Decimal('1200.00'),
        )
        self.subscription = CustomerSubscription.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            account=self.account,
            product=self.product,
            quantity=Decimal('2.00'),
            amount=Decimal('2400.00'),
            interval='month',
            status='Active',
            start_date=date.today() - timedelta(days=90),
            next_billing_date=date.today() + timedelta(days=10),
        )
        self.campaign = Campaign.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Q1 Sensor Promo',
            channel='email',
            status='Draft',
            start_date=date.today(),
            end_date=date.today() + timedelta(days=14),
        )
        self.contract = Contract.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            title='Annual Maintenance SLA',
            account=self.account,
            status='Active',
            start_date=date.today() - timedelta(days=30),
            end_date=date.today() + timedelta(days=335),
            renewal_date=date.today() + timedelta(days=300),
            value=Decimal('12000.00'),
            notes='Includes 24h on-site SLA in Tema.',
        )
        self.custom_table = CustomTable.objects.create(
            workspace=self.workspace,
            name='Site Inspection',
            object_key='custom_site_inspection',
            code_prefix='SIN',
            created_by=self.owner,
        )
        self.ct_site = CustomField.objects.create(
            workspace=self.workspace,
            table=self.custom_table,
            label='Site Name',
            key='site_name',
            field_type='text',
            is_required=True,
            position=1,
        )
        self.custom_record = CustomRecord.objects.create(
            workspace=self.workspace,
            table=self.custom_table,
            owner=self.owner,
            created_by=self.owner,
            values={'site_name': 'Berth 3 Tema'},
        )
        # Grant owner full custom table rights (default role resolves dynamically)
        self.base_url = f'/api/v1/workspaces/{self.workspace.slug}/ai/assists'

    def _post_json(self, path, payload):
        return self.client.post(path, data=json.dumps(payload), content_type='application/json')

    @override_settings(AI_API_KEY='')
    def test_missing_api_key_fails_closed_503(self):
        self.client.force_login(self.owner)
        overview = self.client.get(f'{self.base_url}/')
        self.assertEqual(overview.status_code, 200)
        self.assertFalse(overview.json()['provider']['configured'])

        resp = self._post_json(
            f'{self.base_url}/run/',
            {'assist_type': 'record_summary', 'object_key': 'account', 'record_id': self.account.id},
        )
        self.assertEqual(resp.status_code, 503)

    def test_disabled_object_hidden_and_rejected(self):
        WorkspaceTable.objects.filter(workspace=self.workspace, object_key='contract').update(is_enabled=False)
        self.client.force_login(self.owner)
        overview = self.client.get(f'{self.base_url}/').json()
        keys = {a['key'] for a in overview['assists']}
        self.assertNotIn('contract_summary', keys)

        resp = self._post_json(
            f'{self.base_url}/run/',
            {'assist_type': 'contract_summary', 'record_id': self.contract.id},
        )
        self.assertEqual(resp.status_code, 403)

    def test_hidden_field_absent_from_prompt_and_summary(self):
        self.client.force_login(self.staff)
        captured = {}

        def fake_generate(*, system_instruction, user_payload, **kwargs):
            captured['payload'] = user_payload
            return _mock_ai_resp({
                'summary': 'Proposal stage deal for Tema Port Logistics worth GHS 45,000.',
                'highlights': ['Stage: Proposal'],
                'risks_or_gaps': [],
            })

        with patch('mainapp.service.ai_assist_service.generate_structured_json', side_effect=fake_generate):
            resp = self._post_json(
                f'{self.base_url}/run/',
                {'assist_type': 'record_summary', 'object_key': 'deal', 'record_id': self.deal.id},
            )
        self.assertEqual(resp.status_code, 200)
        serialized_prompt = json.dumps(captured['payload'])
        self.assertNotIn('estimated_margin', serialized_prompt)
        self.assertNotIn('18765.43', serialized_prompt)
        self.assertNotIn('18765.43', json.dumps(resp.json()))

    def test_decline_leaves_record_and_outbox_unchanged(self):
        self.client.force_login(self.owner)
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({
                'subject': 'Following up on calibration',
                'body': 'Hi Ama, checking in on the sensor readings.',
                'note_summary': 'Followed up on calibration drift.',
                'tone': 'Professional',
            }),
        ):
            run_resp = self._post_json(
                f'{self.base_url}/run/',
                {'assist_type': 'ticket_reply_draft', 'record_id': self.ticket.id},
            )
        self.assertEqual(run_resp.status_code, 200)
        run = run_resp.json()['run']
        self.assertEqual(run['status'], AIAssistRun.STATUS_PENDING_CONFIRMATION)
        self.assertEqual(Activity.objects.filter(workspace=self.workspace).count(), 0)

        decline_resp = self._post_json(f'{self.base_url}/{run["id"]}/decline/', {})
        self.assertEqual(decline_resp.status_code, 200)
        self.assertEqual(decline_resp.json()['run']['status'], AIAssistRun.STATUS_DECLINED)
        self.assertEqual(Activity.objects.filter(workspace=self.workspace).count(), 0)
        self.assertTrue(
            AuditLog.objects.filter(workspace=self.workspace, action='ai_assist.declined').exists()
        )

    def test_all_analytical_assists_confirm_apply_persistent_fields(self):
        self.client.force_login(self.owner)

        # Lead score
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({'lead_score': 82, 'tier': 'Hot', 'factors': ['Clear request'], 'explanation': 'Strong buying intent.'}),
        ):
            r = self._post_json(f'{self.base_url}/run/', {'assist_type': 'lead_score', 'record_id': self.lead.id})
        self.assertEqual(r.status_code, 200)
        lead_run = r.json()['run']
        self.lead.refresh_from_db()
        self.assertIsNone(self.lead.lead_score)  # untouched until confirm
        c = self._post_json(f'{self.base_url}/{lead_run["id"]}/confirm/', {'fields': {'lead_score': 85}})
        self.assertEqual(c.status_code, 200)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.lead_score, 85)

        # Deal win probability
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({'win_probability': 74, 'confidence': 'High', 'positive_signals': ['Proposal sent'], 'risk_factors': [], 'explanation': 'Solid.'}),
        ):
            r = self._post_json(f'{self.base_url}/run/', {'assist_type': 'deal_win_probability', 'record_id': self.deal.id})
        self._post_json(f'{self.base_url}/{r.json()["run"]["id"]}/confirm/', {})
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.win_probability, 74)

        # Ticket priority & sentiment
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({'priority': 'High', 'sentiment': 'Frustrated', 'explanation': 'Readings off since Monday.', 'signals': ['Impact']}),
        ):
            r = self._post_json(f'{self.base_url}/run/', {'assist_type': 'ticket_priority_sentiment', 'record_id': self.ticket.id})
        self._post_json(f'{self.base_url}/{r.json()["run"]["id"]}/confirm/', {})
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, 'High')
        self.assertEqual(self.ticket.sentiment, 'Frustrated')

        # Subscription cancellation risk
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({'cancellation_risk': 'High', 'explanation': 'Open high-priority ticket.', 'risk_factors': ['Ticket'], 'recommended_actions': ['Call']}),
        ):
            r = self._post_json(f'{self.base_url}/run/', {'assist_type': 'subscription_cancellation_risk', 'record_id': self.subscription.id})
        self._post_json(f'{self.base_url}/{r.json()["run"]["id"]}/confirm/', {})
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.cancellation_risk, 'High')

        # Campaign message draft
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({'subject': 'Upgrade your sensors', 'message_body': 'Book a checkup.', 'rationale': 'Concise'}),
        ):
            r = self._post_json(f'{self.base_url}/run/', {'assist_type': 'campaign_message_draft', 'record_id': self.campaign.id})
        self._post_json(f'{self.base_url}/{r.json()["run"]["id"]}/confirm/', {})
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.subject, 'Upgrade your sensors')
        self.assertEqual(self.campaign.message_body, 'Book a checkup.')

    def test_workspace_question_two_step_with_custom_table(self):
        self.client.force_login(self.owner)
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            side_effect=[
                _mock_ai_resp({'selected_objects': [self.custom_table.object_key], 'search_terms': ['Berth']}),
                _mock_ai_resp({
                    'answer': 'There is 1 site inspection record: Berth 3 Tema.',
                    'key_findings': ['Berth 3 Tema'],
                    'citation_keys': [f'{self.custom_table.object_key}:{self.custom_record.id}'],
                }),
            ],
        ):
            resp = self._post_json(
                f'{self.base_url}/run/',
                {'assist_type': 'workspace_question', 'question': 'What site inspections do we have?'},
            )
        self.assertEqual(resp.status_code, 200)
        res = resp.json()['run']['result']
        self.assertIn('Berth 3 Tema', res['answer'])
        self.assertEqual(len(res['citations']), 1)
        self.assertEqual(res['citations'][0]['object_key'], self.custom_table.object_key)

    def test_paste_to_record_create_custom_table_and_confirm(self):
        self.client.force_login(self.owner)
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({
                'extracted_fields': {'site_name': 'Berth 7 Takoradi'},
                'summary': 'Ready to create Site Inspection.',
            }),
        ):
            r = self._post_json(
                f'{self.base_url}/run/',
                {
                    'assist_type': 'paste_to_record',
                    'mode': 'create',
                    'object_key': self.custom_table.object_key,
                    'pasted_text': 'New inspection scheduled at Berth 7 Takoradi tomorrow.',
                },
            )
        self.assertEqual(r.status_code, 200)
        run = r.json()['run']
        self.assertEqual(CustomRecord.objects.filter(table=self.custom_table).count(), 1)
        c = self._post_json(f'{self.base_url}/{run["id"]}/confirm/', {})
        self.assertEqual(c.status_code, 200)
        self.assertEqual(CustomRecord.objects.filter(table=self.custom_table).count(), 2)

    def test_duplicate_suggestions_and_caller_private_history(self):
        self.client.force_login(self.owner)
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({
                'summary': 'Found 1 likely duplicate pair.',
                'ranked': [{'pair_id': 0, 'likelihood': 'High', 'reason': 'Same phone and similar name.'}],
            }),
        ):
            resp = self._post_json(
                f'{self.base_url}/run/',
                {'assist_type': 'duplicate_suggestions', 'object_key': 'account'},
            )
        self.assertEqual(resp.status_code, 200)
        run_id = resp.json()['run']['id']
        self.assertEqual(len(resp.json()['run']['result']['suggestions']), 1)

        # Restricted staff user cannot see owner's history run
        self.client.force_login(self.staff)
        staff_overview = self.client.get(f'{self.base_url}/').json()
        self.assertFalse(any(h['id'] == run_id for h in staff_overview['history']))

    def test_deal_next_step_and_contract_summary(self):
        self.client.force_login(self.owner)
        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({
                'next_step': 'Schedule board approval check-in',
                'task_summary': 'Call Tema Port board liaison',
                'rationale': ['Waiting on approval'],
                'suggested_due_days': 2,
            }),
        ):
            r = self._post_json(f'{self.base_url}/run/', {'assist_type': 'deal_next_step', 'record_id': self.deal.id})
        self.assertEqual(r.status_code, 200)
        self._post_json(f'{self.base_url}/{r.json()["run"]["id"]}/confirm/', {})
        self.assertTrue(Activity.objects.filter(target_object_type='deal', target_object_id=self.deal.id, activity_type='task').exists())

        with patch(
            'mainapp.service.ai_assist_service.generate_structured_json',
            return_value=_mock_ai_resp({
                'summary': 'Active SLA worth GHS 12,000.',
                'key_terms': ['24h on-site SLA'],
                'renewal_attention': 'Renews in ~10 months.',
                'open_items': [],
            }),
        ):
            rc = self._post_json(f'{self.base_url}/run/', {'assist_type': 'contract_summary', 'record_id': self.contract.id})
        self.assertEqual(rc.status_code, 200)
        self.assertIn('GHS 12,000', rc.json()['run']['result']['summary'])
