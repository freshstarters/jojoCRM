import hashlib
import hmac
import json
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings

from mainapp.models import (
    Activity,
    Contact,
    FileAttachment,
    Lead,
    SmsWallet,
    User,
    WhatsAppConnection,
    Workspace,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.role_service import ensure_workspace_default_roles


def _sign_meta_payload(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


def _sign_arkesel_payload(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()


@override_settings(
    WHATSAPP_APP_SECRET='meta-platform-secret',
    WHATSAPP_WEBHOOK_VERIFY_TOKEN='meta-platform-verify',
    ARKESEL_WEBHOOK_SECRET='arkesel-test-secret',
    R2_ACCOUNT_ID='test-r2-acct',
    R2_ACCESS_KEY_ID='test-r2-key',
    R2_SECRET_ACCESS_KEY='test-r2-secret',
    R2_BUCKET_NAME='test-r2-bucket',
)
class S66WhatsAppAndInboundSmsTests(TestCase):
    def setUp(self):
        self.ws = Workspace.objects.create(
            name='Accra Traders Ltd',
            slug='accra-traders',
            business_type='retail_trading',
        )
        bt = initialize_workspace_catalog(self.ws, 'retail_trading')
        self.ws.business_type_label = bt.label
        self.ws.contact_label = bt.default_contact_label
        self.ws.save(update_fields=['business_type_label', 'contact_label'])

        owner_role, staff_role = ensure_workspace_default_roles(self.ws)
        self.owner = User.objects.create_user(
            email='owner@accra.example',
            password='StrongPassword123!',
            workspace=self.ws,
            role=owner_role,
            email_verified=True,
        )
        self.staff = User.objects.create_user(
            email='staff@accra.example',
            password='StrongPassword123!',
            workspace=self.ws,
            role=staff_role,
            email_verified=True,
        )
        self.contact = Contact.objects.create(
            workspace=self.ws,
            name='Ama Mensah',
            phone='0241234567',
            email='ama@example.com',
            owner=self.owner,
        )
        self.open_lead = Lead.objects.create(
            workspace=self.ws,
            name='Kwame Boateng',
            phone='+233209876543',
            status=Lead.STATUS_OPEN,
            owner=self.owner,
        )
        self.converted_lead = Lead.objects.create(
            workspace=self.ws,
            name='Converted Lead',
            phone='+233241234567',
            status=Lead.STATUS_CONVERTED,
            owner=self.owner,
        )

    def _login(self, user: User) -> Client:
        client = Client()
        resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': user.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        return client

    def _connect_whatsapp(self, client: Client):
        with patch(
            'mainapp.service.whatsapp_service.verify_whatsapp_phone_number',
            return_value={
                'phone_number_id': '104293847123456',
                'display_phone_number': '+233 24 000 1111',
                'verified_name': 'Accra Traders',
            },
        ):
            return client.post(
                f'/api/v1/workspaces/{self.ws.slug}/whatsapp/connect/',
                data=json.dumps(
                    {
                        'phone_number_id': '104293847123456',
                        'waba_id': '999888777666',
                        'access_token': 'EAA_TEST_TOKEN',
                        'app_secret': 'ws-app-secret',
                        'verify_token': 'ws-verify-token',
                        'calling_enabled': True,
                    }
                ),
                content_type='application/json',
            )

    def test_connect_requires_owner_and_fails_closed_without_token(self):
        staff_client = self._login(self.staff)
        resp = staff_client.post(
            f'/api/v1/workspaces/{self.ws.slug}/whatsapp/connect/',
            data=json.dumps({'phone_number_id': '123', 'waba_id': '456', 'access_token': 'tok'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 403)

        owner_client = self._login(self.owner)
        missing_token_resp = owner_client.post(
            f'/api/v1/workspaces/{self.ws.slug}/whatsapp/connect/',
            data=json.dumps({'phone_number_id': '123', 'waba_id': '456'}),
            content_type='application/json',
        )
        self.assertEqual(missing_token_resp.status_code, 503)

        ok_resp = self._connect_whatsapp(owner_client)
        self.assertEqual(ok_resp.status_code, 200)
        self.assertTrue(ok_resp.json()['whatsapp_connection']['connected'])

    def test_webhook_challenge_and_signature_fail_closed(self):
        owner_client = self._login(self.owner)
        self._connect_whatsapp(owner_client)

        anon = Client()
        bad_get = anon.get(
            '/api/v1/webhooks/whatsapp/?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=12345'
        )
        self.assertEqual(bad_get.status_code, 403)

        ok_get = anon.get(
            '/api/v1/webhooks/whatsapp/?hub.mode=subscribe&hub.verify_token=ws-verify-token&hub.challenge=98765'
        )
        self.assertEqual(ok_get.status_code, 200)
        self.assertEqual(ok_get.content.decode(), '98765')

        body = json.dumps(
            {
                'entry': [
                    {
                        'changes': [
                            {
                                'field': 'messages',
                                'value': {
                                    'metadata': {'phone_number_id': '104293847123456'},
                                    'messages': [],
                                },
                            }
                        ]
                    }
                ]
            }
        ).encode('utf-8')
        bad_sig = anon.post(
            '/api/v1/webhooks/whatsapp/',
            data=body,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256='sha256=deadbeef',
        )
        self.assertEqual(bad_sig.status_code, 401)

    def test_inbound_text_audio_non_audio_and_unknown_numbers(self):
        owner_client = self._login(self.owner)
        self._connect_whatsapp(owner_client)
        anon = Client()

        payload = {
            'entry': [
                {
                    'changes': [
                        {
                            'field': 'messages',
                            'value': {
                                'metadata': {'phone_number_id': '104293847123456'},
                                'messages': [
                                    {
                                        'id': 'wamid.text.1',
                                        'from': '233241234567',
                                        'timestamp': '1764900000',
                                        'type': 'text',
                                        'text': {'body': 'Hello, please send my invoice.'},
                                    },
                                    {
                                        'id': 'wamid.audio.1',
                                        'from': '233209876543',
                                        'timestamp': '1764900010',
                                        'type': 'audio',
                                        'audio': {'id': 'media-audio-1', 'mime_type': 'audio/ogg', 'voice': True},
                                    },
                                    {
                                        'id': 'wamid.image.1',
                                        'from': '233241234567',
                                        'timestamp': '1764900020',
                                        'type': 'image',
                                        'image': {'id': 'media-img-1', 'caption': 'Receipt photo'},
                                    },
                                    {
                                        'id': 'wamid.unknown.1',
                                        'from': '233559999999',
                                        'timestamp': '1764900030',
                                        'type': 'text',
                                        'text': {'body': 'Unknown sender secret text'},
                                    },
                                ],
                                'message_echoes': [
                                    {
                                        'id': 'wamid.echo.1',
                                        'to': '233241234567',
                                        'timestamp': '1764900040',
                                        'type': 'text',
                                        'text': {'body': 'Sure, sending it now.'},
                                    }
                                ],
                            },
                        }
                    ]
                }
            ]
        }
        raw = json.dumps(payload).encode('utf-8')
        with (
            patch(
                'mainapp.service.whatsapp_service.fetch_whatsapp_media_bytes',
                return_value=(b'OggS-test-audio', 'audio/ogg', 'whatsapp-audio-media.ogg'),
            ) as mock_fetch_audio,
            patch('mainapp.service.whatsapp_service.put_object') as mock_put_object,
        ):
            resp = anon.post(
                '/api/v1/webhooks/whatsapp/',
                data=raw,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign_meta_payload(raw, 'ws-app-secret'),
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data['logged_count'], 4)
            self.assertEqual(data['skipped_unknown'], 1)
            # Audio fetched & stored once; image never fetched or stored.
            self.assertEqual(mock_fetch_audio.call_count, 1)
            self.assertEqual(mock_put_object.call_count, 1)

        # Converted lead should not receive activities.
        self.assertFalse(
            Activity.objects.filter(
                workspace=self.ws,
                target_object_type='lead',
                target_object_id=self.converted_lead.id,
            ).exists()
        )
        # Only 1 FileAttachment exists (the audio file on open_lead; no image stored).
        files = list(FileAttachment.objects.filter(workspace=self.ws))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].target_object_type, 'lead')
        self.assertEqual(files[0].target_object_id, self.open_lead.id)
        self.assertTrue(files[0].mime_type.startswith('audio/'))

        # Inline playback download works.
        with patch('mainapp.service.file_service.get_object', return_value=(b'OggS-test-audio', 'audio/ogg')):
            dl = owner_client.get(
                f'/api/v1/workspaces/{self.ws.slug}/records/lead/{self.open_lead.id}/files/{files[0].id}/download/?disposition=inline'
            )
            self.assertEqual(dl.status_code, 200)
            self.assertIn('inline;', dl['Content-Disposition'])

        # Unknown sender did not create Contact/Lead and does not appear in search.
        self.assertEqual(Contact.objects.filter(workspace=self.ws).count(), 1)
        search_resp = owner_client.get(f'/api/v1/workspaces/{self.ws.slug}/search/?q=Unknown%20sender')
        self.assertEqual(search_resp.status_code, 200)
        self.assertEqual(search_resp.json().get('total_count', 0), 0)

    def test_calling_webhook_upserts_and_disconnect_stops_sync(self):
        owner_client = self._login(self.owner)
        self._connect_whatsapp(owner_client)
        anon = Client()

        ringing = json.dumps(
            {
                'entry': [
                    {
                        'changes': [
                            {
                                'field': 'calls',
                                'value': {
                                    'metadata': {'phone_number_id': '104293847123456'},
                                    'calls': [
                                        {
                                            'id': 'wacid.call.1',
                                            'from': '233241234567',
                                            'direction': 'user_initiated',
                                            'event': 'connect',
                                            'timestamp': '1764900100',
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                ]
            }
        ).encode('utf-8')
        resp1 = anon.post(
            '/api/v1/webhooks/whatsapp/',
            data=ringing,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign_meta_payload(ringing, 'ws-app-secret'),
        )
        self.assertEqual(resp1.status_code, 200)

        terminated = json.dumps(
            {
                'entry': [
                    {
                        'changes': [
                            {
                                'field': 'calls',
                                'value': {
                                    'metadata': {'phone_number_id': '104293847123456'},
                                    'calls': [
                                        {
                                            'id': 'wacid.call.1',
                                            'from': '233241234567',
                                            'direction': 'user_initiated',
                                            'event': 'terminate',
                                            'duration': 135,
                                            'timestamp': '1764900235',
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                ]
            }
        ).encode('utf-8')
        resp2 = anon.post(
            '/api/v1/webhooks/whatsapp/',
            data=terminated,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign_meta_payload(terminated, 'ws-app-secret'),
        )
        self.assertEqual(resp2.status_code, 200)

        calls = list(
            Activity.objects.filter(
                workspace=self.ws,
                activity_type=Activity.TYPE_CALL,
                call_channel='whatsapp',
                target_object_type='contact',
                target_object_id=self.contact.id,
            )
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].call_direction, 'inbound')
        self.assertEqual(calls[0].call_status, 'completed')
        self.assertEqual(calls[0].call_duration_seconds, 135)

        # Synced call cannot be edited.
        patch_resp = owner_client.patch(
            f'/api/v1/workspaces/{self.ws.slug}/records/activity/{calls[0].id}/',
            data=json.dumps({'summary': 'Tamper'}),
            content_type='application/json',
        )
        self.assertEqual(patch_resp.status_code, 400)

        # Disconnect stops new syncing while keeping existing timeline logs.
        disc = owner_client.post(
            f'/api/v1/workspaces/{self.ws.slug}/whatsapp/disconnect/',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(disc.status_code, 200)
        self.assertFalse(disc.json()['whatsapp_connection']['connected'])

        after_disc = json.dumps(
            {
                'entry': [
                    {
                        'changes': [
                            {
                                'field': 'messages',
                                'value': {
                                    'metadata': {'phone_number_id': '104293847123456'},
                                    'messages': [
                                        {
                                            'id': 'wamid.after.disc',
                                            'from': '233241234567',
                                            'timestamp': '1764900500',
                                            'type': 'text',
                                            'text': {'body': 'Should not sync'},
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                ]
            }
        ).encode('utf-8')
        resp3 = anon.post(
            f'/api/v1/webhooks/whatsapp/{self.ws.slug}/',
            data=after_disc,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign_meta_payload(after_disc, 'meta-platform-secret'),
        )
        self.assertEqual(resp3.status_code, 200)
        self.assertTrue(resp3.json().get('ignored'))
        # Existing call log still preserved.
        self.assertTrue(Activity.objects.filter(id=calls[0].id).exists())

    def test_outbound_whatsapp_send_and_manual_call_with_audio(self):
        owner_client = self._login(self.owner)
        self._connect_whatsapp(owner_client)

        with patch(
            'mainapp.service.whatsapp_service.send_whatsapp_text_message',
            return_value={'provider_message_id': 'wamid.out.1', 'raw': {}},
        ):
            send_resp = owner_client.post(
                f'/api/v1/workspaces/{self.ws.slug}/records/contact/{self.contact.id}/send-whatsapp/',
                data=json.dumps({'mode': 'text', 'body': 'Your order is ready for pickup.'}),
                content_type='application/json',
            )
            self.assertEqual(send_resp.status_code, 201)
            self.assertEqual(send_resp.json()['activity']['whatsapp_direction'], 'outbound')

        # Manual call with optional audio upload
        audio = SimpleUploadedFile('call.ogg', b'OggS-manual', content_type='audio/ogg')
        with patch('mainapp.service.file_service.put_object'):
            manual_resp = owner_client.post(
                f'/api/v1/workspaces/{self.ws.slug}/records/contact/{self.contact.id}/activities/',
                data={
                    'activity_type': 'call',
                    'summary': 'Follow-up phone call',
                    'call_channel': 'phone',
                    'call_direction': 'outbound',
                    'call_status': 'completed',
                    'call_duration_seconds': '90',
                    'audio_file': audio,
                },
            )
            self.assertEqual(manual_resp.status_code, 201)
            act_data = manual_resp.json()['record']
            self.assertEqual(act_data['call_channel'], 'phone')
            self.assertEqual(act_data['call_duration_seconds'], 90)
            self.assertIsNotNone(act_data['audio_file'])

    def test_arkesel_inbound_sms_reply_logging_and_opt_out_precedence(self):
        SmsWallet.objects.create(workspace=self.ws, inbound_shortcode='1404', approved_sender_id='ACCRA')
        anon = Client()

        # 1. Non-opt-out inbound SMS reply from known Contact -> logs inbound sms Activity.
        inbound_body = json.dumps(
            {
                'event': 'inbound_sms',
                'from': '0241234567',
                'to': '1404',
                'message': 'Yes please deliver tomorrow morning.',
                'message_id': 'ark-in-1',
            }
        ).encode('utf-8')
        resp1 = anon.post(
            '/api/v1/webhooks/arkesel/sms/',
            data=inbound_body,
            content_type='application/json',
            HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=_sign_arkesel_payload(inbound_body, 'arkesel-test-secret'),
        )
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.json()['handled'], 'inbound_sms')
        self.assertEqual(resp1.json()['logged_count'], 1)
        act = Activity.objects.get(
            workspace=self.ws,
            activity_type=Activity.TYPE_SMS,
            sms_direction='inbound',
        )
        self.assertEqual(act.sms_from_phone, '+233241234567')
        self.assertEqual(act.sms_body, 'Yes please deliver tomorrow morning.')

        # 2. Unknown number inbound SMS -> skipped (0 logged).
        unknown_body = json.dumps(
            {
                'event': 'inbound_sms',
                'from': '0551112223',
                'to': '1404',
                'message': 'Who is this?',
                'message_id': 'ark-in-2',
            }
        ).encode('utf-8')
        resp2 = anon.post(
            '/api/v1/webhooks/arkesel/sms/',
            data=unknown_body,
            content_type='application/json',
            HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=_sign_arkesel_payload(unknown_body, 'arkesel-test-secret'),
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()['logged_count'], 0)

        # 3. STOP opt-out keeps S6.3 behavior only (turns off sms_consent, does NOT log inbound sms Activity).
        stop_body = json.dumps(
            {
                'event': 'inbound_sms',
                'from': '0241234567',
                'sender_id': 'ACCRA',
                'workspace_slug': self.ws.slug,
                'message': 'STOP',
            }
        ).encode('utf-8')
        resp3 = anon.post(
            '/api/v1/webhooks/arkesel/sms/',
            data=stop_body,
            content_type='application/json',
            HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=_sign_arkesel_payload(stop_body, 'arkesel-test-secret'),
        )
        self.assertEqual(resp3.status_code, 200)
        self.assertEqual(resp3.json()['handled'], 'opt_out')
        self.contact.refresh_from_db()
        self.assertFalse(self.contact.sms_consent)
        self.assertEqual(
            Activity.objects.filter(
                workspace=self.ws,
                activity_type=Activity.TYPE_SMS,
                sms_direction='inbound',
            ).count(),
            1,
        )
