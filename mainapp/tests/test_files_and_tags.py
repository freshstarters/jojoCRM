import json
from datetime import date, timedelta
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings

from mainapp.integrations.storage import MAX_FILE_SIZE_BYTES, STORAGE_UNCONFIGURED_MESSAGE
from mainapp.models import (
    Account,
    FileAttachment,
    Invoice,
    RecordTag,
    Role,
    Tag,
    User,
    Workspace,
)
from mainapp.service.role_service import build_default_object_rights
from mainapp.tests.helpers import CLEAR_GH_PAYLOAD, make_mock_urlopen


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@jojocrm.example',
    EMAIL_HOST_USER='noreply@jojocrm.example',
    IPINFO_TOKEN='test-token',
    GEO_LOOKUP_IP='',
    TRUSTED_PROXY_IPS=[],
    BYPASS_GEO_CHECK=False,
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
)
class FilesAndTagsTests(TestCase):
    def _signup_workspace(self, *, slug='s43-files-ws', email='owner@s43.example') -> tuple[Client, Workspace, User]:
        client = Client()
        with patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')),
        ):
            resp = client.post(
                '/api/v1/signup/',
                data=json.dumps(
                    {
                        'workspace_name': 'S43 Files & Tags Ltd',
                        'slug': slug,
                        'business_type': 'general_services',
                        'email': email,
                        'password': 'StrongPassword123!',
                    }
                ),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 201)
        ws = Workspace.objects.get(slug=slug)
        user = User.objects.get(email=email)
        user.email_verified = True
        user.save(update_fields=['email_verified'])
        client.force_login(user)
        return client, ws, user

    def test_r2_fail_closed_when_credentials_missing(self):
        client, ws, user = self._signup_workspace(slug='s43-fail-closed', email='fc@s43.example')
        account = Account.objects.create(workspace=ws, owner=user, created_by=user, name='Accra Logistics')

        with override_settings(
            R2_ACCOUNT_ID='',
            R2_ACCESS_KEY_ID='',
            R2_SECRET_ACCESS_KEY='',
            R2_BUCKET_NAME='',
            R2_ENDPOINT_URL='',
        ):
            upload = SimpleUploadedFile('quote.pdf', b'%PDF-1.4\ntest', content_type='application/pdf')
            resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/',
                data={'file': upload},
            )
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.json()['error'], STORAGE_UNCONFIGURED_MESSAGE)
            self.assertEqual(FileAttachment.objects.filter(workspace=ws).count(), 0)

            # Even if a metadata row exists, download must also fail closed
            att = FileAttachment.objects.create(
                workspace=ws,
                target_object_type='account',
                target_object_id=account.id,
                name='quote.pdf',
                file_size=13,
                mime_type='application/pdf',
                storage_key='workspaces/1/account/1/abc/quote.pdf',
                uploaded_by=user,
            )
            dl_resp = client.get(
                f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/{att.id}/download/'
            )
            self.assertEqual(dl_resp.status_code, 503)
            self.assertEqual(dl_resp.json()['error'], STORAGE_UNCONFIGURED_MESSAGE)

    def test_upload_download_delete_on_account_and_invoice(self):
        client, ws, user = self._signup_workspace(slug='s43-up-dl', email='updl@s43.example')
        account = Account.objects.create(workspace=ws, owner=user, created_by=user, name='Kora Industrial Ltd')
        invoice = Invoice.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            invoice_number='INV-0043',
            account=account,
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=14),
        )

        memory_bucket: dict[str, tuple[bytes, str]] = {}

        def fake_put(key, data, content_type='application/octet-stream'):
            memory_bucket[key] = (bytes(data), content_type)

        def fake_get(key):
            return memory_bucket[key]

        def fake_delete(key):
            memory_bucket.pop(key, None)

        with (
            patch('mainapp.service.file_service.put_object', side_effect=fake_put),
            patch('mainapp.service.file_service.get_object', side_effect=fake_get),
            patch('mainapp.service.file_service.delete_object', side_effect=fake_delete),
        ):
            # Upload on Account
            acc_file = SimpleUploadedFile('kyc-profile.txt', b'Account onboarding summary', content_type='text/plain')
            acc_up = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/',
                data={'file': acc_file},
            )
            self.assertEqual(acc_up.status_code, 201)
            acc_file_id = acc_up.json()['file']['id']

            # Upload on Invoice
            inv_file = SimpleUploadedFile('signed-po.pdf', b'%PDF-1.4\nsigned-po', content_type='application/pdf')
            inv_up = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/invoice/{invoice.id}/files/',
                data={'file': inv_file},
            )
            self.assertEqual(inv_up.status_code, 201)
            inv_file_id = inv_up.json()['file']['id']

            # Download from Account and Invoice
            acc_dl = client.get(
                f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/{acc_file_id}/download/'
            )
            self.assertEqual(acc_dl.status_code, 200)
            self.assertEqual(acc_dl.content, b'Account onboarding summary')

            inv_dl = client.get(
                f'/api/v1/workspaces/{ws.slug}/records/invoice/{invoice.id}/files/{inv_file_id}/download/'
            )
            self.assertEqual(inv_dl.status_code, 200)
            self.assertEqual(inv_dl.content, b'%PDF-1.4\nsigned-po')

            # Record detail includes files
            detail_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/invoice/{invoice.id}/')
            self.assertEqual(detail_resp.status_code, 200)
            self.assertEqual(len(detail_resp.json()['record']['files']), 1)

            # Delete file from Account
            del_resp = client.delete(
                f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/{acc_file_id}/'
            )
            self.assertEqual(del_resp.status_code, 200)
            self.assertEqual(del_resp.json()['files'], [])
            self.assertEqual(FileAttachment.objects.filter(workspace=ws).count(), 1)

    def test_100mb_max_size_enforced(self):
        client, ws, user = self._signup_workspace(slug='s43-size-limit', email='size@s43.example')
        account = Account.objects.create(workspace=ws, owner=user, created_by=user, name='Big File Corp')
        oversized = SimpleUploadedFile('huge.bin', b'0123456789abcdef', content_type='application/octet-stream')
        with patch('mainapp.service.file_service.MAX_FILE_SIZE_BYTES', 8):
            resp = client.post(
                f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/',
                data={'file': oversized},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('100 MB', resp.json()['error'])

    def test_tags_shared_across_records_and_filtered_in_lists(self):
        client, ws, user = self._signup_workspace(slug='s43-tags', email='tags@s43.example')
        acc1 = Account.objects.create(workspace=ws, owner=user, created_by=user, name='VIP Account')
        acc2 = Account.objects.create(workspace=ws, owner=user, created_by=user, name='Standard Account')
        invoice = Invoice.objects.create(
            workspace=ws,
            owner=user,
            created_by=user,
            invoice_number='INV-9001',
            account=acc1,
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=7),
        )

        # Create tag once by applying to Account
        apply_acc = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/account/{acc1.id}/tags/',
            data=json.dumps({'name': 'VIP Client', 'color': 'indigo'}),
            content_type='application/json',
        )
        self.assertEqual(apply_acc.status_code, 201)
        tag_id = apply_acc.json()['tag']['id']

        # Apply same tag to Invoice by tag_id
        apply_inv = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/invoice/{invoice.id}/tags/',
            data=json.dumps({'tag_id': tag_id}),
            content_type='application/json',
        )
        self.assertEqual(apply_inv.status_code, 201)
        self.assertEqual(Tag.objects.filter(workspace=ws).count(), 1)

        # Filter Account list by tag
        list_filtered = client.get(f'/api/v1/workspaces/{ws.slug}/records/account/?tag_ids={tag_id}')
        self.assertEqual(list_filtered.status_code, 200)
        results = list_filtered.json()['results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['id'], acc1.id)
        self.assertEqual(results[0]['tags'][0]['name'], 'VIP Client')

        # Remove tag from Account -> Invoice stays tagged and workspace Tag stays intact
        rem_resp = client.delete(
            f'/api/v1/workspaces/{ws.slug}/records/account/{acc1.id}/tags/{tag_id}/'
        )
        self.assertEqual(rem_resp.status_code, 200)
        self.assertEqual(rem_resp.json()['tags'], [])
        self.assertTrue(Tag.objects.filter(workspace=ws, id=tag_id).exists())
        self.assertTrue(
            RecordTag.objects.filter(
                workspace=ws,
                tag_id=tag_id,
                target_object_type='invoice',
                target_object_id=invoice.id,
            ).exists()
        )

        # Workspace tag deletion removes remaining links
        del_tag = client.delete(f'/api/v1/workspaces/{ws.slug}/tags/{tag_id}/')
        self.assertEqual(del_tag.status_code, 200)
        self.assertEqual(Tag.objects.filter(workspace=ws).count(), 0)
        self.assertEqual(RecordTag.objects.filter(workspace=ws).count(), 0)

    def test_file_permissions_for_read_only_role(self):
        client, ws, owner = self._signup_workspace(slug='s43-perms', email='ownerp@s43.example')
        account = Account.objects.create(workspace=ws, owner=owner, created_by=owner, name='Guarded Account')

        read_only_rights = build_default_object_rights(is_owner=False)
        read_only_rights['account'] = {'create': False, 'read': True, 'update': False, 'delete': False}
        read_only_role = Role.objects.create(
            workspace=ws,
            name='Viewer',
            object_rights=read_only_rights,
        )
        staff_user = User.objects.create_user(
            email='viewer@s43.example',
            password='StrongPassword123!',
            workspace=ws,
            role=read_only_role,
            email_verified=True,
        )
        staff_client = Client()
        staff_client.force_login(staff_user)

        upload = SimpleUploadedFile('note.txt', b'hello', content_type='text/plain')
        up_resp = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/account/{account.id}/files/',
            data={'file': upload},
        )
        self.assertEqual(up_resp.status_code, 403)
