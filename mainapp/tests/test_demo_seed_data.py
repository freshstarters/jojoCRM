import io
import json
import os
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings

from mainapp.catalog import BUSINESS_TYPES, BUSINESS_TYPES_BY_KEY
from mainapp.models import (
    Account,
    Activity,
    AIAssistRun,
    Appointment,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Campaign,
    CampaignMember,
    Contact,
    Contract,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    CustomTable,
    CustomerSubscription,
    DashboardLayout,
    Deal,
    DuplicateSuggestion,
    FileAttachment,
    InAppNotification,
    InventoryStock,
    Invoice,
    Job,
    Lead,
    LineItem,
    MailboxConnection,
    Payment,
    Pipeline,
    PipelineStage,
    Policy,
    Product,
    RecordLayout,
    RecordTag,
    Role,
    SavedView,
    ScriptAllowedUrl,
    SmsMessage,
    SmsWallet,
    SmsWalletTopUp,
    SmsWalletTransaction,
    StockTransfer,
    Tag,
    Ticket,
    TicketStatus,
    UnattendedAgentRun,
    User,
    UserAppearancePreference,
    Visit,
    Warehouse,
    WhatsAppConnection,
    Workspace,
    WorkspaceRecordBase,
    WorkspaceTable,
    WorkspaceTheme,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.demo_seed_service import (
    DEFAULT_DEV_DEMO_PASSWORD,
    DEFAULT_DEV_SUPERUSER_PASSWORD,
    DEMO_DEV_PASSWORD_ENV_VAR,
    DEMO_EMAIL_DOMAIN,
    DEMO_PASSWORD_ENV_VAR,
    DEMO_PROFILES_BY_KEY,
    DEV_PLATFORM_STAFF_EMAIL,
    DEV_SUPERUSER_EMAIL,
    DEV_WORKSPACE_SLUG,
    register_demo_seed_extension,
    unregister_demo_seed_extension,
)
from mainapp.service.role_service import (
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    ensure_workspace_default_roles,
)
from mainapp.tests.helpers import CLEAR_GH_PAYLOAD, make_mock_urlopen


@override_settings(
    DEBUG=True,
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
)
class DemoSeedCommandTests(TestCase):
    def _run_seed(self, *args, **kwargs):
        out = io.StringIO()
        err = io.StringIO()
        call_command('seed_demo_data', *args, stdout=out, stderr=err, **kwargs)
        return out.getvalue(), err.getvalue()

    @override_settings(DEBUG=False)
    def test_refused_when_debug_false_without_force(self):
        with self.assertRaises(CommandError) as ctx:
            self._run_seed()

        self.assertIn('DEBUG=False', str(ctx.exception))
        self.assertEqual(Workspace.objects.count(), 0)
        self.assertEqual(User.objects.count(), 0)

    @override_settings(DEBUG=False)
    def test_debug_false_with_force_requires_explicit_password(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(DEMO_PASSWORD_ENV_VAR, None)
            os.environ.pop(DEMO_DEV_PASSWORD_ENV_VAR, None)
            with self.assertRaises(CommandError) as ctx:
                self._run_seed('--force', '--only', 'general_services')

        self.assertIn('password is required', str(ctx.exception).lower())
        self.assertEqual(Workspace.objects.count(), 0)

    @override_settings(DEBUG=False)
    def test_debug_false_with_force_requires_explicit_dev_password(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(DEMO_PASSWORD_ENV_VAR, None)
            os.environ.pop(DEMO_DEV_PASSWORD_ENV_VAR, None)
            with self.assertRaises(CommandError) as ctx:
                self._run_seed(
                    '--force',
                    '--only',
                    'general_services',
                    '--password',
                    'StagingQaPass99!',
                )

        self.assertIn('dev superuser password is required', str(ctx.exception).lower())
        self.assertEqual(Workspace.objects.count(), 0)

    @override_settings(DEBUG=False)
    def test_debug_false_with_force_and_password_succeeds(self):
        output, _ = self._run_seed(
            '--force',
            '--only',
            'general_services',
            '--password',
            'StagingQaPass99!',
            '--dev-password',
            'StagingDevAdmin99!',
        )
        self.assertIn('demo-general-services', output)
        self.assertIn(DEV_WORKSPACE_SLUG, output)
        owner = User.objects.get(email=f'owner.general{DEMO_EMAIL_DOMAIN}')
        self.assertTrue(owner.check_password('StagingQaPass99!'))
        self.assertFalse(owner.check_password(DEFAULT_DEV_DEMO_PASSWORD))
        dev_user = User.objects.get(email=DEV_SUPERUSER_EMAIL)
        self.assertTrue(dev_user.is_superuser)
        self.assertTrue(dev_user.check_password('StagingDevAdmin99!'))
        self.assertFalse(dev_user.check_password(DEFAULT_DEV_SUPERUSER_PASSWORD))

    def test_seed_all_20_business_types_and_idempotency(self):
        output1, _ = self._run_seed()
        self.assertIn('Seeded 21 demo workspace(s):', output1)
        self.assertEqual(Workspace.objects.count(), len(BUSINESS_TYPES) + 1)

        # Verify every business type has a workspace, verified Owner & Staff, enabled tables only,
        # and Deals across all 5 starter stages whenever Deal is enabled.
        expected_stages = {name for name, _ in PipelineStage.STARTER_STAGE_SPECS}
        for bt in BUSINESS_TYPES:
            profile = DEMO_PROFILES_BY_KEY[bt.key]
            ws = Workspace.objects.get(slug=profile.slug)
            self.assertEqual(ws.business_type, bt.key)
            self.assertEqual(ws.contact_label, bt.default_contact_label)

            owner = User.objects.get(email=f'owner.{profile.short_code}{DEMO_EMAIL_DOMAIN}')
            staff = User.objects.get(email=f'staff.{profile.short_code}{DEMO_EMAIL_DOMAIN}')
            self.assertEqual(owner.workspace_id, ws.id)
            self.assertEqual(staff.workspace_id, ws.id)
            self.assertTrue(owner.email_verified)
            self.assertTrue(staff.email_verified)
            self.assertTrue(owner.is_active)
            self.assertTrue(staff.is_active)
            self.assertTrue(owner.role.is_owner)
            self.assertTrue(staff.role.is_default_staff)

            enabled_keys = set(
                WorkspaceTable.objects.filter(workspace=ws, is_enabled=True).values_list(
                    'object_key', flat=True
                )
            )
            self.assertGreaterEqual(Account.objects.filter(workspace=ws).count(), 3)
            self.assertGreaterEqual(Contact.objects.filter(workspace=ws).count(), 4)
            self.assertGreaterEqual(Activity.objects.filter(workspace=ws).count(), 2)
            self.assertGreaterEqual(AuditLog.objects.filter(workspace=ws).count(), 1)

            if 'deal' in enabled_keys:
                deal_stages = set(
                    Deal.objects.filter(workspace=ws, pipeline__is_default=True).values_list(
                        'stage', flat=True
                    )
                )
                self.assertEqual(deal_stages, expected_stages)
                self.assertGreaterEqual(Pipeline.objects.filter(workspace=ws).count(), 2)
                renewal_pipe = Pipeline.objects.get(workspace=ws, name='Renewals & Expansion')
                self.assertFalse(renewal_pipe.is_default)
                self.assertEqual(
                    set(
                        Deal.objects.filter(workspace=ws, pipeline=renewal_pipe).values_list(
                            'stage', flat=True
                        )
                    ),
                    {'Upcoming Renewal', 'Terms Review', 'Renewal Proposal', 'Renewed', 'Churned'},
                )
            else:
                self.assertEqual(Deal.objects.filter(workspace=ws).count(), 0)
                self.assertEqual(Pipeline.objects.filter(workspace=ws).count(), 0)

            if 'visit' in enabled_keys:
                self.assertGreaterEqual(Visit.objects.filter(workspace=ws).count(), 1)
            else:
                self.assertEqual(Visit.objects.filter(workspace=ws).count(), 0)

            if 'appointment' in enabled_keys:
                self.assertGreaterEqual(Appointment.objects.filter(workspace=ws).count(), 1)
            else:
                self.assertEqual(Appointment.objects.filter(workspace=ws).count(), 0)

            if 'ticket' in enabled_keys:
                self.assertGreaterEqual(TicketStatus.objects.filter(workspace=ws).count(), 6)
                self.assertGreaterEqual(Ticket.objects.filter(workspace=ws).count(), 6)
                ticket_statuses = set(
                    TicketStatus.objects.filter(workspace=ws).values_list('name', flat=True)
                )
                used_statuses = set(
                    Ticket.objects.filter(workspace=ws).values_list('status', flat=True)
                )
                self.assertTrue(ticket_statuses <= used_statuses)
            else:
                self.assertEqual(Ticket.objects.filter(workspace=ws).count(), 0)
                self.assertEqual(TicketStatus.objects.filter(workspace=ws).count(), 0)

            if 'campaign' in enabled_keys:
                self.assertEqual(Campaign.objects.filter(workspace=ws).count(), 6)
                self.assertGreater(CampaignMember.objects.filter(workspace=ws).count(), 0)
                self.assertFalse(
                    Activity.objects.filter(workspace=ws, target_object_type='campaign').exists()
                )
            else:
                self.assertEqual(Campaign.objects.filter(workspace=ws).count(), 0)
                self.assertEqual(CampaignMember.objects.filter(workspace=ws).count(), 0)

            self.assertGreaterEqual(Tag.objects.filter(workspace=ws).count(), 5)
            self.assertGreaterEqual(RecordTag.objects.filter(workspace=ws).count(), 6)
            self.assertGreaterEqual(SavedView.objects.filter(workspace=ws).count(), 3)
            self.assertGreaterEqual(CustomTable.objects.filter(workspace=ws).count(), 1)
            self.assertGreaterEqual(CustomRecord.objects.filter(workspace=ws).count(), 3)
            self.assertTrue(ScriptAllowedUrl.objects.filter(workspace=ws).exists())
            self.assertTrue(DashboardLayout.objects.filter(workspace=ws, user__isnull=True).exists())
            self.assertTrue(RecordLayout.objects.filter(workspace=ws, object_key='account').exists())
            ws_theme = WorkspaceTheme.objects.filter(workspace=ws).first()
            self.assertIsNotNone(ws_theme)
            self.assertTrue(bool(ws_theme.logo_bytes))
            self.assertEqual(ws_theme.logo_mime_type, 'image/png')

            if 'lead' in enabled_keys:
                self.assertTrue(
                    Lead.objects.filter(workspace=ws, status=Lead.STATUS_OPEN).exists()
                )
                if 'deal' in enabled_keys:
                    self.assertTrue(
                        Lead.objects.filter(workspace=ws, status=Lead.STATUS_CONVERTED).exists()
                    )
                else:
                    self.assertFalse(
                        Lead.objects.filter(workspace=ws, status=Lead.STATUS_CONVERTED).exists()
                    )
            else:
                self.assertEqual(Lead.objects.filter(workspace=ws).count(), 0)

            for job in Job.objects.filter(workspace=ws):
                self.assertTrue(
                    job.account_id is not None or job.contact_id is not None,
                    f"Seeded job {job.title} in {ws.slug} lacks Account and Contact link.",
                )

            if 'visit' in enabled_keys:
                for visit in Visit.objects.filter(workspace=ws):
                    blob = f"{visit.reason} {visit.notes} {visit.follow_up}".lower()
                    self.assertNotIn('hba1c', blob)
                    self.assertNotIn('mmhg', blob)
                    self.assertNotIn('medication titration', blob)

        # Snapshot counts before second run
        snapshot_before = self._db_counts_snapshot()

        # Mutate a seeded deal stage and verify plain re-run preserves QA edits and adds zero duplicates
        gen_ws = Workspace.objects.get(slug='demo-general-services')
        edited_deal = Deal.objects.filter(workspace=gen_ws).order_by('id').first()
        original_stage = edited_deal.stage
        edited_deal.notes = 'Manual QA note preserved on plain re-run'
        edited_deal.save(update_fields=['notes'])

        self._run_seed()

        snapshot_after = self._db_counts_snapshot()
        self.assertEqual(snapshot_before, snapshot_after)

        edited_deal.refresh_from_db()
        self.assertEqual(edited_deal.notes, 'Manual QA note preserved on plain re-run')
        self.assertEqual(edited_deal.stage, original_stage)

    def test_headline_qa_edge_cases_and_healthcare_patients(self):
        self._run_seed('--only', 'general_services,healthcare_wellness')
        self.assertEqual(Workspace.objects.count(), 3)

        # General services: cloned custom role with hidden margin + visibility diversity + duplicate-match lead
        gen_ws = Workspace.objects.get(slug='demo-general-services')
        coord_role = Role.objects.get(workspace=gen_ws, name='Sales Coordinator')
        self.assertEqual(coord_role.field_rights['deal']['estimated_margin'], FIELD_RIGHT_HIDDEN)
        self.assertEqual(coord_role.field_rights['deal']['win_probability'], FIELD_RIGHT_READ_ONLY)
        coord_user = User.objects.get(email=f'coord.general{DEMO_EMAIL_DOMAIN}')
        self.assertEqual(coord_user.role_id, coord_role.id)

        visibilities = set(Deal.objects.filter(workspace=gen_ws).values_list('visibility', flat=True))
        self.assertIn(WorkspaceRecordBase.VISIBILITY_WORKSPACE, visibilities)
        self.assertIn(WorkspaceRecordBase.VISIBILITY_ROLE, visibilities)
        self.assertIn(WorkspaceRecordBase.VISIBILITY_OWNER, visibilities)

        account_names = set(Account.objects.filter(workspace=gen_ws).values_list('name', flat=True))
        open_lead_companies = set(
            Lead.objects.filter(workspace=gen_ws, status=Lead.STATUS_OPEN).values_list(
                'company', flat=True
            )
        )
        self.assertTrue(account_names & open_lead_companies)

        # Healthcare: Contact labeled Patient, Visits with reason/notes/follow_up, no Deals
        hc_ws = Workspace.objects.get(slug='demo-healthcare-wellness')
        self.assertEqual(hc_ws.contact_label, 'Patient')
        self.assertEqual(Deal.objects.filter(workspace=hc_ws).count(), 0)
        visits = list(Visit.objects.filter(workspace=hc_ws))
        self.assertGreaterEqual(len(visits), 3)
        self.assertTrue(all(v.contact_id and v.reason and v.notes and v.follow_up for v in visits))
        hc_role = Role.objects.get(workspace=hc_ws, name='Front Desk Coordinator')
        self.assertEqual(hc_role.field_rights['visit']['notes'], FIELD_RIGHT_HIDDEN)

    def test_only_flag_accepts_repeatable_and_rejects_unknown(self):
        self._run_seed('--only', 'retail_trading', '--only', 'financial_services')
        slugs = set(Workspace.objects.values_list('slug', flat=True))
        self.assertEqual(slugs, {'demo-retail-trading', 'demo-financial-services', DEV_WORKSPACE_SLUG})

        with self.assertRaises(CommandError) as ctx:
            self._run_seed('--only', 'not_a_real_pack')
        self.assertIn('Unknown pack key', str(ctx.exception))

    def test_reset_refreshes_demo_without_touching_non_seeded_workspaces(self):
        # Create a real non-seeded customer workspace
        real_ws = Workspace.objects.create(
            name='Accra Real Customer Ltd',
            slug='accra-real-customer',
            business_type='general_services',
            business_type_label='General services',
            contact_label='Contact',
        )
        owner_role, _ = ensure_workspace_default_roles(real_ws)
        real_owner = User.objects.create_user(
            email='ceo@realcustomer.gh',
            workspace=real_ws,
            password='RealPassword123!',
            role=owner_role,
            email_verified=True,
        )
        real_ws.created_by = real_owner
        real_ws.save(update_fields=['created_by'])
        initialize_workspace_catalog(real_ws, 'general_services', actor_user=real_owner)
        real_account = Account.objects.create(
            workspace=real_ws,
            name='Real Production Client',
            owner=real_owner,
            created_by=real_owner,
        )

        # Seed demo workspace, mutate it, then reset
        self._run_seed('--only', 'general_services')
        demo_ws = Workspace.objects.get(slug='demo-general-services')
        demo_account = Account.objects.filter(workspace=demo_ws).first()
        demo_account.notes = 'Temporary QA scratch edit'
        demo_account.save(update_fields=['notes'])
        Account.objects.create(
            workspace=demo_ws,
            name='Extra Adhoc QA Account',
            created_by=demo_ws.created_by,
        )

        self._run_seed('--only', 'general_services', '--reset')

        # Real workspace and its records are completely untouched
        self.assertTrue(Workspace.objects.filter(pk=real_ws.pk).exists())
        self.assertTrue(User.objects.filter(pk=real_owner.pk).exists())
        self.assertTrue(Account.objects.filter(pk=real_account.pk).exists())

        # Demo workspace was recreated cleanly without the adhoc account or scratch edit
        refreshed_demo_ws = Workspace.objects.get(slug='demo-general-services')
        self.assertNotEqual(refreshed_demo_ws.id, demo_ws.id)
        self.assertFalse(
            Account.objects.filter(workspace=refreshed_demo_ws, name='Extra Adhoc QA Account').exists()
        )
        refreshed_account = Account.objects.get(
            workspace=refreshed_demo_ws,
            name=demo_account.name,
        )
        self.assertNotEqual(refreshed_account.notes, 'Temporary QA scratch edit')

    def test_reset_refuses_to_delete_colliding_non_demo_workspace(self):
        # A real user manually registered a workspace with a demo-* slug
        colliding_ws = Workspace.objects.create(
            name='Real Company Using Demo Slug',
            slug='demo-general-services',
            business_type='general_services',
            business_type_label='General services',
            contact_label='Contact',
        )
        owner_role, _ = ensure_workspace_default_roles(colliding_ws)
        real_owner = User.objects.create_user(
            email='founder@realcompany.gh',
            workspace=colliding_ws,
            password='RealPassword123!',
            role=owner_role,
            email_verified=True,
        )
        colliding_ws.created_by = real_owner
        colliding_ws.save(update_fields=['created_by'])

        with self.assertRaises(CommandError) as ctx:
            self._run_seed('--only', 'general_services', '--reset')

        self.assertIn('Refusing to modify or reset', str(ctx.exception))
        self.assertTrue(Workspace.objects.filter(pk=colliding_ws.pk).exists())
        self.assertTrue(User.objects.filter(pk=real_owner.pk).exists())

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@jojocrm.example',
        EMAIL_HOST_USER='noreply@jojocrm.example',
        IPINFO_TOKEN='test-token',
        GEO_LOOKUP_IP='',
        TRUSTED_PROXY_IPS=[],
        BYPASS_GEO_CHECK=False,
    )
    def test_self_serve_signup_still_creates_empty_workspace(self):
        self._run_seed('--only', 'general_services')
        client = Client()
        with patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')),
        ):
            response = client.post(
                '/api/v1/signup/',
                data=json.dumps(
                    {
                        'workspace_name': 'Fresh Ghana Startup',
                        'privacy_terms_accepted': True,
                        'slug': 'fresh-ghana-startup',
                        'business_type': 'general_services',
                        'email': 'owner@freshghana.gh',
                        'password': 'StrongPassword123!',
                    }
                ),
                content_type='application/json',
                REMOTE_ADDR='154.160.1.1',
            )
        self.assertEqual(response.status_code, 201)
        fresh_ws = Workspace.objects.get(slug='fresh-ghana-startup')
        self.assertEqual(Account.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Contact.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Lead.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Deal.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Job.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Appointment.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Ticket.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(Activity.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(CustomTable.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(CustomRecord.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(RecordLayout.objects.filter(workspace=fresh_ws).count(), 0)
        self.assertEqual(WorkspaceTheme.objects.filter(workspace=fresh_ws).count(), 0)

    def test_seeded_accounts_can_sign_in_and_load_populated_dashboard_and_options(self):
        self._run_seed('--only', 'general_services')
        client = Client()

        login_resp = client.post(
            '/api/v1/login/',
            data=json.dumps(
                {
                    'email': f'owner.general{DEMO_EMAIL_DOMAIN}',
                    'password': DEFAULT_DEV_DEMO_PASSWORD,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(login_resp.status_code, 200)

        dash_resp = client.get('/api/v1/workspaces/demo-general-services/dashboard/')
        self.assertEqual(dash_resp.status_code, 200)
        dash_data = dash_resp.json()
        self.assertGreater(dash_data['total_records'], 10)
        self.assertEqual(len(dash_data['deal_summary']['stage_counts']), 5)
        self.assertTrue(all(v >= 1 for v in dash_data['deal_summary']['stage_counts'].values()))
        self.assertIn('task_summary', dash_data)
        self.assertIn('active_deals', dash_data)
        self.assertIn('ghana_hubs', dash_data)
        self.assertIn('velocity_series', dash_data)
        self.assertGreaterEqual(dash_data['ghana_hubs']['total_accounts_with_city'], 3)
        self.assertEqual(
            AuditLog.objects.filter(
                workspace__slug='demo-general-services',
                object_type='account',
                action=AuditLog.ACTION_CREATE,
                field_name='record',
            ).count(),
            1,
        )
        conv_lead = Lead.objects.get(
            workspace__slug='demo-general-services',
            status=Lead.STATUS_CONVERTED,
        )
        self.assertIsNotNone(conv_lead.converted_account)
        self.assertEqual(conv_lead.converted_account.name, conv_lead.company)
        self.assertIsNotNone(conv_lead.converted_contact)
        self.assertEqual(conv_lead.converted_contact.name, conv_lead.name)

        opts_resp = client.get('/api/v1/workspaces/demo-general-services/crm/options/')
        self.assertEqual(opts_resp.status_code, 200)
        opts_data = opts_resp.json()
        self.assertGreaterEqual(len(opts_data['accounts']), 3)
        self.assertGreaterEqual(len(opts_data['contacts']), 4)

    def test_extension_hook_executes_for_future_sprint_seeders(self):
        called_packs: list[str] = []

        def sample_extension(ctx):
            called_packs.append(ctx.business_type.key)
            return {'invoices': 2}

        register_demo_seed_extension('test_s3_invoices', sample_extension)
        try:
            self._run_seed('--only', 'retail_trading,healthcare_wellness')
        finally:
            unregister_demo_seed_extension('test_s3_invoices')

        self.assertEqual(called_packs, ['retail_trading', 'healthcare_wellness', 'ict_digital_services'])

    def test_sprint4_seed_coverage_saved_views_analytics_agenda_and_custom_ticket_statuses(self):
        self._run_seed('--only', 'general_services,healthcare_wellness,retail_trading,financial_services')

        # 1. Pack-tailored custom TicketStatuses & non-empty Tickets across all 6 statuses
        hc_ws = Workspace.objects.get(slug='demo-healthcare-wellness')
        gen_ws = Workspace.objects.get(slug='demo-general-services')
        fin_ws = Workspace.objects.get(slug='demo-financial-services')
        ret_ws = Workspace.objects.get(slug='demo-retail-trading')

        self.assertTrue(TicketStatus.objects.filter(workspace=hc_ws, name='Awaiting Authorization').exists())
        self.assertTrue(TicketStatus.objects.filter(workspace=gen_ws, name='Escalated').exists())
        self.assertTrue(TicketStatus.objects.filter(workspace=fin_ws, name='Compliance Review').exists())
        self.assertEqual(Ticket.objects.filter(workspace=ret_ws).count(), 0)

        # 2. Same-day Agenda coverage on Healthcare (Appointments + Visits)
        from django.utils import timezone as dj_tz
        today = dj_tz.localdate()
        self.assertTrue(Appointment.objects.filter(workspace=hc_ws, scheduled_at__date=today).exists())
        self.assertTrue(Visit.objects.filter(workspace=hc_ws, date__date=today).exists())

        # 3. Coordinator role sees SavedViews with hidden fields stripped (S2.4 + S4.5)
        coord_client = Client()
        login_coord = coord_client.post(
            '/api/v1/login/',
            data=json.dumps({
                'email': f'coord.general{DEMO_EMAIL_DOMAIN}',
                'password': DEFAULT_DEV_DEMO_PASSWORD,
            }),
            content_type='application/json',
        )
        self.assertEqual(login_coord.status_code, 200)

        deal_views_resp = coord_client.get('/api/v1/workspaces/demo-general-services/saved-views/deal/')
        self.assertEqual(deal_views_resp.status_code, 200)
        deal_views = deal_views_resp.json()['views']
        shared_deal_view = next((v for v in deal_views if v['name'] == 'High-Value Pipeline'), None)
        self.assertIsNotNone(shared_deal_view)
        self.assertNotIn('estimated_margin', shared_deal_view['columns'])

        # 4. Owner sees default SavedViews, secondary pipeline analytics, and cross-object Activities
        owner_client = Client()
        owner_client.post(
            '/api/v1/login/',
            data=json.dumps({
                'email': f'owner.general{DEMO_EMAIL_DOMAIN}',
                'password': DEFAULT_DEV_DEMO_PASSWORD,
            }),
            content_type='application/json',
        )
        owner_deal_views = owner_client.get('/api/v1/workspaces/demo-general-services/saved-views/deal/').json()['views']
        self.assertTrue(any(v['name'] == 'High-Value Pipeline' and v['is_default'] for v in owner_deal_views))

        dash_data = owner_client.get('/api/v1/workspaces/demo-general-services/dashboard/').json()
        funnels = dash_data['deal_summary']['pipeline_funnels']
        self.assertGreaterEqual(len(funnels), 2)
        self.assertTrue(any(f['pipeline_name'] == 'Renewals & Expansion' for f in funnels))
        self.assertIsNotNone(dash_data['deal_summary']['cycle_velocity']['avg_days'])
        self.assertGreater(len(dash_data['deal_summary']['win_loss_reasons']['won']), 0)
        self.assertGreater(len(dash_data['deal_summary']['win_loss_reasons']['lost']), 0)

        # Cross-object Activities include invoice/contract/ticket/deal/account/contact targets
        act_types = set(
            Activity.objects.filter(workspace=gen_ws).values_list('target_object_type', flat=True)
        )
        self.assertTrue({'account', 'contact', 'deal', 'ticket', 'invoice', 'contract'} <= act_types)

        # 5. Policy S4.3 schedule fields populated on Financial Services
        fin_pol = Policy.objects.filter(workspace=fin_ws).first()
        self.assertIsNotNone(fin_pol)
        self.assertTrue(bool(fin_pol.policy_number))
        self.assertTrue(bool(fin_pol.carrier))

    def test_sprint5_seed_coverage_custom_tables_scripts_layouts_and_themes(self):
        self._run_seed('--only', 'general_services,healthcare_wellness,retail_trading,financial_services')

        gen_ws = Workspace.objects.get(slug='demo-general-services')
        hc_ws = Workspace.objects.get(slug='demo-healthcare-wellness')
        ret_ws = Workspace.objects.get(slug='demo-retail-trading')
        fin_ws = Workspace.objects.get(slug='demo-financial-services')

        # 1. Custom tables & custom-to-custom relation on general_services + script outputs
        owner_client = Client()
        login_res = owner_client.post(
            '/api/v1/login/',
            data=json.dumps({
                'email': f'owner.general{DEMO_EMAIL_DOMAIN}',
                'password': DEFAULT_DEV_DEMO_PASSWORD,
            }),
            content_type='application/json',
        )
        self.assertEqual(login_res.status_code, 200)

        ct_resp = owner_client.get('/api/v1/workspaces/demo-general-services/custom-tables/')
        self.assertEqual(ct_resp.status_code, 200)
        ct_keys = {t['object_key'] for t in ct_resp.json()['custom_tables']}
        self.assertIn('custom_equipment_asset', ct_keys)
        self.assertIn('custom_site_inspection', ct_keys)

        eq_records_resp = owner_client.get(
            '/api/v1/workspaces/demo-general-services/records/custom_equipment_asset/'
        )
        self.assertEqual(eq_records_resp.status_code, 200)
        eq_records = eq_records_resp.json()['records']
        self.assertEqual(len(eq_records), 4)
        first_eq = eq_records[-1]  # oldest or check any with purchase_value >= 50000
        high_val = next(r for r in eq_records if (r['values'].get('purchase_value') or 0) >= 50000)
        self.assertEqual(high_val['values']['service_tier'], 'Priority SLA')
        self.assertIn('GHS', high_val['values']['valuation_summary'])
        self.assertEqual(high_val['script_meta']['tier_sync_script']['status'], 'ok')
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=gen_ws,
                object_type='custom_equipment_asset',
                actor_kind=AuditLog.ACTOR_KIND_SCRIPT,
            ).exists()
        )

        # Custom-to-custom relation records on Site Inspection
        ins_resp = owner_client.get(
            '/api/v1/workspaces/demo-general-services/records/custom_site_inspection/'
        )
        self.assertEqual(ins_resp.status_code, 200)
        ins_records = ins_resp.json()['records']
        self.assertEqual(len(ins_records), 3)
        self.assertTrue(all(r['relations'].get('equipment') for r in ins_records))

        # HTTPS allowlist populated with safe public URL
        allow_resp = owner_client.get('/api/v1/workspaces/demo-general-services/scripts/allowlist/')
        self.assertEqual(allow_resp.status_code, 200)
        self.assertTrue(
            any(
                e['url_prefix'] == 'https://api.exchangerate.host/' and not e['is_private_or_local']
                for e in allow_resp.json()['allowed_urls']
            )
        )

        # 2. Healthcare non-diagnostic Wellness Care Plan linked to Patient (contact)
        self.assertTrue(
            CustomTable.objects.filter(workspace=hc_ws, object_key='custom_wellness_care_plan').exists()
        )
        self.assertTrue(
            CustomRecordRelation.objects.filter(
                workspace=hc_ws,
                target_object_type='contact',
            ).exists()
        )

        # 3. Layouts: workspace default + headline staff override + record layouts
        self.assertTrue(DashboardLayout.objects.filter(workspace=gen_ws, user__isnull=True).exists())
        staff_general = User.objects.get(email=f'staff.general{DEMO_EMAIL_DOMAIN}')
        self.assertTrue(DashboardLayout.objects.filter(workspace=gen_ws, user=staff_general).exists())
        self.assertTrue(RecordLayout.objects.filter(workspace=gen_ws, object_key='account').exists())
        self.assertTrue(RecordLayout.objects.filter(workspace=gen_ws, object_key='deal').exists())
        self.assertTrue(RecordLayout.objects.filter(workspace=hc_ws, object_key='visit').exists())

        # 4. Themes & logos across headline packs + staff personal dark-mode isolation
        self.assertEqual(WorkspaceTheme.objects.get(workspace=gen_ws).preset_key, 'default_blue')
        self.assertEqual(WorkspaceTheme.objects.get(workspace=ret_ws).preset_key, 'warm_amber')
        self.assertEqual(WorkspaceTheme.objects.get(workspace=hc_ws).preset_key, 'emerald_ops')
        self.assertEqual(WorkspaceTheme.objects.get(workspace=fin_ws).preset_key, 'indigo_studio')

        logo_resp = owner_client.get('/api/v1/workspaces/demo-general-services/theme/logo/')
        self.assertEqual(logo_resp.status_code, 200)
        self.assertEqual(logo_resp['Content-Type'], 'image/png')

        staff_client = Client()
        staff_client.post(
            '/api/v1/login/',
            data=json.dumps({
                'email': f'staff.general{DEMO_EMAIL_DOMAIN}',
                'password': DEFAULT_DEV_DEMO_PASSWORD,
            }),
            content_type='application/json',
        )
        staff_theme = staff_client.get('/api/v1/workspaces/demo-general-services/theme/').json()
        self.assertEqual(staff_theme['effective']['mode'], 'dark')
        owner_theme = owner_client.get('/api/v1/workspaces/demo-general-services/theme/').json()
        self.assertEqual(owner_theme['effective']['mode'], 'light')

        # 5. Plain re-run preserves manual QA edits on CustomRecord and WorkspaceTheme
        edited_rec = CustomRecord.objects.filter(workspace=gen_ws).order_by('id').first()
        edited_rec.values['notes'] = 'Manual QA custom record edit preserved'
        edited_rec.save(update_fields=['values'])
        gen_theme = WorkspaceTheme.objects.get(workspace=gen_ws)
        gen_theme.primary_color = '#112233'
        gen_theme.save(update_fields=['primary_color'])

        snap_before = self._db_counts_snapshot()
        self._run_seed('--only', 'general_services,healthcare_wellness,retail_trading,financial_services')
        snap_after = self._db_counts_snapshot()
        self.assertEqual(snap_before, snap_after)

        edited_rec.refresh_from_db()
        self.assertEqual(edited_rec.values['notes'], 'Manual QA custom record edit preserved')
        gen_theme.refresh_from_db()
        self.assertEqual(gen_theme.primary_color, '#112233')

    def test_sprint6_seed_coverage_messaging_wallet_automations_avatars_and_dev_superuser(self):
        from decimal import Decimal

        self._run_seed('--only', 'general_services,retail_trading,healthcare_wellness,financial_services')

        gen_ws = Workspace.objects.get(slug='demo-general-services')
        ret_ws = Workspace.objects.get(slug='demo-retail-trading')
        hc_ws = Workspace.objects.get(slug='demo-healthcare-wellness')
        fin_ws = Workspace.objects.get(slug='demo-financial-services')
        dev_ws = Workspace.objects.get(slug=DEV_WORKSPACE_SLUG)

        # 1. Platform dev superuser & dedicated workspace
        dev_user = User.objects.get(email=DEV_SUPERUSER_EMAIL)
        self.assertEqual(dev_user.workspace_id, dev_ws.id)
        self.assertTrue(dev_user.is_superuser)
        self.assertTrue(dev_user.is_staff)
        self.assertTrue(dev_user.email_verified)
        self.assertTrue(dev_user.role.is_owner)
        self.assertTrue(User.objects.filter(email=DEV_PLATFORM_STAFF_EMAIL, workspace=dev_ws).exists())

        dev_client = Client()
        dev_login = dev_client.post(
            '/api/v1/login/',
            data=json.dumps({
                'email': DEV_SUPERUSER_EMAIL,
                'password': DEFAULT_DEV_SUPERUSER_PASSWORD,
            }),
            content_type='application/json',
        )
        self.assertEqual(dev_login.status_code, 200)

        # 2. PNG avatars on all seeded users (including dev@demo.jojocrm.gh)
        for seeded_user in User.objects.all():
            self.assertTrue(bool(seeded_user.avatar_bytes), f'{seeded_user.email} missing avatar_bytes')
            self.assertEqual(seeded_user.avatar_content_type, 'image/png')
            self.assertTrue(bytes(seeded_user.avatar_bytes).startswith(b'\x89PNG\r\n\x1a\n'))

        avatar_resp = dev_client.get('/api/v1/account/avatar/')
        self.assertEqual(avatar_resp.status_code, 200)
        self.assertEqual(avatar_resp['Content-Type'], 'image/png')

        # 3. Email activities (outbound + synced inbound with attachment count metadata, zero stored attachments)
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_EMAIL,
                email_direction='outbound',
            ).exists()
        )
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_EMAIL,
                email_direction='inbound',
                email_attachment_count=1,
            ).exists()
        )
        # Zero fabricated OAuth MailboxConnection or WhatsAppConnection credentials
        self.assertEqual(MailboxConnection.objects.count(), 0)
        self.assertEqual(WhatsAppConnection.objects.count(), 0)
        self.assertEqual(FileAttachment.objects.count(), 0)

        # 4. SMS Wallet, Top-ups, Ledger reconciliation, Sender IDs, and Low-balance QA pack
        ret_wallet = SmsWallet.objects.get(workspace=ret_ws)
        self.assertTrue(bool(ret_wallet.approved_sender_id))
        self.assertGreater(ret_wallet.balance_ghs, Decimal('100.00'))
        ret_ledger_sum = sum(
            t.amount_ghs for t in SmsWalletTransaction.objects.filter(workspace=ret_ws)
        )
        self.assertEqual(ret_wallet.balance_ghs, ret_ledger_sum)

        fin_wallet = SmsWallet.objects.get(workspace=fin_ws)
        self.assertEqual(fin_wallet.balance_ghs, Decimal('0.02'))
        fin_ledger_sum = sum(
            t.amount_ghs for t in SmsWalletTransaction.objects.filter(workspace=fin_ws)
        )
        self.assertEqual(fin_wallet.balance_ghs, fin_ledger_sum)

        self.assertEqual(SmsWallet.objects.get(workspace=gen_ws).pending_sender_id_status, SmsWallet.PENDING_STATUS_PENDING)
        self.assertEqual(SmsWallet.objects.get(workspace=hc_ws).pending_sender_id_status, SmsWallet.PENDING_STATUS_PENDING)
        self.assertGreaterEqual(SmsMessage.objects.filter(workspace=ret_ws, status=SmsMessage.STATUS_SENT).count(), 2)
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_SMS,
                sms_direction='inbound',
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ret_ws,
                object_type='contact',
                field_name='sms_consent',
            ).exists()
        )

        # 5. Sent Campaigns (Email, SMS with sent+skipped, Call) + preserved Draft/Planned
        self.assertEqual(Campaign.objects.filter(workspace=ret_ws).count(), 6)
        self.assertEqual(Campaign.objects.filter(workspace=ret_ws, status=Campaign.STATUS_SENT).count(), 3)
        sent_sms_cmp = Campaign.objects.get(
            workspace=ret_ws,
            channel=Campaign.CHANNEL_SMS,
            status=Campaign.STATUS_SENT,
        )
        self.assertGreaterEqual(sent_sms_cmp.send_summary.get('sent_count', 0), 1)
        self.assertGreaterEqual(sent_sms_cmp.send_summary.get('skipped_count', 0), 1)
        self.assertTrue(
            CampaignMember.objects.filter(
                campaign=sent_sms_cmp,
                delivery_status=CampaignMember.DELIVERY_SKIPPED,
            ).exists()
        )
        sent_call_cmp = Campaign.objects.get(
            workspace=ret_ws,
            channel=Campaign.CHANNEL_CALL,
            status=Campaign.STATUS_SENT,
        )
        self.assertTrue(
            CampaignMember.objects.filter(
                campaign=sent_call_cmp,
                delivery_status=CampaignMember.DELIVERY_ACTIVITY_CREATED,
                activity__isnull=False,
            ).exists()
        )

        # 6. Automations (Sprint 6: if/else + CustomTable run_script + paused SSRF refused; Sprint 7: 2 agent rules) + InAppNotifications
        self.assertEqual(AutomationRule.objects.filter(workspace=ret_ws).count(), 5)
        self.assertTrue(
            AutomationExecution.objects.filter(
                workspace=ret_ws,
                matched_branch=AutomationExecution.BRANCH_IF,
                status=AutomationExecution.STATUS_SUCCESS,
            ).exists()
        )
        self.assertTrue(
            AutomationExecution.objects.filter(
                workspace=ret_ws,
                matched_branch=AutomationExecution.BRANCH_ELSE,
                status=AutomationExecution.STATUS_SUCCESS,
            ).exists()
        )
        self.assertTrue(
            AutomationExecution.objects.filter(
                workspace=ret_ws,
                status=AutomationExecution.STATUS_REFUSED,
            ).exists()
        )
        self.assertGreaterEqual(InAppNotification.objects.filter(workspace=ret_ws).count(), 2)

        # 7. WhatsApp & Call timeline logs
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_WHATSAPP,
                whatsapp_direction='outbound',
                whatsapp_media_type='text',
            ).exists()
        )
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_WHATSAPP,
                whatsapp_direction='inbound',
                whatsapp_media_type='image',
            ).exists()
        )
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_CALL,
                call_channel='whatsapp',
            ).exists()
        )
        self.assertTrue(
            Activity.objects.filter(
                workspace=ret_ws,
                activity_type=Activity.TYPE_CALL,
                call_channel='phone',
            ).exists()
        )

        # 8. --only ... --reset does NOT reset demo-platform-dev; plain re-run is idempotent
        dev_ws_id_before = dev_ws.id
        snap_before = self._db_counts_snapshot()
        self._run_seed('--only', 'general_services,retail_trading,healthcare_wellness,financial_services')
        snap_after = self._db_counts_snapshot()
        self.assertEqual(snap_before, snap_after)

        self._run_seed('--only', 'retail_trading', '--reset')
        self.assertEqual(Workspace.objects.get(slug=DEV_WORKSPACE_SLUG).id, dev_ws_id_before)

    def test_sprint7_ai_duplicates_and_agent_runs(self):
        with override_settings(AI_PROVIDER='', AI_API_KEY='', AI_MODEL=''):
            output, _ = self._run_seed('--only', 'general_services,agriculture_agribusiness')
            self.assertIn('AiRun=', output)
            self.assertIn('Dup=', output)
            self.assertIn('Agent=', output)

            gen_ws = Workspace.objects.get(slug='demo-general-services')
            agr_ws = Workspace.objects.get(slug='demo-agriculture-agribusiness')
            dev_ws = Workspace.objects.get(slug=DEV_WORKSPACE_SLUG)

            owner_gen = User.objects.get(email=f'owner.general{DEMO_EMAIL_DOMAIN}')
            staff_gen = User.objects.get(email=f'staff.general{DEMO_EMAIL_DOMAIN}')
            coord_gen = User.objects.get(email=f'coord.general{DEMO_EMAIL_DOMAIN}')

            # 1. AIAssistRun coverage (full set on headline/dev, core subset on non-headline)
            owner_gen_types = set(
                AIAssistRun.objects.filter(workspace=gen_ws, user=owner_gen).values_list(
                    'assist_type', flat=True
                )
            )
            for expected_type in (
                AIAssistRun.ASSIST_RECORD_SUMMARY,
                AIAssistRun.ASSIST_WORKSPACE_QUESTION,
                AIAssistRun.ASSIST_FOLLOW_UP_DRAFT,
                AIAssistRun.ASSIST_PASTE_TO_RECORD,
                AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS,
                AIAssistRun.ASSIST_DEAL_WIN_PROBABILITY,
                AIAssistRun.ASSIST_DEAL_NEXT_STEP,
                AIAssistRun.ASSIST_TICKET_PRIORITY_SENTIMENT,
                AIAssistRun.ASSIST_TICKET_REPLY_DRAFT,
                AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
            ):
                self.assertIn(expected_type, owner_gen_types)

            self.assertTrue(
                AIAssistRun.objects.filter(workspace=gen_ws, user=staff_gen).exists()
            )
            self.assertTrue(
                AIAssistRun.objects.filter(workspace=gen_ws, user=coord_gen).exists()
            )
            self.assertTrue(
                AIAssistRun.objects.filter(
                    workspace=gen_ws,
                    user=owner_gen,
                    assist_type=AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
                    status=AIAssistRun.STATUS_CONFIRMED,
                ).exists()
            )
            self.assertTrue(
                AIAssistRun.objects.filter(
                    workspace=gen_ws,
                    user=owner_gen,
                    assist_type=AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
                    status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
                ).exists()
            )
            self.assertTrue(
                AIAssistRun.objects.filter(
                    workspace=gen_ws,
                    user=staff_gen,
                    assist_type=AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
                    status=AIAssistRun.STATUS_COMPLETED,
                ).exists()
            )
            self.assertIsNone(gen_ws.setup_advisor_dismissed_at)
            self.assertGreaterEqual(AIAssistRun.objects.filter(workspace=agr_ws).count(), 8)
            self.assertGreaterEqual(AIAssistRun.objects.filter(workspace=dev_ws).count(), 10)

            # 2. DuplicateSuggestion states + exact-match merge audit
            self.assertTrue(
                DuplicateSuggestion.objects.filter(
                    workspace=gen_ws,
                    object_key=DuplicateSuggestion.OBJECT_ACCOUNT,
                    status=DuplicateSuggestion.STATUS_PENDING,
                ).exists()
            )
            self.assertTrue(
                DuplicateSuggestion.objects.filter(
                    workspace=gen_ws,
                    object_key=DuplicateSuggestion.OBJECT_CONTACT,
                    status=DuplicateSuggestion.STATUS_PENDING,
                ).exists()
            )
            self.assertTrue(
                DuplicateSuggestion.objects.filter(
                    workspace=gen_ws,
                    status=DuplicateSuggestion.STATUS_DISMISSED,
                ).exists()
            )
            self.assertTrue(
                DuplicateSuggestion.objects.filter(
                    workspace=gen_ws,
                    status=DuplicateSuggestion.STATUS_MERGED,
                ).exists()
            )
            self.assertTrue(
                AuditLog.objects.filter(
                    workspace=gen_ws,
                    object_type='account',
                    field_name='merge',
                ).exists()
            )
            self.assertEqual(
                DuplicateSuggestion.objects.filter(
                    workspace=agr_ws,
                    status=DuplicateSuggestion.STATUS_PENDING,
                ).count(),
                2,
            )

            # 3. UnattendedAgentRun completed + all 4 refusal categories on gen_ws & dev_ws
            for ws_check in (gen_ws, dev_ws):
                self.assertTrue(
                    UnattendedAgentRun.objects.filter(
                        workspace=ws_check,
                        status=UnattendedAgentRun.STATUS_COMPLETED,
                    ).exists()
                )
                refusal_cats = set(
                    UnattendedAgentRun.objects.filter(
                        workspace=ws_check,
                        status=UnattendedAgentRun.STATUS_REFUSED,
                    ).values_list('refusal_category', flat=True)
                )
                self.assertEqual(refusal_cats, {'billing', 'roles', 'scripts', 'automations'})
                self.assertTrue(
                    AuditLog.objects.filter(
                        workspace=ws_check,
                        actor_kind=AuditLog.ACTOR_KIND_AGENT,
                    ).exists()
                )

            # 4. API serialization + Coordinator hidden-field redaction on Deal agent run
            owner_client = Client()
            owner_client.force_login(owner_gen)
            ai_res = owner_client.get(f'/api/v1/workspaces/{gen_ws.slug}/ai/assists/')
            self.assertEqual(ai_res.status_code, 200)
            self.assertGreaterEqual(len(ai_res.json().get('history') or []), 10)

            dup_res = owner_client.get(
                f'/api/v1/workspaces/{gen_ws.slug}/duplicates/?status=all'
            )
            self.assertEqual(dup_res.status_code, 200)
            dup_counts = dup_res.json().get('counts') or {}
            self.assertGreaterEqual(dup_counts.get('pending', 0), 2)
            self.assertGreaterEqual(dup_counts.get('dismissed', 0), 1)
            self.assertGreaterEqual(dup_counts.get('merged', 0), 1)

            completed_agent_run = UnattendedAgentRun.objects.get(
                workspace=gen_ws,
                status=UnattendedAgentRun.STATUS_COMPLETED,
            )
            owner_runs_res = owner_client.get(
                f'/api/v1/workspaces/{gen_ws.slug}/records/'
                f'{completed_agent_run.object_key}/{completed_agent_run.record_id}/agent-runs/'
            )
            self.assertEqual(owner_runs_res.status_code, 200)
            owner_completed = next(
                r for r in owner_runs_res.json()['runs'] if r['id'] == completed_agent_run.id
            )
            owner_fields = {c['field'] for c in owner_completed['field_changes']}
            self.assertIn('estimated_margin', owner_fields)
            self.assertIn('notes', owner_fields)

            coord_client = Client()
            coord_client.force_login(coord_gen)
            coord_runs_res = coord_client.get(
                f'/api/v1/workspaces/{gen_ws.slug}/records/'
                f'{completed_agent_run.object_key}/{completed_agent_run.record_id}/agent-runs/'
            )
            self.assertEqual(coord_runs_res.status_code, 200)
            coord_completed = next(
                r for r in coord_runs_res.json()['runs'] if r['id'] == completed_agent_run.id
            )
            coord_fields = {c['field'] for c in coord_completed['field_changes']}
            self.assertNotIn('estimated_margin', coord_fields)
            self.assertIn('notes', coord_fields)

            # 5. End-to-end Confirm & Decline of seeded pending runs WITHOUT an AI API key
            follow_up_run = AIAssistRun.objects.get(
                workspace=gen_ws,
                user=owner_gen,
                assist_type=AIAssistRun.ASSIST_FOLLOW_UP_DRAFT,
                status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
            )
            acts_before = Activity.objects.filter(workspace=gen_ws).count()
            confirm_res = owner_client.post(
                f'/api/v1/workspaces/{gen_ws.slug}/ai/assists/{follow_up_run.id}/confirm/',
                data=json.dumps({'action_mode': 'note'}),
                content_type='application/json',
            )
            self.assertEqual(confirm_res.status_code, 200, confirm_res.content)
            self.assertEqual(
                Activity.objects.filter(workspace=gen_ws).count(), acts_before + 1
            )
            follow_up_run.refresh_from_db()
            self.assertEqual(follow_up_run.status, AIAssistRun.STATUS_CONFIRMED)

            deal_step_run = AIAssistRun.objects.get(
                workspace=gen_ws,
                user=owner_gen,
                assist_type=AIAssistRun.ASSIST_DEAL_NEXT_STEP,
                status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
            )
            acts_before_decline = Activity.objects.filter(workspace=gen_ws).count()
            decline_res = owner_client.post(
                f'/api/v1/workspaces/{gen_ws.slug}/ai/assists/{deal_step_run.id}/decline/',
                data='{}',
                content_type='application/json',
            )
            self.assertEqual(decline_res.status_code, 200, decline_res.content)
            self.assertEqual(
                Activity.objects.filter(workspace=gen_ws).count(), acts_before_decline
            )
            deal_step_run.refresh_from_db()
            self.assertEqual(deal_step_run.status, AIAssistRun.STATUS_DECLINED)

            # 6. Non-destructive idempotency on plain re-run preserves QA edits
            snap_before = self._db_counts_snapshot()
            self._run_seed('--only', 'general_services,agriculture_agribusiness')
            snap_after = self._db_counts_snapshot()
            self.assertEqual(snap_before, snap_after)
            follow_up_run.refresh_from_db()
            deal_step_run.refresh_from_db()
            self.assertEqual(follow_up_run.status, AIAssistRun.STATUS_CONFIRMED)
            self.assertEqual(deal_step_run.status, AIAssistRun.STATUS_DECLINED)

    def _db_counts_snapshot(self) -> dict[str, int]:
        return {
            'workspaces': Workspace.objects.count(),
            'users': User.objects.count(),
            'roles': Role.objects.count(),
            'accounts': Account.objects.count(),
            'contacts': Contact.objects.count(),
            'leads': Lead.objects.count(),
            'pipelines': Pipeline.objects.count(),
            'pipeline_stages': PipelineStage.objects.count(),
            'deals': Deal.objects.count(),
            'jobs': Job.objects.count(),
            'appointments': Appointment.objects.count(),
            'visits': Visit.objects.count(),
            'ticket_statuses': TicketStatus.objects.count(),
            'tickets': Ticket.objects.count(),
            'campaigns': Campaign.objects.count(),
            'campaign_members': CampaignMember.objects.count(),
            'tags': Tag.objects.count(),
            'record_tags': RecordTag.objects.count(),
            'saved_views': SavedView.objects.count(),
            'custom_tables': CustomTable.objects.count(),
            'custom_fields': CustomField.objects.count(),
            'custom_records': CustomRecord.objects.count(),
            'custom_record_relations': CustomRecordRelation.objects.count(),
            'script_allowed_urls': ScriptAllowedUrl.objects.count(),
            'dashboard_layouts': DashboardLayout.objects.count(),
            'record_layouts': RecordLayout.objects.count(),
            'workspace_themes': WorkspaceTheme.objects.count(),
            'user_appearance_preferences': UserAppearancePreference.objects.count(),
            'products': Product.objects.count(),
            'warehouses': Warehouse.objects.count(),
            'inventory_stocks': InventoryStock.objects.count(),
            'stock_transfers': StockTransfer.objects.count(),
            'invoices': Invoice.objects.count(),
            'line_items': LineItem.objects.count(),
            'payments': Payment.objects.count(),
            'contracts': Contract.objects.count(),
            'customer_subscriptions': CustomerSubscription.objects.count(),
            'policies': Policy.objects.count(),
            'activities': Activity.objects.count(),
            'audit_logs': AuditLog.objects.count(),
            'sms_wallets': SmsWallet.objects.count(),
            'sms_top_ups': SmsWalletTopUp.objects.count(),
            'sms_messages': SmsMessage.objects.count(),
            'sms_wallet_transactions': SmsWalletTransaction.objects.count(),
            'automation_rules': AutomationRule.objects.count(),
            'automation_executions': AutomationExecution.objects.count(),
            'in_app_notifications': InAppNotification.objects.count(),
            'ai_assist_runs': AIAssistRun.objects.count(),
            'duplicate_suggestions': DuplicateSuggestion.objects.count(),
            'unattended_agent_runs': UnattendedAgentRun.objects.count(),
        }
