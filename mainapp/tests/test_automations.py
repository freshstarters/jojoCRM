from datetime import date, timedelta
from decimal import Decimal
import json

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    Account,
    Activity,
    Appointment,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Contact,
    Contract,
    CustomField,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    InAppNotification,
    InventoryStock,
    MailboxConnection,
    Policy,
    Product,
    Role,
    User,
    Visit,
    Warehouse,
    Workspace,
    WorkspaceTable,
)
from ..service.automation_service import run_scheduled_automations
from ..service.catalog_service import initialize_workspace_catalog
from ..service.inventory_service import upsert_inventory_stock
from ..service.role_service import FIELD_RIGHT_HIDDEN, ensure_workspace_default_roles
from ..tasks import run_scheduled_automations_task


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@jojocrm.test',
)
class AutomationsAndNotificationsTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-industrial',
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

        self.staff = User.objects.create_user(
            email='staff@kora.test',
            password='Password123!',
            workspace=self.workspace,
            role=self.staff_role,
            email_verified=True,
        )

        self.auto_role = Role.objects.create(
            workspace=self.workspace,
            name='Automation Manager',
            automations=True,
            object_rights={
                'account': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contact': {'create': True, 'read': True, 'update': True, 'delete': False},
                'deal': {'create': True, 'read': True, 'update': True, 'delete': False},
                'activity': {'create': True, 'read': True, 'update': True, 'delete': False},
                'custom_table': {'create': True, 'read': True, 'update': True, 'delete': False},
            },
        )
        self.auto_user = User.objects.create_user(
            email='auto@kora.test',
            password='Password123!',
            workspace=self.workspace,
            role=self.auto_role,
            email_verified=True,
        )

    def _login(self, user: User):
        self.client.force_login(user)

    def test_role_switch_gating_for_automations(self):
        self._login(self.staff)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Blocked rule',
                    'trigger_type': 'record_created',
                    'trigger_object_key': 'contact',
                    'if_actions': [],
                    'else_actions': [],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 403)

        self._login(self.auto_user)
        res_ok = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Allowed rule',
                    'trigger_type': 'record_created',
                    'trigger_object_key': 'contact',
                    'if_actions': [
                        {
                            'type': 'in_app_notification',
                            'config': {
                                'recipient_mode': 'rule_owner',
                                'title': 'New contact',
                                'message': 'Created',
                            },
                        }
                    ],
                    'else_actions': [],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(res_ok.status_code, 201)

    def test_field_changed_if_else_sends_email_on_matched_branch_only(self):
        self._login(self.owner)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Contact city email',
                    'trigger_type': 'field_changed',
                    'trigger_object_key': 'contact',
                    'trigger_config': {'field_key': 'title'},
                    'condition_match': 'all',
                    'conditions': [{'field': 'title', 'operator': 'equals', 'value': 'Director'}],
                    'if_actions': [
                        {
                            'type': 'send_email',
                            'config': {
                                'sender_mode': 'transactional',
                                'to': '{{record.email}}',
                                'subject': 'Welcome Director {{record.name}}',
                                'body': 'Director branch fired.',
                            },
                        }
                    ],
                    'else_actions': [
                        {
                            'type': 'send_email',
                            'config': {
                                'sender_mode': 'transactional',
                                'to': '{{record.email}}',
                                'subject': 'Standard update {{record.name}}',
                                'body': 'Else branch fired.',
                            },
                        }
                    ],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        rule_id = res.json()['rule']['id']

        c_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/',
            data=json.dumps({'name': 'Efua Mensah', 'email': 'efua@kora.test', 'title': 'Analyst'}),
            content_type='application/json',
        )
        self.assertEqual(c_res.status_code, 201)
        contact_id = c_res.json()['record']['id']
        self.assertEqual(len(mail.outbox), 0)

        # Update title -> Director (matches IF branch)
        u_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{contact_id}/',
            data=json.dumps({'title': 'Director'}),
            content_type='application/json',
        )
        self.assertEqual(u_res.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Welcome Director Efua Mensah', mail.outbox[0].subject)
        self.assertNotIn('Else branch fired', mail.outbox[0].body)

        ex = AutomationExecution.objects.filter(rule_id=rule_id).latest('id')
        self.assertEqual(ex.matched_branch, AutomationExecution.BRANCH_IF)
        self.assertEqual(ex.status, AutomationExecution.STATUS_SUCCESS)

        # Update title -> Manager (matches ELSE branch)
        mail.outbox.clear()
        u_res2 = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{contact_id}/',
            data=json.dumps({'title': 'Manager'}),
            content_type='application/json',
        )
        self.assertEqual(u_res2.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Standard update Efua Mensah', mail.outbox[0].subject)

    def test_custom_table_and_single_script_action_per_branch(self):
        table = CustomTable.objects.create(
            workspace=self.workspace,
            object_key='custom_inspections',
            name='Inspections',
            plural_name='Inspections',
            code_prefix='INS',
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=table,
            key='title',
            label='Title',
            field_type=CustomField.TYPE_TEXT,
            is_primary=True,
            position=0,
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=table,
            key='score',
            label='Score',
            field_type=CustomField.TYPE_NUMBER,
            position=1,
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=table,
            key='grade',
            label='Grade',
            field_type=CustomField.TYPE_TEXT,
            position=2,
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=table,
            key='calc_grade',
            label='Calc Grade',
            field_type=CustomField.TYPE_SCRIPT,
            script_expression='SET("grade", IF(FIELD("score") >= 80, "PASS", "REVIEW"))',
            position=3,
        )

        self._login(self.owner)
        # Reject >1 script action on a single branch
        bad_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Two scripts',
                    'trigger_type': 'record_created',
                    'trigger_object_key': 'custom_inspections',
                    'if_actions': [
                        {'type': 'run_script', 'config': {'table_key': 'custom_inspections', 'script_field_key': 'calc_grade'}},
                        {'type': 'run_script', 'config': {'table_key': 'custom_inspections', 'script_field_key': 'calc_grade'}},
                    ],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(bad_res.status_code, 400)

        # Save valid rule with 1 script action on IF branch
        ok_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Grade inspection',
                    'trigger_type': 'record_created',
                    'trigger_object_key': 'custom_inspections',
                    'conditions': [{'field': 'score', 'operator': 'greater_or_equal', 'value': 80}],
                    'if_actions': [
                        {
                            'type': 'run_script',
                            'config': {
                                'table_key': 'custom_inspections',
                                'script_field_key': 'calc_grade',
                            },
                        }
                    ],
                    'else_actions': [],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(ok_res.status_code, 201)
        rule_id = ok_res.json()['rule']['id']

        with self.captureOnCommitCallbacks(execute=True):
            rec_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/records/custom_inspections/',
                data=json.dumps({'values': {'title': 'Batch A', 'score': 92}}),
                content_type='application/json',
            )
        self.assertEqual(rec_res.status_code, 201)
        rec_id = rec_res.json()['record']['id']
        rec = CustomRecord.objects.get(id=rec_id)
        self.assertEqual(rec.values.get('grade'), 'PASS')

        ex = AutomationExecution.objects.filter(rule_id=rule_id).latest('id')
        self.assertEqual(ex.matched_branch, AutomationExecution.BRANCH_IF)
        self.assertEqual(ex.status, AutomationExecution.STATUS_SUCCESS)
        self.assertEqual(ex.action_results[0]['action_type'], 'run_script')

    def test_loop_and_code_steps_rejected_and_private_webhook_refused_and_logged(self):
        self._login(self.owner)
        for bad_type in ('loop', 'for', 'while', 'code', 'custom_code'):
            res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/',
                data=json.dumps(
                    {
                        'name': f'Bad {bad_type}',
                        'trigger_type': 'record_created',
                        'trigger_object_key': 'contact',
                        'if_actions': [{'type': bad_type, 'config': {}}],
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 400)

        # Private / loopback / link-local webhook URLs are refused at runtime and logged
        for url in (
            'http://127.0.0.1:8000/hook',
            'https://10.0.0.5/hook',
            'http://169.254.169.254/latest/meta-data',
            'https://localhost/internal',
        ):
            rule_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/',
                data=json.dumps(
                    {
                        'name': f'Webhook {url}',
                        'trigger_type': 'daily_schedule',
                        'if_actions': [{'type': 'webhook', 'config': {'url': url, 'method': 'POST'}}],
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(rule_res.status_code, 201)
            rule_id = rule_res.json()['rule']['id']

            run_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/automations/{rule_id}/run/',
                data=json.dumps({}),
                content_type='application/json',
            )
            self.assertEqual(run_res.status_code, 200)
            ex = run_res.json()['execution']
            self.assertEqual(ex['status'], 'refused')
            self.assertIn('refused', ex['error_message'].lower())

    def test_low_stock_and_scheduled_date_offset_automations(self):
        wh = Warehouse.objects.create(workspace=self.workspace, name='Main', code='MAIN', is_default=True)
        prod = Product.objects.create(workspace=self.workspace, name='Pump', sku='PMP-1', unit_price=100)
        upsert_inventory_stock(
            self.workspace,
            self.owner,
            {'warehouse_id': wh.id, 'product_id': prod.id, 'quantity_on_hand': '20', 'reorder_level': '5'},
        )

        self._login(self.owner)
        low_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Low stock alert',
                    'trigger_type': 'low_stock',
                    'if_actions': [
                        {
                            'type': 'in_app_notification',
                            'config': {
                                'recipient_mode': 'rule_owner',
                                'title': 'Low stock: {{record.label}}',
                                'message': 'Reorder needed.',
                            },
                        }
                    ],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(low_res.status_code, 201)

        with self.captureOnCommitCallbacks(execute=True):
            upsert_inventory_stock(
                self.workspace,
                self.owner,
                {'warehouse_id': wh.id, 'product_id': prod.id, 'quantity_on_hand': '3'},
            )
        self.assertTrue(
            InAppNotification.objects.filter(
                workspace=self.workspace,
                recipient=self.owner,
                title__startswith='Low stock:',
            ).exists()
        )

        # Date-offset & daily_schedule via Celery task + deduplication
        WorkspaceTable.objects.update_or_create(
            workspace=self.workspace,
            object_key='contract',
            defaults={'is_enabled': True},
        )
        acct = Account.objects.create(workspace=self.workspace, owner=self.owner, name='Kora Client')
        target_end = date.today() + timedelta(days=7)
        Contract.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            account=acct,
            title='Annual Support',
            start_date=date.today() - timedelta(days=30),
            end_date=target_end,
            status=Contract.STATUS_ACTIVE,
        )
        date_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/automations/',
            data=json.dumps(
                {
                    'name': 'Contract expiring in 7d',
                    'trigger_type': 'date_offset',
                    'trigger_object_key': 'contract',
                    'trigger_config': {'field_key': 'end_date', 'offset_days': -7},
                    'if_actions': [
                        {
                            'type': 'in_app_notification',
                            'config': {
                                'recipient_mode': 'record_owner',
                                'title': 'Contract expiring: {{record.label}}',
                                'message': '7 days left',
                            },
                        }
                    ],
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(date_res.status_code, 201)
        res1 = run_scheduled_automations_task.delay(self.workspace.slug, date.today().isoformat()).get()
        self.assertGreaterEqual(res1['executed'], 1)
        res2 = run_scheduled_automations(workspace=self.workspace, as_of_date=date.today())
        self.assertEqual(res2['executed'], 0)
        call_command('run_scheduled_automations', workspace=self.workspace.slug, as_of=date.today().isoformat())

    def test_notification_center_read_dismiss_mailbox_alert_and_reminders(self):
        # Create unread automation notification
        notif = InAppNotification.objects.create(
            workspace=self.workspace,
            recipient=self.staff,
            title='Deal escalated',
            message='Check deal #1',
        )
        # Create persistent mailbox needs_reconnect alert
        MailboxConnection.objects.create(
            workspace=self.workspace,
            user=self.staff,
            provider=MailboxConnection.PROVIDER_GOOGLE,
            mode=MailboxConnection.MODE_TWO_WAY,
            status=MailboxConnection.STATUS_NEEDS_RECONNECT,
            email='staff.sales@gmail.com',
            last_error='Token revoked',
        )

        # Create all 6 reminder records visible to staff
        acct = Account.objects.create(workspace=self.workspace, owner=self.staff, name='Accra Trading')
        contact = Contact.objects.create(workspace=self.workspace, owner=self.staff, account=acct, name='Yaw Boateng')
        prod = Product.objects.create(workspace=self.workspace, owner=self.staff, name='Gold Plan', unit_price=500)
        now = timezone.now()
        today = date.today()

        Activity.objects.create(
            workspace=self.workspace,
            owner=self.staff,
            assignee=self.staff,
            activity_type=Activity.TYPE_TASK,
            target_object_type='contact',
            target_object_id=contact.id,
            summary='Overdue follow-up call',
            due_at=now - timedelta(hours=3),
            is_completed=False,
        )
        Appointment.objects.create(
            workspace=self.workspace,
            owner=self.staff,
            assignee=self.staff,
            contact=contact,
            title='Demo session',
            scheduled_at=now + timedelta(days=2),
            status='Scheduled',
        )
        Visit.objects.create(
            workspace=self.workspace,
            owner=self.staff,
            assignee=self.staff,
            contact=contact,
            date=now - timedelta(days=1),
            reason='Checkup',
            follow_up='Send lab results',
        )
        Contract.objects.create(
            workspace=self.workspace,
            owner=self.staff,
            account=acct,
            title='Service Agreement',
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=10),
            status=Contract.STATUS_ACTIVE,
        )
        Policy.objects.create(
            workspace=self.workspace,
            owner=self.staff,
            account=acct,
            policy_number='POL-101',
            title='Fleet Policy',
            effective_date=today - timedelta(days=340),
            expiry_date=today + timedelta(days=25),
            renewal_date=today + timedelta(days=12),
            status=Policy.STATUS_ACTIVE,
        )
        CustomerSubscription.objects.create(
            workspace=self.workspace,
            owner=self.staff,
            account=acct,
            product=prod,
            quantity=Decimal('1.00'),
            amount=Decimal('500.00'),
            interval='month',
            status=CustomerSubscription.STATUS_ACTIVE,
            start_date=today - timedelta(days=30),
            next_billing_date=today,
        )

        # Ensure Healthcare/Insurance/Commercial objects are enabled for this test workspace
        for obj_key in ('appointment', 'visit', 'policy', 'contract', 'customer_subscription'):
            WorkspaceTable.objects.update_or_create(
                workspace=self.workspace,
                object_key=obj_key,
                defaults={'is_enabled': True},
            )

        self._login(self.staff)
        res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/notifications/')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['unread_notifications_count'], 1)
        self.assertEqual(data['mailbox_alerts_count'], 1)
        self.assertEqual(data['unread_count'], 2)
        categories = {r['category'] for r in data['reminders']}
        self.assertEqual(
            categories,
            {
                'overdue_task',
                'upcoming_appointment',
                'visit_followup',
                'expiring_contract',
                'policy_renewal',
                'due_subscription',
            },
        )

        # Mark notification read -> unread_notifications_count drops to 0, mailbox alert remains
        read_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/notifications/{notif.id}/read/'
        )
        self.assertEqual(read_res.status_code, 200)
        self.assertTrue(read_res.json()['notification']['is_read'])

        # Dismiss notification -> removed from inbox
        dis_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/notifications/{notif.id}/dismiss/'
        )
        self.assertEqual(dis_res.status_code, 200)

        # Mute overdue_tasks and hide visit.follow_up via S2.4 field rights
        self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/notifications/preferences/',
            data=json.dumps({'overdue_tasks_enabled': False}),
            content_type='application/json',
        )
        self.staff_role.field_rights = {'visit': {'follow_up': FIELD_RIGHT_HIDDEN}}
        self.staff_role.save(update_fields=['field_rights'])

        res_after = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/notifications/')
        data_after = res_after.json()
        self.assertEqual(len(data_after['notifications']), 0)
        self.assertEqual(data_after['unread_count'], 1)  # mailbox needs_reconnect alert
        cats_after = {r['category'] for r in data_after['reminders']}
        self.assertNotIn('overdue_task', cats_after)
        self.assertNotIn('visit_followup', cats_after)
