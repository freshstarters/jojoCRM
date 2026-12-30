"""Tests for S7.4 AI workspace setup advisor."""

from __future__ import annotations

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from mainapp.models import (
    AIAssistRun,
    AuditLog,
    Contact,
    Role,
    User,
    Workspace,
    WorkspacePack,
    WorkspaceTable,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.role_service import ensure_workspace_default_roles


AI_CONFIGURED_SETTINGS = {
    'AI_PROVIDER': 'gemini',
    'AI_API_KEY': 'test-fake-gemini-key',
    'AI_MODEL': 'gemini-2.5-flash',
}

AI_MISSING_SETTINGS = {
    'AI_PROVIDER': '',
    'AI_API_KEY': '',
    'AI_MODEL': '',
}

AUTO_SHOP_MOCK_RESPONSE = {
    'provider': 'gemini',
    'model': 'gemini-2.5-flash',
    'usage': {'prompt_tokens': 120, 'completion_tokens': 90, 'total_tokens': 210},
    'data': {
        'summary': 'Use Motor and automotive with Jobs, Vehicles, Products, and Invoices.',
        'recommended_business_type': {
            'key': 'automotive',
            'reason': 'Fits garages handling repairs, spare parts, and vehicle tracking.',
        },
        'recommended_contact_label': {
            'label': 'Customer',
            'reason': 'Matches individual car owners dropping off vehicles.',
        },
        'recommended_tables': [
            {'key': 'vehicle', 'reason': 'Track customer cars and service history.'},
            {'key': 'job', 'reason': 'Manage repair work orders for mechanics.'},
            {'key': 'product', 'reason': 'Manage spare parts and oil inventory.'},
            {'key': 'invoice', 'reason': 'Bill customers for parts and labor.'},
            {'key': 'appointment', 'reason': 'Schedule bay drop-offs.'},
        ],
        'optional_tables_off': [
            {'key': 'policy', 'reason': 'Insurance policies are not needed for a repair garage.'},
            {'key': 'property', 'reason': 'No real estate units are being managed.'},
            {'key': 'lead', 'reason': 'Walk-in repair customers can go straight to Contacts.'},
            {'key': 'contact', 'reason': 'Should be ignored because contact is core.'},
        ],
        'follow_up_questions': ['Do you also sell monthly fleet maintenance contracts?'],
    },
}

CLINIC_MOCK_RESPONSE = {
    'provider': 'gemini',
    'model': 'gemini-2.5-flash',
    'usage': {'prompt_tokens': 130, 'completion_tokens': 95, 'total_tokens': 225},
    'data': {
        'summary': 'Use Healthcare and wellness with Patient label, Appointments, Visits, and billing.',
        'recommended_business_type': {
            'key': 'healthcare_wellness',
            'reason': 'Built for outpatient clinics managing patient care and pharmacy stock.',
        },
        'recommended_contact_label': {
            'label': 'Patient',
            'reason': 'Uses familiar clinic terminology for people receiving care.',
        },
        'recommended_tables': [
            {'key': 'appointment', 'reason': 'Schedule doctor consultations.'},
            {'key': 'visit', 'reason': 'Record clinical visit notes and follow-ups.'},
            {'key': 'inventory', 'reason': 'Track pharmacy medication stock.'},
            {'key': 'invoice', 'reason': 'Bill patients for consultations and medicines.'},
        ],
        'optional_tables_off': [
            {'key': 'shipment', 'reason': 'Outpatient clinics do not dispatch freight shipments.'},
            {'key': 'deal', 'reason': 'Walk-in patients do not go through a B2B sales pipeline.'},
        ],
        'follow_up_questions': ['Do you offer recurring wellness plans?'],
    },
}


@override_settings(
    BYPASS_GEO_CHECK=False,
    ALLOWED_HOSTS=['testserver', 'localhost'],
)
class SetupAdvisorTests(TestCase):
    def setUp(self):
        cache.clear()
        self.workspace = Workspace.objects.create(
            name='Accra Demo Co',
            slug='accra-demo-co',
            business_type='general_services',
            business_type_label='General services',
            contact_label='Contact',
        )
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner = User.objects.create_user(
            email='owner@accra.demo.gh',
            workspace=self.workspace,
            role=self.owner_role,
            password='StrongPassword123!',
            email_verified=True,
        )
        self.staff = User.objects.create_user(
            email='staff@accra.demo.gh',
            workspace=self.workspace,
            role=self.staff_role,
            password='StrongPassword123!',
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])
        initialize_workspace_catalog(self.workspace, 'general_services', actor_user=self.owner)

    def test_public_advisor_blocks_non_ghana_connection(self):
        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.views.public_views.check_request_connection_is_clearly_ghana',
            return_value=False,
        ):
            resp = self.client.post(
                '/api/v1/catalog/setup-advisor/',
                data=json.dumps({'description': 'We run an auto repair shop.'}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 403)

    def test_public_advisor_fails_closed_when_ai_unconfigured(self):
        with override_settings(**AI_MISSING_SETTINGS), patch(
            'mainapp.views.public_views.check_request_connection_is_clearly_ghana',
            return_value=True,
        ):
            resp = self.client.post(
                '/api/v1/catalog/setup-advisor/',
                data=json.dumps({'description': 'We run an auto repair shop.'}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 503)

    def test_public_advisor_returns_tailored_auto_shop_and_clinic_recommendations(self):
        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.views.public_views.check_request_connection_is_clearly_ghana',
            return_value=True,
        ), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=AUTO_SHOP_MOCK_RESPONSE,
        ):
            resp = self.client.post(
                '/api/v1/catalog/setup-advisor/',
                data=json.dumps({'description': 'Auto repair garage with spare parts.'}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        rec = resp.json()['recommendation']
        self.assertEqual(rec['recommended_business_type']['key'], 'automotive')
        self.assertEqual(rec['recommended_contact_label']['label'], 'Customer')
        off_keys = {t['key'] for t in rec['optional_tables_off']}
        self.assertNotIn('contact', off_keys)
        self.assertIn('policy', off_keys)

        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.views.public_views.check_request_connection_is_clearly_ghana',
            return_value=True,
        ), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=CLINIC_MOCK_RESPONSE,
        ):
            clinic_resp = self.client.post(
                '/api/v1/catalog/setup-advisor/',
                data=json.dumps({'description': 'Private outpatient clinic in Kumasi.'}),
                content_type='application/json',
            )
        self.assertEqual(clinic_resp.status_code, 200)
        clinic_rec = clinic_resp.json()['recommendation']
        self.assertEqual(clinic_rec['recommended_business_type']['key'], 'healthcare_wellness')
        self.assertEqual(clinic_rec['recommended_contact_label']['label'], 'Patient')

    def test_public_advisor_rate_limit(self):
        with override_settings(**AI_CONFIGURED_SETTINGS, AI_SETUP_ADVISOR_PUBLIC_RATE_LIMIT_PER_MINUTE=1), patch(
            'mainapp.views.public_views.check_request_connection_is_clearly_ghana',
            return_value=True,
        ), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=AUTO_SHOP_MOCK_RESPONSE,
        ):
            r1 = self.client.post(
                '/api/v1/catalog/setup-advisor/',
                data=json.dumps({'description': 'Auto shop'}),
                content_type='application/json',
            )
            r2 = self.client.post(
                '/api/v1/catalog/setup-advisor/',
                data=json.dumps({'description': 'Auto shop again'}),
                content_type='application/json',
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 429)

    def test_signup_applies_optional_advisor_overrides_and_blocks_core_disable(self):
        with patch(
            'mainapp.views.auth_views.check_request_connection_is_clearly_ghana',
            return_value=True,
        ), patch('mainapp.views.auth_views.send_verification_email'):
            bad_resp = self.client.post(
                '/api/v1/signup/',
                data=json.dumps({
                    'workspace_name': 'Bad Core Test',
                    'business_type': 'automotive',
                    'email': 'badcore@example.gh',
                    'password': 'StrongPassword123!',
                    'privacy_terms_accepted': True,
                    'disable_table_keys': ['contact'],
                }),
                content_type='application/json',
            )
            self.assertEqual(bad_resp.status_code, 400)

            good_resp = self.client.post(
                '/api/v1/signup/',
                data=json.dumps({
                    'workspace_name': 'Kumasi Auto Lab',
                    'business_type': 'automotive',
                    'email': 'autolab@example.gh',
                    'password': 'StrongPassword123!',
                    'privacy_terms_accepted': True,
                    'contact_label': 'Customer',
                    'enable_table_keys': ['booking'],
                    'disable_table_keys': ['lead'],
                    'setup_advisor_applied': True,
                }),
                content_type='application/json',
            )
        self.assertEqual(good_resp.status_code, 201)
        ws = Workspace.objects.get(slug='kumasi-auto-lab')
        self.assertEqual(ws.contact_label, 'Customer')
        self.assertIsNotNone(ws.setup_advisor_dismissed_at)
        self.assertTrue(WorkspaceTable.objects.get(workspace=ws, object_key='booking').is_enabled)
        self.assertFalse(WorkspaceTable.objects.get(workspace=ws, object_key='lead').is_enabled)

    def test_workspace_advisor_decline_leaves_packs_tables_and_labels_untouched(self):
        self.client.force_login(self.owner)
        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=CLINIC_MOCK_RESPONSE,
        ):
            run_resp = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/run/',
                data=json.dumps({
                    'assist_type': 'workspace_setup_advisor',
                    'description': 'We are opening a private clinic.',
                }),
                content_type='application/json',
            )
        self.assertEqual(run_resp.status_code, 200)
        run = run_resp.json()['run']
        self.assertEqual(run['status'], AIAssistRun.STATUS_PENDING_CONFIRMATION)
        self.assertTrue(run['result']['can_apply'])

        # Decline
        dec_resp = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/{run["id"]}/decline/',
            content_type='application/json',
        )
        self.assertEqual(dec_resp.status_code, 200)
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.business_type, 'general_services')
        self.assertEqual(self.workspace.contact_label, 'Contact')
        self.assertIsNone(self.workspace.setup_advisor_dismissed_at)
        self.assertFalse(
            WorkspacePack.objects.filter(workspace=self.workspace, pack_key='healthcare_wellness').exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(workspace=self.workspace, action='ai_assist.declined').exists()
        )

    def test_workspace_advisor_confirm_switches_primary_applies_selected_and_preserves_roles(self):
        self.client.force_login(self.owner)
        # Create a custom role and verify roles are completely untouched on business-type switch
        custom_role = Role.objects.create(workspace=self.workspace, name='Custom Ops')
        roles_before = set(Role.objects.filter(workspace=self.workspace).values_list('id', 'name'))

        # Turn on 'deal' and ensure 'visit' is off before running
        WorkspaceTable.objects.filter(workspace=self.workspace, object_key='visit').delete()

        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=CLINIC_MOCK_RESPONSE,
        ):
            run_resp = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/run/',
                data=json.dumps({
                    'assist_type': 'workspace_setup_advisor',
                    'description': 'Private clinic with consultations and pharmacy.',
                }),
                content_type='application/json',
            )
        self.assertEqual(run_resp.status_code, 200)
        run_id = run_resp.json()['run']['id']

        confirm_resp = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/{run_id}/confirm/',
            data=json.dumps({
                'switch_primary_business_type': True,
                'business_type_key': 'healthcare_wellness',
                'enable_table_keys': ['visit'],
                'disable_table_keys': ['deal'],
                'apply_contact_label': True,
                'contact_label': 'Clinic Patient',
            }),
            content_type='application/json',
        )
        self.assertEqual(confirm_resp.status_code, 200)
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.business_type, 'healthcare_wellness')
        self.assertEqual(self.workspace.business_type_label, 'Healthcare and wellness')
        self.assertEqual(self.workspace.contact_label, 'Clinic Patient')
        self.assertIsNotNone(self.workspace.setup_advisor_dismissed_at)
        self.assertTrue(
            WorkspacePack.objects.get(workspace=self.workspace, is_primary=True).pack_key == 'healthcare_wellness'
        )
        self.assertTrue(
            WorkspaceTable.objects.get(workspace=self.workspace, object_key='visit').is_enabled
        )
        self.assertFalse(
            WorkspaceTable.objects.get(workspace=self.workspace, object_key='deal').is_enabled
        )
        # Existing roles untouched
        roles_after = set(Role.objects.filter(workspace=self.workspace).values_list('id', 'name'))
        self.assertEqual(roles_before, roles_after)
        self.assertTrue(Role.objects.filter(pk=custom_role.pk).exists())

    def test_workspace_advisor_refuses_disabling_non_empty_table(self):
        self.client.force_login(self.owner)
        # Ensure 'lead' table is on and has a record
        from mainapp.models import Lead

        WorkspaceTable.objects.update_or_create(
            workspace=self.workspace,
            object_key='lead',
            defaults={'is_core': False, 'is_enabled': True, 'source_pack_key': 'general_services'},
        )
        Lead.objects.create(workspace=self.workspace, name='Existing Prospect')

        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=AUTO_SHOP_MOCK_RESPONSE,
        ):
            run_resp = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/run/',
                data=json.dumps({
                    'assist_type': 'workspace_setup_advisor',
                    'description': 'Auto repair garage.',
                }),
                content_type='application/json',
            )
        run_id = run_resp.json()['run']['id']
        confirm_resp = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/{run_id}/confirm/',
            data=json.dumps({
                'switch_primary_business_type': False,
                'enable_table_keys': [],
                'disable_table_keys': ['lead'],
                'apply_contact_label': False,
            }),
            content_type='application/json',
        )
        self.assertEqual(confirm_resp.status_code, 409)
        self.assertTrue(WorkspaceTable.objects.get(workspace=self.workspace, object_key='lead').is_enabled)

    def test_non_owner_without_pack_permission_can_preview_but_cannot_apply(self):
        self.client.force_login(self.staff)
        with override_settings(**AI_CONFIGURED_SETTINGS), patch(
            'mainapp.service.setup_advisor_service.generate_structured_json',
            return_value=CLINIC_MOCK_RESPONSE,
        ):
            run_resp = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/run/',
                data=json.dumps({
                    'assist_type': 'workspace_setup_advisor',
                    'description': 'Private clinic.',
                }),
                content_type='application/json',
            )
        self.assertEqual(run_resp.status_code, 200)
        run = run_resp.json()['run']
        self.assertFalse(run['result']['can_apply'])
        self.assertEqual(run['status'], AIAssistRun.STATUS_COMPLETED)

        # Direct confirm attempt must be rejected with 403
        confirm_resp = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/ai/assists/{run["id"]}/confirm/',
            data=json.dumps({
                'switch_primary_business_type': True,
                'business_type_key': 'healthcare_wellness',
            }),
            content_type='application/json',
        )
        self.assertEqual(confirm_resp.status_code, 403)
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.business_type, 'general_services')

    def test_dashboard_banner_dismiss_endpoint(self):
        self.client.force_login(self.staff)
        staff_resp = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/',
            data=json.dumps({'dismiss_setup_advisor': True}),
            content_type='application/json',
        )
        self.assertEqual(staff_resp.status_code, 403)

        self.client.force_login(self.owner)
        owner_resp = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/',
            data=json.dumps({'dismiss_setup_advisor': True}),
            content_type='application/json',
        )
        self.assertEqual(owner_resp.status_code, 200)
        self.workspace.refresh_from_db()
        self.assertIsNotNone(self.workspace.setup_advisor_dismissed_at)
