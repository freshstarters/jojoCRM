from datetime import date, timedelta
from decimal import Decimal
import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    AIAssistRun,
    AIConversation,
    AIConversationMessage,
    Account,
    Activity,
    Contract,
    Deal,
    Role,
    User,
    Workspace,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.role_service import FIELD_RIGHT_HIDDEN, ensure_workspace_default_roles


def _mock_resp(data: dict, *, provider='gemini', model='gemini-3.5-flash-lite'):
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
    AI_ASSIST_RATE_LIMIT_PER_MINUTE=60,
)
class S78JojoChatDrawerTests(TestCase):
    def setUp(self):
        cache.clear()
        self.workspace = Workspace.objects.create(
            name='Kora Chat Ltd',
            slug='kora-chat',
            business_type='general_services',
            contact_label='Contact',
        )
        initialize_workspace_catalog(self.workspace, 'general_services')
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)

        self.owner = User.objects.create_user(
            email='owner@korachat.gh',
            password='Password123!',
            workspace=self.workspace,
            role=self.owner_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        self.restricted_role = Role.objects.create(
            workspace=self.workspace,
            name='Chat Rep',
            object_rights={
                'account': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contact': {'create': True, 'read': True, 'update': True, 'delete': False},
                'deal': {'create': True, 'read': True, 'update': True, 'delete': False},
                'activity': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contract': {'create': False, 'read': False, 'update': False, 'delete': False},
                'campaign': {'create': False, 'read': False, 'update': False, 'delete': False},
            },
            field_rights={
                'account': {'email': FIELD_RIGHT_HIDDEN},
                'deal': {'estimated_margin': FIELD_RIGHT_HIDDEN},
            },
        )
        self.rep = User.objects.create_user(
            email='rep@korachat.gh',
            password='Password123!',
            workspace=self.workspace,
            role=self.restricted_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )

        self.account_tema = Account.objects.create(
            workspace=self.workspace,
            owner=self.rep,
            created_by=self.rep,
            name='Tema Port Logistics',
            city='Tema',
            email='secret-tema@temaport.gh',
            visibility='workspace',
        )
        self.account_kora_1 = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Kora Industrial North',
            city='Tamale',
            visibility='workspace',
        )
        self.account_kora_2 = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Kora Industrial South',
            city='Takoradi',
            visibility='workspace',
        )
        self.private_owner_account = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            name='Owner Private Holdings',
            visibility='private',
        )
        self.deal_tema = Deal.objects.create(
            workspace=self.workspace,
            owner=self.rep,
            created_by=self.rep,
            account=self.account_tema,
            title='Tema Conveyor Upgrade',
            estimated_margin=Decimal('42.50'),
            visibility='workspace',
        )
        self.contract_secret = Contract.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            title='Secret Master MSA',
            start_date=date.today(),
            end_date=date.today() + timedelta(days=90),
            visibility='workspace',
        )

    def _post_json(self, url, payload):
        return self.client.post(url, data=json.dumps(payload), content_type='application/json')

    def _patch_json(self, url, payload):
        return self.client.patch(url, data=json.dumps(payload), content_type='application/json')

    @override_settings(AI_API_KEY='')
    def test_chat_fails_closed_without_api_key(self):
        self.client.force_login(self.owner)
        res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/chat/',
            {'message': 'Summarize my deals'},
        )
        self.assertEqual(res.status_code, 503)

    def test_overview_quick_prompts_respect_permissions(self):
        self.client.force_login(self.rep)
        res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        prompt_ids = {p['id'] for p in data.get('quick_prompts') or []}
        self.assertIn('open_deals', prompt_ids)
        self.assertIn('recent_accounts', prompt_ids)
        self.assertNotIn('contracts_renewal', prompt_ids)
        self.assertNotIn('campaign_overview', prompt_ids)

    def test_conversation_crud_caller_private_and_preserves_runs_on_delete(self):
        self.client.force_login(self.owner)
        with patch('mainapp.service.ai_assist_service.generate_structured_json') as mock_llm:
            mock_llm.side_effect = [
                _mock_resp({'assist_type': 'workspace_question', 'object_key': '', 'record_query': '', 'instruction': ''}),
                _mock_resp({'selected_objects': ['account'], 'search_terms': ['Tema']}),
                _mock_resp({
                    'answer': 'Tema Port Logistics is an active account.',
                    'key_findings': ['Located in Tema.'],
                    'citation_keys': [f'account:{self.account_tema.id}'],
                }),
            ]
            res = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/chat/',
                {'message': 'Tell me about Tema Port Logistics'},
            )
        self.assertEqual(res.status_code, 200)
        conv_id = res.json()['conversation']['id']
        run_id = res.json()['assistant_message']['assist_run']['id']

        # Rep cannot read, message, or delete Owner's thread
        self.client.force_login(self.rep)
        self.assertEqual(
            self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/').status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/').status_code,
            404,
        )
        self.assertEqual(
            self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/messages/',
                {'message': 'Snooping'},
            ).status_code,
            404,
        )

        # Deleting Owner's thread removes conversation but preserves AIAssistRun
        self.client.force_login(self.owner)
        del_res = self.client.delete(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/'
        )
        self.assertEqual(del_res.status_code, 200)
        self.assertFalse(AIConversation.objects.filter(id=conv_id).exists())
        run = AIAssistRun.objects.get(id=run_id)
        self.assertIsNone(run.conversation_id)

    def test_multi_turn_followup_retains_history_and_enforces_s24_redaction(self):
        self.client.force_login(self.rep)
        # Rep cannot pin owner's private account
        create_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/',
            {'pinned_object_key': 'account', 'pinned_record_id': self.private_owner_account.id},
        )
        self.assertIn(create_res.status_code, (403, 404))

        # Turn 1: Rep asks about Tema Port Logistics
        captured_payloads = []

        def fake_llm(*, system_instruction, user_payload, temperature=0.2, max_output_tokens=2048):
            captured_payloads.append(user_payload)
            if 'intent router' in system_instruction:
                return _mock_resp({'assist_type': 'workspace_question', 'object_key': '', 'record_query': '', 'instruction': ''})
            if 'Step 1 of Workspace Q&A' in system_instruction:
                return _mock_resp({'selected_objects': ['account', 'deal'], 'search_terms': ['Tema']})
            return _mock_resp({
                'answer': 'Tema Port Logistics has the Tema Conveyor Upgrade deal.',
                'key_findings': ['Visible deal found.'],
                'citation_keys': [f'account:{self.account_tema.id}', f'deal:{self.deal_tema.id}'],
            })

        with patch('mainapp.service.ai_assist_service.generate_structured_json', side_effect=fake_llm):
            res1 = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/chat/',
                {'message': 'Tell me about Tema Port Logistics'},
            )
            self.assertEqual(res1.status_code, 200)
            conv_id = res1.json()['conversation']['id']

            # Hidden fields never leaked in Turn 1 LLM payload
            serialized_turn1 = json.dumps(captured_payloads)
            self.assertNotIn('secret-tema@temaport.gh', serialized_turn1)
            self.assertNotIn('42.50', serialized_turn1)

            # Turn 2: Follow-up retains prior server-rebuilt conversation_history
            captured_payloads.clear()
            res2 = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/messages/',
                {'message': 'What is their deal margin and email?'},
            )
            self.assertEqual(res2.status_code, 200)
            self.assertTrue(
                any(
                    'conversation_history' in p and len(p['conversation_history']) >= 2
                    for p in captured_payloads
                )
            )
            # Still strips hidden fields on follow-up
            serialized_turn2 = json.dumps(captured_payloads)
            self.assertNotIn('secret-tema@temaport.gh', serialized_turn2)
            self.assertNotIn('42.50', serialized_turn2)

        # Now revoke Rep's read access to Deal; prior turn referencing Deal must be redacted!
        self.restricted_role.object_rights = {
            **self.restricted_role.object_rights,
            'deal': {'create': False, 'read': False, 'update': False, 'delete': False},
        }
        self.restricted_role.save(update_fields=['object_rights'])

        detail_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/'
        )
        self.assertEqual(detail_res.status_code, 200)
        msgs = detail_res.json()['messages']
        self.assertTrue(any(m.get('redacted') is True for m in msgs))

        # Turn 3: Rebuilt server history drops redacted deal turns completely
        captured_payloads.clear()
        with patch('mainapp.service.ai_assist_service.generate_structured_json', side_effect=fake_llm):
            res3 = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/messages/',
                {'message': 'Remind me what we discussed'},
            )
        self.assertEqual(res3.status_code, 200)
        for p in captured_payloads:
            for h in p.get('conversation_history') or []:
                self.assertNotIn('Tema Conveyor Upgrade', h.get('content', ''))

    def test_hybrid_router_disambiguation_and_pending_card_persists(self):
        self.client.force_login(self.owner)
        # Ambiguous match: "Kora" matches 2 accounts
        with patch('mainapp.service.ai_assist_service.generate_structured_json') as mock_llm:
            mock_llm.return_value = _mock_resp({
                'assist_type': 'follow_up_draft',
                'object_key': 'account',
                'record_query': 'Kora',
                'instruction': 'Check in on renewal',
            })
            res_amb = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/chat/',
                {'message': 'Draft a follow-up for Kora'},
            )
        self.assertEqual(res_amb.status_code, 200)
        conv_id = res_amb.json()['conversation']['id']
        disambig = res_amb.json()['assistant_message']['metadata'].get('disambiguation') or {}
        candidates = disambig.get('candidates') or []
        self.assertEqual(len(candidates), 2)
        self.assertEqual(Activity.objects.filter(workspace=self.workspace).count(), 0)

        # User clicks a candidate -> explicit mode runs follow_up_draft and creates pending_confirmation card
        chosen = candidates[0]
        with patch('mainapp.service.ai_assist_service.generate_structured_json') as mock_llm:
            mock_llm.return_value = _mock_resp({
                'subject': 'Checking in',
                'body': 'Hello team, checking in on your renewal.',
                'note_summary': 'Sent renewal check-in draft.',
            })
            res_draft = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/messages/',
                {
                    'mode': 'follow_up_draft',
                    'object_key': chosen['object_key'],
                    'record_id': chosen['record_id'],
                    'message': 'Draft follow-up for ' + chosen['label'],
                    'set_pinned_context': True,
                    'pinned_object_key': chosen['object_key'],
                    'pinned_record_id': chosen['record_id'],
                },
            )
        self.assertEqual(res_draft.status_code, 200)
        run_id = res_draft.json()['assistant_message']['assist_run']['id']
        self.assertEqual(res_draft.json()['assistant_message']['assist_run']['status'], 'pending_confirmation')
        self.assertEqual(Activity.objects.filter(workspace=self.workspace).count(), 0)

        # Asking a follow-up question keeps the earlier pending confirmation card pending
        with patch('mainapp.service.ai_assist_service.generate_structured_json') as mock_llm:
            mock_llm.side_effect = [
                _mock_resp({'assist_type': 'workspace_question', 'object_key': '', 'record_query': '', 'instruction': ''}),
                _mock_resp({'selected_objects': ['account'], 'search_terms': ['Kora']}),
                _mock_resp({'answer': 'Both Kora accounts are active.', 'key_findings': [], 'citation_keys': []}),
            ]
            res_follow = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/messages/',
                {'message': 'Are there any other notes on them?'},
            )
        self.assertEqual(res_follow.status_code, 200)
        self.assertEqual(res_follow.json()['conversation']['pending_confirmations_count'], 1)
        self.assertEqual(AIAssistRun.objects.get(id=run_id).status, 'pending_confirmation')

        # Natural-language paste_to_record creates pending_confirmation with zero DB writes
        before_accounts = Account.objects.filter(workspace=self.workspace).count()
        with patch('mainapp.service.ai_assist_service.generate_structured_json') as mock_llm:
            mock_llm.side_effect = [
                _mock_resp({
                    'assist_type': 'paste_to_record',
                    'object_key': 'account',
                    'record_query': '',
                    'instruction': '',
                    'paste_mode': 'create',
                }),
                _mock_resp({
                    'extracted_fields': {'name': 'Savannah Solar Ltd', 'city': 'Accra'},
                    'summary': 'Extracted 2 fields for Account.',
                }),
            ]
            res_paste = self._post_json(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/conversations/{conv_id}/messages/',
                {'message': 'Create an account from this: Savannah Solar Ltd, Accra'},
            )
        self.assertEqual(res_paste.status_code, 200)
        paste_run = res_paste.json()['assistant_message']['assist_run']
        self.assertEqual(paste_run['status'], 'pending_confirmation')
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), before_accounts)
        self.assertEqual(res_paste.json()['conversation']['pending_confirmations_count'], 2)

        # Declining leaves records unchanged
        dec_res = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/{paste_run["id"]}/decline/',
            {},
        )
        self.assertEqual(dec_res.status_code, 200)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), before_accounts)
        self.assertEqual(AIAssistRun.objects.get(id=paste_run['id']).status, 'declined')
