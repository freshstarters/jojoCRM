"""Tests for S8.5 Public marketing website backend endpoints, contact inquiries, and reserved slugs."""

import json
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings

from ..models import ContactInquiry


class PublicWebsiteBackendTests(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def tearDown(self):
        cache.clear()
        super().tearDown()

    @override_settings(
        CONTACT_INQUIRY_RECIPIENT_EMAIL='private-inbox@jojocrm.internal',
        PUBLIC_SUPPORT_EMAIL='',
    )
    def test_public_contact_config_hides_private_recipient_email(self):
        res = self.client.get('/api/v1/public/contact/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIsNone(body['public_support_email'])
        self.assertNotIn('private-inbox@jojocrm.internal', json.dumps(body))
        self.assertTrue(len(body['topics']) >= 5)
        self.assertTrue(len(body['team_sizes']) >= 4)

    @override_settings(
        CONTACT_INQUIRY_RECIPIENT_EMAIL='private-inbox@jojocrm.internal',
        PUBLIC_SUPPORT_EMAIL='hello@jojocrm.com',
    )
    def test_public_contact_config_exposes_explicit_public_support_email(self):
        res = self.client.get('/api/v1/public/contact/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['public_support_email'], 'hello@jojocrm.com')
        self.assertNotIn('private-inbox@jojocrm.internal', json.dumps(body))

    def test_contact_inquiry_validation_errors(self):
        res = self.client.post(
            '/api/v1/public/contact/',
            data=json.dumps({
                'full_name': 'A',
                'email': 'not-an-email',
                'topic': 'unknown_topic',
                'business_type': 'not_a_pack',
                'team_size': 'huge',
                'message': 'Too short',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)
        body = res.json()
        self.assertIn('field_errors', body)
        for key in ('full_name', 'email', 'topic', 'business_type', 'team_size', 'message'):
            self.assertIn(key, body['field_errors'])
        self.assertEqual(ContactInquiry.objects.count(), 0)

    @override_settings(
        CONTACT_INQUIRY_RECIPIENT_EMAIL='',
        BYPASS_GEO_CHECK=False,
        IPINFO_TOKEN='',
    )
    def test_contact_inquiry_records_globally_without_recipient_or_geo_gate(self):
        res = self.client.post(
            '/api/v1/public/contact/',
            data=json.dumps({
                'full_name': 'Kwame Mensah',
                'email': 'KWAME@Example.com',
                'company_name': 'Kora Industrial Ltd',
                'phone': '+233 24 000 1111',
                'business_type': 'retail_trading',
                'team_size': '6-15',
                'topic': 'pricing_billing',
                'message': 'We have 10 staff across Accra and Kumasi and would like to confirm yearly GHS billing.',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        body = res.json()
        self.assertTrue(body['recorded'])
        self.assertFalse(body['email_dispatched'])
        self.assertTrue(body['reference_code'].startswith('INQ-'))

        inquiry = ContactInquiry.objects.get(reference_code=body['reference_code'])
        self.assertEqual(inquiry.full_name, 'Kwame Mensah')
        self.assertEqual(inquiry.email, 'kwame@example.com')
        self.assertEqual(inquiry.company_name, 'Kora Industrial Ltd')
        self.assertEqual(inquiry.business_type, 'retail_trading')
        self.assertEqual(inquiry.email_dispatch_status, ContactInquiry.DISPATCH_SKIPPED_UNCONFIGURED)
        self.assertFalse(inquiry.email_dispatched)

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@jojocrm.com',
        CONTACT_INQUIRY_RECIPIENT_EMAIL='sales@jojocrm.com',
    )
    def test_contact_inquiry_dispatches_email_when_recipient_and_email_configured(self):
        mail.outbox.clear()
        res = self.client.post(
            '/api/v1/public/contact/',
            data=json.dumps({
                'full_name': 'Ama Boateng',
                'email': 'ama@clinic.gh',
                'company_name': 'Accra Care Clinic',
                'topic': 'onboarding_packs',
                'business_type': 'healthcare_wellness',
                'message': 'Can we migrate our patient appointments and follow-up visits into jojoCRM?',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        body = res.json()
        self.assertTrue(body['recorded'])
        self.assertTrue(body['email_dispatched'])

        inquiry = ContactInquiry.objects.get(reference_code=body['reference_code'])
        self.assertEqual(inquiry.email_dispatch_status, ContactInquiry.DISPATCH_SENT)
        self.assertEqual(inquiry.email_dispatch_error, '')
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, ['sales@jojocrm.com'])
        self.assertEqual(sent.reply_to, ['ama@clinic.gh'])
        self.assertIn(inquiry.reference_code, sent.subject)
        self.assertIn('Accra Care Clinic', sent.body)

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
        EMAIL_HOST='smtp.gmail.com',
        EMAIL_PORT=465,
        EMAIL_HOST_USER='',
        EMAIL_HOST_PASSWORD='',
        DEFAULT_FROM_EMAIL='',
        CONTACT_INQUIRY_RECIPIENT_EMAIL='sales@jojocrm.com',
    )
    def test_contact_inquiry_email_fails_closed_when_smtp_credentials_missing(self):
        res = self.client.post(
            '/api/v1/public/contact/',
            data=json.dumps({
                'full_name': 'Yaw Osei',
                'email': 'yaw@logistics.gh',
                'topic': 'sales_demo',
                'message': 'Please share details about tracking shipments and vehicles for our fleet.',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        body = res.json()
        self.assertTrue(body['recorded'])
        self.assertFalse(body['email_dispatched'])

        inquiry = ContactInquiry.objects.get(reference_code=body['reference_code'])
        self.assertFalse(inquiry.email_dispatched)
        self.assertEqual(inquiry.email_dispatch_status, ContactInquiry.DISPATCH_FAILED)
        self.assertIn('not configured', inquiry.email_dispatch_error.lower())

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@jojocrm.com',
        CONTACT_INQUIRY_RECIPIENT_EMAIL='sales@jojocrm.com',
    )
    def test_contact_inquiry_honeypot_ignores_bot_submission(self):
        mail.outbox.clear()
        res = self.client.post(
            '/api/v1/public/contact/',
            data=json.dumps({
                'full_name': 'Bot User',
                'email': 'bot@spam.invalid',
                'topic': 'other',
                'message': 'Buy spam links right now!',
                'website': 'https://spam.example.com',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(ContactInquiry.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        CONTACT_INQUIRY_RECIPIENT_EMAIL='',
        CONTACT_INQUIRY_RATE_LIMIT_PER_WINDOW=2,
        CONTACT_INQUIRY_RATE_LIMIT_WINDOW_SECONDS=900,
    )
    def test_contact_inquiry_rate_limit_enforced(self):
        payload = {
            'full_name': 'Kojo Appiah',
            'email': 'kojo@example.gh',
            'topic': 'support',
            'message': 'Checking rate limiting behavior for public contact submissions.',
        }
        for _ in range(2):
            res = self.client.post(
                '/api/v1/public/contact/',
                data=json.dumps(payload),
                content_type='application/json',
                REMOTE_ADDR='41.215.10.20',
            )
            self.assertEqual(res.status_code, 201)

        blocked = self.client.post(
            '/api/v1/public/contact/',
            data=json.dumps(payload),
            content_type='application/json',
            REMOTE_ADDR='41.215.10.20',
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(ContactInquiry.objects.count(), 2)

    @patch('mainapp.views.auth_views.check_request_connection_is_clearly_ghana', return_value=True)
    def test_marketing_routes_are_reserved_workspace_slugs(self, _mock_geo):
        for slug in ('about', 'contact', 'pricing', 'faq', 'terms'):
            res = self.client.post(
                '/api/v1/signup/',
                data=json.dumps({
                    'workspace_name': f'{slug.title()} Co',
                    'slug': slug,
                    'business_type': 'general_services',
                    'email': f'owner-{slug}@example.gh',
                    'password': 'StrongPassword123!',
                    'privacy_terms_accepted': True,
                }),
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 400, f'Expected reserved slug {slug!r} to be rejected')
            self.assertIn('reserved', res.json().get('error', '').lower())

    @override_settings(
        SEAT_PRICE_MONTHLY_GHS='40.00',
        SEAT_PRICE_YEARLY_GHS='400.00',
        SEAT_MINIMUM_BILLABLE_SEATS=5,
        SEAT_TRIAL_DAYS=60,
        SEAT_PENDING_SETUP_GRACE_HOURS=48,
    )
    def test_public_seat_pricing_exposes_floor_high_water_mark_and_policies(self):
        res = self.client.get('/api/v1/public/seat-pricing/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['pricing_configured'])
        self.assertEqual(body['currency'], 'GHS')
        self.assertEqual(body['monthly_price_ghs'], '40.00')
        self.assertEqual(body['yearly_price_ghs'], '400.00')
        self.assertEqual(body['minimum_billable_seats'], 5)
        self.assertEqual(body['minimum_monthly_total_ghs'], '200.00')
        self.assertEqual(body['minimum_yearly_total_ghs'], '2000.00')
        self.assertEqual(body['trial_days'], 60)
        self.assertEqual(body['pending_setup_grace_hours'], 48)
        self.assertTrue(body['all_features_included'])
        self.assertFalse(body['free_plan_available'])
        self.assertIn('highest active verified seat count', body['high_water_mark_policy'])
        self.assertEqual(
            [p['key'] for p in body['mobile_money_providers']],
            ['mtn', 'telecel', 'airteltigo'],
        )

    @override_settings(
        SEAT_PRICE_MONTHLY_GHS='',
        SEAT_PRICE_YEARLY_GHS='',
    )
    def test_public_seat_pricing_marks_unconfigured_when_rates_blank(self):
        res = self.client.get('/api/v1/public/seat-pricing/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body['pricing_configured'])
        self.assertIsNone(body['monthly_price_ghs'])
        self.assertIsNone(body['yearly_price_ghs'])
