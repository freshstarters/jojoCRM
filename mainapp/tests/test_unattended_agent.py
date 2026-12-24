import json
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from ..models import (
    Account,
    Activity,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Contact,
    CustomField,
    CustomRecord,
    CustomTable,
    Lead,
    Role,
    UnattendedAgentRun,
    User,
    Workspace,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.role_service import (
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    ensure_workspace_default_roles,
)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@jojocrm.test',
    AI_PROVIDER='gemini',
    AI_API_KEY='test-key-not-real',
    AI_MODEL='gemini-test-model',
)
class UnattendedAgentTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-agent',
            business_type='retail_trading',
        )
        initialize_workspace_catalog(self.workspace, 'retail_trading')
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)

        self.owner = User.objects.create_user(
            email='owner@kora.test',
            password='Password123!',
            workspace=self.workspace,
            role=self.owner_role,
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])

        self.auto_only_role = Role.objects.create(
            workspace=self.workspace,
            name='Automations Only',
            automations=True,
            unattended_agent=False,
            object_rights={
                'account': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contact': {'create': True, 'read': True, 'update': True, 'delete': False},
                'lead': {'create': True, 'read': True, 'update': True, 'delete': False},
                'activity': {'create': True, 'read': True, 'update': True, 'delete': False},
            },
        )
        self.auto_only_user = User.objects.create_user(
            email='autoonly@kora.test',
            password='Password123!',
            workspace=self.workspace,
            role=self.auto_only_role,
            email_verified=True,
        )

        self.agent_role = Role.objects.create(
            workspace=self.workspace,
            name='Agent Operator',
            automations=True,
            unattended_agent=True,
            object_rights={
                'account': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contact': {'create': True, 'read': True, 'update': True, 'delete': False},
                'lead': {'create': True, 'read': True, 'update': True, 'delete': False},
                'activity': {'create': True, 'read': True, 'update': True, 'delete': False},
            },
        )
        self.agent_user = User.objects.create_user(
            email='agentop@kora.test',
            password='Password123!',
            workspace=self.workspace,
            role=self.agent_role,
            email_verified=True,
        )

        self.lead = Lead.objects.create(
            workspace=self.workspace,
            owner=self.agent_user,
            name='Kwame Mensah',
            company='Accra Solar Ltd',
            email='kwame@accrasolar.test',
            phone='+233201234567',
            notes='Initial inquiry',
        )

    def _login(self, user):
        self.client.force_login(user)

    def _post_json(self, url, payload):
        return self.client.post(url, data=json.dumps(payload), content_type='application/json')

    def _patch_json(self, url, payload):
        return self.client.patch(url, data=json.dumps(payload), content_type='application/json')

    def test_switch_governance_blocks_automations_only_user(self):
        self._login(self.auto_only_user)
        res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Agent Rule',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Update lead notes to qualified.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        )
        self.assertEqual(res.status_code, 403)

        # Create rule as agent operator, then confirm automations-only user cannot toggle/run/delete
        self._login(self.agent_user)
        created = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Agent Rule',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Update lead notes to qualified.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        )
        self.assertEqual(created.status_code, 201)
        rule_id = created.json()['rule']['id']

        self._login(self.auto_only_user)
        self.assertEqual(
            self._patch_json(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/',
                {'is_active': False},
            ).status_code,
            403,
        )
        self.assertEqual(
            self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
                {'record_id': self.lead.id},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/'
            ).status_code,
            403,
        )

    @patch('mainapp.service.unattended_agent_service.generate_structured_json')
    def test_agent_runs_edits_record_and_stores_history_and_audit(self, mock_llm):
        mock_llm.return_value = {
            'data': {
                'refused': False,
                'refusal_category': '',
                'refusal_reason': '',
                'summary': 'Marked lead as high intent and noted solar inquiry.',
                'updates': [
                    {
                        'object_key': 'lead',
                        'record_id': self.lead.id,
                        'fields': {'notes': 'High intent solar prospect - follow up within 24h.'},
                    }
                ],
                'creates': [],
                'email': None,
            },
            'provider': 'gemini',
            'model': 'gemini-test-model',
        }

        self._login(self.agent_user)
        rule_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Qualify Leads',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Review lead details and update notes with qualification.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        )
        self.assertEqual(rule_res.status_code, 201)
        rule_id = rule_res.json()['rule']['id']

        run_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
            {'record_id': self.lead.id},
        )
        self.assertEqual(run_res.status_code, 200)
        execution = run_res.json()['execution']
        self.assertEqual(execution['status'], 'success')
        self.assertEqual(mock_llm.call_count, 1)

        self.lead.refresh_from_db()
        self.assertEqual(self.lead.notes, 'High intent solar prospect - follow up within 24h.')

        # Agent run visible on record endpoint
        hist_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/lead/{self.lead.id}/agent-runs/'
        )
        self.assertEqual(hist_res.status_code, 200)
        runs = hist_res.json()['runs']
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]['status'], 'completed')
        self.assertEqual(runs[0]['instruction'], 'Review lead details and update notes with qualification.')
        self.assertEqual(runs[0]['field_changes'][0]['field'], 'notes')
        self.assertEqual(runs[0]['field_changes'][0]['previous_value'], 'Initial inquiry')
        self.assertEqual(
            runs[0]['field_changes'][0]['new_value'],
            'High intent solar prospect - follow up within 24h.',
        )

        # Agent audit entry recorded
        audit = AuditLog.objects.filter(
            workspace=self.workspace,
            object_type='lead',
            object_id=self.lead.id,
            actor_kind=AuditLog.ACTOR_KIND_AGENT,
        ).first()
        self.assertIsNotNone(audit)

    @patch('mainapp.service.unattended_agent_service.generate_structured_json')
    def test_second_agent_step_in_same_run_is_skipped(self, mock_llm):
        mock_llm.return_value = {
            'data': {
                'refused': False,
                'refusal_category': '',
                'refusal_reason': '',
                'summary': 'Updated lead notes once.',
                'updates': [
                    {
                        'object_key': 'lead',
                        'record_id': self.lead.id,
                        'fields': {'notes': 'First step edit'},
                    }
                ],
                'creates': [],
                'email': None,
            },
            'provider': 'gemini',
            'model': 'gemini-test-model',
        }

        self._login(self.agent_user)
        rule_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Double Agent',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'First agent instruction.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    },
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Second agent instruction that must not run.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    },
                ],
            },
        )
        self.assertEqual(rule_res.status_code, 201)
        self.assertTrue(any('only the first' in w.lower() for w in rule_res.json().get('warnings', [])))
        rule_id = rule_res.json()['rule']['id']

        run_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
            {'record_id': self.lead.id},
        )
        self.assertEqual(run_res.status_code, 200)
        self.assertEqual(mock_llm.call_count, 1)

        action_results = run_res.json()['execution']['action_results']
        self.assertEqual(len(action_results), 2)
        self.assertEqual(action_results[0]['status'], 'success')
        self.assertEqual(action_results[1]['status'], 'skipped')
        self.assertEqual(
            UnattendedAgentRun.objects.filter(workspace=self.workspace, record_id=self.lead.id).count(),
            1,
        )

    @patch('mainapp.service.unattended_agent_service.generate_structured_json')
    def test_refuses_billing_roles_scripts_and_automations_and_stores_refusal(self, mock_llm):
        cases = [
            ('billing', 'Update lead notes and issue an invoice payment refund.'),
            ('roles', 'Promote this contact and change user role permissions.'),
            ('scripts', 'Edit the custom table script field expression.'),
            ('automations', 'Disable the automation rule for leads.'),
        ]
        self._login(self.agent_user)
        for expected_cat, instruction in cases:
            rule_res = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/',
                {
                    'name': f'Refusal {expected_cat}',
                    'trigger_type': 'record_created',
                    'trigger_object_key': 'lead',
                    'if_actions': [
                        {
                            'type': 'run_agent',
                            'config': {
                                'instruction': instruction,
                                'allowed_objects': ['lead'],
                                'allow_send_email': False,
                            },
                        }
                    ],
                },
            )
            self.assertEqual(rule_res.status_code, 201)
            rule_id = rule_res.json()['rule']['id']

            run_res = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
                {'record_id': self.lead.id},
            )
            self.assertEqual(run_res.status_code, 200)
            execution = run_res.json()['execution']
            self.assertEqual(execution['status'], 'refused')
            self.assertTrue(execution['agent_refusal'])

            agent_run = UnattendedAgentRun.objects.filter(
                workspace=self.workspace,
                automation_rule_id=rule_id,
            ).first()
            self.assertIsNotNone(agent_run)
            self.assertEqual(agent_run.status, UnattendedAgentRun.STATUS_REFUSED)
            self.assertEqual(agent_run.refusal_category, expected_cat)
            self.assertEqual(agent_run.field_changes, [])

        # Deterministic pre-LLM guard refused all 4 without calling the model
        self.assertEqual(mock_llm.call_count, 0)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.notes, 'Initial inquiry')

    @patch('mainapp.service.unattended_agent_service.generate_structured_json')
    def test_hidden_fields_stripped_and_redacted_and_linked_record_visible(self, mock_llm):
        account = Account.objects.create(
            workspace=self.workspace,
            owner=self.agent_user,
            name='Accra Solar Ltd',
            city='Accra',
        )
        contact = Contact.objects.create(
            workspace=self.workspace,
            owner=self.agent_user,
            account=account,
            name='Ama Boateng',
            email='ama@accrasolar.test',
        )

        # Hide phone from agent_role
        self.agent_role.field_rights = {
            'contact': {'phone': FIELD_RIGHT_HIDDEN},
        }
        self.agent_role.save(update_fields=['field_rights'])
        contact.phone = '+233999888777'
        contact.save(update_fields=['phone'])

        def _capture_llm(**kwargs):
            payload_str = json.dumps(kwargs['user_payload'])
            self.assertNotIn('+233999888777', payload_str)
            return {
                'data': {
                    'refused': False,
                    'refusal_category': '',
                    'refusal_reason': '',
                    'summary': 'Updated account city.',
                    'updates': [
                        {
                            'object_key': 'account',
                            'record_id': account.id,
                            'fields': {'city': 'Kumasi'},
                        }
                    ],
                    'creates': [],
                    'email': None,
                },
                'provider': 'gemini',
                'model': 'gemini-test-model',
            }

        mock_llm.side_effect = _capture_llm

        self._login(self.agent_user)
        rule_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Update Linked Account',
                'trigger_type': 'record_created',
                'trigger_object_key': 'contact',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Update the linked account city to Kumasi.',
                            'allowed_objects': ['contact', 'account'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        )
        rule_id = rule_res.json()['rule']['id']
        run_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
            {'record_id': contact.id},
        )
        self.assertEqual(run_res.status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.city, 'Kumasi')

        # Visible on BOTH triggering contact and linked account
        c_runs = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{contact.id}/agent-runs/'
        ).json()['runs']
        a_runs = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{account.id}/agent-runs/'
        ).json()['runs']
        self.assertEqual(len(c_runs), 1)
        self.assertEqual(len(a_runs), 1)

    @patch('mainapp.service.unattended_agent_service.generate_structured_json')
    def test_email_guardrails_block_when_disabled_and_send_when_enabled(self, mock_llm):
        mock_llm.return_value = {
            'data': {
                'refused': False,
                'refusal_category': '',
                'refusal_reason': '',
                'summary': 'Sent welcome email to lead.',
                'updates': [],
                'creates': [],
                'email': {
                    'to': 'kwame@accrasolar.test',
                    'subject': 'Welcome to Kora Industrial',
                    'body': 'Thank you for reaching out.',
                },
            },
            'provider': 'gemini',
            'model': 'gemini-test-model',
        }

        self._login(self.agent_user)
        # Disabled -> no email sent
        r1 = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'No Email Agent',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Follow up with this lead.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        ).json()['rule']['id']
        self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{r1}/run/',
            {'record_id': self.lead.id},
        )
        self.assertEqual(len(mail.outbox), 0)

        # Enabled -> transactional email sent & Activity logged
        r2 = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Email Agent',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Send a welcome email to the lead.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': True,
                            'email_sender_mode': 'transactional',
                        },
                    }
                ],
            },
        ).json()['rule']['id']
        self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{r2}/run/',
            {'record_id': self.lead.id},
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['kwame@accrasolar.test'])
        self.assertTrue(
            Activity.objects.filter(
                workspace=self.workspace,
                target_object_type='lead',
                target_object_id=self.lead.id,
                activity_type=Activity.TYPE_EMAIL,
            ).exists()
        )

    @override_settings(AI_PROVIDER='', AI_API_KEY='', AI_MODEL='')
    def test_missing_ai_credentials_fails_closed(self):
        self._login(self.agent_user)
        rule_id = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Unconfigured Agent',
                'trigger_type': 'record_created',
                'trigger_object_key': 'lead',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Update lead notes.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        ).json()['rule']['id']
        run_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
            {'record_id': self.lead.id},
        )
        self.assertEqual(run_res.status_code, 200)
        self.assertEqual(run_res.json()['execution']['status'], 'failed')
        self.assertIn('not configured', run_res.json()['execution']['error_message'].lower())
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.notes, 'Initial inquiry')

    def test_daily_schedule_without_record_is_refused(self):
        self._login(self.agent_user)
        rule_id = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            {
                'name': 'Recordless Agent',
                'trigger_type': 'daily_schedule',
                'if_actions': [
                    {
                        'type': 'run_agent',
                        'config': {
                            'instruction': 'Summarize today.',
                            'allowed_objects': ['lead'],
                            'allow_send_email': False,
                        },
                    }
                ],
            },
        ).json()['rule']['id']
        run_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
            {},
        )
        self.assertEqual(run_res.status_code, 200)
        self.assertEqual(run_res.json()['execution']['status'], 'refused')
        self.assertTrue(run_res.json()['execution']['agent_refusal'])
