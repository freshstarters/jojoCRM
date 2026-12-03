import base64
from datetime import timedelta
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    Activity,
    Contact,
    FileAttachment,
    Lead,
    MailboxConnection,
    Role,
    User,
    Workspace,
    WorkspaceTable,
)
from ..service.catalog_service import ensure_workspace_catalog
from ..service.mailbox_service import encrypt_mailbox_token


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii').rstrip('=')


@override_settings(
    APP_BASE_URL='http://localhost:5173',
    GOOGLE_MAILBOX_CLIENT_ID='google-mbx-client',
    GOOGLE_MAILBOX_CLIENT_SECRET='google-mbx-secret',
    GOOGLE_MAILBOX_REDIRECT_URI='http://localhost:5173/api/v1/mailbox/google/callback/',
    MICROSOFT_MAILBOX_CLIENT_ID='ms-mbx-client',
    MICROSOFT_MAILBOX_CLIENT_SECRET='ms-mbx-secret',
    MICROSOFT_MAILBOX_TENANT_ID='common',
    MICROSOFT_MAILBOX_REDIRECT_URI='http://localhost:5173/api/v1/mailbox/microsoft/callback/',
)
class MailboxTwoWaySyncTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-industrial',
            business_type='retail_and_trading',
        )
        ensure_workspace_catalog(self.workspace)
        self.owner_role = Role.objects.create(
            workspace=self.workspace,
            name='Owner',
            is_owner=True,
        )
        self.staff_role = Role.objects.create(
            workspace=self.workspace,
            name='Staff',
            is_default_staff=True,
            object_rights={
                'contact': {'read': True, 'create': True, 'update': True, 'delete': False},
                'lead': {'read': True, 'create': True, 'update': True, 'delete': False},
                'activity': {'read': True, 'create': True, 'update': True, 'delete': True},
            },
        )
        self.owner = User.objects.create_user(
            email='owner@kora.example',
            password='StrongPassword123!',
            workspace=self.workspace,
            role=self.owner_role,
            email_verified=True,
        )
        self.staff = User.objects.create_user(
            email='staff@kora.example',
            password='StrongPassword123!',
            workspace=self.workspace,
            role=self.staff_role,
            email_verified=True,
        )
        self.contact = Contact.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Ama Boateng',
            email='ama@client.example',
        )
        self.open_lead = Lead.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Kwesi Prospect',
            email='kwesi@prospect.example',
            status=Lead.STATUS_OPEN,
        )
        self.converted_lead = Lead.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Old Prospect',
            email='ama@client.example',
            status=Lead.STATUS_CONVERTED,
        )
        self.private_other_contact = Contact.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            visibility=Contact.VISIBILITY_OWNER,
            name='Secret Owner Contact',
            email='secret@vip.example',
        )

    def _connect_mailbox(
        self,
        *,
        user=None,
        provider=MailboxConnection.PROVIDER_GOOGLE,
        mode=MailboxConnection.MODE_TWO_WAY,
        email='rep.mailbox@gmail.com',
        granted_scopes=None,
        sync_cursor='',
    ) -> MailboxConnection:
        user = user or self.owner
        if granted_scopes is None:
            if provider == MailboxConnection.PROVIDER_GOOGLE:
                granted_scopes = (
                    'https://www.googleapis.com/auth/gmail.send '
                    'https://www.googleapis.com/auth/gmail.readonly '
                    'https://www.googleapis.com/auth/userinfo.email'
                    if mode == MailboxConnection.MODE_TWO_WAY
                    else 'https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/userinfo.email'
                )
            else:
                granted_scopes = (
                    'https://graph.microsoft.com/Mail.Send https://graph.microsoft.com/Mail.Read https://graph.microsoft.com/User.Read offline_access'
                    if mode == MailboxConnection.MODE_TWO_WAY
                    else 'https://graph.microsoft.com/Mail.Send https://graph.microsoft.com/User.Read offline_access'
                )
        return MailboxConnection.objects.create(
            user=user,
            workspace=self.workspace,
            provider=provider,
            mode=mode,
            status=MailboxConnection.STATUS_CONNECTED,
            email=email,
            provider_account_id='acct-1',
            granted_scopes=granted_scopes,
            encrypted_access_token=encrypt_mailbox_token('access-token-1'),
            encrypted_refresh_token=encrypt_mailbox_token('refresh-token-1'),
            token_expires_at=timezone.now() + timedelta(hours=1),
            sync_cursor=sync_cursor,
        )

    def test_oauth_start_requests_two_way_scopes_and_callback_fails_closed_without_read_scope(self):
        self.client.force_login(self.owner)

        bad = self.client.get('/api/v1/mailbox/google/start/?mode=invalid')
        self.assertEqual(bad.status_code, 400)

        google_res = self.client.get(
            '/api/v1/mailbox/google/start/?mode=two_way_sync&response=json'
        )
        self.assertEqual(google_res.status_code, 200)
        google_url = google_res.json()['authorization_url']
        google_params = parse_qs(urlparse(google_url).query)
        self.assertIn('https://www.googleapis.com/auth/gmail.readonly', google_params['scope'][0])

        # Callback missing gmail.readonly fails closed
        state = google_params['state'][0]
        with patch('mainapp.integrations.mailbox_providers._http_request') as mock_http:
            mock_http.side_effect = [
                (
                    200,
                    json.dumps(
                        {
                            'access_token': 'acc-1',
                            'refresh_token': 'ref-1',
                            'expires_in': 3600,
                            'scope': 'https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/userinfo.email',
                        }
                    ).encode('utf-8'),
                    {},
                ),
            ]
            cb = self.client.get(
                f'/api/v1/mailbox/google/callback/?code=auth-code&state={state}'
            )
            self.assertEqual(cb.status_code, 302)
            self.assertIn('mailbox_error=', cb['Location'])
            self.assertFalse(MailboxConnection.objects.filter(user=self.owner).exists())

        ms_res = self.client.get(
            '/api/v1/mailbox/microsoft/start/?mode=two_way_sync&response=json'
        )
        self.assertEqual(ms_res.status_code, 200)
        ms_params = parse_qs(urlparse(ms_res.json()['authorization_url']).query)
        self.assertIn('https://graph.microsoft.com/Mail.Read', ms_params['scope'][0])

    def test_mode_switching_requires_reauth_when_missing_read_scope_and_preserves_token_on_downgrade(self):
        self.client.force_login(self.owner)
        conn = self._connect_mailbox(mode=MailboxConnection.MODE_SEND_ONLY)

        # Upgrade without read scope -> requires_reauth
        res = self.client.patch(
            '/api/v1/mailbox/mode/',
            data=json.dumps({'mode': MailboxConnection.MODE_TWO_WAY}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['requires_reauth'])
        self.assertIn('gmail.readonly', parse_qs(urlparse(body['authorization_url']).query)['scope'][0])

        # Grant read scope, then downgrade and re-upgrade instantaneously
        conn.granted_scopes = (
            'https://www.googleapis.com/auth/gmail.send '
            'https://www.googleapis.com/auth/gmail.readonly '
            'https://www.googleapis.com/auth/userinfo.email'
        )
        conn.mode = MailboxConnection.MODE_TWO_WAY
        conn.save()

        down = self.client.patch(
            '/api/v1/mailbox/mode/',
            data=json.dumps({'mode': MailboxConnection.MODE_SEND_ONLY}),
            content_type='application/json',
        )
        self.assertEqual(down.status_code, 200)
        self.assertFalse(down.json()['requires_reauth'])
        self.assertEqual(down.json()['mailbox_connection']['mode'], MailboxConnection.MODE_SEND_ONLY)

        up = self.client.patch(
            '/api/v1/mailbox/mode/',
            data=json.dumps({'mode': MailboxConnection.MODE_TWO_WAY}),
            content_type='application/json',
        )
        self.assertEqual(up.status_code, 200)
        self.assertFalse(up.json()['requires_reauth'])
        self.assertEqual(up.json()['mailbox_connection']['mode'], MailboxConnection.MODE_TWO_WAY)

    def test_gmail_two_way_sync_matches_contact_and_lead_skips_unmatched_and_attachments(self):
        self.client.force_login(self.owner)
        self._connect_mailbox(provider=MailboxConnection.PROVIDER_GOOGLE)

        msg_contact_with_att = {
            'id': 'gm-1',
            'labelIds': ['INBOX'],
            'internalDate': '1796200000000',
            'payload': {
                'headers': [
                    {'name': 'From', 'value': 'Ama Boateng <ama@client.example>'},
                    {'name': 'To', 'value': 'rep.mailbox@gmail.com'},
                    {'name': 'Subject', 'value': 'PO #8841 attached'},
                    {'name': 'Message-ID', 'value': '<gm-1@client.example>'},
                ],
                'mimeType': 'multipart/mixed',
                'parts': [
                    {
                        'mimeType': 'text/plain',
                        'body': {'data': _b64url('Please find our signed PO attached.')},
                    },
                    {
                        'mimeType': 'application/pdf',
                        'filename': 'PO-8841.pdf',
                        'headers': [
                            {'name': 'Content-Disposition', 'value': 'attachment; filename="PO-8841.pdf"'}
                        ],
                        'body': {'attachmentId': 'att-999'},
                    },
                ],
            },
        }
        msg_lead_outbound = {
            'id': 'gm-2',
            'labelIds': ['SENT'],
            'internalDate': '1796203600000',
            'payload': {
                'headers': [
                    {'name': 'From', 'value': 'rep.mailbox@gmail.com'},
                    {'name': 'To', 'value': 'kwesi@prospect.example'},
                    {'name': 'Subject', 'value': 'Follow up on quote'},
                    {'name': 'Message-ID', 'value': '<gm-2@gmail.com>'},
                ],
                'mimeType': 'text/plain',
                'body': {'data': _b64url('Checking in on the quote we sent.')},
            },
        }
        msg_unknown = {
            'id': 'gm-3',
            'labelIds': ['INBOX'],
            'internalDate': '1796207200000',
            'payload': {
                'headers': [
                    {'name': 'From', 'value': 'stranger@unknown.example'},
                    {'name': 'To', 'value': 'rep.mailbox@gmail.com'},
                    {'name': 'Subject', 'value': 'Newsletter promo'},
                ],
                'mimeType': 'text/plain',
                'body': {'data': _b64url('Special discount just for you!')},
            },
        }
        msg_draft = {
            'id': 'gm-4',
            'labelIds': ['DRAFT'],
            'internalDate': '1796208200000',
            'payload': {
                'headers': [
                    {'name': 'From', 'value': 'rep.mailbox@gmail.com'},
                    {'name': 'To', 'value': 'ama@client.example'},
                    {'name': 'Subject', 'value': 'Unsent draft'},
                ],
                'mimeType': 'text/plain',
                'body': {'data': _b64url('Draft text')},
            },
        }

        with patch('mainapp.integrations.mailbox_providers._http_request') as mock_http:
            mock_http.side_effect = [
                (200, json.dumps({'historyId': '5001'}).encode('utf-8'), {}),
                (
                    200,
                    json.dumps(
                        {
                            'messages': [
                                {'id': 'gm-1'},
                                {'id': 'gm-2'},
                                {'id': 'gm-3'},
                                {'id': 'gm-4'},
                            ]
                        }
                    ).encode('utf-8'),
                    {},
                ),
                (200, json.dumps(msg_contact_with_att).encode('utf-8'), {}),
                (200, json.dumps(msg_lead_outbound).encode('utf-8'), {}),
                (200, json.dumps(msg_unknown).encode('utf-8'), {}),
                (200, json.dumps(msg_draft).encode('utf-8'), {}),
            ]
            res = self.client.post('/api/v1/mailbox/sync/', data='{}', content_type='application/json')

        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertEqual(payload['synced_count'], 2)
        self.assertEqual(payload['skipped_count'], 1)
        self.assertEqual(Contact.objects.filter(workspace=self.workspace).count(), 2)
        self.assertEqual(Lead.objects.filter(workspace=self.workspace).count(), 2)
        self.assertEqual(FileAttachment.objects.count(), 0)

        contact_act = Activity.objects.get(
            workspace=self.workspace,
            target_object_type='contact',
            target_object_id=self.contact.id,
            activity_type=Activity.TYPE_EMAIL,
        )
        self.assertEqual(contact_act.email_direction, 'inbound')
        self.assertEqual(contact_act.email_attachment_count, 1)
        self.assertEqual(contact_act.email_body, 'Please find our signed PO attached.')

        # Converted lead sharing ama@client.example was skipped
        self.assertFalse(
            Activity.objects.filter(
                workspace=self.workspace,
                target_object_type='lead',
                target_object_id=self.converted_lead.id,
            ).exists()
        )
        # Open lead received outbound message
        lead_act = Activity.objects.get(
            workspace=self.workspace,
            target_object_type='lead',
            target_object_id=self.open_lead.id,
            activity_type=Activity.TYPE_EMAIL,
        )
        self.assertEqual(lead_act.email_direction, 'outbound')

        # Unknown address does not appear in search
        search_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/search/?q=Newsletter'
        )
        self.assertEqual(search_res.status_code, 200)
        self.assertEqual(search_res.json()['total_count'], 0)

        # Matched email appears in search
        matched_search = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/search/?q=8841'
        )
        self.assertEqual(matched_search.status_code, 200)
        self.assertEqual(matched_search.json()['total_count'], 1)

        # Incremental sync deduplicates and saves updated historyId
        conn = MailboxConnection.objects.get(user=self.owner)
        self.assertEqual(conn.sync_cursor, '5001')
        with patch('mainapp.integrations.mailbox_providers._http_request') as mock_http2:
            mock_http2.side_effect = [
                (
                    200,
                    json.dumps(
                        {
                            'historyId': '5002',
                            'history': [{'messagesAdded': [{'message': {'id': 'gm-1'}}]}],
                        }
                    ).encode('utf-8'),
                    {},
                ),
                (200, json.dumps(msg_contact_with_att).encode('utf-8'), {}),
            ]
            res2 = self.client.post('/api/v1/mailbox/sync/', data='{}', content_type='application/json')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()['synced_count'], 0)
        conn.refresh_from_db()
        self.assertEqual(conn.sync_cursor, '5002')

    def test_lead_disabled_and_private_record_visibility_respected(self):
        WorkspaceTable.objects.filter(workspace=self.workspace, object_key='lead').update(
            is_enabled=False
        )
        self.client.force_login(self.staff)
        self._connect_mailbox(
            user=self.staff,
            provider=MailboxConnection.PROVIDER_GOOGLE,
            email='staff.rep@gmail.com',
        )

        msg_to_lead_and_private = {
            'id': 'gm-priv-1',
            'labelIds': ['INBOX'],
            'internalDate': '1796200000000',
            'payload': {
                'headers': [
                    {'name': 'From', 'value': 'kwesi@prospect.example'},
                    {'name': 'To', 'value': 'staff.rep@gmail.com, secret@vip.example'},
                    {'name': 'Subject', 'value': 'Disabled lead & private contact'},
                ],
                'mimeType': 'text/plain',
                'body': {'data': _b64url('Should not match either.')},
            },
        }

        with patch('mainapp.integrations.mailbox_providers._http_request') as mock_http:
            mock_http.side_effect = [
                (200, json.dumps({'historyId': '7001'}).encode('utf-8'), {}),
                (200, json.dumps({'messages': [{'id': 'gm-priv-1'}]}).encode('utf-8'), {}),
                (200, json.dumps(msg_to_lead_and_private).encode('utf-8'), {}),
            ]
            res = self.client.post('/api/v1/mailbox/sync/', data='{}', content_type='application/json')

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['synced_count'], 0)
        self.assertEqual(Activity.objects.filter(activity_type=Activity.TYPE_EMAIL).count(), 0)

    def test_microsoft_two_way_sync_and_disconnect_stops_new_copies(self):
        self.client.force_login(self.owner)
        self._connect_mailbox(
            provider=MailboxConnection.PROVIDER_MICROSOFT,
            email='owner@kora.onmicrosoft.com',
        )
        now_iso = timezone.now().isoformat()
        inbox_payload = {
            'value': [
                {
                    'id': 'ms-in-1',
                    'internetMessageId': '<ms-in-1@client.example>',
                    'subject': 'Outlook reply',
                    'from': {'emailAddress': {'address': 'ama@client.example'}},
                    'toRecipients': [{'emailAddress': {'address': 'owner@kora.onmicrosoft.com'}}],
                    'body': {'contentType': 'text', 'content': 'Confirmed for Tuesday.'},
                    'sentDateTime': now_iso,
                    'isDraft': False,
                    'hasAttachments': True,
                },
                {
                    'id': 'ms-removed',
                    '@removed': {'reason': 'deleted'},
                },
            ],
            '@odata.deltaLink': 'https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=in1',
        }
        sent_payload = {
            'value': [],
            '@odata.deltaLink': 'https://graph.microsoft.com/v1.0/me/mailFolders/sentitems/messages/delta?$deltatoken=sent1',
        }

        with patch('mainapp.integrations.mailbox_providers._http_request') as mock_http:
            mock_http.side_effect = [
                (200, json.dumps(inbox_payload).encode('utf-8'), {}),
                (200, json.dumps(sent_payload).encode('utf-8'), {}),
            ]
            res = self.client.post('/api/v1/mailbox/sync/', data='{}', content_type='application/json')

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['synced_count'], 1)
        self.assertEqual(
            Activity.objects.filter(
                workspace=self.workspace,
                target_object_type='contact',
                target_object_id=self.contact.id,
                activity_type=Activity.TYPE_EMAIL,
            ).count(),
            1,
        )

        # Disconnect stops further syncs, existing copied email remains
        disc = self.client.post('/api/v1/mailbox/disconnect/', data='{}', content_type='application/json')
        self.assertEqual(disc.status_code, 200)
        sync_after = self.client.post('/api/v1/mailbox/sync/', data='{}', content_type='application/json')
        self.assertEqual(sync_after.status_code, 400)
        self.assertEqual(
            Activity.objects.filter(
                workspace=self.workspace,
                target_object_type='contact',
                target_object_id=self.contact.id,
                activity_type=Activity.TYPE_EMAIL,
            ).count(),
            1,
        )

    def test_revoked_read_token_marks_needs_reconnect_and_cli_runs(self):
        self._connect_mailbox(provider=MailboxConnection.PROVIDER_GOOGLE)

        with patch('mainapp.integrations.mailbox_providers._http_request') as mock_http:
            mock_http.return_value = (
                403,
                json.dumps({'error': {'status': 'insufficientPermissions', 'message': 'Insufficient Permission'}}).encode('utf-8'),
                {},
            )
            call_command('sync_mailboxes', workspace=self.workspace.slug)

        conn = MailboxConnection.objects.get(user=self.owner)
        self.assertEqual(conn.status, MailboxConnection.STATUS_NEEDS_RECONNECT)
        self.assertIn('permission', conn.last_error.lower())
