"""Tests for S8.3 — Privacy notice, processing terms, workspace export, and permanent deletion."""

from __future__ import annotations

import io
import json
import urllib.error
import zipfile
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from ..integrations.storage import StorageConfigurationError, StorageOperationError
from ..models import (
    AIAssistRun,
    Account,
    AuditLog,
    Contact,
    CustomField,
    CustomRecord,
    CustomTable,
    DashboardLayout,
    Deal,
    FileAttachment,
    Pipeline,
    PipelineStage,
    RecordLayout,
    Role,
    TrialEmailRegistry,
    User,
    WhatsAppConnection,
    Workspace,
    WorkspaceSeatSubscription,
    WorkspaceTheme,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.role_service import ensure_workspace_default_roles
from ..service.seat_billing_service import get_or_create_seat_subscription
from .helpers import CLEAR_GH_PAYLOAD, make_mock_urlopen

BASE_PRIVACY_SETTINGS = {
    'DATABASE_HOSTING_COUNTRY': 'United States (Oregon, US West)',
    'FILE_STORAGE_HOSTING_COUNTRY': 'Western Europe (WEUR)',
    'DPC_REGISTRATION_NUMBER': '',
    'PRIVACY_MAIL_PROVIDER_NAME': '',
    'PRIVACY_WHATSAPP_ENABLED': '',
    'PRIVACY_NOTICE_VERSION': '2026-01',
    'EMAIL_BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
    'SERVER_EMAIL_HOST': 'smtp.gmail.com',
    'ARKESEL_API_KEY': 'ark-test-key',
    'PAYSTACK_SECRET_KEY': 'sk_test_key',
    'AI_PROVIDER': 'gemini',
    'AI_API_KEY': 'ai-test-key',
    'AI_MODEL': 'gemini-3.5-flash-lite',
    'WHATSAPP_APP_SECRET': '',
    'WHATSAPP_WEBHOOK_VERIFY_TOKEN': '',
    'IPINFO_TOKEN': 'ipinfo-test-token',
    'GOOGLE_OAUTH_CLIENT_ID': 'google-client-id',
    'MICROSOFT_OAUTH_CLIENT_ID': 'ms-client-id',
}

# Minimal valid 1x1 PNG
TINY_PNG = (
    b'\x89PNG\r\n\x1a\n'
    b'\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4'
    b'\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa75\x81\x84'
    b'\x00\x00\x00\x00IEND\xaeB`\x82'
)


@override_settings(**BASE_PRIVACY_SETTINGS)
class PrivacyNoticeTests(TestCase):
    def test_public_privacy_notice_lists_regions_roles_and_active_providers(self):
        res = self.client.get('/api/v1/public/privacy-notice/')
        self.assertEqual(res.status_code, 200)
        body = res.json()

        self.assertEqual(body['version'], '2026-01')
        self.assertEqual(
            body['hosting']['database_location'],
            'United States (Oregon, US West)',
        )
        self.assertEqual(
            body['hosting']['file_storage_location'],
            'Western Europe (WEUR)',
        )
        self.assertIn('Tenant', body['roles']['controller'])
        self.assertIn('Data Controller', body['roles']['summary'])
        self.assertEqual(body['roles']['processor'], 'jojoCRM')
        self.assertFalse(body['dpc_registration']['registered'])
        self.assertEqual(body['dpc_registration']['registration_number'], '')
        self.assertIn('Act 843', body['dpc_registration']['act'])
        self.assertFalse(body['whatsapp_enabled'])

        providers_by_key = {p['key']: p for p in body['providers']}
        self.assertEqual(providers_by_key['transactional_mail']['name'], 'Google (Gmail SMTP)')
        self.assertIn('Google (Gmail)', providers_by_key['mailbox_sync']['name'])
        self.assertIn('Microsoft', providers_by_key['mailbox_sync']['name'])
        self.assertEqual(providers_by_key['sms']['name'], 'Arkesel')
        self.assertEqual(providers_by_key['payments']['name'], 'Paystack')
        self.assertIn('Google Gemini', providers_by_key['ai_model']['name'])
        self.assertIn('Cloudflare R2', providers_by_key['file_storage']['name'])
        self.assertIn('Western Europe (WEUR)', providers_by_key['file_storage']['name'])
        self.assertEqual(providers_by_key['geolocation']['name'], 'IPinfo')
        self.assertNotIn('whatsapp', providers_by_key)

    @override_settings(
        DATABASE_HOSTING_COUNTRY='',
        FILE_STORAGE_HOSTING_COUNTRY='Western Europe (WEUR)',
    )
    def test_public_privacy_notice_fails_closed_when_db_hosting_unset(self):
        res = self.client.get('/api/v1/public/privacy-notice/')
        self.assertEqual(res.status_code, 503)
        self.assertIn('not configured', res.json()['error'].lower())

    @override_settings(
        DATABASE_HOSTING_COUNTRY='United States (Oregon, US West)',
        FILE_STORAGE_HOSTING_COUNTRY='',
    )
    def test_public_privacy_notice_fails_closed_when_storage_hosting_unset(self):
        res = self.client.get('/api/v1/public/privacy-notice/')
        self.assertEqual(res.status_code, 503)

    @override_settings(DPC_REGISTRATION_NUMBER='DPC-GH-2026-0042')
    def test_public_privacy_notice_shows_dpc_reference_when_configured(self):
        res = self.client.get('/api/v1/public/privacy-notice/')
        self.assertEqual(res.status_code, 200)
        dpc = res.json()['dpc_registration']
        self.assertTrue(dpc['registered'])
        self.assertEqual(dpc['registration_number'], 'DPC-GH-2026-0042')
        self.assertIn('DPC-GH-2026-0042', dpc['status_text'])

    @override_settings(WHATSAPP_APP_SECRET='meta-secret-123')
    def test_public_privacy_notice_includes_meta_when_whatsapp_configured(self):
        res = self.client.get('/api/v1/public/privacy-notice/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['whatsapp_enabled'])
        providers_by_key = {p['key']: p for p in body['providers']}
        self.assertIn('whatsapp', providers_by_key)
        self.assertIn('Meta', providers_by_key['whatsapp']['name'])

    def test_workspace_privacy_includes_meta_when_workspace_has_connected_whatsapp(self):
        ws = Workspace.objects.create(
            name='Accra Ops', slug='accra-ops', business_type='general_services'
        )
        owner_role, _ = ensure_workspace_default_roles(ws)
        owner = User.objects.create_user(
            email='owner@accraops.example',
            workspace=ws,
            role=owner_role,
            password='StrongPassword123!',
            email_verified=True,
        )
        WhatsAppConnection.objects.create(
            workspace=ws,
            status=WhatsAppConnection.STATUS_CONNECTED,
            phone_number_id='100200300',
            display_phone_number='+233200000001',
        )
        self.client.force_login(owner)
        res = self.client.get(f'/api/v1/workspaces/{ws.slug}/privacy/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['whatsapp_enabled'])
        self.assertTrue(any(p['key'] == 'whatsapp' for p in body['providers']))


@override_settings(
    **{
        **BASE_PRIVACY_SETTINGS,
        'EMAIL_BACKEND': 'django.core.mail.backends.locmem.EmailBackend',
        'DEFAULT_FROM_EMAIL': 'noreply@jojocrm.example',
        'EMAIL_HOST_USER': 'noreply@jojocrm.example',
        'DEBUG': False,
    }
)
class SignupPrivacyAcceptanceTests(TestCase):
    @patch('mainapp.integrations.geolocation.urllib.request.urlopen')
    def test_signup_requires_privacy_terms_acceptance(self, mock_urlopen):
        mock_urlopen.return_value = make_mock_urlopen(
            json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')
        )
        # Missing field -> 400
        res_missing = self.client.post(
            '/api/v1/signup/',
            data=json.dumps({
                'workspace_name': 'No Terms Co',
                'business_type': 'general_services',
                'email': 'noterms@example.gh',
                'password': 'StrongPassword123!',
            }),
            content_type='application/json',
            REMOTE_ADDR='154.160.1.1',
        )
        self.assertEqual(res_missing.status_code, 400)
        self.assertIn('privacy', res_missing.json()['error'].lower())
        self.assertEqual(Workspace.objects.count(), 0)

        # Explicit False -> 400
        res_false = self.client.post(
            '/api/v1/signup/',
            data=json.dumps({
                'workspace_name': 'False Terms Co',
                'business_type': 'general_services',
                'email': 'falseterms@example.gh',
                'password': 'StrongPassword123!',
                'privacy_terms_accepted': False,
            }),
            content_type='application/json',
            REMOTE_ADDR='154.160.1.1',
        )
        self.assertEqual(res_false.status_code, 400)

        # Accepted -> 201 and persisted on Workspace
        res_ok = self.client.post(
            '/api/v1/signup/',
            data=json.dumps({
                'workspace_name': 'Accepted Terms Co',
                'business_type': 'general_services',
                'email': 'accepted@example.gh',
                'password': 'StrongPassword123!',
                'privacy_terms_accepted': True,
                'privacy_terms_version': '2026-01',
            }),
            content_type='application/json',
            REMOTE_ADDR='154.160.1.1',
        )
        self.assertEqual(res_ok.status_code, 201)
        ws = Workspace.objects.get(slug='accepted-terms-co')
        self.assertIsNotNone(ws.privacy_terms_accepted_at)
        self.assertEqual(ws.privacy_terms_version, '2026-01')
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws, field_name='privacy_terms_accepted'
            ).exists()
        )

    @patch('mainapp.integrations.geolocation.urllib.request.urlopen')
    @override_settings(DATABASE_HOSTING_COUNTRY='', FILE_STORAGE_HOSTING_COUNTRY='')
    def test_signup_still_allowed_when_hosting_env_blank(self, mock_urlopen):
        mock_urlopen.return_value = make_mock_urlopen(
            json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')
        )
        res = self.client.post(
            '/api/v1/signup/',
            data=json.dumps({
                'workspace_name': 'Env Blank Co',
                'business_type': 'general_services',
                'email': 'envblank@example.gh',
                'password': 'StrongPassword123!',
                'privacy_terms_accepted': True,
            }),
            content_type='application/json',
            REMOTE_ADDR='154.160.1.1',
        )
        self.assertEqual(res.status_code, 201)


@override_settings(**BASE_PRIVACY_SETTINGS)
class WorkspaceExportAndDeleteTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-industrial',
            business_type='general_services',
            business_type_label='General services',
            privacy_terms_accepted_at=timezone.now(),
            privacy_terms_version='2026-01',
        )
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.staff_role.allow_export = True
        self.staff_role.save(update_fields=['allow_export'])

        self.owner = User.objects.create_user(
            email='owner@kora.example',
            workspace=self.workspace,
            role=self.owner_role,
            password='OwnerPassword123!',
            email_verified=True,
        )
        self.staff = User.objects.create_user(
            email='staff@kora.example',
            workspace=self.workspace,
            role=self.staff_role,
            password='StaffPassword123!',
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])
        initialize_workspace_catalog(self.workspace, 'general_services', actor_user=self.owner)
        self.sub = get_or_create_seat_subscription(self.workspace)
        self.sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
        self.sub.paystack_authorization_code = 'AUTH_SECRET_SHOULD_NOT_EXPORT'
        self.sub.paystack_customer_code = 'CUS_SECRET_SHOULD_NOT_EXPORT'
        self.sub.save()

        self.account = Account.objects.create(
            workspace=self.workspace, name='Tema Port Ltd', owner=self.owner, created_by=self.owner
        )
        self.contact = Contact.objects.create(
            workspace=self.workspace,
            account=self.account,
            name='Ama Mensah',
            email='ama@temaport.example',
            owner=self.owner,
            created_by=self.owner,
        )
        pipeline = Pipeline.objects.get(workspace=self.workspace, is_default=True)
        stage = pipeline.stages.order_by('position', 'id').first()
        self.deal = Deal.objects.create(
            workspace=self.workspace,
            title='Forklift Supply',
            account=self.account,
            contact=self.contact,
            pipeline=pipeline,
            pipeline_stage=stage,
            stage=stage.name,
            amount=15000,
            owner=self.owner,
            created_by=self.owner,
        )
        self.custom_table = CustomTable.objects.create(
            workspace=self.workspace,
            object_key='custom_equip',
            name='Equipment',
            plural_name='Equipment',
            created_by=self.owner,
        )
        self.custom_field = CustomField.objects.create(
            workspace=self.workspace,
            table=self.custom_table,
            key='serial',
            label='Serial Number',
            field_type=CustomField.TYPE_TEXT,
            is_primary=True,
        )
        self.custom_record = CustomRecord.objects.create(
            workspace=self.workspace,
            table=self.custom_table,
            primary_label='EQ-9001',
            values={'serial': 'EQ-9001'},
            owner=self.owner,
            created_by=self.owner,
        )
        DashboardLayout.objects.create(
            workspace=self.workspace,
            user=None,
            widgets=[{'id': 'kpi_deals', 'visible': True}],
            updated_by=self.owner,
        )
        RecordLayout.objects.create(
            workspace=self.workspace,
            object_key='account',
            sections=[{'id': 'details', 'label': 'Details', 'fields': ['name']}],
            updated_by=self.owner,
        )
        WorkspaceTheme.objects.create(
            workspace=self.workspace,
            preset_key='default_blue',
            logo_bytes=TINY_PNG,
            logo_mime_type='image/png',
            logo_filename='kora-logo.png',
            updated_by=self.owner,
        )
        self.file_att = FileAttachment.objects.create(
            workspace=self.workspace,
            target_object_type='account',
            target_object_id=self.account.id,
            name='brochure.pdf',
            file_size=1024,
            mime_type='application/pdf',
            storage_key=f'workspaces/{self.workspace.id}/account/{self.account.id}/abc/brochure.pdf',
            uploaded_by=self.owner,
        )
        AIAssistRun.objects.create(
            workspace=self.workspace,
            user=self.owner,
            assist_type='summarize_record',
            object_key='account',
            record_id=self.account.id,
            provider='gemini',
            model='gemini-3.5-flash-lite',
            status='completed',
        )
        self.trial_entry = TrialEmailRegistry.objects.create(
            email=self.owner.email,
            first_workspace=self.workspace,
            first_workspace_slug=self.workspace.slug,
            started_at=timezone.now(),
        )

    def test_staff_cannot_export_or_delete_workspace_but_can_read_privacy(self):
        self.client.force_login(self.staff)
        priv_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/privacy/')
        self.assertEqual(priv_res.status_code, 200)
        ws_priv = priv_res.json()['workspace_privacy']
        self.assertFalse(ws_priv['can_export_workspace'])
        self.assertFalse(ws_priv['can_delete_workspace'])

        exp_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/export/')
        self.assertEqual(exp_res.status_code, 403)

        del_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/delete/',
            data=json.dumps({
                'confirm_slug': self.workspace.slug,
                'confirm_permanent': True,
                'password': 'StaffPassword123!',
            }),
            content_type='application/json',
        )
        self.assertEqual(del_res.status_code, 403)
        self.assertTrue(Workspace.objects.filter(pk=self.workspace.id).exists())

    def test_owner_export_zip_contains_all_datasets_and_strips_secrets(self):
        self.client.force_login(self.owner)
        res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/export/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'application/zip')
        self.assertIn('.zip', res['Content-Disposition'])

        zf = zipfile.ZipFile(io.BytesIO(res.content))
        names = set(zf.namelist())
        self.assertIn('manifest.json', names)
        self.assertIn('workspace.json', names)
        self.assertIn('theme/theme.json', names)
        self.assertIn('theme/kora-logo.png', names)
        self.assertIn('layouts/dashboard_layouts.json', names)
        self.assertIn('layouts/record_layouts.json', names)
        self.assertIn('custom_tables/schemas.json', names)
        self.assertIn('custom_tables/rows/custom_equip.json', names)
        self.assertIn('records/account.json', names)
        self.assertIn('records/contact.json', names)
        self.assertIn('records/deal.json', names)
        self.assertIn('files_metadata.json', names)
        self.assertIn('audit_logs.json', names)
        self.assertIn('ai_history.json', names)

        # Verify actual records & logo binary
        accounts = json.loads(zf.read('records/account.json'))
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['name'], 'Tema Port Ltd')

        custom_rows = json.loads(zf.read('custom_tables/rows/custom_equip.json'))
        self.assertEqual(custom_rows['records'][0]['primary_label'], 'EQ-9001')

        self.assertEqual(zf.read('theme/kora-logo.png'), TINY_PNG)

        files_meta = json.loads(zf.read('files_metadata.json'))
        self.assertEqual(files_meta[0]['name'], 'brochure.pdf')

        ai_hist = json.loads(zf.read('ai_history.json'))
        self.assertEqual(len(ai_hist['assist_runs']), 1)

        # Ensure zero secrets or password hashes leaked anywhere in the archive
        joined_text = ''.join(
            zf.read(name).decode('utf-8', errors='ignore')
            for name in names
            if name.endswith('.json')
        )
        self.assertNotIn('AUTH_SECRET_SHOULD_NOT_EXPORT', joined_text)
        self.assertNotIn('CUS_SECRET_SHOULD_NOT_EXPORT', joined_text)
        self.assertNotIn(self.owner.password, joined_text)
        self.assertNotIn('pbkdf2_', joined_text)

        self.assertTrue(
            AuditLog.objects.filter(
                workspace=self.workspace, field_name='workspace_export'
            ).exists()
        )

    def test_unpaid_workspace_owner_can_export_and_delete(self):
        self.sub.status = WorkspaceSeatSubscription.STATUS_UNPAID
        self.sub.save(update_fields=['status'])

        self.client.force_login(self.owner)
        exp_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/export/')
        self.assertEqual(exp_res.status_code, 200)
        self.assertEqual(exp_res['Content-Type'], 'application/zip')

        with patch('mainapp.service.privacy_service.get_r2_config'), patch(
            'mainapp.service.privacy_service.delete_object'
        ) as mock_del:
            del_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/delete/',
                data=json.dumps({
                    'confirm_slug': self.workspace.slug,
                    'confirm_permanent': True,
                    'password': 'OwnerPassword123!',
                }),
                content_type='application/json',
            )
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.json()['deleted'])
        self.assertEqual(del_res.json()['deleted_files_count'], 1)
        mock_del.assert_called_once_with(self.file_att.storage_key, ignore_not_found=True)

        # Workspace and all records are gone
        self.assertFalse(Workspace.objects.filter(slug='kora-industrial').exists())
        self.assertEqual(Account.objects.count(), 0)
        self.assertEqual(CustomRecord.objects.count(), 0)
        self.assertEqual(FileAttachment.objects.count(), 0)
        self.assertEqual(User.objects.count(), 0)

        # TrialEmailRegistry preserved with cleared workspace FK/slug
        self.trial_entry.refresh_from_db()
        self.assertEqual(self.trial_entry.email, self.owner.email)
        self.assertIsNone(self.trial_entry.first_workspace)
        self.assertEqual(self.trial_entry.first_workspace_slug, '')

        # Workspace can no longer be opened
        reopen = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/')
        self.assertIn(reopen.status_code, (401, 404))

    def test_delete_confirmation_validation_and_r2_fail_closed(self):
        self.client.force_login(self.owner)

        # Wrong slug -> 400
        res_bad_slug = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/delete/',
            data=json.dumps({
                'confirm_slug': 'wrong-slug',
                'confirm_permanent': True,
                'password': 'OwnerPassword123!',
            }),
            content_type='application/json',
        )
        self.assertEqual(res_bad_slug.status_code, 400)

        # Wrong password -> 403
        res_bad_pw = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/delete/',
            data=json.dumps({
                'confirm_slug': self.workspace.slug,
                'confirm_permanent': True,
                'password': 'WrongPassword!',
            }),
            content_type='application/json',
        )
        self.assertEqual(res_bad_pw.status_code, 403)

        # Missing R2 config when attachments exist -> fails closed (503) without deleting DB
        with patch(
            'mainapp.service.privacy_service.get_r2_config',
            side_effect=StorageConfigurationError('R2 missing'),
        ):
            res_no_r2 = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/delete/',
                data=json.dumps({
                    'confirm_slug': self.workspace.slug,
                    'confirm_permanent': True,
                    'password': 'OwnerPassword123!',
                }),
                content_type='application/json',
            )
        self.assertEqual(res_no_r2.status_code, 503)
        self.assertTrue(Workspace.objects.filter(pk=self.workspace.id).exists())

        # R2 502 error -> fails closed without deleting DB
        with patch('mainapp.service.privacy_service.get_r2_config'), patch(
            'mainapp.service.privacy_service.delete_object',
            side_effect=StorageOperationError('R2 down', status_code=502),
        ):
            res_r2_err = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/delete/',
                data=json.dumps({
                    'confirm_slug': self.workspace.slug,
                    'confirm_permanent': True,
                    'password': 'OwnerPassword123!',
                }),
                content_type='application/json',
            )
        self.assertEqual(res_r2_err.status_code, 502)
        self.assertTrue(Workspace.objects.filter(pk=self.workspace.id).exists())

    def test_delete_treats_r2_404_as_deleted_and_skips_r2_when_no_files(self):
        # Remove file attachment record -> skips R2 even if R2 unconfigured
        self.file_att.delete()
        self.owner.set_unusable_password()
        self.owner.save(update_fields=['password'])

        self.client.force_login(self.owner)
        # OAuth/passkey-only owner does not need password
        with patch(
            'mainapp.service.privacy_service.get_r2_config',
            side_effect=AssertionError('R2 should not be called when 0 files exist'),
        ):
            res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/delete/',
                data=json.dumps({
                    'confirm_slug': self.workspace.slug,
                    'confirm_permanent': True,
                }),
                content_type='application/json',
            )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Workspace.objects.filter(pk=self.workspace.id).exists())

    def test_storage_delete_object_ignore_not_found_handles_404(self):
        from ..integrations import storage

        err_404 = urllib.error.HTTPError(
            url='https://example.r2.cloudflarestorage.com/bucket/key',
            code=404,
            msg='Not Found',
            hdrs={},
            fp=io.BytesIO(b''),
        )
        with override_settings(
            R2_ACCOUNT_ID='acc',
            R2_ACCESS_KEY_ID='key',
            R2_SECRET_ACCESS_KEY='sec',
            R2_BUCKET_NAME='bucket',
        ), patch('mainapp.integrations.storage.urllib.request.urlopen', side_effect=err_404):
            # Should NOT raise when ignore_not_found=True
            storage.delete_object('workspaces/1/missing.pdf', ignore_not_found=True)

            # SHOULD raise when ignore_not_found=False
            with self.assertRaises(StorageOperationError):
                storage.delete_object('workspaces/1/missing.pdf', ignore_not_found=False)
