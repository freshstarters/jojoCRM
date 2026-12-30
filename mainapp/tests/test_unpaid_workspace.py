import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    CustomTable,
    CustomRecord,
    SeatBillingPayment,
    UnattendedAgentRun,
    User,
    Workspace,
    WorkspaceInvite,
    WorkspaceSeatSubscription,
)
from ..service.ai_assist_service import run_ai_assist
from ..service.ai_chat_service import create_conversation, send_chat_message
from ..service.automation_service import (
    execute_automation_rule,
    run_scheduled_automations,
    trigger_record_automations,
)
from ..service.role_service import compute_user_permissions_version, ensure_workspace_default_roles
from ..service.seat_billing_service import (
    WORKSPACE_UNPAID_CODE,
    is_workspace_unpaid,
    process_due_seat_billing,
)
from ..service.unattended_agent_service import execute_unattended_agent_action


@override_settings(
    PAYSTACK_SECRET_KEY='sk_test_unpaid_ws',
    PAYSTACK_WEBHOOK_SECRET='',
    SEAT_PRICE_MONTHLY_GHS='40.00',
    SEAT_PRICE_YEARLY_GHS='400.00',
    SEAT_MINIMUM_BILLABLE_SEATS=5,
    SEAT_TRIAL_DAYS=60,
    APP_BASE_URL='http://localhost:5173',
)
class UnpaidWorkspaceTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Unpaid Ltd',
            slug='kora-unpaid',
            business_type='general_services',
            business_type_label='General services',
        )
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner = User.objects.create_user(
            email='owner@koraunpaid.example',
            workspace=self.workspace,
            role=self.owner_role,
            password='StrongPassword123!',
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])

        self.account = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Volta Steel Co',
        )
        self.sub = WorkspaceSeatSubscription.objects.create(
            workspace=self.workspace,
            status=WorkspaceSeatSubscription.STATUS_UNPAID,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_method=WorkspaceSeatSubscription.METHOD_CARD,
            auto_renew=False,
        )

    def _login(self, user=None):
        self.client.force_login(user or self.owner)

    def test_unpaid_workspace_allows_signin_reads_and_export(self):
        # Sign in works
        login_res = self.client.post(
            '/api/v1/login/',
            data=json.dumps({
                'email': self.owner.email,
                'password': 'StrongPassword123!',
            }),
            content_type='application/json',
        )
        self.assertEqual(login_res.status_code, 200)
        login_body = login_res.json()
        self.assertTrue(login_body['permissions']['workspace_read_only'])
        self.assertTrue(login_body['seat_billing']['is_unpaid'])
        self.assertTrue(login_body['seat_billing']['read_only'])

        # Record list & detail GET work
        list_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/records/account/')
        self.assertEqual(list_res.status_code, 200)
        detail_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{self.account.id}/'
        )
        self.assertEqual(detail_res.status_code, 200)

        # CSV export works while unpaid
        export_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/export/'
        )
        self.assertEqual(export_res.status_code, 200)
        self.assertIn('Volta Steel Co', export_res.content.decode('utf-8'))

        # Personal theme toggle stays allowed
        theme_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/personal/',
            data=json.dumps({'mode': 'dark'}),
            content_type='application/json',
        )
        self.assertNotEqual(theme_res.status_code, 402)

    def test_unpaid_workspace_refuses_writes_sends_automations_scripts_and_ai_http(self):
        self._login()
        slug = self.workspace.slug

        blocked_calls = [
            ('post', f'/api/v1/workspaces/{slug}/records/account/', {'name': 'Blocked Co'}),
            ('patch', f'/api/v1/workspaces/{slug}/records/account/{self.account.id}/', {'name': 'Edited'}),
            ('post', f'/api/v1/workspaces/{slug}/records/account/bulk-action/', {'action': 'delete', 'ids': [self.account.id]}),
            ('post', f'/api/v1/workspaces/{slug}/records/account/{self.account.id}/send-email/', {'to': 'a@b.com', 'subject': 'Hi', 'body': 'Test'}),
            ('post', f'/api/v1/workspaces/{slug}/sms-wallet/send/', {'to': '+233200000000', 'message': 'Hi'}),
            ('post', f'/api/v1/workspaces/{slug}/records/account/{self.account.id}/send-whatsapp/', {'message': 'Hi'}),
            ('post', f'/api/v1/workspaces/{slug}/automations/run-scheduled/', {}),
            ('post', f'/api/v1/workspaces/{slug}/custom-tables/sample/scripts/run/', {'record_id': 1, 'expression': '1+1'}),
            ('post', f'/api/v1/workspaces/{slug}/ai/assists/run/', {'assist_type': 'workspace_question', 'question': 'Hi'}),
            ('post', f'/api/v1/workspaces/{slug}/ai/chat/', {'message': 'Hello Jojo'}),
            ('post', '/api/v1/mailbox/sync/', {}),
        ]

        for method, url, payload in blocked_calls:
            fn = getattr(self.client, method)
            res = fn(url, data=json.dumps(payload), content_type='application/json')
            self.assertEqual(res.status_code, 402, f'Expected 402 for {method.upper()} {url}, got {res.status_code}')
            body = res.json()
            self.assertEqual(body.get('code'), WORKSPACE_UNPAID_CODE)
            self.assertTrue(body.get('workspace_read_only'))

        # Account record was not mutated
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, 'Volta Steel Co')

    def test_unpaid_workspace_service_guards_refuse_automation_agent_and_ai(self):
        rule = AutomationRule.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Daily check',
            is_active=True,
            trigger_type=AutomationRule.TRIGGER_DAILY_SCHEDULE,
            if_actions=[],
        )

        # Scheduled automations skip unpaid workspace
        sched = run_scheduled_automations(workspace=self.workspace)
        self.assertEqual(sched['executed'], 0)
        self.assertGreaterEqual(sched['skipped'], 1)

        # Direct rule execution records refused execution
        ex = execute_automation_rule(rule, record=self.account, object_key='account')
        self.assertEqual(ex.status, AutomationExecution.STATUS_REFUSED)
        self.assertIn('unpaid', ex.error_message.lower())

        # Record-triggered automation returns without creating execution
        before_count = AutomationExecution.objects.filter(rule=rule).count()
        trigger_record_automations(self.workspace, 'account', self.account, 'updated')
        self.assertEqual(AutomationExecution.objects.filter(rule=rule).count(), before_count)

        # Unattended agent refuses without executing LLM
        agent_result = execute_unattended_agent_action(
            rule=rule,
            config={'allowed_objects': ['account'], 'allow_send_email': False},
            acting_user=self.owner,
            record=self.account,
            object_key='account',
            execution=ex,
            rendered_instruction='Update account name to Hacked',
        )
        self.assertEqual(agent_result['status'], 'refused')
        self.assertEqual(agent_result['refusal_category'], 'billing')
        self.assertTrue(UnattendedAgentRun.objects.filter(workspace=self.workspace, status='refused').exists())

        # On-demand AI assist & Jojo chat raise HTTP 402 CrmDomainError
        with self.assertRaises(CrmDomainError) as ctx1:
            run_ai_assist(self.workspace, self.owner, {'assist_type': 'workspace_question', 'question': 'Hi'})
        self.assertEqual(ctx1.exception.status_code, 402)

        with self.assertRaises(CrmDomainError) as ctx2:
            create_conversation(self.workspace, self.owner, {'title': 'Blocked'})
        self.assertEqual(ctx2.exception.status_code, 402)

        with self.assertRaises(CrmDomainError) as ctx3:
            send_chat_message(self.workspace, self.owner, None, {'message': 'Hello'})
        self.assertEqual(ctx3.exception.status_code, 402)

    def test_lazy_expiration_transitions_prepaid_workspace_to_unpaid(self):
        self.sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
        self.sub.payment_method = WorkspaceSeatSubscription.METHOD_MOBILE_MONEY
        self.sub.auto_renew = False
        self.sub.current_period_end = timezone.now() - timedelta(minutes=5)
        self.sub.save()

        self.assertTrue(is_workspace_unpaid(self.workspace))
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, WorkspaceSeatSubscription.STATUS_UNPAID)
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=self.workspace,
                object_type='seat_subscription',
                new_value='unpaid',
            ).exists()
        )

    def test_successful_payment_lifts_unpaid_state_and_restores_edits(self):
        self._login()
        unpaid_ver = compute_user_permissions_version(self.owner, self.workspace)
        self.assertTrue(unpaid_ver.endswith(':b1'))

        # Billing PATCH still allowed while unpaid
        patch_billing = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/',
            data=json.dumps({'billing_interval': 'monthly'}),
            content_type='application/json',
        )
        self.assertEqual(patch_billing.status_code, 200)

        # Create pending card payment & verify via mocked Paystack
        payment = SeatBillingPayment.objects.create(
            workspace=self.workspace,
            subscription=self.sub,
            initiated_by=self.owner,
            reference='seat_recover_001',
            kind=SeatBillingPayment.KIND_CARD_PAYMENT,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_channel='card',
            seat_count=5,
            unit_price_ghs='40.00',
            amount_ghs='200.00',
            currency='GHS',
            status=SeatBillingPayment.STATUS_PENDING,
        )

        mock_verify = {
            'status': 'success',
            'id': 987654321,
            'amount': 20000,
            'currency': 'GHS',
            'channel': 'card',
            'authorization': {
                'authorization_code': 'AUTH_recover_123',
                'reusable': True,
                'card_type': 'visa',
                'last4': '4081',
                'exp_month': '12',
                'exp_year': '2029',
                'bank': 'TEST BANK',
            },
            'customer': {'customer_code': 'CUS_recover_123'},
        }

        with patch(
            'mainapp.service.seat_billing_service.verify_paystack_transaction',
            return_value=mock_verify,
        ):
            verify_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/billing/verify/',
                data=json.dumps({'reference': payment.reference}),
                content_type='application/json',
            )
        self.assertEqual(verify_res.status_code, 200)
        verify_body = verify_res.json()
        self.assertTrue(verify_body['verified'])
        self.assertEqual(verify_body['subscription']['status'], 'active')
        self.assertFalse(verify_body['subscription']['is_unpaid'])

        active_ver = compute_user_permissions_version(self.owner, self.workspace)
        self.assertTrue(active_ver.endswith(':b0'))
        self.assertNotEqual(unpaid_ver, active_ver)

        # Edit now succeeds again
        edit_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{self.account.id}/',
            data=json.dumps({'name': 'Volta Steel Recovered'}),
            content_type='application/json',
        )
        self.assertEqual(edit_res.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, 'Volta Steel Recovered')

    def test_unpaid_workspace_skips_two_way_mailbox_sync(self):
        from ..models import MailboxConnection
        from ..service.mailbox_service import sync_mailbox_connection

        conn = MailboxConnection.objects.create(
            workspace=self.workspace,
            user=self.owner,
            provider=MailboxConnection.PROVIDER_GOOGLE,
            email=self.owner.email,
            mode=MailboxConnection.MODE_TWO_WAY,
            status=MailboxConnection.STATUS_CONNECTED,
            granted_scopes='https://www.googleapis.com/auth/gmail.readonly',
            encrypted_access_token='dummy',
        )
        res = sync_mailbox_connection(conn, force=True)
        self.assertTrue(res.get('skipped_unpaid'))
        self.assertEqual(res.get('synced_count'), 0)
