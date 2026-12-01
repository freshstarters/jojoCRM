import json
import socket
import time
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from ..integrations.script_http_client import MAX_HTTP_RESPONSE_BYTES
from ..models import (
    Account,
    AuditLog,
    CustomField,
    CustomRecord,
    CustomTable,
    ScriptAllowedUrl,
    User,
    Workspace,
)
from ..service.role_service import ensure_workspace_default_roles
from ..service.script_sandbox_service import (
    MAX_EVAL_STEPS,
    SCRIPT_TIMEOUT_SECONDS,
    evaluate_script_expression,
)


class ScriptSandboxTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-industrial',
            business_type='general_services',
            business_type_label='General services',
        )
        self.owner = User.objects.create_user(
            email='owner@kora.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner.role = self.owner_role
        self.owner.save(update_fields=['role'])

        self.staff = User.objects.create_user(
            email='staff@kora.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
            role=self.staff_role,
        )

        # Second workspace for cross-workspace isolation tests
        self.other_workspace = Workspace.objects.create(
            name='Other Workspace',
            slug='other-ws',
            business_type='general_services',
            business_type_label='General services',
        )
        self.other_owner = User.objects.create_user(
            email='other@other.test',
            workspace=self.other_workspace,
            password='Password123!',
            email_verified=True,
        )
        self.other_workspace.created_by = self.other_owner
        self.other_workspace.save(update_fields=['created_by'])
        other_owner_role, _ = ensure_workspace_default_roles(self.other_workspace)
        self.other_owner.role = other_owner_role
        self.other_owner.save(update_fields=['role'])
        self.other_account = Account.objects.create(
            workspace=self.other_workspace,
            name='Secret Rival Co',
            city='Kumasi',
            owner=self.other_owner,
            created_by=self.other_owner,
        )

        self.account = Account.objects.create(
            workspace=self.workspace,
            name='Kora Industrial Ltd',
            city='Accra',
            owner=self.owner,
            created_by=self.owner,
        )

    def _login(self, user):
        self.client.force_login(user)

    def _create_table(self, name: str, plural_name: str, extra_fields: list[dict] | None = None):
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({
                'name': name,
                'plural_name': plural_name,
                'fields': extra_fields or [],
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()['custom_table']

    def test_computed_script_field_writes_on_save_and_logs_audit(self):
        self._login(self.owner)
        tbl = self._create_table(
            'Shipment',
            'Shipments',
            [
                {'label': 'Weight', 'field_type': 'number'},
                {'label': 'Rate', 'field_type': 'number'},
                {
                    'label': 'Total Cost',
                    'field_type': 'script',
                    'script_expression': 'ROUND(weight * rate, 2)',
                },
                {
                    'label': 'Tier',
                    'field_type': 'script',
                    'script_expression': 'IF(weight >= 10, UPPER("heavy"), LOWER("Standard"))',
                },
            ],
        )
        obj_key = tbl['object_key']

        create_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{obj_key}/',
            data=json.dumps({'values': {'name': 'Accra Freight', 'weight': 12.5, 'rate': 40}}),
            content_type='application/json',
        )
        self.assertEqual(create_res.status_code, 201, create_res.content)
        rec = create_res.json()['record']
        self.assertEqual(rec['values']['total_cost'], 500)
        self.assertEqual(rec['values']['tier'], 'HEAVY')
        self.assertEqual(rec['script_meta']['total_cost']['status'], 'ok')

        # Verify audit log has ACTOR_KIND_SCRIPT entry
        script_logs = AuditLog.objects.filter(
            workspace=self.workspace,
            object_type=obj_key,
            object_id=rec['id'],
            actor_kind=AuditLog.ACTOR_KIND_SCRIPT,
        )
        self.assertTrue(script_logs.filter(field_name='total_cost', new_value=500).exists())
        self.assertTrue(script_logs.filter(field_name='tier', new_value='HEAVY').exists())

    def test_standard_functions_empty_text_date_math(self):
        self._login(self.owner)
        tbl = self._create_table(
            'Contract Check',
            'Contract Checks',
            [
                {'label': 'Notes', 'field_type': 'text'},
                {'label': 'Start', 'field_type': 'date'},
                {
                    'label': 'Summary',
                    'field_type': 'script',
                    'script_expression': (
                        'CONCAT(IF(IS_EMPTY(notes), "No notes", TRIM(notes)), '
                        '" | ", DATE_ADD(start, 7), " | ", DATE_DIFF("2026-12-10", start))'
                    ),
                },
            ],
        )
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'Check 1', 'notes': '   ', 'start': '2026-12-01'}}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()['record']['values']['summary'], 'No notes | 2026-12-08 | 9')

    def test_lookup_and_child_rollups_sum_count_min_max_auto_refresh(self):
        self._login(self.owner)
        # Parent table: Project -> Account, with rollups from Task
        projects_tbl = self._create_table(
            'Project',
            'Projects',
            [
                {
                    'label': 'Account',
                    'field_type': 'relation',
                    'relation_target_object_key': 'account',
                },
                {
                    'label': 'Account City',
                    'field_type': 'script',
                    'script_expression': 'LOOKUP("account", "city")',
                },
            ],
        )
        tasks_tbl = self._create_table(
            'Task Item',
            'Task Items',
            [
                {
                    'label': 'Project',
                    'field_type': 'relation',
                    'relation_target_object_key': projects_tbl['object_key'],
                },
                {'label': 'Hours', 'field_type': 'number'},
            ],
        )

        # Add rollup script fields to Project now that Task Item exists
        for label, expr in [
            ('Total Hours', f'SUM("{tasks_tbl["object_key"]}", "hours")'),
            ('Task Count', f'COUNT("{tasks_tbl["object_key"]}")'),
            ('Min Hours', f'MIN("{tasks_tbl["object_key"]}", "hours")'),
            ('Max Hours', f'MAX("{tasks_tbl["object_key"]}", "hours")'),
        ]:
            f_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{projects_tbl["object_key"]}/fields/',
                data=json.dumps({'label': label, 'field_type': 'script', 'script_expression': expr}),
                content_type='application/json',
            )
            self.assertEqual(f_res.status_code, 201, f_res.content)

        # Create project linked to Account
        p_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{projects_tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'Solar Rollout', 'account': self.account.id}}),
            content_type='application/json',
        )
        self.assertEqual(p_res.status_code, 201)
        project_id = p_res.json()['record']['id']
        self.assertEqual(p_res.json()['record']['values']['account_city'], 'Accra')
        self.assertEqual(p_res.json()['record']['values']['task_count'], 0)

        # Create 2 child tasks -> parent rollups auto-refresh
        t1 = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{tasks_tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'Survey', 'project': project_id, 'hours': 4}}),
            content_type='application/json',
        )
        self.assertEqual(t1.status_code, 201)
        t2 = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{tasks_tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'Install', 'project': project_id, 'hours': 12}}),
            content_type='application/json',
        )
        self.assertEqual(t2.status_code, 201)

        p_detail = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{projects_tbl["object_key"]}/{project_id}/'
        ).json()['record']
        self.assertEqual(p_detail['values']['total_hours'], 16)
        self.assertEqual(p_detail['values']['task_count'], 2)
        self.assertEqual(p_detail['values']['min_hours'], 4)
        self.assertEqual(p_detail['values']['max_hours'], 12)

    def test_cross_workspace_read_and_write_refused(self):
        self._login(self.owner)
        tbl = self._create_table(
            'Audit Probe',
            'Audit Probes',
            [
                {
                    'label': 'Cross Read',
                    'field_type': 'script',
                    'script_expression': f'GET_RECORD("account", {self.other_account.id}, "name")',
                },
                {
                    'label': 'Cross Write',
                    'field_type': 'script',
                    'script_expression': f'WRITE_RECORD("account", {self.other_account.id}, "city", "Hacked")',
                },
            ],
        )
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'Probe 1'}}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        rec = res.json()['record']
        self.assertEqual(rec['script_meta']['cross_read']['status'], 'error')
        self.assertIn('not found in this workspace', rec['script_meta']['cross_read']['error'].lower())
        self.assertEqual(rec['script_meta']['cross_write']['status'], 'error')
        self.other_account.refresh_from_db()
        self.assertEqual(self.other_account.city, 'Kumasi')

    def test_protected_objects_and_script_chaining_refused(self):
        self._login(self.owner)
        tbl = self._create_table(
            'Guard Test',
            'Guard Tests',
            [
                {'label': 'Score', 'field_type': 'number'},
                {
                    'label': 'Computed',
                    'field_type': 'script',
                    'script_expression': 'score * 2',
                },
            ],
        )
        rec_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'Row 1', 'score': 5}}),
            content_type='application/json',
        )
        rec_id = rec_res.json()['record']['id']

        for bad_expr in [
            f'WRITE_RECORD("role", {self.staff_role.id}, "name", "Admin")',
            'WRITE_RECORD("billing", 1, "plan", "free")',
            'SET("computed", 999)',
            f'WRITE_RECORD("{tbl["object_key"]}", {rec_id}, "computed", 999)',
        ]:
            run_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{tbl["object_key"]}/scripts/run/',
                data=json.dumps({'record_id': rec_id, 'script_expression': bad_expr}),
                content_type='application/json',
            )
            self.assertEqual(run_res.status_code, 200)
            self.assertFalse(run_res.json()['ok'], bad_expr)

    def test_owner_only_allowlist_and_private_network_url_refused_at_runtime(self):
        # Staff cannot edit allowlist
        self._login(self.staff)
        staff_post = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/scripts/allowlist/',
            data=json.dumps({'url_prefix': 'https://api.example.com'}),
            content_type='application/json',
        )
        self.assertEqual(staff_post.status_code, 403)

        # Owner can add https:// URLs including a private IP (with warning), and runtime still refuses it
        self._login(self.owner)
        for private_url in [
            'https://127.0.0.1/hook',
            'https://localhost/api',
            'https://10.0.0.5/data',
            'https://169.254.169.254/latest/meta-data',
            'https://192.168.1.10/status',
        ]:
            add_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/scripts/allowlist/',
                data=json.dumps({'url_prefix': private_url}),
                content_type='application/json',
            )
            self.assertEqual(add_res.status_code, 201, add_res.content)
            self.assertTrue(add_res.json()['allowed_url']['is_private_or_local'])

        tbl = self._create_table(
            'Webhook Probe',
            'Webhook Probes',
            [
                {
                    'label': 'Local Call',
                    'field_type': 'script',
                    'script_expression': 'HTTP_GET("https://127.0.0.1/hook")',
                },
                {
                    'label': 'Metadata Call',
                    'field_type': 'script',
                    'script_expression': 'HTTP_GET("https://169.254.169.254/latest/meta-data")',
                },
                {
                    'label': 'Unlisted Call',
                    'field_type': 'script',
                    'script_expression': 'HTTP_GET("https://unlisted.example.com/data")',
                },
            ],
        )
        rec_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{tbl["object_key"]}/',
            data=json.dumps({'values': {'name': 'SSRF Check'}}),
            content_type='application/json',
        )
        self.assertEqual(rec_res.status_code, 201)
        meta = rec_res.json()['record']['script_meta']
        self.assertEqual(meta['local_call']['status'], 'error')
        self.assertIn('refused', meta['local_call']['error'].lower())
        self.assertEqual(meta['metadata_call']['status'], 'error')
        self.assertIn('refused', meta['metadata_call']['error'].lower())
        self.assertEqual(meta['unlisted_call']['status'], 'error')
        self.assertIn('allowlist', meta['unlisted_call']['error'].lower())

    def test_dns_resolving_to_private_ip_is_refused(self):
        self._login(self.owner)
        ScriptAllowedUrl.objects.create(
            workspace=self.workspace,
            url_prefix='https://rebind.example.com',
            created_by=self.owner,
        )
        tbl = CustomTable.objects.create(
            workspace=self.workspace,
            object_key='custom_dns_test',
            name='DNS Test',
            plural_name='DNS Tests',
            created_by=self.owner,
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=tbl,
            key='name',
            label='Name',
            field_type='text',
            is_primary=True,
        )
        rec = CustomRecord.objects.create(
            workspace=self.workspace,
            table=tbl,
            values={'name': 'Row'},
            primary_label='Row',
        )
        with patch('mainapp.integrations.script_http_client.socket.getaddrinfo') as mock_dns:
            mock_dns.return_value = [
                (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.1.2.3', 443)),
            ]
            outcome = evaluate_script_expression(
                self.workspace,
                tbl,
                rec,
                'HTTP_GET("https://rebind.example.com/secret")',
            )
        self.assertFalse(outcome['ok'])
        self.assertIn('refused', outcome['error'].lower())

    def test_http_response_size_cap_and_step_timeout_cap(self):
        tbl = CustomTable.objects.create(
            workspace=self.workspace,
            object_key='custom_cap_test',
            name='Cap Test',
            plural_name='Cap Tests',
            created_by=self.owner,
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=tbl,
            key='name',
            label='Name',
            field_type='text',
            is_primary=True,
        )
        rec = CustomRecord.objects.create(
            workspace=self.workspace,
            table=tbl,
            values={'name': 'Row'},
            primary_label='Row',
        )

        # Exceed step cap / 1s timeout simulation
        with patch('mainapp.service.script_sandbox_service.time.monotonic') as mock_mono:
            mock_mono.side_effect = [0.0, 0.0, SCRIPT_TIMEOUT_SECONDS + 0.1, SCRIPT_TIMEOUT_SECONDS + 0.1]
            outcome = evaluate_script_expression(self.workspace, tbl, rec, '1 + 2')
        self.assertFalse(outcome['ok'])
        self.assertIn('timed out', outcome['error'].lower())

        # Oversized HTTP response
        ScriptAllowedUrl.objects.create(
            workspace=self.workspace,
            url_prefix='https://api.public-example.org',
            created_by=self.owner,
        )

        class FakeResp:
            status = 200
            def getheader(self, _k):
                return 'text/plain'
            def read(self, _n):
                return b'A' * (MAX_HTTP_RESPONSE_BYTES + 100)

        with patch('mainapp.integrations.script_http_client.socket.getaddrinfo') as mock_dns, \
             patch('mainapp.integrations.script_http_client._PinnedHttpsConnection') as mock_conn_cls:
            mock_dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]
            mock_conn = mock_conn_cls.return_value
            mock_conn.getresponse.return_value = FakeResp()
            outcome = evaluate_script_expression(
                self.workspace,
                tbl,
                rec,
                'HTTP_GET("https://api.public-example.org/big")',
            )
        self.assertFalse(outcome['ok'])
        self.assertIn('limit', outcome['error'].lower())

    def test_script_enforces_visibility_hidden_fields_and_locked_invoice(self):
        from ..models import CustomField, CustomRecord, CustomTable, Deal, Invoice, InvoiceStatus, Role, User

        tbl = CustomTable.objects.create(
            workspace=self.workspace,
            name='Review Log',
            plural_name='Review Logs',
            object_key='custom_review_log',
            created_by=self.owner,
        )
        CustomField.objects.create(
            workspace=self.workspace,
            table=tbl,
            key='name',
            label='Name',
            field_type=CustomField.TYPE_TEXT,
            is_primary=True,
            is_required=True,
            position=1,
        )
        rec = CustomRecord.objects.create(
            workspace=self.workspace,
            table=tbl,
            owner=self.owner,
            created_by=self.owner,
            primary_label='Log 1',
            values={'name': 'Log 1'},
            visibility='workspace',
        )

        # Staff with scripts=True but hidden estimated_margin on Deal
        staff_role = Role.objects.create(
            workspace=self.workspace,
            name='Script Staff',
            scripts=True,
            object_rights={
                'deal': {'create': False, 'read': True, 'update': False, 'delete': False},
                'custom_review_log': {'create': True, 'read': True, 'update': True, 'delete': False},
            },
            field_rights={'deal': {'estimated_margin': 'hidden'}},
        )
        staff_user = User.objects.create_user(
            email='scriptstaff@example.com',
            workspace=self.workspace,
            role=staff_role,
            email_verified=True,
        )
        private_deal = Deal.objects.create(
            workspace=self.workspace,
            title='Owner Secret Deal',
            amount=Decimal('5000.00'),
            estimated_margin=Decimal('1200.00'),
            owner=self.owner,
            visibility='private',
        )
        shared_deal = Deal.objects.create(
            workspace=self.workspace,
            title='Shared Deal',
            amount=Decimal('5000.00'),
            estimated_margin=Decimal('900.00'),
            owner=self.owner,
            visibility='workspace',
        )

        res_priv = evaluate_script_expression(
            self.workspace, tbl, rec, f'GET_RECORD("deal", {private_deal.id}, "title")', user=staff_user
        )
        self.assertFalse(res_priv['ok'])

        res_hidden = evaluate_script_expression(
            self.workspace, tbl, rec, f'GET_RECORD("deal", {shared_deal.id}, "estimated_margin")', user=staff_user
        )
        self.assertFalse(res_hidden['ok'])
        self.assertIn('hidden', res_hidden['error'].lower())

        # Issued invoice locked against script WRITE_RECORD mutation
        issued_status, _ = InvoiceStatus.objects.get_or_create(
            workspace=self.workspace,
            name='Issued',
            defaults={'position': 2, 'category': InvoiceStatus.CATEGORY_ISSUED, 'tone': 'info'},
        )
        inv = Invoice.objects.create(
            workspace=self.workspace,
            invoice_number='INV-LOCK-1',
            invoice_status=issued_status,
            status='Issued',
            issue_date=timezone.now().date(),
            due_date=timezone.now().date(),
            total_amount=Decimal('1000.00'),
            owner=self.owner,
        )
        res_inv = evaluate_script_expression(
            self.workspace,
            tbl,
            rec,
            f'WRITE_RECORD("invoice", {inv.id}, "total_amount", 0)',
            persist_writes=True,
            user=self.owner,
        )
        self.assertFalse(res_inv['ok'])
        self.assertIn('non-draft', res_inv['error'].lower())
