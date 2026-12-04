from datetime import timedelta
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    Activity,
    AuditLog,
    Contact,
    ExternalIdentity,
    MailboxConnection,
    Role,
    User,
    Workspace,
)
from ..service.mailbox_service import decrypt_mailbox_token, encrypt_mailbox_token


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
class MailboxSendTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-industrial',
            business_type='retail_and_trading',
        )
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
            created_by=self.owner,
            visibility=Contact.VISIBILITY_WORKSPACE,
            name='Ama Mensah',
            email='ama@client.example',
        )
        self.private_contact = Contact.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            created_by=self.owner,
            visibility=Contact.VISIBILITY_OWNER,
            name='Private VIP',
            email='vip@client.example',
        )

    def _login_user(self, user: User):
        self.client.force_login(user)

    def _connect_via_oauth(
        self,
        provider: str,
        *,
        mailbox_email: str,
        account_id: str = 'acct-1',
        access_token: str = 'access-tok-1',
        refresh_token: str = 'refresh-tok-1',
    ):
        start_res = self.client.get(f'/api/v1/mailbox/{provider}/start/?response=json')
        self.assertEqual(start_res.status_code, 200)
        auth_url = start_res.json()['authorization_url']
        parsed = urlparse(auth_url)
        state = parse_qs(parsed.query)['state'][0]

        with (
            patch(
                'mainapp.integrations.mailbox_providers._http_post_form',
                return_value=(
                    200,
                    {
                        'access_token': access_token,
                        'refresh_token': refresh_token,
                        'expires_in': 3600,
                        'scope': 'mail.send',
                    },
                    '',
                    '',
                ),
            ),
            patch(
                'mainapp.integrations.mailbox_providers._fetch_provider_mailbox_profile',
                return_value=(mailbox_email, account_id),
            ),
        ):
            cb_res = self.client.get(
                f'/api/v1/mailbox/{provider}/callback/?code=auth-code-123&state={state}'
            )
        return cb_res

    @override_settings(
        GOOGLE_MAILBOX_CLIENT_ID='',
        GOOGLE_MAILBOX_CLIENT_SECRET='',
        GOOGLE_OAUTH_CLIENT_ID='',
        GOOGLE_OAUTH_CLIENT_SECRET='',
        MICROSOFT_MAILBOX_CLIENT_ID='',
        MICROSOFT_MAILBOX_CLIENT_SECRET='',
        MICROSOFT_OAUTH_CLIENT_ID='',
        MICROSOFT_OAUTH_CLIENT_SECRET='',
    )
    def test_missing_provider_credentials_fail_closed(self):
        self._login_user(self.owner)
        status_res = self.client.get('/api/v1/mailbox/')
        self.assertEqual(status_res.status_code, 200)
        self.assertFalse(status_res.json()['providers']['google']['configured'])
        self.assertFalse(status_res.json()['providers']['microsoft']['configured'])

        google_start = self.client.get('/api/v1/mailbox/google/start/?response=json')
        self.assertEqual(google_start.status_code, 503)

        ms_start = self.client.get('/api/v1/mailbox/microsoft/start/?response=json')
        self.assertEqual(ms_start.status_code, 503)

    def test_connect_google_mailbox_does_not_create_signin_identity(self):
        self._login_user(self.owner)
        cb_res = self._connect_via_oauth(
            'google',
            mailbox_email='sales-alias@gmail.com',
            account_id='google-sub-99',
        )
        self.assertEqual(cb_res.status_code, 302)
        self.assertIn('mailbox_connected=google', cb_res['Location'])

        # Separate from sign-in: ExternalIdentity remains untouched
        self.assertEqual(ExternalIdentity.objects.filter(user=self.owner).count(), 0)

        conn = MailboxConnection.objects.get(user=self.owner)
        self.assertEqual(conn.provider, MailboxConnection.PROVIDER_GOOGLE)
        self.assertEqual(conn.email, 'sales-alias@gmail.com')
        self.assertEqual(conn.status, MailboxConnection.STATUS_CONNECTED)
        self.assertNotEqual(conn.encrypted_access_token, 'access-tok-1')
        self.assertEqual(decrypt_mailbox_token(conn.encrypted_access_token), 'access-tok-1')

        # Session and auth methods report connected mailbox
        methods = self.client.get('/api/v1/auth/methods/').json()
        self.assertTrue(methods['mailbox_connection']['connected'])
        self.assertEqual(methods['mailbox_connection']['provider'], 'google')
        self.assertEqual(methods['mailbox_connection']['email'], 'sales-alias@gmail.com')

    def test_seamless_replacement_with_microsoft_and_shared_mailbox(self):
        self._login_user(self.owner)
        self._connect_via_oauth('google', mailbox_email='shared@kora.example')

        with patch('mainapp.service.mailbox_service.revoke_mailbox_token') as mock_revoke:
            cb_res = self._connect_via_oauth(
                'microsoft',
                mailbox_email='shared@kora.example',
                account_id='ms-oid-1',
            )
            self.assertEqual(cb_res.status_code, 302)
            self.assertIn('mailbox_connected=microsoft', cb_res['Location'])
            mock_revoke.assert_called_once()

        self.assertEqual(MailboxConnection.objects.filter(user=self.owner).count(), 1)
        conn = MailboxConnection.objects.get(user=self.owner)
        self.assertEqual(conn.provider, MailboxConnection.PROVIDER_MICROSOFT)

        # Second user can also connect the same shared mailbox address
        self._login_user(self.staff)
        staff_cb = self._connect_via_oauth(
            'microsoft',
            mailbox_email='shared@kora.example',
            account_id='ms-oid-2',
        )
        self.assertEqual(staff_cb.status_code, 302)
        self.assertEqual(MailboxConnection.objects.filter(email='shared@kora.example').count(), 2)

    def test_send_from_record_creates_email_activity_visible_to_authorized_users(self):
        self._login_user(self.owner)
        self._connect_via_oauth('google', mailbox_email='founder@kora.example')

        with patch(
            'mainapp.service.mailbox_service.send_mailbox_email',
            return_value='gmail-msg-001',
        ) as mock_send:
            res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/send-email/',
                data=json.dumps(
                    {
                        'to': 'ama@client.example, AMA@client.example',
                        'cc': 'ops@client.example, ama@client.example',
                        'bcc': 'audit@kora.example',
                        'subject': 'Follow up on quote',
                        'body': 'Hello Ama,\nPlease find the updated quote.',
                    }
                ),
                content_type='application/json',
            )

        self.assertEqual(res.status_code, 201)
        mock_send.assert_called_once()
        kwargs = mock_send.call_args.kwargs
        self.assertEqual(kwargs['to_emails'], ['ama@client.example'])
        self.assertEqual(kwargs['cc_emails'], ['ops@client.example'])
        self.assertEqual(kwargs['bcc_emails'], ['audit@kora.example'])

        act_data = res.json()['activity']
        self.assertEqual(act_data['activity_type'], Activity.TYPE_EMAIL)
        self.assertEqual(act_data['email_from'], 'founder@kora.example')
        self.assertEqual(act_data['email_to'], ['ama@client.example'])
        self.assertEqual(act_data['email_cc'], ['ops@client.example'])
        self.assertEqual(act_data['email_bcc'], ['audit@kora.example'])
        self.assertEqual(act_data['email_subject'], 'Follow up on quote')
        self.assertIn('updated quote', act_data['email_body'])

        # Staff user who can see the workspace-visible Contact sees the email Activity
        self._login_user(self.staff)
        detail_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/'
        )
        self.assertEqual(detail_res.status_code, 200)
        activities = detail_res.json()['record']['activities']
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities[0]['activity_type'], Activity.TYPE_EMAIL)
        self.assertEqual(activities[0]['email_bcc'], ['audit@kora.example'])

        # Sent email activity cannot be edited via PATCH
        patch_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/records/activity/{act_data["id"]}/',
            data=json.dumps({'summary': 'Tampered summary'}),
            content_type='application/json',
        )
        self.assertEqual(patch_res.status_code, 400)

    def test_owner_only_record_email_activity_hidden_from_other_staff(self):
        self._login_user(self.owner)
        self._connect_via_oauth('microsoft', mailbox_email='founder@kora.example')

        with patch('mainapp.service.mailbox_service.send_mailbox_email', return_value='ms-1'):
            res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.private_contact.id}/send-email/',
                data=json.dumps(
                    {
                        'to': 'vip@client.example',
                        'subject': 'Private note',
                        'body': 'Confidential update.',
                    }
                ),
                content_type='application/json',
            )
        self.assertEqual(res.status_code, 201)

        self._login_user(self.staff)
        list_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/activity/?activity_type=email'
        )
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(len(list_res.json()['results']), 0)

    def test_recipient_cap_enforced(self):
        self._login_user(self.owner)
        self._connect_via_oauth('google', mailbox_email='founder@kora.example')
        too_many = [f'user{i}@client.example' for i in range(26)]
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/send-email/',
            data=json.dumps(
                {
                    'to': too_many,
                    'subject': 'Too many recipients',
                    'body': 'Hello',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn('25', res.json()['error'])

    def test_disconnect_refuses_further_sends_until_reconnected(self):
        self._login_user(self.owner)
        self._connect_via_oauth('google', mailbox_email='founder@kora.example')

        with patch('mainapp.service.mailbox_service.send_mailbox_email', return_value='g-1'):
            first = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/send-email/',
                data=json.dumps({'to': 'ama@client.example', 'subject': 'First', 'body': 'Hi'}),
                content_type='application/json',
            )
        self.assertEqual(first.status_code, 201)

        with patch('mainapp.service.mailbox_service.revoke_mailbox_token'):
            disc = self.client.post('/api/v1/mailbox/disconnect/')
        self.assertEqual(disc.status_code, 200)
        self.assertFalse(disc.json()['mailbox_connection']['connected'])

        refused = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/send-email/',
            data=json.dumps({'to': 'ama@client.example', 'subject': 'Second', 'body': 'Hi'}),
            content_type='application/json',
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(Activity.objects.filter(activity_type=Activity.TYPE_EMAIL).count(), 1)

    def test_revoked_refresh_token_marks_needs_reconnect_and_creates_no_activity(self):
        self._login_user(self.owner)
        MailboxConnection.objects.create(
            user=self.owner,
            workspace=self.workspace,
            provider=MailboxConnection.PROVIDER_GOOGLE,
            status=MailboxConnection.STATUS_CONNECTED,
            email='founder@kora.example',
            encrypted_access_token=encrypt_mailbox_token('expired-access'),
            encrypted_refresh_token=encrypt_mailbox_token('revoked-refresh'),
            token_expires_at=timezone.now() - timedelta(minutes=10),
        )

        with patch(
            'mainapp.integrations.mailbox_providers._http_post_form',
            return_value=(400, {}, 'invalid_grant', 'Token has been revoked.'),
        ):
            res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/send-email/',
                data=json.dumps({'to': 'ama@client.example', 'subject': 'Hello', 'body': 'Test'}),
                content_type='application/json',
            )

        self.assertEqual(res.status_code, 401)
        self.assertEqual(Activity.objects.filter(activity_type=Activity.TYPE_EMAIL).count(), 0)
        conn = MailboxConnection.objects.get(user=self.owner)
        self.assertEqual(conn.status, MailboxConnection.STATUS_NEEDS_RECONNECT)
        self.assertEqual(conn.encrypted_access_token, '')
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=self.workspace,
                object_type='mailbox_connection',
                field_name='status',
                new_value=MailboxConnection.STATUS_NEEDS_RECONNECT,
            ).exists()
        )

    def test_send_email_rejects_crlf_in_subject(self):
        self._login_user(self.owner)
        MailboxConnection.objects.create(
            user=self.owner,
            workspace=self.workspace,
            provider=MailboxConnection.PROVIDER_GOOGLE,
            status=MailboxConnection.STATUS_CONNECTED,
            email='founder@kora.example',
            encrypted_access_token=encrypt_mailbox_token('valid-access'),
            encrypted_refresh_token=encrypt_mailbox_token('valid-refresh'),
            token_expires_at=timezone.now() + timedelta(minutes=30),
        )

        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{self.contact.id}/send-email/',
            data=json.dumps({
                'to': 'ama@client.example',
                'subject': 'Hello\r\nBcc: attacker@evil.example',
                'body': 'Test',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn('line breaks', res.json().get('error', '').lower())
