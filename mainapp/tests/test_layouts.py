from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from mainapp.models import (
    Account,
    Activity,
    DashboardLayout,
    Deal,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    Pipeline,
    PipelineStage,
    Product,
    RecordLayout,
    Role,
    User,
    Warehouse,
    Workspace,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.demo_seed_service import seed_demo_workspaces
from mainapp.service.pipeline_service import ensure_workspace_pipeline, get_ordered_pipeline_stages
from mainapp.service.role_service import FIELD_RIGHT_HIDDEN, ensure_workspace_default_roles


class LayoutBuilderTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Layout Test Co',
            slug='layout-test-co',
            business_type='wholesale_distribution',
        )
        initialize_workspace_catalog(self.workspace, 'wholesale_distribution')
        self.owner = User.objects.create_user(
            email='owner@layout.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner.refresh_from_db()

        self.staff = User.objects.create_user(
            email='staff@layout.test',
            password='Password123!',
            email_verified=True,
            email_verified_at=timezone.now(),
            workspace=self.workspace,
            role=self.staff_role,
        )

        self.layout_role = Role.objects.create(
            workspace=self.workspace,
            name='Layout Editor',
            theme_and_layouts=True,
            object_rights={
                'account': {'read': True, 'create': True, 'update': True, 'delete': False},
                'deal': {'read': True, 'create': True, 'update': True, 'delete': False},
                'activity': {'read': True, 'create': True, 'update': True, 'delete': False},
            },
        )
        self.editor = User.objects.create_user(
            email='editor@layout.test',
            password='Password123!',
            email_verified=True,
            email_verified_at=timezone.now(),
            workspace=self.workspace,
            role=self.layout_role,
        )

    def test_personal_dashboard_reorder_and_reset_isolated_per_user(self):
        self.client.force_login(self.staff)
        resp = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data['is_customized'])
        self.assertFalse(data['can_edit_workspace_default'])
        widgets = data['widgets']
        self.assertGreaterEqual(len(widgets), 4)

        reordered = [widgets[1], widgets[0], *widgets[2:]]
        put_resp = self.client.put(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/',
            data={'widgets': reordered},
            content_type='application/json',
        )
        self.assertEqual(put_resp.status_code, 200)
        put_data = put_resp.json()
        self.assertTrue(put_data['is_customized'])
        self.assertEqual(put_data['widgets'][0]['id'], widgets[1]['id'])

        # Editor still sees default order unaffected by staff's personal layout
        self.client.force_login(self.editor)
        editor_resp = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/')
        self.assertEqual(editor_resp.status_code, 200)
        self.assertFalse(editor_resp.json()['is_customized'])
        self.assertEqual(editor_resp.json()['widgets'][0]['id'], widgets[0]['id'])

        # Staff resets back to workspace default
        self.client.force_login(self.staff)
        del_resp = self.client.delete(f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/')
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(del_resp.json()['is_customized'])
        self.assertEqual(del_resp.json()['widgets'][0]['id'], widgets[0]['id'])

    def test_workspace_default_layout_requires_theme_and_layouts_and_rejects_html(self):
        self.client.force_login(self.staff)
        resp = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/')
        widgets = resp.json()['widgets']

        forbidden = self.client.put(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/default/',
            data={'widgets': widgets},
            content_type='application/json',
        )
        self.assertEqual(forbidden.status_code, 403)

        self.client.force_login(self.editor)
        bad_html = [{**widgets[0], 'title': '<script>alert(1)</script>'}]
        html_resp = self.client.put(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/default/',
            data={'widgets': bad_html},
            content_type='application/json',
        )
        self.assertEqual(html_resp.status_code, 400)

        custom_default = [widgets[2], widgets[0]]
        ok_resp = self.client.put(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/dashboard/default/',
            data={'widgets': custom_default},
            content_type='application/json',
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertTrue(ok_resp.json()['has_workspace_default'])
        self.assertEqual(len(ok_resp.json()['workspace_default_widgets']), 2)

    def test_record_layout_persistence_and_hidden_field_enforcement(self):
        self.client.force_login(self.staff)
        denied = self.client.put(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/records/account/',
            data={'sections': [{'id': 's1', 'title': 'Main', 'fields': ['name', 'city']}]},
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)

        self.client.force_login(self.editor)
        save_resp = self.client.put(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/records/account/',
            data={
                'sections': [
                    {'id': 'top', 'title': 'Reach First', 'fields': ['email', 'phone']},
                    {'id': 'core', 'title': 'Identity', 'fields': ['name', 'city', 'notes']},
                ]
            },
            content_type='application/json',
        )
        self.assertEqual(save_resp.status_code, 200)
        saved = save_resp.json()
        self.assertTrue(saved['is_customized'])
        self.assertEqual(saved['sections'][0]['title'], 'Reach First')
        self.assertEqual([f['key'] for f in saved['sections'][0]['fields']], ['email', 'phone'])

        # Reload check
        reload_resp = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/records/account/'
        )
        self.assertEqual(reload_resp.status_code, 200)
        self.assertEqual([f['key'] for f in reload_resp.json()['sections'][0]['fields']], ['email', 'phone'])

        # Hide email field for staff role and verify it is stripped from record layout for staff
        self.staff_role.field_rights = {'account': {'email': FIELD_RIGHT_HIDDEN}}
        self.staff_role.save(update_fields=['field_rights'])
        self.client.force_login(self.staff)
        staff_resp = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/layouts/records/account/'
        )
        self.assertEqual(staff_resp.status_code, 200)
        top_keys = [f['key'] for f in staff_resp.json()['sections'][0]['fields']]
        self.assertNotIn('email', top_keys)
        self.assertEqual(top_keys, ['phone'])

    def test_dashboard_period_pipeline_analytics_and_presets_respect_sharing(self):
        p_default = ensure_workspace_pipeline(self.workspace)
        default_stages = get_ordered_pipeline_stages(self.workspace, pipeline_id=p_default.id)
        won_default = next(s for s in default_stages if s.outcome == PipelineStage.OUTCOME_WON)

        p_enterprise = Pipeline.objects.create(workspace=self.workspace, name='Enterprise', is_default=False)
        st_ent_open = PipelineStage.objects.create(
            workspace=self.workspace,
            pipeline=p_enterprise,
            name='Discovery',
            position=1,
            outcome=PipelineStage.OUTCOME_OPEN,
        )
        st_ent_won = PipelineStage.objects.create(
            workspace=self.workspace,
            pipeline=p_enterprise,
            name='Signed',
            position=2,
            outcome=PipelineStage.OUTCOME_WON,
        )

        now = timezone.now()
        d1 = Deal.objects.create(
            workspace=self.workspace,
            title='Default Won Deal',
            amount=Decimal('5000.00'),
            pipeline=p_default,
            pipeline_stage=won_default,
            stage=won_default.name,
            closed_at=now,
            close_reason='Best Price',
            visibility='workspace',
        )
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        d1_created = max(month_start + timedelta(minutes=5), now - timedelta(days=5))
        if d1_created >= now:
            d1_created = now - timedelta(minutes=1)
        Deal.objects.filter(id=d1.id).update(created_at=d1_created)

        d2 = Deal.objects.create(
            workspace=self.workspace,
            title='Enterprise Won Deal',
            amount=Decimal('12000.00'),
            pipeline=p_enterprise,
            pipeline_stage=st_ent_won,
            stage=st_ent_won.name,
            closed_at=now,
            close_reason='Strong SLA',
            visibility='private',
            owner=self.owner,
        )
        Deal.objects.filter(id=d2.id).update(created_at=now - timedelta(days=200))

        # Low stock product + receivables invoice
        wh = Warehouse.objects.create(workspace=self.workspace, name='Accra Central')
        prod = Product.objects.create(
            workspace=self.workspace,
            name='Industrial Pump',
            sku='PUMP-01',
            unit_price=Decimal('450.00'),
        )
        InventoryStock.objects.create(
            workspace=self.workspace,
            warehouse=wh,
            product=prod,
            quantity_on_hand=Decimal('3.00'),
            reorder_level=Decimal('10.00'),
        )

        issued_status = InvoiceStatus.objects.filter(workspace=self.workspace, category=InvoiceStatus.CATEGORY_ISSUED).first()
        acc = Account.objects.create(workspace=self.workspace, name='Kora Industrial Ltd')
        Invoice.objects.create(
            workspace=self.workspace,
            invoice_number='INV-1001',
            account=acc,
            invoice_status=issued_status,
            status=issued_status.name if issued_status else 'Issued',
            total_amount=Decimal('2500.00'),
            amount_paid=Decimal('500.00'),
            issue_date=timezone.localdate(now),
            due_date=timezone.localdate(now) - timedelta(days=3),
            visibility='workspace',
        )

        # Owner sees both pipelines, low stock, and receivables
        self.client.force_login(self.owner)
        all_resp = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/dashboard/?period=all_time&pipeline_id=all'
        )
        self.assertEqual(all_resp.status_code, 200)
        all_data = all_resp.json()
        self.assertEqual(all_data['deal_summary']['cycle_velocity']['closed_count'], 2)
        self.assertEqual(all_data['inventory_summary']['low_stock_count'], 1)
        self.assertEqual(all_data['inventory_summary']['low_stock_items'][0]['name'], 'Industrial Pump')
        self.assertEqual(all_data['invoice_summary']['total_outstanding'], '2000.00')
        self.assertEqual(all_data['invoice_summary']['overdue_count'], 1)

        # Pipeline-scoped analytics
        ent_resp = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/dashboard/?period=all_time&pipeline_id={p_enterprise.id}'
        )
        self.assertEqual(ent_resp.status_code, 200)
        ent_data = ent_resp.json()
        self.assertEqual(ent_data['deal_summary']['cycle_velocity']['closed_count'], 1)
        self.assertEqual(ent_data['deal_summary']['win_loss_reasons']['won'][0]['reason'], 'Strong SLA')

        # Period filter: this_month excludes d2 (200 days ago)
        month_resp = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/dashboard/?period=this_month&pipeline_id=all'
        )
        self.assertEqual(month_resp.status_code, 200)
        self.assertEqual(month_resp.json()['deal_summary']['won_count'], 1)

        # Staff cannot see owner's private deal d2
        self.client.force_login(self.staff)
        staff_resp = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/dashboard/?period=all_time&pipeline_id=all'
        )
        self.assertEqual(staff_resp.status_code, 200)
        self.assertEqual(staff_resp.json()['deal_summary']['cycle_velocity']['closed_count'], 1)

    def test_activity_list_returns_human_readable_parent_labels_within_rights(self):
        acc = Account.objects.create(workspace=self.workspace, name='Volta Logistics')
        Activity.objects.create(
            workspace=self.workspace,
            activity_type=Activity.TYPE_TASK,
            target_object_type='account',
            target_object_id=acc.id,
            summary='Confirm warehouse delivery',
            visibility='workspace',
        )
        self.client.force_login(self.staff)
        resp = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/records/activity/')
        self.assertEqual(resp.status_code, 200)
        rows = resp.json()['results']
        self.assertEqual(len(rows), 1)
        self.assertIn('Volta Logistics', rows[0]['target_record_label'])
        self.assertIn(f'ACC-{acc.id}', rows[0]['target_record_label'])

    def test_seed_demo_workspaces_idempotently_registers_baseline_layouts(self):
        summaries_1 = seed_demo_workspaces(
            only_packs=['general_services'],
            force=True,
            password='DemoPassword123!',
            dev_password='DevPassword1234!',
        )
        pack_summaries_1 = [s for s in summaries_1 if s.workspace_slug != 'demo-platform-dev']
        self.assertEqual(len(pack_summaries_1), 1)
        ws = Workspace.objects.get(slug=pack_summaries_1[0].workspace_slug)
        self.assertTrue(
            DashboardLayout.objects.filter(workspace=ws, user__isnull=True).exists()
        )
        count_before = DashboardLayout.objects.filter(workspace=ws).count()

        summaries_2 = seed_demo_workspaces(
            only_packs=['general_services'],
            force=True,
            password='DemoPassword123!',
            dev_password='DevPassword1234!',
        )
        pack_summaries_2 = [s for s in summaries_2 if s.workspace_slug != 'demo-platform-dev']
        self.assertEqual(len(pack_summaries_2), 1)
        self.assertEqual(DashboardLayout.objects.filter(workspace=ws).count(), count_before)
